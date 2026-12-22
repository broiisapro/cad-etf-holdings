"""Tests for fund-metrics and flow-estimate sanity checks (issue #229).

Each check is exercised on a small hand-built metrics series; the QA and CLI
integration tests prove findings are counted as warnings only and never change
a flow row or the QA exit code.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import polars as pl
import pytest
from typer.testing import CliRunner

from etfh.analytics import FundNotFoundError
from etfh.cli import app
from etfh.flowcheck import (
    ABSOLUTE_TOLERANCE,
    AUM_IDENTITY_TOLERANCE,
    FLOW_CHECK_COLUMNS,
    FLOW_RESIDUAL_TOLERANCE,
    NAV_JUMP_THRESHOLD,
    STALE_AFTER_DAYS,
    flow_checks,
)
from etfh.qa import exit_code, render, render_json, render_markdown, summarize
from etfh.schema import DDL_FUND_METRICS, DDL_HOLDINGS
from tests._analytics_helpers import make_con, metric

runner = CliRunner()

_NOV_2 = date(2026, 11, 2)
_NOV_3 = date(2026, 11, 3)
_NOV_4 = date(2026, 11, 4)
_NOV_5 = date(2026, 11, 5)
_NOV_6 = date(2026, 11, 6)

_KNOWN_2 = datetime(2026, 11, 2, 22, tzinfo=UTC)
_KNOWN_3 = datetime(2026, 11, 3, 22, tzinfo=UTC)
_KNOWN_4 = datetime(2026, 11, 4, 22, tzinfo=UTC)
_KNOWN_5 = datetime(2026, 11, 5, 22, tzinfo=UTC)


def _checks(frame: pl.DataFrame, check: str) -> list[dict[str, Any]]:
    return [row for row in frame.iter_rows(named=True) if row["check"] == check]


def test_clean_series_has_no_findings_and_typed_columns() -> None:
    con = make_con(
        metrics=[
            metric(
                "CLEAN",
                _NOV_2,
                nav=25.0,
                shares=1_000_000.0,
                aum=25_000_000.0,
                known_at=_KNOWN_2,
            ),
            metric(
                "CLEAN",
                _NOV_3,
                nav=25.5,
                shares=1_040_000.0,
                aum=26_520_000.0,
                known_at=_KNOWN_3,
            ),
        ]
    )
    frame = flow_checks(con, _NOV_4)
    assert frame.is_empty()
    assert frame.columns == list(FLOW_CHECK_COLUMNS)


def test_aum_identity_mismatch_beyond_tolerance_is_flagged() -> None:
    con = make_con(
        metrics=[metric("BAD", _NOV_2, nav=10.0, shares=100.0, aum=1200.0, known_at=_KNOWN_2)]
    )
    frame = flow_checks(con, _NOV_3)
    identity = _checks(frame, "aum_identity")
    assert len(identity) == 1
    # The 0.5 % relative tolerance dominates the 1.0 currency floor: 6.0 here.
    assert identity[0]["observed"] == pytest.approx(1200.0)
    assert identity[0]["expected"] == pytest.approx(1000.0)
    assert identity[0]["tolerance"] == pytest.approx(
        max(ABSOLUTE_TOLERANCE, AUM_IDENTITY_TOLERANCE * 1200.0)
    )
    assert identity[0]["severity"] == "warning"
    assert identity[0]["as_of_date"] == _NOV_2
    assert "AUM" in identity[0]["detail"]


def test_aum_identity_within_tolerance_is_not_flagged() -> None:
    # 100 x 10 = 1000; a 4.0 difference is under the 5.0 relative tolerance.
    con = make_con(
        metrics=[metric("OK", _NOV_2, nav=10.0, shares=100.0, aum=1004.0, known_at=_KNOWN_2)]
    )
    frame = flow_checks(con, _NOV_3)
    assert _checks(frame, "aum_identity") == []
    # The same row still fails the tighter flow residual is impossible without
    # a previous date, so a single row yields nothing.
    assert frame.is_empty()


def test_shares_in_thousands_is_diagnosed_as_unit_scale_not_identity() -> None:
    # Shares reported as "100" when the real count is 100,000 units.
    con = make_con(
        metrics=[
            metric(
                "THOU",
                _NOV_2,
                nav=10.0,
                shares=100.0,
                aum=1_000_000.0,
                known_at=_KNOWN_2,
            )
        ]
    )
    frame = flow_checks(con, _NOV_3)
    scale = _checks(frame, "shares_unit_scale")
    assert len(scale) == 1
    assert scale[0]["observed"] == pytest.approx(1000.0)
    assert scale[0]["expected"] == pytest.approx(1.0)
    assert "thousands" in scale[0]["detail"]
    assert _checks(frame, "aum_identity") == []


def test_shares_1000x_too_large_is_diagnosed_as_unit_scale() -> None:
    # Shares reported as 100,000 units when the real count is 100 thousands.
    con = make_con(
        metrics=[
            metric(
                "UNITS",
                _NOV_2,
                nav=10.0,
                shares=100_000.0,
                aum=1000.0,
                known_at=_KNOWN_2,
            )
        ]
    )
    frame = flow_checks(con, _NOV_3)
    scale = _checks(frame, "shares_unit_scale")
    assert len(scale) == 1
    assert scale[0]["observed"] == pytest.approx(0.001)
    assert "1000x too large" in scale[0]["detail"]
    assert _checks(frame, "aum_identity") == []


def test_nav_jump_over_20_percent_between_consecutive_dates_is_flagged() -> None:
    con = make_con(
        metrics=[
            metric("JUMP", _NOV_2, nav=10.0, shares=100.0, aum=1000.0, known_at=_KNOWN_2),
            metric("JUMP", _NOV_3, nav=12.5, shares=100.0, aum=1250.0, known_at=_KNOWN_3),
        ]
    )
    frame = flow_checks(con, _NOV_4)
    jumps = _checks(frame, "nav_jump")
    assert len(jumps) == 1
    assert jumps[0]["observed"] == pytest.approx(0.25)
    assert jumps[0]["tolerance"] == pytest.approx(NAV_JUMP_THRESHOLD)
    assert jumps[0]["prev_as_of_date"] == _NOV_2
    assert jumps[0]["as_of_date"] == _NOV_3
    # The AUM identity is consistent on both dates, so no other finding.
    assert frame.height == 1


def test_nav_move_of_exactly_20_percent_is_not_a_jump() -> None:
    con = make_con(
        metrics=[
            metric("EDGE", _NOV_2, nav=10.0, shares=100.0, aum=1000.0, known_at=_KNOWN_2),
            metric("EDGE", _NOV_3, nav=12.0, shares=100.0, aum=1200.0, known_at=_KNOWN_3),
        ]
    )
    assert flow_checks(con, _NOV_4).is_empty()


def test_flow_residual_compares_aum_change_with_flow_plus_nav_return() -> None:
    con = make_con(
        metrics=[
            metric("RES", _NOV_2, nav=10.0, shares=100.0, aum=1000.0, known_at=_KNOWN_2),
            metric("RES", _NOV_3, nav=11.0, shares=110.0, aum=1300.0, known_at=_KNOWN_3),
        ]
    )
    frame = flow_checks(con, _NOV_4)
    residual = _checks(frame, "flow_residual")
    assert len(residual) == 1
    row = residual[0]
    # flow = 10 x 11 = 110; prev AUM x 10 % NAV return = 100; expected = 210.
    # Actual AUM change = 300, so the residual is 90.
    assert row["observed"] == pytest.approx(90.0)
    assert row["expected"] == pytest.approx(0.0)
    assert row["tolerance"] == pytest.approx(
        max(ABSOLUTE_TOLERANCE, FLOW_RESIDUAL_TOLERANCE * 1300.0)
    )
    assert row["prev_as_of_date"] == _NOV_2
    assert row["as_of_date"] == _NOV_3
    # The inconsistent AUM on Nov 3 also breaks the identity itself.
    assert len(_checks(frame, "aum_identity")) == 1


def test_flow_residual_skips_a_nav_only_date_and_uses_the_previous_shares_date() -> None:
    con = make_con(
        metrics=[
            metric("GAP", _NOV_2, nav=10.0, shares=100.0, aum=1000.0, known_at=_KNOWN_2),
            metric("GAP", _NOV_3, nav=11.0, shares=None, aum=None, known_at=_KNOWN_3),
            metric("GAP", _NOV_4, nav=12.0, shares=110.0, aum=1320.0, known_at=_KNOWN_4),
        ]
    )
    # Nov 4 has no shares date on Nov 3, so the flow compares Nov 2 -> Nov 4:
    # flow = 10 x 12 = 120; prev AUM x 20 % = 200; expected change = 320 = actual.
    assert flow_checks(con, _NOV_5).is_empty()


def test_stale_factsheet_is_flagged_when_fetched_more_than_the_threshold_later() -> None:
    stale_as_of = date(2024, 9, 30)
    known = datetime(2026, 10, 27, 18, tzinfo=UTC)
    con = make_con(
        metrics=[
            metric(
                "OLD",
                stale_as_of,
                nav=10.0,
                shares=100.0,
                aum=1000.0,
                known_at=known,
            )
        ]
    )
    frame = flow_checks(con, date(2026, 10, 27))
    stale = _checks(frame, "stale_factsheet")
    assert len(stale) == 1
    assert stale[0]["observed"] == float((date(2026, 10, 27) - stale_as_of).days)
    assert stale[0]["tolerance"] == float(STALE_AFTER_DAYS)
    assert stale[0]["severity"] == "warning"
    assert "days" in stale[0]["detail"]


def test_fresh_factsheet_at_the_threshold_boundary_is_not_stale() -> None:
    accepted = date(2026, 9, 30)
    at_threshold = accepted + timedelta(days=STALE_AFTER_DAYS)
    known_ok = datetime(at_threshold.year, at_threshold.month, at_threshold.day, 18, tzinfo=UTC)
    con = make_con(
        metrics=[
            metric(
                "FRESH",
                accepted,
                nav=10.0,
                shares=100.0,
                aum=1000.0,
                known_at=known_ok,
            ),
            metric(
                "STALE",
                accepted,
                nav=10.0,
                shares=100.0,
                aum=1000.0,
                known_at=known_ok + timedelta(days=1),
            ),
        ]
    )
    later = at_threshold + timedelta(days=2)
    frame = flow_checks(con, later)
    stale = _checks(frame, "stale_factsheet")
    assert [row["fund_ticker"] for row in stale] == ["STALE"]


def test_republished_metrics_version_known_later_does_not_change_earlier_asof() -> None:
    con = make_con(
        metrics=[
            metric(
                "REP",
                _NOV_2,
                nav=10.0,
                shares=100.0,
                aum=1000.0,
                known_at=_KNOWN_2,
                file_version=1,
            ),
            metric(
                "REP",
                _NOV_2,
                nav=10.0,
                shares=100.0,
                aum=2_000_000.0,
                known_at=_KNOWN_5,
                file_version=2,
            ),
        ]
    )
    before = flow_checks(con, _NOV_4)
    assert before.is_empty()
    after = flow_checks(con, _NOV_6)
    assert [row["check"] for row in after.iter_rows(named=True)] == ["aum_identity"]


def test_findings_can_be_filtered_by_fund_and_date_range() -> None:
    con = make_con(
        metrics=[
            metric("ONE", _NOV_2, nav=10.0, shares=100.0, aum=10_000.0, known_at=_KNOWN_2),
            metric("TWO", _NOV_3, nav=10.0, shares=100.0, aum=10_000.0, known_at=_KNOWN_3),
        ]
    )
    all_findings = flow_checks(con, _NOV_4)
    assert {row["fund_ticker"] for row in all_findings.iter_rows(named=True)} == {"ONE", "TWO"}
    only_one = flow_checks(con, _NOV_4, fund="ONE")
    assert {row["fund_ticker"] for row in only_one.iter_rows(named=True)} == {"ONE"}
    only_nov_3 = flow_checks(con, _NOV_4, start=_NOV_3, end=_NOV_3)
    assert [row["as_of_date"] for row in only_nov_3.iter_rows(named=True)] == [_NOV_3]
    with pytest.raises(ValueError):
        flow_checks(con, _NOV_4, start=_NOV_3, end=_NOV_2)


def test_unknown_fund_and_missing_metrics_table_degrade_sensibly() -> None:
    con = make_con()
    assert flow_checks(con, _NOV_4).is_empty()
    with pytest.raises(FundNotFoundError):
        flow_checks(con, _NOV_4, fund="NOPE")
    bare = duckdb.connect(":memory:")
    try:
        assert flow_checks(bare, _NOV_4).is_empty()
    finally:
        bare.close()


def test_qa_fund_metrics_section_counts_flow_checks_as_warnings_only() -> None:
    con = make_con(
        metrics=[metric("QA", _NOV_2, nav=10.0, shares=100.0, aum=1200.0, known_at=_KNOWN_2)]
    )
    summary = summarize(con)
    assert summary.metrics.errors == 0
    assert summary.metrics.flow_warnings == 1
    assert summary.metrics.flow_checks == (("aum_identity", 1),)
    assert summary.metrics.warnings == 1
    assert exit_code(summary) == 0

    text = render(summary)
    metrics_section = text.split("fund metrics:", 1)[1]
    assert "  flow checks: 1 warning(s) (warnings only)" in metrics_section
    assert "    aum_identity: 1" in metrics_section

    markdown = render_markdown(summary)
    assert "- flow checks: 1 warning(s) (warnings only)" in markdown
    assert "- flow-check counts: aum_identity (1)" in markdown

    payload = json.loads(render_json(summary))
    assert payload["fund_metrics"]["flow_warnings"] == 1
    assert payload["fund_metrics"]["flow_checks"] == [{"check": "aum_identity", "count": 1}]
    assert payload["exit_status"] == 0

    # Point-in-time: nothing is known before the metrics version's known_at.
    early = summarize(con, asof=date(2026, 11, 1))
    assert early.metrics.flow_warnings == 0
    assert early.metrics.flow_checks == ()
    assert "flow checks: 0 warning(s) (warnings only)" in render(early)
    con.close()


def _write_metrics_db(
    path: Path,
    rows: list[dict[str, Any]],
    *,
    holdings: list[dict[str, Any]] | None = None,
) -> Path:
    con = duckdb.connect(str(path))
    try:
        con.execute(DDL_FUND_METRICS)
        con.execute(DDL_HOLDINGS)
        for row in rows:
            con.execute(
                "INSERT INTO fund_metrics VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    row["fund_ticker"],
                    row["as_of_date"],
                    row["known_at"],
                    row["file_version"],
                    row["nav_per_unit"],
                    row["shares_outstanding"],
                    row["aum"],
                    row["currency"],
                    row["source_id"],
                    row["raw_file_sha256"],
                ],
            )
        placeholders = ", ".join("?" for _ in range(19))
        for row in holdings or []:
            con.execute(
                f"INSERT INTO holdings VALUES ({placeholders})",
                [
                    row["fund_ticker"],
                    row["as_of_date"],
                    row["known_at"],
                    row["file_version"],
                    row["security_id"],
                    row["security_name"],
                    row["security_ticker"],
                    row["exchange"],
                    row["isin"],
                    row["cusip"],
                    row["asset_class"],
                    row["sector"],
                    row["country"],
                    row["currency"],
                    row["weight"],
                    row["shares"],
                    row["market_value"],
                    row["source_id"],
                    row["raw_file_sha256"],
                ],
            )
    finally:
        con.close()
    return path


def test_flows_check_prints_findings_and_keeps_flow_rows(tmp_path: Path) -> None:
    db = _write_metrics_db(
        tmp_path / "etfh.duckdb",
        [
            metric(
                "BAD",
                _NOV_2,
                nav=10.0,
                shares=100.0,
                aum=1000.0,
                known_at=_KNOWN_2,
            ),
            metric(
                "BAD",
                _NOV_3,
                nav=10.0,
                shares=100.0,
                aum=1200.0,
                known_at=_KNOWN_3,
            ),
        ],
    )
    result = runner.invoke(
        app,
        [
            "flows",
            "--fund",
            "BAD",
            "--from",
            "2026-11-02",
            "--to",
            "2026-11-03",
            "--asof",
            "2026-11-04",
            "--db",
            str(db),
            "--check",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "flows BAD 2026-11-02..2026-11-03 as of 2026-11-04: 2 row(s)" in result.output
    assert "flow checks for BAD 2026-11-02..2026-11-03: 2 finding(s)" in result.output
    assert "warning aum_identity 2026-11-03" in result.output
    assert "warning flow_residual 2026-11-03" in result.output
    assert "method: Δshares × NAV" in result.output

    plain = runner.invoke(
        app,
        [
            "flows",
            "--fund",
            "BAD",
            "--from",
            "2026-11-02",
            "--to",
            "2026-11-03",
            "--asof",
            "2026-11-04",
            "--db",
            str(db),
        ],
    )
    assert plain.exit_code == 0, plain.output
    assert "flow checks" not in plain.output

    machine = runner.invoke(
        app,
        [
            "flows",
            "--fund",
            "BAD",
            "--from",
            "2026-11-02",
            "--to",
            "2026-11-03",
            "--asof",
            "2026-11-04",
            "--db",
            str(db),
            "--json",
            "--check",
        ],
    )
    assert machine.exit_code == 0, machine.output
    payload = json.loads(machine.output)
    assert payload["method"].startswith("Δshares × NAV")
    assert len(payload["rows"]) == 2
    assert {entry["check"] for entry in payload["checks"]} == {
        "aum_identity",
        "flow_residual",
    }
    assert all(entry["severity"] == "warning" for entry in payload["checks"])

    plain_json = runner.invoke(
        app,
        [
            "flows",
            "--fund",
            "BAD",
            "--from",
            "2026-11-02",
            "--to",
            "2026-11-03",
            "--asof",
            "2026-11-04",
            "--db",
            str(db),
            "--json",
        ],
    )
    assert plain_json.exit_code == 0, plain_json.output
    assert "checks" not in json.loads(plain_json.output)


def test_flows_check_without_metrics_still_reports_zero_findings(tmp_path: Path) -> None:
    holding = {
        "fund_ticker": "HOLD",
        "as_of_date": _NOV_2,
        "known_at": _KNOWN_2,
        "file_version": 1,
        "security_id": "ISIN:CA600000AA15",
        "security_name": "Fictional Alpha Corp.",
        "security_ticker": None,
        "exchange": None,
        "isin": None,
        "cusip": None,
        "asset_class": "equity",
        "sector": "Technology",
        "country": "CA",
        "currency": "CAD",
        "weight": 1.0,
        "shares": None,
        "market_value": None,
        "source_id": "daily",
        "raw_file_sha256": "a" * 64,
    }
    db = _write_metrics_db(tmp_path / "hold.duckdb", [], holdings=[holding])
    result = runner.invoke(
        app,
        [
            "flows",
            "--fund",
            "HOLD",
            "--from",
            "2026-11-02",
            "--to",
            "2026-11-03",
            "--asof",
            "2026-11-04",
            "--db",
            str(db),
            "--check",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "no fund metrics for HOLD yet" in result.output
    assert "flow checks for HOLD 2026-11-02..2026-11-03: 0 finding(s)" in result.output
    assert "method: Δshares × NAV" in result.output
