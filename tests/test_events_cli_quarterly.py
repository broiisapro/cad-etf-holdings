"""CLI tests for quarterly events and the separated event-study summary."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from typer.main import get_command
from typer.testing import CliRunner

from etfh.cli import app

from ._events_helpers import D0, D1, K0, K1, Q1, Q2, holding, make_con, portfolio

runner = CliRunner()
_WIDE = {"COLUMNS": "200"}


def _quarterly_portfolios() -> list[dict[str, Any]]:
    return [
        portfolio(
            "QFUND",
            Q1,
            datetime(2026, 7, 2, 15, 0, tzinfo=UTC),
            [
                holding("ISIN:QLISTA0001", 0.4, ticker="QLISTA"),
                holding("ISIN:QLISTX0001", 0.1, ticker="QLISTX"),
            ],
            source_id="quarterly",
        ),
        portfolio(
            "QFUND",
            Q2,
            datetime(2026, 10, 1, 15, 0, tzinfo=UTC),
            [
                holding("ISIN:QLISTA0001", 0.5, ticker="QLISTA"),
                holding("ISIN:QLISTY0001", 0.15, ticker="QLISTY"),
            ],
            source_id="quarterly",
        ),
        portfolio(
            "DFUND",
            D0,
            K0,
            [holding("ISIN:DLISTA0001", 0.5, ticker="DLISTA")],
        ),
        portfolio(
            "DFUND",
            D1,
            K1,
            [
                holding("ISIN:DLISTA0001", 0.45, ticker="DLISTA"),
                holding("ISIN:DLISTZ0001", 0.05, ticker="DLISTZ"),
            ],
        ),
    ]


@pytest.fixture()
def quarterly_db(tmp_path: Path) -> Path:
    db = tmp_path / "etfh.duckdb"
    con = make_con(_quarterly_portfolios(), path=db)
    con.close()
    return db


def test_event_study_help_lists_include_quarterly() -> None:
    command = get_command(app).commands["event-study"]
    options = {option for param in command.params for option in param.opts}
    assert "--include-quarterly" in options


def test_without_the_flag_only_daily_events_are_measured(
    quarterly_db: Path, tmp_path: Path
) -> None:
    out = tmp_path / "study-daily"
    result = runner.invoke(
        app,
        [
            "event-study",
            "--db",
            str(quarterly_db),
            "--raw",
            str(tmp_path / "raw"),
            "--out",
            str(out),
            "--source",
            "synthetic",
        ],
        env=_WIDE,
    )
    assert result.exit_code == 0, result.output
    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert summary["n_events"] == 1
    assert summary["n_used"] == 1
    assert summary["by_source_kind"]["daily"]["n_events"] == 1
    assert summary["by_source_kind"]["daily"]["n_used"] == 1
    assert summary["by_source_kind"]["quarterly"]["n_events"] == 0
    assert summary["by_source_kind"]["quarterly"]["n_used"] == 0
    assert summary["windows"] is not None
    assert "daily events 1: used 1" in result.output
    assert "quarterly events" not in result.output


def test_include_quarterly_reports_daily_and_quarterly_separately(
    quarterly_db: Path, tmp_path: Path
) -> None:
    out = tmp_path / "study-both"
    result = runner.invoke(
        app,
        [
            "event-study",
            "--db",
            str(quarterly_db),
            "--raw",
            str(tmp_path / "raw"),
            "--out",
            str(out),
            "--source",
            "synthetic",
            "--include-quarterly",
        ],
        env=_WIDE,
    )
    assert result.exit_code == 0, result.output
    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    daily = summary["by_source_kind"]["daily"]
    quarterly = summary["by_source_kind"]["quarterly"]
    assert (daily["n_events"], daily["n_used"]) == (1, 1)
    assert (quarterly["n_events"], quarterly["n_used"]) == (1, 1)
    assert daily["windows"]["[0,1]"]["n"] == 1
    assert quarterly["windows"]["[0,1]"]["n"] == 1
    # Both kinds are present, so the top-level pooled windows are withheld.
    assert summary["windows"] is None
    assert summary["n_events"] == 2
    assert summary["n_used"] == 2
    assert "daily events 1: used 1" in result.output
    assert "quarterly events 1: used 1" in result.output
    assert "CAR[0,1]" in result.output

    internal = (out / "per_event.internal.csv").read_text(encoding="utf-8")
    assert internal.splitlines()[0].endswith(",source_kind")
    assert internal.count("\n") == 3  # header plus two used events
    assert ",daily\n" in internal
    assert ",quarterly\n" in internal

    public = (out / "summary.json").read_text(encoding="utf-8")
    public += (out / "car_by_day.csv").read_text(encoding="utf-8")
    for identifier in (
        "QFUND",
        "DFUND",
        "QLISTY",
        "DLISTZ",
        "ISIN:QLISTY0001",
        "ISIN:DLISTZ0001",
    ):
        assert identifier not in public
        assert identifier not in result.output


def test_event_study_report_prints_placebo_and_size_buckets_as_aggregates(
    quarterly_db: Path, tmp_path: Path
) -> None:
    out = tmp_path / "study-robustness"
    result = runner.invoke(
        app,
        [
            "event-study",
            "--db",
            str(quarterly_db),
            "--raw",
            str(tmp_path / "raw"),
            "--out",
            str(out),
            "--source",
            "synthetic",
            "--include-quarterly",
        ],
        env=_WIDE,
    )
    assert result.exit_code == 0, result.output
    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert summary["placebo"] is None
    assert summary["size_buckets"] is None
    daily = summary["by_source_kind"]["daily"]
    assert daily["placebo"]["k"] == 50
    assert daily["placebo"]["n_events"] == 1
    assert daily["placebo"]["n_pseudo"] == 50
    assert daily["placebo"]["windows"]["[0,1]"]["n_pseudo"] == 50
    assert set(daily["size_buckets"]) == {"small", "medium", "large"}
    assert sum(bucket["n_used"] for bucket in daily["size_buckets"].values()) == 1
    assert "placebo CAR[0,1]:" in result.output
    assert "upper-tail p" in result.output
    assert "size small (" in result.output
    public = (out / "summary.json").read_text(encoding="utf-8")
    public += result.output
    for identifier in ("QFUND", "DFUND", "QLISTY", "DLISTZ", "ISIN:"):
        assert identifier not in public
