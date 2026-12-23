"""Tests for the QA summary, report and exit code.

Every database is hand-made here (the frozen DDLs plus explicit rows), so the
QA rules are tested without depending on the build.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

import duckdb
import pytest

from etfh import analytics
from etfh.qa import (
    QaSummary,
    UnmatchedQuality,
    exit_code,
    render,
    render_markdown,
    summarize,
    unmatched_shares,
)
from etfh.schema import (
    DDL_FILE_VERSIONS,
    DDL_FUND_METRICS,
    DDL_HOLDINGS,
    DDL_HOLDINGS_CHANGES,
    DDL_QA_EVENTS,
)

SHA_A = "a" * 64
SHA_B = "b" * 64
SHA_C = "c" * 64
SHA_D = "d" * 64
NOW = datetime(2026, 11, 3, 22, 0, tzinfo=UTC)
AS_OF = date(2026, 11, 2)

_DDL = (DDL_FILE_VERSIONS, DDL_HOLDINGS, DDL_QA_EVENTS, DDL_HOLDINGS_CHANGES)
_SHARE_COLUMNS = [
    "fund_ticker",
    "as_of_date",
    "source_id",
    "unmatched_weight",
    "total_weight",
    "share",
]


def _connect(
    tmp_path: Path, *, tables: bool = True, sources: bool = False, metrics: bool = False
) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect(str(tmp_path / "etfh.duckdb"))
    if tables:
        for ddl in _DDL:
            con.execute(ddl)
        if sources:
            con.execute(
                "CREATE TABLE sources ("
                "source_id VARCHAR, issuer VARCHAR, kind VARCHAR, format VARCHAR)"
            )
        if metrics:
            con.execute(DDL_FUND_METRICS)
    return con


def _file_version(
    con: duckdb.DuckDBPyConnection,
    sha: str,
    *,
    fund: str = "SYNA",
    source: str = "syn_csv",
    as_of: date = AS_OF,
    status: str = "included",
    version: int = 1,
    known_at: datetime = NOW,
) -> None:
    con.execute(
        "INSERT INTO file_versions VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [source, fund, as_of, version, known_at, sha, f"raw/{sha}.csv", status],
    )


def _qa_event(
    con: duckdb.DuckDBPyConnection,
    sha: str,
    *,
    fund: str = "SYNA",
    source: str = "syn_csv",
    as_of: date = AS_OF,
    check: str = "weight_sum",
    severity: str = "error",
    detail: str = "sum=0.8500 expected=1±0.005",
    excluded: bool = True,
) -> None:
    con.execute(
        "INSERT INTO qa_events VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [sha, source, fund, as_of, check, severity, detail, excluded],
    )


def _holding(
    con: duckdb.DuckDBPyConnection,
    index: int,
    *,
    security_id: str | None,
    fund: str = "SYNA",
    source: str = "syn_csv",
    as_of: date = AS_OF,
    sha: str = SHA_A,
    version: int = 1,
    asset_class: str = "equity",
    weight: float = 0.01,
    name: str | None = None,
    known_at: datetime = NOW,
) -> None:
    con.execute(
        "INSERT INTO holdings VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            fund,
            as_of,
            known_at,
            version,
            security_id,
            name or f"Synthetic Name {index:02d}",
            None,
            None,
            None,
            None,
            asset_class,
            "Unknown",
            "Unknown",
            None,
            weight,
            0.0,
            None,
            source,
            sha,
        ],
    )


def _source(
    con: duckdb.DuckDBPyConnection,
    source_id: str,
    *,
    issuer: str,
    kind: str,
    format: str = "csv",
) -> None:
    con.execute("INSERT INTO sources VALUES (?, ?, ?, ?)", [source_id, issuer, kind, format])


def _fund_metric(
    con: duckdb.DuckDBPyConnection,
    *,
    fund: str = "SYNQ",
    source: str = "syn_metrics",
    as_of: date = AS_OF,
    version: int = 1,
    nav: float | None = 10.0,
    shares: float | None = 100.0,
    aum: float | None = 1000.0,
    sha: str = SHA_A,
    known_at: datetime = NOW,
) -> None:
    """One ``fund_metrics`` row in the frozen column order."""
    con.execute(
        "INSERT INTO fund_metrics VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [fund, as_of, known_at, version, nav, shares, aum, "CAD", source, sha],
    )


def test_clean_database_exits_zero(tmp_path: Path) -> None:
    con = _connect(tmp_path)
    _file_version(con, SHA_A)
    _holding(con, 1, security_id="ISIN:SYN1")
    summary = summarize(con)
    assert exit_code(summary) == 0
    assert summary.files_included == 1
    assert summary.files_excluded == 0
    text = render(summary)
    assert "files: 1 total (1 included, 0 excluded)" in text
    assert "warnings: 0" in text
    assert "unmatched securities: 0" in text
    assert "syn_csv 0.00%" in text
    assert "inconsistent:" not in text


def test_two_excluded_errored_files_exit_zero_and_are_listed(tmp_path: Path) -> None:
    con = _connect(tmp_path)
    _file_version(con, SHA_B, fund="SYND", source="syn_xlsx", status="excluded")
    _file_version(con, SHA_A, fund="SYNC", source="syn_csv", status="excluded")
    _qa_event(con, SHA_B, fund="SYND", source="syn_xlsx", check="duplicate_security")
    _qa_event(
        con,
        SHA_A,
        fund="SYNC",
        check="weight_sum",
        detail="sum=0.8500 expected=1±0.005 (asset_class=equity, delta=0.1500)",
    )
    summary = summarize(con)
    assert exit_code(summary) == 0
    assert summary.files_excluded == 2
    assert summary.inconsistent_files == ()
    text = render(summary)
    assert "files: 2 total (0 included, 2 excluded)" in text
    assert "excluded files:" in text
    assert "SYNC as_of=2026-11-02 source=syn_csv" in text
    assert "SYND as_of=2026-11-02 source=syn_xlsx" in text
    assert "error weight_sum: sum=0.8500 expected=1±0.005" in text
    assert "error duplicate_security:" in text
    assert text.index("SYNC as_of") < text.index("SYND as_of")


def test_errored_file_marked_included_is_inconsistent_and_exits_one(tmp_path: Path) -> None:
    con = _connect(tmp_path)
    _file_version(con, SHA_A, status="included")
    _holding(con, 1, security_id="ISIN:SYN1")
    _qa_event(con, SHA_A)
    summary = summarize(con)
    assert exit_code(summary) == 1
    assert len(summary.inconsistent_files) == 1
    entry = summary.inconsistent_files[0]
    assert entry.fund_ticker == "SYNA"
    assert entry.source_id == "syn_csv"
    assert entry.sha256 == SHA_A
    assert entry.reason == "errored but not excluded (status=included)"
    text = render(summary)
    assert "inconsistent:" in text
    assert f"sha={SHA_A}: errored but not excluded (status=included)" in text
    assert "    error weight_sum: sum=0.8500" in text


def test_errored_file_without_a_version_row_is_inconsistent_and_exits_one(tmp_path: Path) -> None:
    con = _connect(tmp_path)
    _file_version(con, SHA_A)
    _holding(con, 1, security_id="ISIN:SYN1")
    _qa_event(con, SHA_B, check="parse_error", detail="ValueError: bad table", excluded=True)
    summary = summarize(con)
    assert exit_code(summary) == 1
    assert summary.excluded_files == ()
    assert len(summary.inconsistent_files) == 1
    entry = summary.inconsistent_files[0]
    assert entry.sha256 == SHA_B
    assert entry.reason == "errored file has no file_versions row"
    text = render(summary)
    assert "inconsistent:" in text
    assert f"sha={SHA_B}: errored file has no file_versions row" in text
    assert "    error parse_error: ValueError: bad table" in text


def test_included_file_without_holdings_rows_is_inconsistent(tmp_path: Path) -> None:
    """Two funds store one file, but every row was written under the first."""
    con = _connect(tmp_path)
    for fund in ("SYNA", "SYNC"):
        _file_version(con, SHA_A, fund=fund)
    _holding(con, 1, security_id="ISIN:SYN1", fund="SYNA", weight=1.0)
    _holding(con, 1, security_id="ISIN:SYN1", fund="SYNA", weight=1.0)
    summary = summarize(con)
    assert exit_code(summary) == 1
    assert [(entry.fund_ticker, entry.reason) for entry in summary.inconsistent_files] == [
        ("SYNC", "included but has no holdings rows")
    ]
    assert f"SYNC as_of=2026-11-02 source=syn_csv sha={SHA_A}: included but has" in render(summary)
    assert "included but has no holdings rows" in render_markdown(summary)


def test_holdings_rows_under_another_fund_are_inconsistent(tmp_path: Path) -> None:
    con = _connect(tmp_path)
    _file_version(con, SHA_A, fund="SYNA")
    _holding(con, 1, security_id="ISIN:SYN1", fund="SYNA")
    _holding(con, 2, security_id="ISIN:SYN2", fund="SYNC")
    # Rows of an excluded file must not reach the holdings table either.
    _file_version(con, SHA_B, fund="SYND", status="excluded")
    _holding(con, 3, security_id="ISIN:SYN3", fund="SYND", sha=SHA_B)
    summary = summarize(con)
    assert exit_code(summary) == 1
    assert [(entry.fund_ticker, entry.reason) for entry in summary.inconsistent_files] == [
        ("SYNC", "holdings rows without an included file version"),
        ("SYND", "holdings rows without an included file version"),
    ]


def test_findings_stay_with_the_fund_when_two_funds_store_one_file(tmp_path: Path) -> None:
    con = _connect(tmp_path)
    _file_version(con, SHA_A, fund="SYNA")
    _holding(con, 1, security_id="ISIN:SYN1", fund="SYNA")
    _file_version(con, SHA_A, fund="SYNC", status="excluded")
    _file_version(con, SHA_A, fund="SYND", status="excluded")
    _qa_event(con, SHA_A, fund="SYNC", check="parse_error", detail="SYNC failed")
    _qa_event(con, SHA_A, fund="SYND", check="parse_error", detail="SYND failed")
    summary = summarize(con)
    assert (summary.files_included, summary.files_excluded) == (1, 2)
    assert summary.inconsistent_files == ()
    assert [(entry.fund_ticker, entry.findings) for entry in summary.excluded_files] == [
        ("SYNC", (("parse_error", "error", "SYNC failed"),)),
        ("SYND", (("parse_error", "error", "SYND failed"),)),
    ]
    assert exit_code(summary) == 0


def test_asof_leaves_out_findings_of_a_fund_that_stored_the_file_later(tmp_path: Path) -> None:
    con = _connect(tmp_path, sources=True)
    _source(con, "syn_csv", issuer="synthetic", kind="daily_holdings")
    _file_version(con, SHA_A, fund="SYNA")
    _holding(con, 1, security_id="ISIN:SYN1", fund="SYNA")
    later = datetime(2026, 11, 10, 22, tzinfo=UTC)
    _file_version(con, SHA_A, fund="SYNC", status="excluded", known_at=later)
    _qa_event(con, SHA_A, fund="SYNC", check="parse_error")
    _qa_event(con, SHA_A, fund="SYNC", check="negative_weight", severity="warning")
    before = summarize(con, asof=date(2026, 11, 4))
    assert (before.files_included, before.files_excluded, before.warnings) == (1, 0, 0)
    assert before.inconsistent_files == ()
    after = summarize(con, asof=date(2026, 11, 10))
    assert (after.files_included, after.files_excluded, after.warnings) == (1, 1, 1)
    assert exit_code(after) == 0


def test_missing_tables_exit_one(tmp_path: Path) -> None:
    con = _connect(tmp_path, tables=False)
    summary = summarize(con)
    assert summary.tables_missing
    assert exit_code(summary) == 1
    assert "missing tables" in render(summary)


def test_warnings_counted_without_excluding(tmp_path: Path) -> None:
    con = _connect(tmp_path)
    _file_version(con, SHA_A)
    _holding(con, 1, security_id="ISIN:SYN1")
    _qa_event(con, SHA_A, check="negative_weight", severity="warning", excluded=False)
    _qa_event(con, SHA_A, check="declared_unit", severity="info", excluded=False)
    summary = summarize(con)
    assert summary.warnings == 1
    assert exit_code(summary) == 0
    assert "warnings: 1" in render(summary)


def test_unmatched_securities_exclude_cash_fx_and_derivative_rows(tmp_path: Path) -> None:
    con = _connect(tmp_path)
    _file_version(con, SHA_A)
    _holding(con, 0, security_id=None, name="Alpha Corp.")
    _holding(con, 1, security_id=None, name="Beta Corp.")
    _holding(con, 2, security_id=None, asset_class="cash", name="Cash")
    _holding(con, 3, security_id=None, asset_class="derivative", name="Call option")
    _holding(con, 4, security_id=None, asset_class="fx", name="FX forward")
    _holding(con, 5, security_id="ISIN:CA600000AA15", name="Gamma Corp.")
    summary = summarize(con)
    assert summary.unmatched_rows == 2
    assert summary.unmatched_examples == ("SYNA Alpha Corp.", "SYNA Beta Corp.")
    text = render(summary)
    assert "unmatched securities: 2 row(s), showing up to 10:" in text
    assert "  SYNA Cash" not in text
    assert "  SYNA Call option" not in text


def test_unmatched_examples_capped_at_ten(tmp_path: Path) -> None:
    con = _connect(tmp_path)
    _file_version(con, SHA_A)
    for index in range(12):
        _holding(con, index, security_id=None)
    _holding(con, 99, security_id="ISIN:CA600000AA15")
    _holding(con, 100, security_id=None, asset_class="cash")
    summary = summarize(con)
    assert summary.unmatched_rows == 12
    assert len(summary.unmatched_examples) == 10
    assert summary.unmatched_examples[0] == "SYNA Synthetic Name 00"
    text = render(summary)
    assert "unmatched securities: 12 row(s), showing up to 10:" in text
    assert text.count("\n  SYNA ") == 10


def test_unmatched_shares_per_included_file_version(tmp_path: Path) -> None:
    con = _connect(tmp_path)
    _file_version(con, SHA_A, fund="SYNA", source="syn_csv")
    _file_version(con, SHA_B, fund="SYNB", source="syn_xlsx")
    _file_version(con, SHA_C, fund="SYNC", source="syn_csv", status="excluded")
    _holding(con, 0, security_id=None, weight=0.4)
    _holding(con, 1, security_id="ISIN:CA600000AA15", weight=0.5)
    _holding(con, 2, security_id=None, asset_class="cash", weight=0.1)
    _holding(con, 3, security_id="ISIN:CA600000AA15", fund="SYNB", source="syn_xlsx", sha=SHA_B)
    _holding(
        con,
        4,
        security_id=None,
        fund="SYNC",
        source="syn_csv",
        sha=SHA_C,
        weight=1.0,
    )
    frame = unmatched_shares(con)
    assert frame.columns == _SHARE_COLUMNS
    rows = list(frame.iter_rows(named=True))
    assert len(rows) == 2
    assert rows[0]["fund_ticker"] == "SYNA"
    assert rows[0]["source_id"] == "syn_csv"
    assert rows[0]["unmatched_weight"] == pytest.approx(0.4)
    assert rows[0]["total_weight"] == pytest.approx(0.9)
    assert rows[0]["share"] == pytest.approx(0.4 / 0.9)
    assert rows[1]["fund_ticker"] == "SYNB"
    assert rows[1]["unmatched_weight"] == 0.0
    assert rows[1]["total_weight"] == pytest.approx(0.01)
    assert rows[1]["share"] == 0.0


def test_unmatched_shares_empty_tables(tmp_path: Path) -> None:
    con = _connect(tmp_path)
    frame = unmatched_shares(con)
    assert frame.columns == _SHARE_COLUMNS
    assert frame.is_empty()
    asof_frame = unmatched_shares(con, AS_OF)
    assert asof_frame.columns == _SHARE_COLUMNS
    assert asof_frame.is_empty()


def test_share_is_zero_when_only_non_security_rows_exist(tmp_path: Path) -> None:
    con = _connect(tmp_path, sources=True)
    _file_version(con, SHA_A)
    _holding(con, 0, security_id=None, asset_class="cash", weight=0.6)
    _holding(con, 1, security_id=None, asset_class="fx", weight=-0.4)
    _holding(con, 2, security_id=None, asset_class="derivative", weight=0.5)
    frame = unmatched_shares(con)
    row = frame.row(0, named=True)
    assert row["unmatched_weight"] == 0.0
    assert row["total_weight"] == 0.0
    assert row["share"] == 0.0
    asof_row = unmatched_shares(con, date(2026, 11, 4)).row(0, named=True)
    assert asof_row["unmatched_weight"] == 0.0
    assert asof_row["total_weight"] == 0.0
    assert asof_row["share"] == 0.0


def _versioned_share(
    con: duckdb.DuckDBPyConnection,
    sha: str,
    *,
    fund: str = "SYNA",
    source: str = "syn_csv",
    as_of: date = AS_OF,
    version: int = 1,
    known_at: datetime = NOW,
    unmatched: float = 0.4,
    matched: float = 0.5,
) -> None:
    """One included file version with an unmatched and a matched row."""
    _file_version(
        con,
        sha,
        fund=fund,
        source=source,
        as_of=as_of,
        version=version,
        known_at=known_at,
    )
    _holding(
        con,
        0,
        security_id=None,
        fund=fund,
        source=source,
        as_of=as_of,
        sha=sha,
        version=version,
        known_at=known_at,
        weight=unmatched,
    )
    _holding(
        con,
        1,
        security_id="ISIN:CA600000AA15",
        fund=fund,
        source=source,
        as_of=as_of,
        sha=sha,
        version=version,
        known_at=known_at,
        weight=matched,
    )


def test_unmatched_shares_asof_uses_only_the_version_known_by_then(tmp_path: Path) -> None:
    con = _connect(tmp_path, sources=True)
    _source(con, "syn_csv", issuer="synthetic", kind="daily_holdings")
    _versioned_share(
        con,
        SHA_A,
        version=1,
        known_at=datetime(2026, 11, 2, 22, tzinfo=UTC),
        unmatched=0.4,
        matched=0.5,
    )
    _versioned_share(
        con,
        SHA_D,
        version=2,
        known_at=datetime(2026, 11, 5, 22, tzinfo=UTC),
        unmatched=0.9,
        matched=0.1,
    )
    latest = unmatched_shares(con)
    assert latest.height == 1
    assert latest["share"][0] == pytest.approx(0.9)
    before_republish = unmatched_shares(con, date(2026, 11, 4))
    assert before_republish.height == 1
    row = before_republish.row(0, named=True)
    assert row["as_of_date"] == AS_OF
    assert row["source_id"] == "syn_csv"
    assert row["unmatched_weight"] == pytest.approx(0.4)
    assert row["total_weight"] == pytest.approx(0.9)
    assert row["share"] == pytest.approx(0.4 / 0.9)
    # The version chosen is the one analytics uses for the same date.
    selected = analytics.holdings_asof(con, "SYNA", date(2026, 11, 4))
    assert selected["raw_file_sha256"].unique().to_list() == [SHA_A]
    after_republish = unmatched_shares(con, date(2026, 11, 6))
    assert after_republish["share"][0] == pytest.approx(0.9)


def test_unmatched_shares_asof_keeps_the_latest_portfolio_date_known_by_then(
    tmp_path: Path,
) -> None:
    con = _connect(tmp_path, sources=True)
    _source(con, "syn_csv", issuer="synthetic", kind="daily_holdings")
    _versioned_share(
        con,
        SHA_A,
        as_of=date(2026, 11, 2),
        known_at=datetime(2026, 11, 2, 22, tzinfo=UTC),
        unmatched=0.2,
        matched=0.8,
    )
    _versioned_share(
        con,
        SHA_D,
        as_of=date(2026, 11, 3),
        known_at=datetime(2026, 11, 10, 22, tzinfo=UTC),
        unmatched=0.7,
        matched=0.3,
    )
    before = unmatched_shares(con, date(2026, 11, 4)).row(0, named=True)
    assert before["as_of_date"] == date(2026, 11, 2)
    assert before["share"] == pytest.approx(0.2)
    after = unmatched_shares(con, date(2026, 11, 11)).row(0, named=True)
    assert after["as_of_date"] == date(2026, 11, 3)
    assert after["share"] == pytest.approx(0.7)


def test_unmatched_shares_asof_follows_the_daily_over_quarterly_priority(
    tmp_path: Path,
) -> None:
    con = _connect(tmp_path, sources=True)
    _source(con, "alpha_daily", issuer="alpha", kind="daily_holdings")
    _source(con, "alpha_qpd", issuer="alpha", kind="quarterly_disclosure", format="pdf")
    _versioned_share(
        con,
        SHA_A,
        source="alpha_daily",
        as_of=date(2026, 10, 30),
        known_at=datetime(2026, 10, 30, 22, tzinfo=UTC),
        unmatched=0.1,
        matched=0.9,
    )
    _versioned_share(
        con,
        SHA_B,
        source="alpha_qpd",
        as_of=date(2026, 9, 30),
        known_at=datetime(2026, 10, 15, 12, tzinfo=UTC),
        unmatched=0.9,
        matched=0.1,
    )
    row = unmatched_shares(con, date(2026, 11, 4)).row(0, named=True)
    assert row["source_id"] == "alpha_daily"
    assert row["as_of_date"] == date(2026, 10, 30)
    assert row["share"] == pytest.approx(0.1)
    selected = analytics.holdings_asof(con, "SYNA", date(2026, 11, 4))
    assert selected["source_id"].unique().to_list() == ["alpha_daily"]


def test_unmatched_shares_asof_skips_a_fund_with_nothing_known_yet(tmp_path: Path) -> None:
    con = _connect(tmp_path, sources=True)
    _source(con, "syn_csv", issuer="synthetic", kind="daily_holdings")
    _versioned_share(
        con,
        SHA_A,
        known_at=datetime(2026, 11, 10, 22, tzinfo=UTC),
        unmatched=0.4,
        matched=0.6,
    )
    assert unmatched_shares(con, date(2026, 11, 4)).is_empty()
    assert unmatched_shares(con).height == 1


def _unmatched_version(
    con: duckdb.DuckDBPyConnection,
    index: int,
    sha: str,
    *,
    fund: str,
    source: str,
    unmatched: float,
    matched: float,
) -> None:
    _file_version(con, sha, fund=fund, source=source)
    _holding(con, index, security_id=None, fund=fund, source=source, sha=sha, weight=unmatched)
    _holding(
        con,
        index + 1,
        security_id="ISIN:CA600000AA15",
        fund=fund,
        source=source,
        sha=sha,
        weight=matched,
    )


def _quality(summary: QaSummary, kind: str) -> UnmatchedQuality:
    return next(quality for quality in summary.unmatched_quality if quality.kind == kind)


def test_daily_and_quarterly_quality_are_separate(tmp_path: Path) -> None:
    con = _connect(tmp_path, sources=True)
    _source(con, "evolve_daily", issuer="evolve", kind="daily_holdings")
    _source(con, "bmo_daily", issuer="bmo", kind="daily_holdings")
    _source(con, "vanguard_qpd", issuer="vanguard", kind="quarterly_disclosure", format="pdf")
    _unmatched_version(
        con, 0, SHA_A, fund="ESPX", source="evolve_daily", unmatched=0.5, matched=0.5
    )
    _unmatched_version(con, 2, SHA_B, fund="ZEM", source="bmo_daily", unmatched=0.2, matched=0.8)
    _unmatched_version(con, 4, SHA_C, fund="XEQT", source="bmo_daily", unmatched=0.1, matched=0.9)
    _unmatched_version(con, 6, SHA_D, fund="VFV", source="vanguard_qpd", unmatched=0.9, matched=0.1)
    _unmatched_version(
        con, 8, "e" * 64, fund="VIU", source="vanguard_qpd", unmatched=0.3, matched=0.7
    )
    summary = summarize(con)
    daily = _quality(summary, "daily")
    quarterly = _quality(summary, "quarterly")
    assert daily.issuer_medians == (
        ("bmo", pytest.approx(0.15)),
        ("evolve", pytest.approx(0.5)),
    )
    assert [row.fund_ticker for row in daily.worst_funds] == ["ESPX", "ZEM", "XEQT"]
    assert quarterly.issuer_medians == (("vanguard", pytest.approx(0.6)),)
    assert [row.fund_ticker for row in quarterly.worst_funds] == ["VFV", "VIU"]
    text = render(summary)
    assert "unmatched weight share (included files):" in text
    assert "  daily files:" in text
    assert "  quarterly files:" in text
    assert "      bmo 15.00%" in text
    assert "      evolve 50.00%" in text
    assert "      vanguard 60.00%" in text
    assert "    worst funds:" in text
    assert "      ESPX as_of=2026-11-02 source=evolve_daily share=50.00%" in text
    assert "      XEQT as_of=2026-11-02 source=bmo_daily share=10.00%" in text
    assert "      VFV as_of=2026-11-02 source=vanguard_qpd share=90.00%" in text
    # The daily section must not absorb the quarterly median or vice versa.
    daily_section = text.split("  daily files:", 1)[1].split("  quarterly files:", 1)[0]
    assert "vanguard" not in daily_section
    assert "bmo" not in text.split("  quarterly files:", 1)[1]


def test_worst_funds_only_lists_positive_shares(tmp_path: Path) -> None:
    con = _connect(tmp_path, sources=True)
    _source(con, "evolve_daily", issuer="evolve", kind="daily_holdings")
    _source(con, "vanguard_qpd", issuer="vanguard", kind="quarterly_disclosure", format="pdf")
    _unmatched_version(
        con, 0, SHA_A, fund="ZERO1", source="evolve_daily", unmatched=0.0, matched=0.5
    )
    _unmatched_version(
        con, 2, SHA_B, fund="ZERO2", source="evolve_daily", unmatched=0.0, matched=0.5
    )
    _unmatched_version(
        con, 4, SHA_C, fund="HAS1", source="evolve_daily", unmatched=0.4, matched=0.6
    )
    _unmatched_version(con, 6, SHA_D, fund="VFV", source="vanguard_qpd", unmatched=0.9, matched=0.1)
    summary = summarize(con)
    assert [row.fund_ticker for row in _quality(summary, "daily").worst_funds] == ["HAS1"]
    assert [row.fund_ticker for row in _quality(summary, "quarterly").worst_funds] == ["VFV"]
    text = render(summary)
    assert "ZERO1 as_of=" not in text
    assert "ZERO2 as_of=" not in text
    assert "    worst funds: none" not in text


def test_synthetic_quarterly_source_is_classified_quarterly(tmp_path: Path) -> None:
    con = _connect(tmp_path, sources=True)
    _source(con, "syn_pdf", issuer="synthetic", kind="synthetic", format="pdf")
    _source(con, "syn_csv", issuer="synthetic", kind="synthetic", format="csv")
    _unmatched_version(con, 0, SHA_A, fund="SYNF", source="syn_pdf", unmatched=0.8, matched=0.2)
    _unmatched_version(con, 2, SHA_B, fund="SYNA", source="syn_csv", unmatched=0.1, matched=0.9)
    summary = summarize(con)
    assert [row.fund_ticker for row in _quality(summary, "daily").worst_funds] == ["SYNA"]
    assert [row.fund_ticker for row in _quality(summary, "quarterly").worst_funds] == ["SYNF"]


def test_worst_funds_take_the_worst_file_per_fund_and_cap_at_ten(tmp_path: Path) -> None:
    con = _connect(tmp_path)
    for index in range(12):
        fund = f"F{index:02d}"
        sha = f"{index:064x}"
        _unmatched_version(
            con,
            index * 2,
            sha,
            fund=fund,
            source="syn_csv",
            unmatched=0.01 * (index + 1),
            matched=0.5,
        )
    _file_version(con, SHA_D, fund="F00", source="syn_csv", version=2)
    _holding(
        con, 30, security_id=None, fund="F00", source="syn_csv", sha=SHA_D, version=2, weight=0.9
    )
    _holding(
        con,
        31,
        security_id="ISIN:CA600000AA15",
        fund="F00",
        source="syn_csv",
        sha=SHA_D,
        version=2,
        weight=0.1,
    )
    summary = summarize(con)
    worst_funds = _quality(summary, "daily").worst_funds
    assert len(worst_funds) == 10
    assert worst_funds[0].fund_ticker == "F00"
    assert worst_funds[0].share == pytest.approx(0.9)
    assert [row.fund_ticker for row in worst_funds[1:]] == [
        f"F{index:02d}" for index in range(11, 2, -1)
    ]
    assert _quality(summary, "quarterly").worst_funds == ()


def test_max_unmatched_share_checks_only_daily_files_and_exits_three(tmp_path: Path) -> None:
    con = _connect(tmp_path, sources=True)
    _source(con, "evolve_daily", issuer="evolve", kind="daily_holdings")
    _source(con, "vanguard_qpd", issuer="vanguard", kind="quarterly_disclosure", format="pdf")
    _unmatched_version(
        con, 0, SHA_A, fund="ESPX", source="evolve_daily", unmatched=0.5, matched=0.5
    )
    _unmatched_version(con, 2, SHA_B, fund="VFV", source="vanguard_qpd", unmatched=0.9, matched=0.1)
    summary = summarize(con, max_unmatched_share=0.1)
    assert exit_code(summary) == 3
    assert [row.fund_ticker for row in summary.unmatched_over_threshold] == ["ESPX"]
    assert summary.max_unmatched_share == 0.1
    text = render(summary)
    assert "unmatched threshold 10.00% exceeded by 1 included daily file(s):" in text
    assert "  ESPX as_of=2026-11-02 source=evolve_daily share=50.00%" in text
    # The quarterly file is reported in its own quality section, never as a
    # threshold breach.
    threshold_section = text.split("unmatched threshold", 1)[1]
    assert "VFV" not in threshold_section
    assert "      VFV as_of=2026-11-02 source=vanguard_qpd share=90.00%" in text


def test_max_unmatched_share_not_checked_by_default(tmp_path: Path) -> None:
    con = _connect(tmp_path, sources=True)
    _source(con, "evolve_daily", issuer="evolve", kind="daily_holdings")
    _unmatched_version(
        con, 0, SHA_A, fund="ESPX", source="evolve_daily", unmatched=0.9, matched=0.1
    )
    summary = summarize(con)
    assert summary.unmatched_over_threshold == ()
    assert exit_code(summary) == 0
    assert "unmatched threshold" not in render(summary)


def test_max_unmatched_share_below_the_threshold_passes(tmp_path: Path) -> None:
    con = _connect(tmp_path, sources=True)
    _source(con, "evolve_daily", issuer="evolve", kind="daily_holdings")
    _unmatched_version(
        con, 0, SHA_A, fund="ESPX", source="evolve_daily", unmatched=0.1, matched=0.9
    )
    summary = summarize(con, max_unmatched_share=0.2)
    assert summary.unmatched_over_threshold == ()
    assert exit_code(summary) == 0
    assert "unmatched threshold 20.00%: no included daily file exceeds it" in render(summary)


def test_a_quarterly_file_never_trips_the_threshold(tmp_path: Path) -> None:
    con = _connect(tmp_path, sources=True)
    _source(con, "vanguard_qpd", issuer="vanguard", kind="quarterly_disclosure", format="pdf")
    _unmatched_version(con, 0, SHA_A, fund="VFV", source="vanguard_qpd", unmatched=0.9, matched=0.1)
    summary = summarize(con, max_unmatched_share=0.1)
    assert summary.unmatched_over_threshold == ()
    assert exit_code(summary) == 0
    text = render(summary)
    assert "unmatched threshold 10.00%: no included daily file exceeds it" in text
    assert "unmatched threshold 10.00% exceeded" not in text


def test_max_unmatched_share_without_a_sources_table_checks_every_file(tmp_path: Path) -> None:
    con = _connect(tmp_path)
    _unmatched_version(con, 0, SHA_A, fund="ESPX", source="syn_csv", unmatched=0.9, matched=0.1)
    summary = summarize(con, max_unmatched_share=0.5)
    assert exit_code(summary) == 3
    assert [row.fund_ticker for row in summary.unmatched_over_threshold] == ["ESPX"]


def test_inconsistent_database_takes_precedence_over_the_threshold(tmp_path: Path) -> None:
    con = _connect(tmp_path, sources=True)
    _source(con, "evolve_daily", issuer="evolve", kind="daily_holdings")
    _unmatched_version(
        con, 0, SHA_A, fund="ESPX", source="evolve_daily", unmatched=0.9, matched=0.1
    )
    _qa_event(con, SHA_A, fund="ESPX", source="evolve_daily", excluded=False)
    summary = summarize(con, max_unmatched_share=0.1)
    assert summary.unmatched_over_threshold
    assert exit_code(summary) == 1


def test_invalid_threshold_rejected(tmp_path: Path) -> None:
    con = _connect(tmp_path)
    with pytest.raises(ValueError, match="between 0 and 1"):
        summarize(con, max_unmatched_share=1.5)
    with pytest.raises(ValueError, match="between 0 and 1"):
        summarize(con, max_unmatched_share=-0.1)


def _report_with_insertion_order(root: Path, *, reverse: bool) -> str:
    """Render the same database content with rows inserted in either order."""
    root.mkdir(parents=True, exist_ok=True)
    con = _connect(root, sources=True)
    sources = [
        ("evolve_daily", "evolve", "daily_holdings", "xlsx"),
        ("bmo_daily", "bmo", "daily_holdings", "xlsx"),
        ("vanguard_qpd", "vanguard", "quarterly_disclosure", "pdf"),
    ]
    for source_id, issuer, kind, source_format in reversed(sources) if reverse else sources:
        _source(con, source_id, issuer=issuer, kind=kind, format=source_format)
    versions = [
        (SHA_A, "ESPX", "evolve_daily", 0.5, 0.5),
        (SHA_B, "ZEM", "bmo_daily", 0.2, 0.8),
        (SHA_C, "XEQT", "bmo_daily", 0.1, 0.9),
        (SHA_D, "ZERO", "bmo_daily", 0.0, 0.5),
        ("e" * 64, "VFV", "vanguard_qpd", 0.9, 0.1),
        ("f" * 64, "VIU", "vanguard_qpd", 0.3, 0.7),
    ]
    base_index = {fund: index * 2 for index, (_sha, fund, *_rest) in enumerate(versions)}
    for sha, fund, source_id, unmatched, matched in reversed(versions) if reverse else versions:
        _unmatched_version(
            con,
            base_index[fund],
            sha,
            fund=fund,
            source=source_id,
            unmatched=unmatched,
            matched=matched,
        )
    _file_version(con, "9" * 64, fund="SYNC", source="evolve_daily", status="excluded")
    _qa_event(con, "9" * 64, fund="SYNC", source="evolve_daily", check="weight_sum")
    text = render(summarize(con, max_unmatched_share=0.1))
    con.close()
    return text


def test_render_does_not_depend_on_insertion_order(tmp_path: Path) -> None:
    forward = _report_with_insertion_order(tmp_path / "forward", reverse=False)
    backward = _report_with_insertion_order(tmp_path / "backward", reverse=True)
    assert forward == backward
    assert "  daily files:" in forward
    assert "  quarterly files:" in forward
    assert forward.count("    worst funds:") == 2


# --- fund metrics (D66, interfaces wave 06 §4) ---------------------------------


def test_metrics_section_is_rendered_even_without_metrics(tmp_path: Path) -> None:
    con = _connect(tmp_path)
    summary = summarize(con)
    text = render(summary)
    assert "fund metrics:" in text
    assert "  files: 0 total (0 included, 0 excluded)" in text
    assert "  funds with metrics: 0" in text
    assert "  latest as-of per issuer: none" in text
    assert "  findings: 0 error(s), 0 warning(s), 0 info(s)" in text
    assert summary.metrics.excluded_files == ()
    assert summary.metrics.inconsistent_files == ()
    assert exit_code(summary) == 0


def test_metrics_files_funds_and_latest_dates(tmp_path: Path) -> None:
    con = _connect(tmp_path, sources=True, metrics=True)
    _source(con, "bmo_daily", issuer="bmo", kind="daily_holdings")
    _source(con, "bmo_metrics", issuer="bmo", kind="fund_metrics")
    _source(con, "evolve_metrics", issuer="evolve", kind="fund_metrics")
    _file_version(con, SHA_A, fund="ZEM", source="bmo_daily")
    _holding(con, 1, security_id="ISIN:SYN1", fund="ZEM", source="bmo_daily")
    for day in (date(2026, 10, 27), date(2026, 10, 28), date(2026, 10, 29)):
        _file_version(con, SHA_B, fund="ZEM", source="bmo_metrics", as_of=day)
        _fund_metric(con, fund="ZEM", source="bmo_metrics", as_of=day, sha=SHA_B)
    _file_version(con, SHA_C, fund="ESPX", source="evolve_metrics", as_of=date(2026, 10, 20))
    _fund_metric(con, fund="ESPX", source="evolve_metrics", as_of=date(2026, 10, 20), sha=SHA_C)
    _fund_metric(con, fund="ESPX", source="evolve_metrics", as_of=date(2026, 10, 15), sha=SHA_C)
    summary = summarize(con)
    assert summary.metrics.files_included == 2
    assert summary.metrics.files_excluded == 0
    assert summary.metrics.funds == ("ESPX", "ZEM")
    assert summary.metrics.latest_by_issuer == (
        ("bmo", date(2026, 10, 29)),
        ("evolve", date(2026, 10, 20)),
    )
    assert exit_code(summary) == 0
    text = render(summary)
    assert "  files: 2 total (2 included, 0 excluded)" in text
    assert "  funds with metrics: 2" in text
    assert "    bmo 2026-10-29" in text
    assert "    evolve 2026-10-20" in text
    # A file is one fund's stored input: the three dated versions of the
    # BMO metrics history are one metrics file, and the top line still counts
    # holdings inputs only.
    assert "files: 1 total (1 included, 0 excluded)" in text


def test_excluded_metrics_file_is_listed_and_exits_zero(tmp_path: Path) -> None:
    con = _connect(tmp_path, sources=True, metrics=True)
    _source(con, "syn_metrics", issuer="synthetic", kind="fund_metrics")
    _file_version(con, SHA_B, fund="SYNQ", source="syn_metrics", status="excluded")
    _qa_event(
        con,
        SHA_B,
        fund="SYNQ",
        source="syn_metrics",
        check="duplicate_date",
        detail="SYNQ 2026-11-02 appears 2 times",
        excluded=True,
    )
    summary = summarize(con)
    assert exit_code(summary) == 0
    assert summary.metrics.files_excluded == 1
    assert summary.metrics.errors == 1
    entry = summary.metrics.excluded_files[0]
    assert entry.fund_tickers == ("SYNQ",)
    assert entry.versions == 1
    assert entry.findings == (("duplicate_date", "error", "SYNQ 2026-11-02 appears 2 times"),)
    text = render(summary)
    assert "excluded files:" in text
    assert "    as_of=2026-11-02 source=syn_metrics funds=SYNQ versions=1" in text
    assert "      error duplicate_date: SYNQ 2026-11-02 appears 2 times" in text
    # It belongs to the metrics section, not to the holdings excluded list.
    assert "  SYNQ as_of=" not in text


def test_metrics_error_on_an_included_file_is_inconsistent_and_exits_one(tmp_path: Path) -> None:
    con = _connect(tmp_path, sources=True, metrics=True)
    _source(con, "syn_metrics", issuer="synthetic", kind="fund_metrics")
    _file_version(con, SHA_B, fund="SYNQ", source="syn_metrics")
    _qa_event(
        con,
        SHA_B,
        fund="SYNQ",
        source="syn_metrics",
        check="nav_positive",
        detail="1 of 1 nav_per_unit value(s) are not positive: 0",
        excluded=False,
    )
    summary = summarize(con)
    assert exit_code(summary) == 1
    assert summary.inconsistent_files == ()
    assert len(summary.metrics.inconsistent_files) == 1
    entry = summary.metrics.inconsistent_files[0]
    assert entry.reason == "errored but not excluded (status=included)"
    assert entry.source_id == "syn_metrics"
    text = render(summary)
    assert "fund metrics:" in text
    metrics_section = text.split("fund metrics:", 1)[1]
    assert "  inconsistent:" in metrics_section
    assert "source=syn_metrics" in metrics_section


def test_metrics_parse_error_without_a_version_is_inconsistent(tmp_path: Path) -> None:
    con = _connect(tmp_path, sources=True, metrics=True)
    _source(con, "syn_daily", issuer="synthetic", kind="daily_holdings")
    _file_version(con, SHA_A, fund="SYNA", source="syn_daily")
    _holding(con, 1, security_id="ISIN:SYN1", source="syn_daily")
    _qa_event(
        con,
        SHA_B,
        fund="SYNQ",
        source="syn_daily",
        check="metrics_parse_error",
        detail="ValueError: no NAV table",
        excluded=True,
    )
    summary = summarize(con)
    # The holdings file is clean; only the metrics attempt failed.
    assert summary.inconsistent_files == ()
    assert exit_code(summary) == 1
    assert summary.metrics.files_included == 0
    assert summary.metrics.files_excluded == 0
    entry = summary.metrics.inconsistent_files[0]
    assert entry.source_id == "syn_daily"
    assert entry.versions == 0
    assert entry.reason == "errored metrics file has no file_versions row"
    assert entry.findings == (("metrics_parse_error", "error", "ValueError: no NAV table"),)


def test_metrics_findings_never_make_a_holdings_file_inconsistent(tmp_path: Path) -> None:
    con = _connect(tmp_path, sources=True, metrics=True)
    _source(con, "purpose_daily", issuer="purpose", kind="daily_holdings")
    _source(con, "purpose_metrics", issuer="purpose", kind="fund_metrics")
    # One raw file: a clean holdings version and an excluded metrics version.
    _file_version(con, SHA_A, fund="PHR", source="purpose_daily")
    _holding(con, 1, security_id="ISIN:SYN1", fund="PHR", source="purpose_daily")
    _file_version(con, SHA_A, fund="PHR", source="purpose_metrics", status="excluded")
    _qa_event(
        con,
        SHA_A,
        fund="PHR",
        source="purpose_daily",
        check="partial_list",
        severity="info",
        excluded=False,
    )
    _qa_event(
        con,
        SHA_A,
        fund="PHR",
        source="purpose_metrics",
        check="duplicate_date",
        excluded=True,
    )
    summary = summarize(con)
    assert summary.inconsistent_files == ()
    assert summary.metrics.inconsistent_files == ()
    assert exit_code(summary) == 0
    assert summary.metrics.files_excluded == 1
    assert summary.files_included == 1
    assert summary.files_excluded == 0
    text = render(summary)
    holdings_section = text.split("fund metrics:", 1)[0]
    metrics_section = text.split("fund metrics:", 1)[1]
    assert "duplicate_date" not in holdings_section
    assert "partial_list" not in metrics_section
    assert "duplicate_date" in metrics_section


def test_holdings_findings_never_make_a_metrics_file_inconsistent(tmp_path: Path) -> None:
    con = _connect(tmp_path, sources=True, metrics=True)
    _source(con, "purpose_daily", issuer="purpose", kind="daily_holdings")
    _source(con, "purpose_metrics", issuer="purpose", kind="fund_metrics")
    _file_version(con, SHA_A, fund="PHR", source="purpose_daily", status="excluded")
    _file_version(con, SHA_A, fund="PHR", source="purpose_metrics")
    _qa_event(
        con,
        SHA_A,
        fund="PHR",
        source="purpose_daily",
        check="weight_sum",
        detail="sum=0.8500 expected=1±0.005",
        excluded=True,
    )
    _qa_event(
        con,
        SHA_A,
        fund="PHR",
        source="purpose_metrics",
        check="aum_consistency",
        severity="warning",
        detail="1 row(s) differ from NAV x shares",
        excluded=False,
    )
    summary = summarize(con)
    assert summary.metrics.inconsistent_files == ()
    assert summary.metrics.excluded_files == ()
    assert summary.metrics.files_included == 1
    assert summary.metrics.warnings == 1
    assert summary.metrics.errors == 0
    assert summary.warnings == 1
    assert exit_code(summary) == 0
    text = render(summary)
    assert "excluded files:" in text
    holdings_section = text.split("fund metrics:", 1)[0]
    metrics_section = text.split("fund metrics:", 1)[1]
    assert "weight_sum" in holdings_section
    assert "weight_sum" not in metrics_section
    assert "aum_consistency" not in holdings_section


def test_metrics_findings_counted_by_severity(tmp_path: Path) -> None:
    con = _connect(tmp_path, sources=True, metrics=True)
    _source(con, "syn_metrics", issuer="synthetic", kind="fund_metrics")
    _file_version(con, SHA_B, fund="SYNQ", source="syn_metrics")
    _qa_event(con, SHA_B, fund="SYNQ", source="syn_metrics", check="nav_positive")
    _qa_event(
        con,
        SHA_B,
        fund="SYNQ",
        source="syn_metrics",
        check="aum_consistency",
        severity="warning",
        excluded=False,
    )
    _qa_event(
        con,
        SHA_B,
        fund="SYNQ",
        source="syn_metrics",
        check="declared_unit",
        severity="info",
        excluded=False,
    )
    summary = summarize(con)
    assert (summary.metrics.errors, summary.metrics.warnings, summary.metrics.infos) == (1, 1, 1)
    # The global warning count still covers every kind of file.
    assert summary.warnings == 1
    text = render(summary)
    assert "  findings: 1 error(s), 1 warning(s), 1 info(s)" in text


def test_metrics_section_without_a_fund_metrics_table(tmp_path: Path) -> None:
    con = _connect(tmp_path, sources=True)
    _source(con, "syn_metrics", issuer="synthetic", kind="fund_metrics")
    _file_version(con, SHA_B, fund="SYNQ", source="syn_metrics")
    summary = summarize(con)
    assert summary.metrics.files_included == 1
    assert summary.metrics.funds == ()
    assert summary.metrics.latest_by_issuer == ()
    assert exit_code(summary) == 0
    text = render(summary)
    assert "  files: 1 total (1 included, 0 excluded)" in text
    assert "  funds with metrics: 0" in text


def test_metrics_rows_identify_a_source_without_the_metrics_kind(tmp_path: Path) -> None:
    con = _connect(tmp_path, sources=True, metrics=True)
    _source(con, "syn_metrics", issuer="synthetic", kind="synthetic")
    _file_version(con, SHA_B, fund="SYNQ", source="syn_metrics")
    _fund_metric(con, fund="SYNQ", source="syn_metrics", sha=SHA_B)
    summary = summarize(con)
    assert summary.metrics.files_included == 1
    assert summary.metrics.funds == ("SYNQ",)
    assert summary.metrics.latest_by_issuer == (("synthetic", AS_OF),)


def test_metrics_row_checks_identify_a_source_without_the_kind(tmp_path: Path) -> None:
    """A metrics-only finding is enough evidence when the config kind is older."""
    con = _connect(tmp_path, sources=True)
    _source(con, "syn_metrics", issuer="synthetic", kind="synthetic")
    _file_version(con, SHA_B, fund="SYNQ", source="syn_metrics", status="excluded")
    _qa_event(
        con,
        SHA_B,
        fund="SYNQ",
        source="syn_metrics",
        check="duplicate_date",
        detail="SYNQ 2026-11-02 x2",
        excluded=True,
    )
    summary = summarize(con)
    assert summary.files_included == 0
    assert summary.files_excluded == 0
    assert summary.metrics.files_excluded == 1
    assert summary.metrics.errors == 1
    assert exit_code(summary) == 0
    text = render(summary)
    assert "  SYNQ as_of=" not in text
    assert "source=syn_metrics" in text.split("fund metrics:", 1)[1]


def test_metrics_parse_error_on_a_holdings_file_keeps_it_in_holdings(tmp_path: Path) -> None:
    """The parse error shares the raw file's source; the holdings file stays clean."""
    con = _connect(tmp_path, sources=True)
    _source(con, "syn_daily", issuer="synthetic", kind="daily_holdings")
    _file_version(con, SHA_A, fund="SYNA", source="syn_daily")
    _holding(con, 1, security_id="ISIN:SYN1", source="syn_daily")
    _qa_event(
        con,
        SHA_A,
        fund="SYNA",
        source="syn_daily",
        check="metrics_parse_error",
        detail="ValueError: no NAV table",
        excluded=True,
    )
    summary = summarize(con)
    assert summary.files_included == 1
    assert summary.files_excluded == 0
    assert summary.inconsistent_files == ()
    assert summary.metrics.files_included == 0
    assert summary.metrics.files_excluded == 0
    assert len(summary.metrics.inconsistent_files) == 1
    assert exit_code(summary) == 1
    text = render(summary)
    holdings_section = text.split("fund metrics:", 1)[0]
    metrics_section = text.split("fund metrics:", 1)[1]
    assert "metrics_parse_error" not in holdings_section
    assert "metrics_parse_error" in metrics_section


def _metrics_report_with_insertion_order(root: Path, *, reverse: bool) -> str:
    """Render a database with metrics rows inserted in either order."""
    root.mkdir(parents=True, exist_ok=True)
    con = _connect(root, sources=True, metrics=True)
    sources = [
        ("purpose_daily", "purpose", "daily_holdings", "json"),
        ("purpose_metrics", "purpose", "fund_metrics", "json"),
        ("bmo_metrics", "bmo", "fund_metrics", "json"),
    ]
    for source_id, issuer, kind, source_format in reversed(sources) if reverse else sources:
        _source(con, source_id, issuer=issuer, kind=kind, format=source_format)
    metrics = [
        (SHA_B, "PHR", "purpose_metrics", date(2026, 10, 27), "included"),
        (SHA_C, "PHR", "purpose_metrics", date(2026, 10, 28), "included"),
        (SHA_D, "ZEM", "bmo_metrics", date(2026, 10, 29), "excluded"),
        ("e" * 64, "ZEM", "bmo_metrics", date(2026, 10, 29), "included"),
    ]
    for sha, fund, source_id, as_of, status in reversed(metrics) if reverse else metrics:
        _file_version(con, sha, fund=fund, source=source_id, as_of=as_of, status=status)
        if status == "included":
            _fund_metric(con, fund=fund, source=source_id, as_of=as_of, sha=sha)
    events = [
        (SHA_B, "PHR", "purpose_metrics", "aum_consistency", "warning"),
        (SHA_D, "ZEM", "bmo_metrics", "duplicate_date", "error"),
    ]
    for sha, fund, source_id, check, severity in reversed(events) if reverse else events:
        _qa_event(con, sha, fund=fund, source=source_id, check=check, severity=severity)
    _file_version(con, "9" * 64, fund="SYNA", source="purpose_daily", status="included")
    text = render(summarize(con))
    con.close()
    return text


def test_metrics_render_does_not_depend_on_insertion_order(tmp_path: Path) -> None:
    forward = _metrics_report_with_insertion_order(tmp_path / "forward", reverse=False)
    backward = _metrics_report_with_insertion_order(tmp_path / "backward", reverse=True)
    assert forward == backward
    assert "  files: 4 total (3 included, 1 excluded)" in forward
    assert "files: 1 total (1 included, 0 excluded)" in forward
    assert forward.index("    bmo") < forward.index("    purpose")


# --- non-security lines (D80c, D82) and point-in-time summaries -----------------


def test_balancing_lines_leave_the_unmatched_share_and_get_their_own_line(
    tmp_path: Path,
) -> None:
    con = _connect(tmp_path)
    _file_version(con, SHA_A)
    _holding(con, 0, security_id=None, name="Fictional Alpha Corp.", weight=0.4)
    _holding(con, 1, security_id="ISIN:CA600000AA15", name="Fictional Beta Corp.", weight=0.5)
    _holding(
        con,
        2,
        security_id=None,
        name="  OTHER   assets less Liabilities ",
        asset_class="other",
        weight=-0.1,
    )
    _holding(con, 3, security_id=None, asset_class="cash", name="Cash", weight=0.1)

    frame = unmatched_shares(con)
    row = frame.row(0, named=True)
    assert row["unmatched_weight"] == pytest.approx(0.4)
    assert row["total_weight"] == pytest.approx(0.9)
    assert row["share"] == pytest.approx(0.4 / 0.9)

    summary = summarize(con)
    assert summary.unmatched_rows == 1
    assert summary.balancing_lines.rows == 1
    assert summary.balancing_lines.weight_sum == pytest.approx(-0.1)
    assert summary.physical_commodity_lines.rows == 0
    text = render(summary)
    assert "balancing lines: 1 rows, Σ weight -0.1000" in text
    assert "physical commodity lines" not in text


def test_physical_commodity_lines_are_non_securities_and_counted(tmp_path: Path) -> None:
    con = _connect(tmp_path)
    _file_version(con, SHA_B, fund="KILO", source="purpose_daily")
    _holding(
        con,
        0,
        security_id=None,
        fund="KILO",
        source="purpose_daily",
        sha=SHA_B,
        name="Gold Bars",
        asset_class="commodity",
        weight=1.0,
    )
    _qa_event(
        con,
        SHA_B,
        fund="KILO",
        source="purpose_daily",
        check="commodity_quantity",
        severity="info",
        detail="191,450 oz",
        excluded=False,
    )
    row = unmatched_shares(con).row(0, named=True)
    assert row["unmatched_weight"] == 0.0
    assert row["total_weight"] == 0.0
    assert row["share"] == 0.0

    summary = summarize(con)
    assert summary.unmatched_rows == 0
    assert summary.physical_commodity_lines.rows == 1
    assert summary.physical_commodity_lines.weight_sum == pytest.approx(1.0)
    assert summary.balancing_lines.rows == 0
    assert "physical commodity lines: 1 rows, Σ weight 1.0000" in render(summary)


def test_physical_crypto_lines_have_their_own_count(tmp_path: Path) -> None:
    con = _connect(tmp_path, sources=True)
    _source(con, "evolve_daily", issuer="evolve", kind="daily_holdings")
    _file_version(con, SHA_A, fund="CRYA", source="evolve_daily")
    _file_version(con, SHA_B, fund="CRYB", source="evolve_daily")
    crypto = {"security_id": None, "source": "evolve_daily", "asset_class": "crypto"}
    _holding(con, 0, fund="CRYA", sha=SHA_A, name="Physical Bitcoin", weight=0.7, **crypto)
    _holding(
        con,
        1,
        fund="CRYA",
        source="evolve_daily",
        sha=SHA_A,
        security_id=None,
        name="Northgate Bitcoin ETF",
        weight=0.3,
    )
    # The class alone, without the parser's note, is not evidence.
    _holding(con, 0, fund="CRYB", sha=SHA_B, name="Physical Ether", weight=1.0, **crypto)
    _qa_event(
        con,
        SHA_A,
        fund="CRYA",
        source="evolve_daily",
        check="physical_crypto",
        severity="info",
        detail="Physical Bitcoin",
        excluded=False,
    )
    for frame in (unmatched_shares(con), unmatched_shares(con, date(2026, 12, 31))):
        totals = dict(zip(frame["fund_ticker"], frame["total_weight"], strict=True))
        assert totals == pytest.approx({"CRYA": 0.3, "CRYB": 1.0})

    for summary in (summarize(con), summarize(con, asof=date(2026, 12, 31))):
        assert summary.unmatched_rows == 2
        assert summary.physical_crypto_lines.rows == 1
        assert summary.physical_crypto_lines.weight_sum == pytest.approx(0.7)
        assert summary.physical_commodity_lines.rows == 0
        text = render(summary)
        assert "physical crypto lines: 1 rows, Σ weight 0.7000" in text
        assert "physical commodity lines" not in text
        assert "**Physical crypto lines:** 1 row(s)" in render_markdown(summary)


def test_asof_summary_is_point_in_time_in_every_section(tmp_path: Path) -> None:
    con = _connect(tmp_path, sources=True, metrics=True)
    _source(con, "syn_csv", issuer="synthetic", kind="daily_holdings")
    _source(con, "syn_metrics", issuer="synthetic", kind="fund_metrics")
    # Version 1 is the only one known on 2026-11-04.
    _versioned_share(
        con,
        SHA_A,
        version=1,
        known_at=datetime(2026, 11, 2, 22, tzinfo=UTC),
        unmatched=0.4,
        matched=0.5,
    )
    # A republished version that fails validation is known later.
    _file_version(
        con, SHA_B, version=2, known_at=datetime(2026, 11, 5, 22, tzinfo=UTC), status="excluded"
    )
    _qa_event(con, SHA_B, check="weight_sum", excluded=True)
    # A third, failing version is also known later.
    _versioned_share(
        con,
        SHA_C,
        version=3,
        known_at=datetime(2026, 11, 6, 22, tzinfo=UTC),
        unmatched=0.9,
        matched=0.1,
    )
    _qa_event(
        con,
        SHA_C,
        check="negative_weight",
        severity="warning",
        detail="1 non-cash/fx/derivative row(s) have negative weights",
        excluded=False,
    )
    # Fund metrics are only known after the date too.
    _file_version(
        con,
        SHA_D,
        fund="SYNQ",
        source="syn_metrics",
        known_at=datetime(2026, 11, 6, 22, tzinfo=UTC),
    )
    _fund_metric(
        con,
        fund="SYNQ",
        source="syn_metrics",
        sha=SHA_D,
        known_at=datetime(2026, 11, 6, 22, tzinfo=UTC),
    )

    whole = summarize(con)
    assert (whole.files_included, whole.files_excluded) == (2, 1)
    assert [entry.fund_ticker for entry in whole.excluded_files] == ["SYNA"]
    assert whole.warnings == 1
    assert whole.unmatched_shares[0].share == pytest.approx(0.9)
    assert whole.metrics.files_included == 1
    assert whole.metrics.funds == ("SYNQ",)
    assert whole.metrics.latest_by_issuer == (("synthetic", AS_OF),)
    assert exit_code(whole) == 0

    at = summarize(con, asof=date(2026, 11, 4))
    assert at.asof == date(2026, 11, 4)
    assert (at.files_included, at.files_excluded) == (1, 0)
    assert at.excluded_files == ()
    assert at.inconsistent_files == ()
    assert at.warnings == 0
    assert at.unmatched_rows == 1
    assert at.unmatched_shares[0].share == pytest.approx(0.4 / 0.9)
    assert at.balancing_lines.rows == 0
    assert at.metrics.files_included == 0
    assert at.metrics.funds == ()
    assert at.metrics.latest_by_issuer == ()
    assert exit_code(at) == 0
    assert "excluded files:" not in render(at)
    assert "SYNA as_of=2026-11-02 source=syn_csv share=44.44%" in render(at)
