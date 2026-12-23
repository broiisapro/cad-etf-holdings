"""Tests for the dashboard's Owners tab (``etfh/dashboard/owners.py`` and app)."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import polars as pl
import pytest
from streamlit.testing.v1 import AppTest

from etfh.dashboard import demo, owners
from tests._dashboard_helpers import (
    APP_PATH,
    AS_OF,
    QUALITY_AS_OF,
    build_synthetic_db,
    install_fake_analytics,
    make_empty_db,
    make_quality_db,
)


@pytest.fixture(scope="module")
def synthetic_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return build_synthetic_db(tmp_path_factory.mktemp("owners-synthetic"))


@pytest.fixture(scope="module")
def quality_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return make_quality_db(tmp_path_factory.mktemp("owners-quality") / "etfh.duckdb")


def _run_app(monkeypatch: pytest.MonkeyPatch, db_path: Path, asof: date = AS_OF) -> AppTest:
    monkeypatch.setenv("ETFH_DB", str(db_path))
    app = AppTest.from_file(str(APP_PATH), default_timeout=120)
    app.run()
    app.date_input(key="asof").set_value(asof).run()
    return app


def _frame_with_columns(app: AppTest, columns: list[str]) -> Any:
    return next(frame.value for frame in app.dataframe if list(frame.value.columns) == columns)


def _owners_frame(app: AppTest) -> Any:
    return _frame_with_columns(
        app, ["Fund", "As of", "Weight", "AUM", "Value", "Source", "Coverage"]
    )


def _has_owners_frame(app: AppTest) -> bool:
    return any(
        list(frame.value.columns)
        == ["Fund", "As of", "Weight", "AUM", "Value", "Source", "Coverage"]
        for frame in app.dataframe
    )


def _history_frame(app: AppTest, *, include_partial: bool = False) -> Any:
    columns = ["As of", "Funds", "Total weight", "Funds with value", "Total value"]
    if include_partial:
        columns += ["Partial funds", "Partial weight"]
    return _frame_with_columns(app, columns)


def _sample_owners() -> pl.DataFrame:
    return pl.DataFrame(
        {
            "fund": ["AFUND", "BFUND", "QFUND"],
            "asof": [date(2026, 11, 2)] * 3,
            "as_of_date": [date(2026, 11, 2), date(2026, 11, 2), date(2026, 9, 30)],
            "security_id": ["ISIN:A", "ISIN:A", "ISIN:A"],
            "weight": [0.20, 0.10, 0.40],
            "aum": [1_000_000.0, None, 2_000_000.0],
            "value": [200_000.0, None, 800_000.0],
            "currency": ["CAD", None, "CAD"],
            "source_id": ["daily_a", "daily_b", "qpd"],
            "source_kind": ["daily", "daily", "quarterly"],
            "partial": [False, False, True],
        }
    )


def _sample_history() -> pl.DataFrame:
    return pl.DataFrame(
        {
            "asof": [date(2026, 11, 1), date(2026, 11, 2)],
            "n_funds": [2, 3],
            "total_weight": [0.30, 0.1556],
            "total_value": [None, 1_000_000.0],
            "n_funds_with_value": [0, 1],
            "n_partial_funds": [1, 1],
            "partial_weight": [0.40, 0.40],
            "partial_value": [None, 800_000.0],
            "n_partial_funds_with_value": [0, 1],
            "stale_funds": [[], []],
        },
        schema_overrides={"stale_funds": pl.List(pl.String)},
    )


def test_owners_table_formats_missing_values_and_coverage() -> None:
    table = owners.owners_table(_sample_owners())

    assert table.columns == ["Fund", "As of", "Weight", "AUM", "Value", "Source", "Coverage"]
    rows = table.to_dicts()
    assert rows[0] == {
        "Fund": "AFUND",
        "As of": "2026-11-02",
        "Weight": "20.00%",
        "AUM": "1,000,000 CAD",
        "Value": "200,000 CAD",
        "Source": "daily_a",
        "Coverage": "Full portfolio",
    }
    assert rows[1]["AUM"] == "-"
    assert rows[1]["Value"] == "-"
    assert rows[2]["As of"] == "2026-09-30"
    assert rows[2]["Coverage"] == "Top holdings only"


def test_owners_table_handles_an_empty_frame() -> None:
    frame = pl.DataFrame(
        schema={
            "fund": pl.String,
            "as_of_date": pl.Date,
            "weight": pl.Float64,
            "aum": pl.Float64,
            "value": pl.Float64,
            "currency": pl.String,
            "source_id": pl.String,
            "partial": pl.Boolean,
        }
    )
    table = owners.owners_table(frame)
    assert table.is_empty()
    assert table.columns == ["Fund", "As of", "Weight", "AUM", "Value", "Source", "Coverage"]


def test_owner_totals_sums_only_the_rows_given_and_reports_coverage() -> None:
    complete = _sample_owners().filter(~pl.col("partial"))
    totals = owners.owner_totals(complete)

    assert totals.n_funds == 2
    assert totals.weight == pytest.approx(0.30)
    assert totals.value == pytest.approx(200_000.0)
    assert totals.n_funds_with_value == 1
    assert totals.currency == "CAD"
    assert totals.funds_label == "2"
    assert totals.weight_label == "30.00%"
    assert totals.value_label == "200,000 CAD"

    no_values = complete.with_columns(pl.lit(None, dtype=pl.Float64).alias("value"))
    missing = owners.owner_totals(no_values)
    assert missing.value is None
    assert missing.value_label == "-"
    assert missing.n_funds_with_value == 0

    mixed = pl.DataFrame(
        {
            "weight": [0.20, 0.10],
            "value": [100.0, 50.0],
            "currency": ["CAD", "USD"],
        }
    )
    mixed_totals = owners.owner_totals(mixed)
    assert mixed_totals.currency is None
    assert mixed_totals.value_label == "150 (mixed currencies)"

    empty = owners.owner_totals(complete.head(0))
    assert empty.n_funds == 0
    assert empty.value_label == "-"


def test_history_table_keeps_partial_columns_separate() -> None:
    history = _sample_history()

    complete = owners.history_table(history)
    assert complete.columns == [
        "As of",
        "Funds",
        "Total weight",
        "Funds with value",
        "Total value",
    ]
    assert complete.to_dicts()[-1] == {
        "As of": "2026-11-02",
        "Funds": "3",
        "Total weight": "15.56%",
        "Funds with value": "1",
        "Total value": "1,000,000.00",
    }
    assert complete.to_dicts()[0]["Total value"] == "-"

    with_partial = owners.history_table(history, include_partial=True)
    assert with_partial.columns[-2:] == ["Partial funds", "Partial weight"]
    assert with_partial.to_dicts()[-1]["Partial funds"] == "1"
    assert with_partial.to_dicts()[-1]["Partial weight"] == "40.00%"


def test_window_start_counts_back_from_the_as_of_date() -> None:
    assert owners.window_start(date(2026, 11, 2), 7) == date(2026, 10, 26)


def test_ownership_history_chart_uses_total_weight() -> None:
    import importlib

    module = importlib.import_module("etfh.dashboard.app")
    spec = module.ownership_history_chart(_sample_history()).to_dict()

    assert spec["encoding"]["y"]["field"] == "total_weight"
    assert spec["encoding"]["x"]["field"] == "asof"
    assert spec["mark"]["type"] == "line"


def test_owners_tab_shows_a_synthetic_security_and_its_history(
    monkeypatch: pytest.MonkeyPatch, synthetic_db: Path
) -> None:
    app = _run_app(monkeypatch, synthetic_db)
    assert not app.exception
    assert any("Enter a ticker, MIC:TICKER" in caption.value for caption in app.caption)
    assert not _has_owners_frame(app)

    app.text_input(key="owners_query").input("NWM").run()

    assert not app.exception
    subheaders = [subheader.value for subheader in app.subheader]
    assert "Security owners" in subheaders
    assert "Northwind Materials Inc." in subheaders
    assert any("Security id: ISIN:CA600000AA15" in caption.value for caption in app.caption)
    metrics = {metric.label: metric.value for metric in app.metric}
    assert metrics["Owning funds"] == "3"
    assert metrics["Combined weight"] == "15.56%"
    assert metrics["Combined value"] == "-"
    assert any(
        "Value known for 0 of 3 owners (same-date published AUM only)." in caption.value
        for caption in app.caption
    )

    table = _owners_frame(app).to_dict("records")
    assert [row["Fund"] for row in table] == ["SYNA", "SYNE", "SYNB"]
    assert [row["Weight"] for row in table] == ["6.54%", "5.40%", "3.62%"]
    assert {row["Coverage"] for row in table} == {"Full portfolio"}
    assert {row["Source"] for row in table} == {"syn_csv", "syn_json", "syn_xlsx"}

    history = _history_frame(app).to_dict("records")
    assert len(history) == 8
    assert history[0]["As of"] == "2026-10-26"
    assert history[0]["Funds"] == "0"
    assert history[-1] == {
        "As of": "2026-11-02",
        "Funds": "3",
        "Total weight": "15.56%",
        "Funds with value": "0",
        "Total value": "-",
    }


def test_owners_tab_accepts_a_mic_qualified_ticker(
    monkeypatch: pytest.MonkeyPatch, synthetic_db: Path
) -> None:
    app = _run_app(monkeypatch, synthetic_db)
    app.text_input(key="owners_query").input("XTSE:MAPL").run()

    assert not app.exception
    assert "Maple Ridge Resources Inc." in [subheader.value for subheader in app.subheader]
    table = _owners_frame(app).to_dict("records")
    assert [row["Fund"] for row in table] == ["SYNA"]
    assert table[0]["Weight"] == "6.26%"


def test_owners_tab_lists_ambiguous_candidates_without_guessing(
    monkeypatch: pytest.MonkeyPatch, synthetic_db: Path
) -> None:
    app = _run_app(monkeypatch, synthetic_db)
    app.text_input(key="owners_query").input("MAPL").run()

    assert not app.exception
    assert any(
        "'MAPL' matches 2 securities; narrow the query." in warning.value for warning in app.warning
    )
    candidates = _frame_with_columns(
        app,
        ["security_id", "security_name", "security_ticker", "exchange", "isin", "cusip", "match"],
    ).to_dict("records")
    assert sorted(row["security_id"] for row in candidates) == [
        "TKR:XNYS:MAPL",
        "TKR:XTSE:MAPL",
    ]
    assert not _has_owners_frame(app)


def test_owners_tab_reports_unknown_security(
    monkeypatch: pytest.MonkeyPatch, synthetic_db: Path
) -> None:
    app = _run_app(monkeypatch, synthetic_db)
    app.text_input(key="owners_query").input("NOPE").run()

    assert not app.exception
    assert any("No security matches 'NOPE'." in warning.value for warning in app.warning)


def test_owners_tab_keeps_partial_lists_out_of_totals(
    monkeypatch: pytest.MonkeyPatch, quality_db: Path
) -> None:
    app = _run_app(monkeypatch, quality_db, asof=QUALITY_AS_OF)
    app.text_input(key="owners_query").input("ISIN:CA600001AA97").run()

    assert not app.exception
    assert any(
        "No owner of ISIN:CA600001AA97 is known as of 2026-11-02." in caption.value
        for caption in app.caption
    )
    assert not _has_owners_frame(app)

    app.checkbox(key="owners_include_partial").check().run()

    assert not app.exception
    table = _owners_frame(app).to_dict("records")
    assert table == [
        {
            "Fund": "QTR",
            "As of": "2026-09-30",
            "Weight": "50.00%",
            "AUM": "-",
            "Value": "-",
            "Source": "gamma_qpd",
            "Coverage": "Top holdings only",
        }
    ]
    metrics = {metric.label: metric.value for metric in app.metric}
    assert metrics["Complete owners"] == "0"
    assert metrics["Combined weight"] == "0.00%"
    assert any(
        "1 top-holdings-only owner(s) are flagged in the table and excluded from the totals above."
        in info.value
        for info in app.info
    )
    history = _history_frame(app, include_partial=True).to_dict("records")
    assert history[-1]["Funds"] == "0"
    assert history[-1]["Partial funds"] == "1"
    assert history[-1]["Partial weight"] == "50.00%"


def test_owners_tab_reports_a_database_without_tables(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db = make_empty_db(tmp_path / "etfh.duckdb")
    with install_fake_analytics():
        app = _run_app(monkeypatch, db)
        app.text_input(key="owners_query").input("NWM").run()

    assert not app.exception
    assert any(
        "Ownership data is not available in this database yet" in caption.value
        for caption in app.caption
    )


def test_demo_owners_tab_shows_synthetic_data_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    demo.demo_database.clear()
    monkeypatch.setenv("ETFH_DEMO", "1")
    monkeypatch.setenv("ETFH_DB", str(tmp_path / "real-store.duckdb"))
    app = AppTest.from_file(str(APP_PATH), default_timeout=180).run()

    assert not app.exception
    assert app.info[0].value.startswith("Demo data — synthetic funds")
    app.date_input(key="asof").set_value(AS_OF).run()
    app.text_input(key="owners_query").input("NWM").run()

    assert not app.exception
    table = _owners_frame(app).to_dict("records")
    assert [row["Fund"] for row in table] == ["SYNA", "SYNE", "SYNB"]
    assert not (tmp_path / "real-store.duckdb").exists()
