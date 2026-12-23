"""Tests for fund concentration/turnover and pair overlap time series (issue #220)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import duckdb
import polars as pl
import pytest
from typer.main import get_command
from typer.testing import CliRunner

from etfh import analytics
from etfh.analytics import FundNotFoundError
from etfh.asof import cutoff_utc
from etfh.cli import app
from etfh.export import export_aggregates
from etfh.trends import (
    FUND_TRENDS_COLUMNS,
    PAIR_TRENDS_COLUMNS,
    fund_trends,
    pair_trends,
)
from tests._analytics_helpers import AS_OF, holding, make_con, standard_rows
from tests._build_helpers import FIXTURES, build_fixture_db

runner = CliRunner()
_WIDE = {"COLUMNS": "200"}
_GOLDEN = json.loads((FIXTURES / "expected_trends.json").read_text(encoding="utf-8"))


def _at(day: date, hour: int = 22) -> datetime:
    return datetime(day.year, day.month, day.day, hour, tzinfo=UTC)


def _normalize_fund_rows(frame: pl.DataFrame) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for row in frame.iter_rows(named=True):
        rows.append(
            {
                "asof": row["asof"].isoformat(),
                "as_of_date": row["as_of_date"].isoformat(),
                "n_holdings": int(row["n_holdings"]),
                "top10_weight": f"{row['top10_weight']:.6f}",
                "hhi": f"{row['hhi']:.6f}",
                "turnover": None if row["turnover"] is None else f"{row['turnover']:.6f}",
                "partial": bool(row["partial"]),
                "stale": bool(row["stale"]),
            }
        )
    return rows


def _normalize_pair_rows(frame: pl.DataFrame) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for row in frame.iter_rows(named=True):
        rows.append(
            {
                "asof": row["asof"].isoformat(),
                "as_of_date_a": row["as_of_date_a"].isoformat(),
                "as_of_date_b": row["as_of_date_b"].isoformat(),
                "overlap": f"{row['overlap']:.6f}",
                "n_common": int(row["n_common"]),
                "partial": bool(row["partial"]),
                "stale": bool(row["stale"]),
            }
        )
    return rows


def test_fund_trends_matches_concentration_and_repeats_on_weekends() -> None:
    con = make_con(standard_rows())
    frame = fund_trends(con, "XFUND", date(2026, 10, 29), date(2026, 11, 2))
    assert frame.columns == list(FUND_TRENDS_COLUMNS)
    assert frame["asof"].to_list() == [
        date(2026, 10, 30),
        date(2026, 10, 31),
        date(2026, 11, 1),
        date(2026, 11, 2),
    ]
    assert frame["as_of_date"].to_list() == [AS_OF] * 4
    metrics = analytics.concentration(con, "XFUND", AS_OF)
    assert frame["n_holdings"].to_list() == [metrics.n_holdings] * 4
    assert frame["top10_weight"].to_list() == pytest.approx([metrics.top10_weight] * 4)
    assert frame["hhi"].to_list() == pytest.approx([metrics.hhi] * 4)
    assert frame["turnover"].to_list() == [None, 0.0, 0.0, 0.0]
    assert frame["partial"].to_list() == [False] * 4


def test_turnover_compares_to_previous_portfolio_and_excludes_cash() -> None:
    day1 = date(2026, 10, 29)
    day2 = date(2026, 10, 30)
    rows = [
        holding("TFUND", "ISIN:A", 0.60, as_of=day1, known_at=_at(day1)),
        holding("TFUND", "ISIN:B", 0.40, as_of=day1, known_at=_at(day1)),
        holding("TFUND", "ISIN:A", 0.50, as_of=day2, known_at=_at(day2)),
        holding("TFUND", "ISIN:B", 0.30, as_of=day2, known_at=_at(day2)),
        holding("TFUND", "ISIN:C", 0.10, as_of=day2, known_at=_at(day2)),
        holding(
            "TFUND",
            "CASH:CAD",
            0.10,
            as_of=day2,
            known_at=_at(day2),
            asset_class="cash",
            name="Cash",
        ),
    ]
    frame = fund_trends(make_con(rows), "TFUND", day1, date(2026, 10, 31))
    assert frame["asof"].to_list() == [day1, day2, date(2026, 10, 31)]
    assert frame["as_of_date"].to_list() == [day1, day2, day2]
    assert frame["n_holdings"].to_list() == [2, 3, 3]
    assert frame["top10_weight"].to_list() == pytest.approx([1.0, 0.90, 0.90])
    assert frame["hhi"].to_list() == pytest.approx([0.52, 0.35, 0.35])
    assert frame["turnover"].to_list() == pytest.approx([None, 0.15, 0.0])


def test_republished_version_changes_turnover_only_from_its_known_at() -> None:
    day = date(2026, 10, 29)
    rows = [
        holding("RFUND", "ISIN:A", 0.60, as_of=day, known_at=_at(day), file_version=1),
        holding("RFUND", "ISIN:B", 0.40, as_of=day, known_at=_at(day), file_version=1),
        holding(
            "RFUND",
            "ISIN:A",
            0.70,
            as_of=day,
            known_at=_at(date(2026, 10, 30), 12),
            file_version=2,
        ),
        holding(
            "RFUND",
            "ISIN:B",
            0.30,
            as_of=day,
            known_at=_at(date(2026, 10, 30), 12),
            file_version=2,
        ),
    ]
    frame = fund_trends(make_con(rows), "RFUND", day, date(2026, 10, 30))
    assert frame["asof"].to_list() == [day, date(2026, 10, 30)]
    assert frame["as_of_date"].to_list() == [day, day]
    assert frame["top10_weight"].to_list() == pytest.approx([1.0, 1.0])
    assert frame["hhi"].to_list() == pytest.approx([0.52, 0.58])
    assert frame["turnover"].to_list() == pytest.approx([None, 0.10])


def test_version_known_exactly_at_the_cutoff_is_excluded() -> None:
    earlier = date(2026, 10, 29)
    rows = [
        holding("KFUND", "ISIN:A", 0.60, as_of=earlier, known_at=_at(earlier)),
        holding("KFUND", "ISIN:B", 0.40, as_of=earlier, known_at=_at(earlier)),
        holding("KFUND", "ISIN:A", 0.90, as_of=AS_OF, known_at=cutoff_utc(AS_OF)),
        holding("KFUND", "ISIN:B", 0.10, as_of=AS_OF, known_at=cutoff_utc(AS_OF)),
    ]
    frame = fund_trends(make_con(rows), "KFUND", AS_OF, date(2026, 10, 31))
    assert frame["asof"].to_list() == [AS_OF, date(2026, 10, 31)]
    assert frame["as_of_date"].to_list() == [earlier, AS_OF]
    assert frame["top10_weight"].to_list() == pytest.approx([1.0, 1.0])
    assert frame["turnover"].to_list() == pytest.approx([0.0, 0.30])


def test_partial_quarterly_lists_are_flagged_and_never_mixed_into_turnover() -> None:
    rows = [
        holding(
            "QFUND",
            "ISIN:A",
            0.50,
            as_of=date(2026, 9, 30),
            known_at=_at(date(2026, 10, 28)),
            source_id="quarterly",
        ),
        holding(
            "QFUND",
            "ISIN:B",
            0.20,
            as_of=date(2026, 9, 30),
            known_at=_at(date(2026, 10, 28)),
            source_id="quarterly",
        ),
        holding(
            "QFUND",
            "ISIN:A",
            0.60,
            as_of=date(2026, 10, 30),
            known_at=_at(date(2026, 10, 30)),
        ),
        holding(
            "QFUND",
            "ISIN:B",
            0.40,
            as_of=date(2026, 10, 30),
            known_at=_at(date(2026, 10, 30)),
        ),
        holding(
            "QFUND",
            "ISIN:A",
            0.80,
            as_of=date(2026, 10, 31),
            known_at=_at(date(2026, 10, 31)),
        ),
        holding(
            "QFUND",
            "ISIN:B",
            0.20,
            as_of=date(2026, 10, 31),
            known_at=_at(date(2026, 10, 31)),
        ),
    ]
    frame = fund_trends(make_con(rows), "QFUND", date(2026, 10, 28), date(2026, 10, 31))
    assert frame["asof"].to_list() == [
        date(2026, 10, 28),
        date(2026, 10, 29),
        date(2026, 10, 30),
        date(2026, 10, 31),
    ]
    assert frame["as_of_date"].to_list() == [
        date(2026, 9, 30),
        date(2026, 9, 30),
        date(2026, 10, 30),
        date(2026, 10, 31),
    ]
    assert frame["partial"].to_list() == [True, True, False, False]
    assert frame["turnover"].to_list() == pytest.approx([None, None, None, 0.20])


def test_partial_list_daily_file_is_flagged_and_never_turned_over() -> None:
    day = date(2026, 10, 30)
    partial_sha = "b" * 64
    rows = []
    for security_id, weight in (("ISIN:A", 0.60), ("ISIN:B", 0.40)):
        row = holding("PFUND", security_id, weight, as_of=day, known_at=_at(day))
        row["raw_file_sha256"] = partial_sha
        rows.append(row)
    frame = fund_trends(
        make_con(rows, partial_list_shas=[partial_sha]), "PFUND", day, date(2026, 10, 31)
    )
    assert frame["partial"].to_list() == [True, True]
    assert frame["turnover"].to_list() == [None, None]
    assert frame["n_holdings"].to_list() == [2, 2]


def test_daily_holdings_win_over_a_newer_quarterly_disclosure() -> None:
    day = date(2026, 10, 29)
    rows = [
        holding("MFUND", "ISIN:A", 0.60, as_of=day, known_at=_at(day)),
        holding("MFUND", "ISIN:B", 0.40, as_of=day, known_at=_at(day)),
        holding(
            "MFUND",
            "ISIN:A",
            0.40,
            as_of=date(2026, 10, 31),
            known_at=_at(date(2026, 10, 31)),
            source_id="quarterly",
        ),
        holding(
            "MFUND",
            "ISIN:B",
            0.20,
            as_of=date(2026, 10, 31),
            known_at=_at(date(2026, 10, 31)),
            source_id="quarterly",
        ),
    ]
    frame = fund_trends(make_con(rows), "MFUND", date(2026, 11, 1), date(2026, 11, 1))
    assert frame["as_of_date"].to_list() == [day]
    assert frame["partial"].to_list() == [False]
    assert frame["n_holdings"].to_list() == [2]


def test_empty_ranges_and_unknown_funds() -> None:
    con = make_con(standard_rows())
    empty = fund_trends(con, "XFUND", date(2026, 10, 1), date(2026, 10, 10))
    assert empty.height == 0
    assert empty.columns == list(FUND_TRENDS_COLUMNS)
    single_day_empty = fund_trends(con, "XFUND", date(2026, 10, 29), date(2026, 10, 29))
    assert single_day_empty.height == 0
    with pytest.raises(ValueError):
        fund_trends(con, "XFUND", date(2026, 11, 2), date(2026, 10, 1))
    with pytest.raises(FundNotFoundError) as error:
        fund_trends(con, "NOPE", date(2026, 10, 1), date(2026, 10, 10))
    assert error.value.fund == "NOPE"

    pair_empty = pair_trends(con, "XFUND", "YFUND", date(2026, 10, 1), date(2026, 10, 10))
    assert pair_empty.height == 0
    assert pair_empty.columns == list(PAIR_TRENDS_COLUMNS)
    one_sided = pair_trends(con, "XFUND", "QFUND", date(2026, 10, 29), date(2026, 10, 31))
    assert one_sided.height == 0
    with pytest.raises(ValueError):
        pair_trends(con, "XFUND", "YFUND", date(2026, 11, 2), date(2026, 10, 1))
    with pytest.raises(FundNotFoundError) as error:
        pair_trends(con, "XFUND", "NOPE", date(2026, 10, 29), date(2026, 11, 2))
    assert error.value.fund == "NOPE"


def _pair_rows() -> list[dict[str, Any]]:
    day1 = date(2026, 10, 29)
    day2 = date(2026, 10, 30)
    return [
        holding("PFUND", "ISIN:A", 0.60, as_of=day1, known_at=_at(day1)),
        holding("PFUND", "ISIN:B", 0.40, as_of=day1, known_at=_at(day1)),
        holding("QFUND", "ISIN:A", 0.50, as_of=day1, known_at=_at(day1)),
        holding("QFUND", "ISIN:B", 0.30, as_of=day1, known_at=_at(day1)),
        holding(
            "QFUND",
            "CASH:CAD",
            0.20,
            as_of=day1,
            known_at=_at(day1),
            asset_class="cash",
            name="Cash",
        ),
        holding("PFUND", "ISIN:A", 0.50, as_of=day2, known_at=_at(day2)),
        holding("PFUND", "ISIN:B", 0.50, as_of=day2, known_at=_at(day2)),
        holding("QFUND", "ISIN:A", 0.70, as_of=day2, known_at=_at(day2)),
        holding("QFUND", "ISIN:B", 0.20, as_of=day2, known_at=_at(day2)),
        holding(
            "QFUND",
            "CASH:CAD",
            0.10,
            as_of=day2,
            known_at=_at(day2),
            asset_class="cash",
            name="Cash",
        ),
    ]


def test_pair_trends_overlap_over_time_excludes_cash_and_is_symmetric() -> None:
    con = make_con(_pair_rows())
    frame = pair_trends(con, "PFUND", "QFUND", date(2026, 10, 29), date(2026, 10, 31))
    assert frame.columns == list(PAIR_TRENDS_COLUMNS)
    assert frame["asof"].to_list() == [
        date(2026, 10, 29),
        date(2026, 10, 30),
        date(2026, 10, 31),
    ]
    assert frame["as_of_date_a"].to_list() == [
        date(2026, 10, 29),
        date(2026, 10, 30),
        date(2026, 10, 30),
    ]
    assert frame["as_of_date_b"].to_list() == frame["as_of_date_a"].to_list()
    assert frame["overlap"].to_list() == pytest.approx([0.80, 0.70, 0.70])
    assert frame["n_common"].to_list() == [2, 2, 2]
    assert frame["partial"].to_list() == [False, False, False]

    reverse = pair_trends(con, "QFUND", "PFUND", date(2026, 10, 29), date(2026, 10, 31))
    assert reverse["overlap"].to_list() == pytest.approx(frame["overlap"].to_list())
    assert reverse["as_of_date_a"].to_list() == frame["as_of_date_b"].to_list()
    assert reverse["as_of_date_b"].to_list() == frame["as_of_date_a"].to_list()

    self_pair = pair_trends(con, "PFUND", "PFUND", date(2026, 10, 29), date(2026, 10, 29))
    assert self_pair["overlap"].to_list() == pytest.approx([1.0])
    cash_heavy = pair_trends(con, "QFUND", "QFUND", date(2026, 10, 29), date(2026, 10, 29))
    assert cash_heavy["overlap"].to_list() == pytest.approx([0.80])


def test_pair_trends_sums_duplicate_lines_and_flags_partial_lists() -> None:
    day = date(2026, 10, 29)
    rows = [
        holding("DFUND", "ISIN:A", 0.30, as_of=day, known_at=_at(day)),
        holding("DFUND", "ISIN:A", 0.30, as_of=day, known_at=_at(day)),
        holding("DFUND", "ISIN:B", 0.40, as_of=day, known_at=_at(day)),
        holding(
            "QONLY",
            "ISIN:A",
            0.50,
            as_of=date(2026, 9, 30),
            known_at=_at(date(2026, 10, 28)),
            source_id="quarterly",
        ),
        holding(
            "QONLY",
            "ISIN:B",
            0.20,
            as_of=date(2026, 9, 30),
            known_at=_at(date(2026, 10, 28)),
            source_id="quarterly",
        ),
    ]
    con = make_con(rows)
    frame = pair_trends(con, "DFUND", "QONLY", date(2026, 10, 29), date(2026, 10, 29))
    assert frame["overlap"].to_list() == pytest.approx([0.70])
    assert frame["n_common"].to_list() == [2]
    assert frame["partial"].to_list() == [True]


@pytest.fixture(scope="module")
def synthetic_db_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out_dir = tmp_path_factory.mktemp("trends_build")
    build_fixture_db(out_dir)
    return out_dir / "etfh.duckdb"


@pytest.fixture(scope="module")
def synthetic_con(synthetic_db_path: Path) -> duckdb.DuckDBPyConnection:
    connection = duckdb.connect(str(synthetic_db_path), read_only=True)
    yield connection
    connection.close()


@pytest.mark.parametrize("fund", ["SYNA", "SYNB"])
def test_golden_fund_trends_on_the_synthetic_store(
    synthetic_con: duckdb.DuckDBPyConnection, fund: str
) -> None:
    frame = fund_trends(synthetic_con, fund, date(2026, 10, 29), date(2026, 11, 3))
    key = f"fund_{fund.lower()}"
    assert _normalize_fund_rows(frame) == _GOLDEN[key]["rows"]


def test_golden_pair_trends_on_the_synthetic_store(
    synthetic_con: duckdb.DuckDBPyConnection,
) -> None:
    frame = pair_trends(synthetic_con, "SYNA", "SYNB", date(2026, 10, 29), date(2026, 11, 3))
    assert _normalize_pair_rows(frame) == _GOLDEN["pair_syna_synb"]["rows"]


def test_trends_help_lists_the_options(synthetic_db_path: Path) -> None:
    result = runner.invoke(
        app,
        [
            "trends",
            "--db",
            str(synthetic_db_path),
            "--from",
            "2026-10-29",
            "--to",
            "2026-11-03",
            "--fund",
            "SYNA",
            "--help",
        ],
        env=_WIDE,
    )
    assert result.exit_code == 0, result.output
    command = get_command(app).commands["trends"]
    options = {opt for param in command.params for opt in getattr(param, "opts", [])}
    assert {"--db", "--from", "--to", "--fund", "--pair", "--json"} <= options


@pytest.mark.parametrize(
    ("case", "args"),
    [
        (
            "fund_syna",
            ["--fund", "SYNA", "--from", "2026-10-29", "--to", "2026-11-03"],
        ),
        (
            "fund_synb",
            ["--fund", "SYNB", "--from", "2026-10-29", "--to", "2026-11-03"],
        ),
        (
            "pair_syna_synb",
            ["--pair", "SYNA,SYNB", "--from", "2026-10-29", "--to", "2026-11-03"],
        ),
    ],
)
def test_trends_json_golden_on_the_synthetic_store(
    synthetic_db_path: Path, case: str, args: list[str]
) -> None:
    result = runner.invoke(
        app,
        ["trends", *args, "--db", str(synthetic_db_path), "--json"],
        env=_WIDE,
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == _GOLDEN[case]


def test_trends_text_output(synthetic_db_path: Path) -> None:
    fund = runner.invoke(
        app,
        [
            "trends",
            "--fund",
            "SYNA",
            "--from",
            "2026-10-29",
            "--to",
            "2026-11-03",
            "--db",
            str(synthetic_db_path),
        ],
        env=_WIDE,
    )
    assert fund.exit_code == 0, fund.output
    assert "trends SYNA 2026-10-29..2026-11-03: 6 as-of date(s)" in fund.output
    assert "2026-10-30  as_of=2026-10-30  holdings=24  top10=0.6086" in fund.output
    assert "2026-10-29  as_of=2026-10-29  holdings=24  top10=0.6269  hhi=0.0507  turnover=-" in (
        fund.output
    )

    pair = runner.invoke(
        app,
        [
            "trends",
            "--pair",
            "SYNA,SYNB",
            "--from",
            "2026-10-29",
            "--to",
            "2026-11-03",
            "--db",
            str(synthetic_db_path),
        ],
        env=_WIDE,
    )
    assert pair.exit_code == 0, pair.output
    assert "overlap trends SYNA/SYNB 2026-10-29..2026-11-03: 6 as-of date(s)" in pair.output
    assert "2026-10-29  as_of=2026-10-29/2026-10-29  overlap=0.2725  common=8" in pair.output


def test_trends_arguments_and_errors_exit_two(synthetic_db_path: Path) -> None:
    base = ["--db", str(synthetic_db_path), "--from", "2026-10-29", "--to", "2026-11-03"]
    neither = runner.invoke(app, ["trends", *base], env=_WIDE)
    assert neither.exit_code == 2, neither.output
    assert "exactly one of --fund or --pair" in neither.output

    both = runner.invoke(app, ["trends", "--fund", "SYNA", "--pair", "SYNA,SYNB", *base], env=_WIDE)
    assert both.exit_code == 2, both.output
    assert "exactly one of --fund or --pair" in both.output

    for bad_pair in ("SYNA", "SYNA,SYNB,SYNE", "SYNA,", ",SYNB"):
        result = runner.invoke(app, ["trends", "--pair", bad_pair, *base], env=_WIDE)
        assert result.exit_code == 2, result.output
        assert "--pair must be two fund tickers" in result.output

    reversed_range = runner.invoke(
        app,
        [
            "trends",
            "--fund",
            "SYNA",
            "--db",
            str(synthetic_db_path),
            "--from",
            "2026-11-03",
            "--to",
            "2026-10-29",
        ],
        env=_WIDE,
    )
    assert reversed_range.exit_code == 2, reversed_range.output
    assert "--from must not be after --to" in reversed_range.output

    unknown = runner.invoke(app, ["trends", "--fund", "NOPE", *base], env=_WIDE)
    assert unknown.exit_code == 2, unknown.output
    assert "unknown fund 'NOPE'" in unknown.output

    missing_db = runner.invoke(
        app,
        [
            "trends",
            "--fund",
            "SYNA",
            "--db",
            str(synthetic_db_path.parent / "absent.duckdb"),
            "--from",
            "2026-10-29",
            "--to",
            "2026-11-03",
        ],
        env=_WIDE,
    )
    assert missing_db.exit_code == 2, missing_db.output
    assert "database not found" in missing_db.output


def test_trends_empty_range_is_valid_empty_json(synthetic_db_path: Path) -> None:
    result = runner.invoke(
        app,
        [
            "trends",
            "--fund",
            "SYNA",
            "--db",
            str(synthetic_db_path),
            "--from",
            "2026-10-01",
            "--to",
            "2026-10-02",
            "--json",
        ],
        env=_WIDE,
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["rows"] == []
    assert payload["fund"] == "SYNA"


def test_export_writes_aggregate_trends_csv(synthetic_db_path: Path, tmp_path: Path) -> None:
    out_dir = tmp_path / "exports"
    connection = duckdb.connect(str(synthetic_db_path), read_only=True)
    try:
        paths = export_aggregates(
            connection, out_dir, asof=date(2026, 11, 3), funds=["SYNA", "SYNB"]
        )
    finally:
        connection.close()
    assert [path.name for path in paths] == [
        "overlap_matrix.csv",
        "concentration.csv",
        "sector_breakdown.csv",
        "trends.csv",
    ]
    trends = pl.read_csv(out_dir / "trends.csv", try_parse_dates=True)
    assert trends.columns == [
        "fund",
        "asof",
        "as_of_date",
        "n_holdings",
        "top10_weight",
        "hhi",
        "turnover",
        "partial",
        "stale",
    ]
    assert trends.height == 12
    assert sorted(trends["fund"].unique().to_list()) == ["SYNA", "SYNB"]
    syna = trends.filter(trends["fund"] == "SYNA")
    golden = _GOLDEN["fund_syna"]["rows"]
    assert [day.isoformat() for day in syna["asof"].to_list()] == [row["asof"] for row in golden]
    assert [int(value) for value in syna["n_holdings"].to_list()] == [
        row["n_holdings"] for row in golden
    ]
    assert [f"{value:.6f}" for value in syna["top10_weight"].to_list()] == [
        row["top10_weight"] for row in golden
    ]
    text = (out_dir / "trends.csv").read_text(encoding="utf-8")
    for forbidden in (
        "security_id",
        "security_name",
        "security_ticker",
        "isin",
        "cusip",
        "ISIN:",
        "CUSIP:",
        "Quarrystone",
    ):
        assert forbidden not in text
