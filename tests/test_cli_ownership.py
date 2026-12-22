"""CLI tests for ``etfh owners`` on the synthetic store and hand-made fixtures."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import duckdb
import pytest
from typer.main import get_command
from typer.testing import CliRunner

from etfh.cli import app
from tests._analytics_helpers import AS_OF, holding, make_con, metric
from tests._build_helpers import FIXTURES, build_fixture_db

runner = CliRunner()
_WIDE = {"COLUMNS": "200"}
_GOLDEN = json.loads((FIXTURES / "expected_owners.json").read_text(encoding="utf-8"))
_TABLES = (
    "file_versions",
    "sources",
    "holdings",
    "qa_events",
    "holdings_changes",
    "fund_metrics",
)


def _run(*args: str) -> Any:
    return runner.invoke(app, list(args), env=_WIDE)


@pytest.fixture(scope="module")
def owners_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out_dir = tmp_path_factory.mktemp("owners_build")
    build_fixture_db(out_dir)
    return out_dir / "etfh.duckdb"


def _write_handmade_db(
    path: Path,
    rows: list[dict[str, Any]],
    *,
    metrics: list[dict[str, Any]] | None = None,
    partial_list_shas: list[str] | None = None,
) -> Path:
    source = make_con(rows, metrics=metrics, partial_list_shas=partial_list_shas)
    target = duckdb.connect(str(path))
    try:
        for table in _TABLES:
            frame = source.execute(f"SELECT * FROM {table}").pl()
            target.register("_rows", frame)
            target.execute(f"CREATE TABLE {table} AS SELECT * FROM _rows")
            target.unregister("_rows")
    finally:
        source.close()
        target.close()
    return path


def test_owners_help_lists_the_options(owners_db: Path) -> None:
    result = _run("owners", "SYNA", "--db", str(owners_db), "--help")
    assert result.exit_code == 0, result.output
    command = get_command(app).commands["owners"]
    options = {opt for param in command.params for opt in getattr(param, "opts", [])}
    assert {
        "--db",
        "--asof",
        "--from",
        "--to",
        "--json",
        "--include-partial",
    } <= options


@pytest.mark.parametrize(
    ("case", "args"),
    [
        (
            "snapshot_2026_11_02",
            ["owners", "NWM", "--db", "{db}", "--asof", "2026-11-02", "--json"],
        ),
        (
            "snapshot_2026_11_03",
            ["owners", "NWM", "--db", "{db}", "--asof", "2026-11-03", "--json"],
        ),
        (
            "history_2026_10_29_2026_11_03",
            [
                "owners",
                "NWM",
                "--db",
                "{db}",
                "--from",
                "2026-10-29",
                "--to",
                "2026-11-03",
                "--json",
            ],
        ),
        (
            "mic_ticker_mapl_2026_11_02",
            ["owners", "XTSE:MAPL", "--db", "{db}", "--asof", "2026-11-02", "--json"],
        ),
    ],
)
def test_owners_json_golden_on_the_synthetic_store(
    owners_db: Path, case: str, args: list[str]
) -> None:
    result = _run(*(arg.format(db=owners_db) for arg in args))
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == _GOLDEN[case]


def test_owners_text_snapshot_and_history(owners_db: Path) -> None:
    snapshot = _run("owners", "NWM", "--db", str(owners_db), "--asof", "2026-11-02")
    assert snapshot.exit_code == 0, snapshot.output
    assert "ISIN:CA600000AA15  Northwind Materials Inc." in snapshot.output
    assert "owners as of 2026-11-02: 3 fund(s)" in snapshot.output
    assert "SYNA  weight=0.0654  value=-  aum=-  source=daily  as_of=2026-11-02" in (
        snapshot.output
    )
    assert "total: 3 fund(s), weight=0.1556, value=-" in snapshot.output

    history = _run(
        "owners",
        "NWM",
        "--db",
        str(owners_db),
        "--from",
        "2026-10-29",
        "--to",
        "2026-11-03",
    )
    assert history.exit_code == 0, history.output
    assert "ownership history 2026-10-29..2026-11-03: 6 as-of date(s)" in history.output
    assert "  2026-10-31  funds=3  weight=0.1450  value=-" in history.output


def test_owners_normalized_name_query(owners_db: Path) -> None:
    result = _run(
        "owners",
        "  northwind materials, inc. ",
        "--db",
        str(owners_db),
        "--asof",
        "2026-11-02",
        "--json",
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["security_id"] == "ISIN:CA600000AA15"
    assert payload["security_name"] == "Northwind Materials Inc."
    assert [row["fund"] for row in payload["owners"]] == ["SYNA", "SYNE", "SYNB"]


def test_owners_ambiguous_ticker_exits_two_with_candidates(owners_db: Path) -> None:
    result = _run("owners", "MAPL", "--db", str(owners_db), "--asof", "2026-11-02")
    assert result.exit_code == 2, result.output
    assert "matches more than one security" in result.output
    assert "TKR:XNYS:MAPL" in result.output
    assert "TKR:XTSE:MAPL" in result.output


def test_owners_unknown_query_and_bad_arguments_exit_two(owners_db: Path) -> None:
    unknown = _run("owners", "NOT-A-TICKER", "--db", str(owners_db), "--asof", "2026-11-02")
    assert unknown.exit_code == 2, unknown.output
    assert "no security matches" in unknown.output

    only_from = _run("owners", "NWM", "--db", str(owners_db), "--from", "2026-10-29")
    assert only_from.exit_code == 2, only_from.output
    assert "--from and --to must be given together" in only_from.output

    both = _run(
        "owners",
        "NWM",
        "--db",
        str(owners_db),
        "--asof",
        "2026-11-02",
        "--from",
        "2026-10-29",
        "--to",
        "2026-11-03",
    )
    assert both.exit_code == 2, both.output
    assert "--asof cannot be combined with --from/--to" in both.output

    reversed_range = _run(
        "owners",
        "NWM",
        "--db",
        str(owners_db),
        "--from",
        "2026-11-03",
        "--to",
        "2026-10-29",
    )
    assert reversed_range.exit_code == 2, reversed_range.output
    assert "--from must not be after --to" in reversed_range.output

    missing_db = _run(
        "owners", "NWM", "--db", str(owners_db.parent / "absent.duckdb"), "--asof", "2026-11-02"
    )
    assert missing_db.exit_code == 2, missing_db.output
    assert "database not found" in missing_db.output


def test_owners_include_partial_keeps_partial_out_of_totals(tmp_path: Path) -> None:
    db = _write_handmade_db(
        tmp_path / "handmade.duckdb",
        [
            holding("AFUND", "ISIN:A", 0.20),
            holding("ZFUND", "ISIN:A", 0.40, source_id="quarterly"),
        ],
        metrics=[metric("AFUND", AS_OF, nav=10.0, shares=10.0, aum=100.0)],
    )
    default = _run("owners", "ISIN:A", "--db", str(db), "--asof", AS_OF.isoformat(), "--json")
    assert default.exit_code == 0, default.output
    payload = json.loads(default.output)
    assert [row["fund"] for row in payload["owners"]] == ["AFUND"]
    assert payload["owners"][0]["value"] == "20.00"
    assert payload["totals"] == {
        "n_funds": 1,
        "weight": "0.2000",
        "value": "20.00",
        "n_funds_with_value": 1,
    }
    assert payload["partial_totals"] == {
        "n_funds": 0,
        "weight": "0.0000",
        "value": "0.00",
        "n_funds_with_value": 0,
    }

    included = _run(
        "owners",
        "ISIN:A",
        "--db",
        str(db),
        "--asof",
        AS_OF.isoformat(),
        "--include-partial",
        "--json",
    )
    assert included.exit_code == 0, included.output
    payload = json.loads(included.output)
    assert payload["include_partial"] is True
    assert [(row["fund"], row["partial"], row["source_kind"]) for row in payload["owners"]] == [
        ("ZFUND", True, "quarterly"),
        ("AFUND", False, "daily"),
    ]
    assert payload["totals"] == {
        "n_funds": 1,
        "weight": "0.2000",
        "value": "20.00",
        "n_funds_with_value": 1,
    }
    assert payload["partial_totals"] == {
        "n_funds": 1,
        "weight": "0.4000",
        "value": None,
        "n_funds_with_value": 0,
    }

    text = _run(
        "owners",
        "ISIN:A",
        "--db",
        str(db),
        "--asof",
        AS_OF.isoformat(),
        "--include-partial",
    )
    assert text.exit_code == 0, text.output
    assert "[partial]" in text.output
    assert "partial lists (not mixed into totals): 1 fund(s), weight=0.4000, value=-" in (
        text.output
    )
