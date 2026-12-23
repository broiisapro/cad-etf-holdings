"""Tests for the dashboard's Trends tab (``etfh/dashboard/trends.py`` and app)."""

from __future__ import annotations

import importlib
from datetime import date
from pathlib import Path
from typing import Any

import polars as pl
import pytest
from streamlit.testing.v1 import AppTest

from etfh.dashboard import trends
from etfh.trends import FUND_TRENDS_COLUMNS, PAIR_TRENDS_COLUMNS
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
    return build_synthetic_db(tmp_path_factory.mktemp("trends-synthetic"))


@pytest.fixture(scope="module")
def quality_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return make_quality_db(tmp_path_factory.mktemp("trends-quality") / "etfh.duckdb")


def _run_app(monkeypatch: pytest.MonkeyPatch, db_path: Path, asof: date = AS_OF) -> AppTest:
    monkeypatch.setenv("ETFH_DB", str(db_path))
    app = AppTest.from_file(str(APP_PATH), default_timeout=120)
    app.run()
    app.date_input(key="asof").set_value(asof).run()
    return app


def _frame_with_columns(app: AppTest, columns: list[str]) -> Any:
    return next(frame.value for frame in app.dataframe if list(frame.value.columns) == columns)


FUND_COLUMNS = [
    "As of",
    "Portfolio date",
    "Holdings",
    "Top 10 weight",
    "HHI",
    "Turnover",
    "Coverage",
]
PAIR_COLUMNS = [
    "As of",
    "Portfolio date A",
    "Portfolio date B",
    "Overlap",
    "Common holdings",
    "Coverage",
]


def _sample_fund_series() -> pl.DataFrame:
    return pl.DataFrame(
        {
            "asof": [date(2026, 10, 29), date(2026, 10, 30), date(2026, 10, 31)],
            "as_of_date": [date(2026, 10, 29), date(2026, 10, 30), date(2026, 10, 30)],
            "n_holdings": [1234, 3, 3],
            "top10_weight": [0.6269, 0.6086, 0.6086],
            "hhi": [0.050719, 0.047044, 0.047044],
            "turnover": [None, 0.15, 0.0],
            "partial": [False, True, False],
            "stale": [False, False, False],
        },
        schema={
            "asof": pl.Date,
            "as_of_date": pl.Date,
            "n_holdings": pl.Int64,
            "top10_weight": pl.Float64,
            "hhi": pl.Float64,
            "turnover": pl.Float64,
            "partial": pl.Boolean,
            "stale": pl.Boolean,
        },
    )


def _sample_pair_series() -> pl.DataFrame:
    return pl.DataFrame(
        {
            "asof": [date(2026, 10, 30), date(2026, 10, 31)],
            "as_of_date_a": [date(2026, 10, 30), date(2026, 10, 30)],
            "as_of_date_b": [date(2026, 10, 29), date(2026, 10, 30)],
            "overlap": [0.2725, 0.2655],
            "n_common": [8, 10],
            "partial": [False, True],
            "stale": [False, False],
        },
        schema={
            "asof": pl.Date,
            "as_of_date_a": pl.Date,
            "as_of_date_b": pl.Date,
            "overlap": pl.Float64,
            "n_common": pl.Int64,
            "partial": pl.Boolean,
            "stale": pl.Boolean,
        },
    )


def test_fund_trends_table_formats_every_column() -> None:
    table = trends.fund_trends_table(_sample_fund_series())

    assert table.columns == FUND_COLUMNS
    assert table.to_dicts() == [
        {
            "As of": "2026-10-29",
            "Portfolio date": "2026-10-29",
            "Holdings": "1,234",
            "Top 10 weight": "62.69%",
            "HHI": "0.0507",
            "Turnover": "-",
            "Coverage": "Full portfolio",
        },
        {
            "As of": "2026-10-30",
            "Portfolio date": "2026-10-30",
            "Holdings": "3",
            "Top 10 weight": "60.86%",
            "HHI": "0.0470",
            "Turnover": "15.00%",
            "Coverage": "Top holdings only",
        },
        {
            "As of": "2026-10-31",
            "Portfolio date": "2026-10-30",
            "Holdings": "3",
            "Top 10 weight": "60.86%",
            "HHI": "0.0470",
            "Turnover": "0.00%",
            "Coverage": "Full portfolio",
        },
    ]


def test_pair_trends_table_formats_every_column() -> None:
    table = trends.pair_trends_table(_sample_pair_series())

    assert table.columns == PAIR_COLUMNS
    assert table.to_dicts() == [
        {
            "As of": "2026-10-30",
            "Portfolio date A": "2026-10-30",
            "Portfolio date B": "2026-10-29",
            "Overlap": "27.25%",
            "Common holdings": "8",
            "Coverage": "Full portfolio",
        },
        {
            "As of": "2026-10-31",
            "Portfolio date A": "2026-10-30",
            "Portfolio date B": "2026-10-30",
            "Overlap": "26.55%",
            "Common holdings": "10",
            "Coverage": "Top holdings only",
        },
    ]


def test_empty_trend_tables_keep_their_display_columns() -> None:
    fund_table = trends.fund_trends_table(
        pl.DataFrame(schema=dict.fromkeys(FUND_TRENDS_COLUMNS, pl.String))
    )
    pair_table = trends.pair_trends_table(
        pl.DataFrame(schema=dict.fromkeys(PAIR_TRENDS_COLUMNS, pl.String))
    )

    assert fund_table.is_empty()
    assert fund_table.columns == FUND_COLUMNS
    assert pair_table.is_empty()
    assert pair_table.columns == PAIR_COLUMNS


def test_latest_points_read_the_last_row_and_handle_empty_series() -> None:
    fund_point = trends.latest_fund_point(_sample_fund_series())
    assert fund_point is not None
    assert fund_point.asof == date(2026, 10, 31)
    assert fund_point.as_of_date == date(2026, 10, 30)
    assert fund_point.turnover == 0.0
    assert fund_point.partial is False

    pair_point = trends.latest_pair_point(_sample_pair_series())
    assert pair_point is not None
    assert pair_point.overlap == pytest.approx(0.2655)
    assert pair_point.n_common == 10
    assert pair_point.partial is True

    assert (
        trends.latest_fund_point(pl.DataFrame(schema=dict.fromkeys(FUND_TRENDS_COLUMNS, pl.String)))
        is None
    )
    assert (
        trends.latest_pair_point(pl.DataFrame(schema=dict.fromkeys(PAIR_TRENDS_COLUMNS, pl.String)))
        is None
    )


def test_trend_charts_encode_the_series_and_omit_null_turnover() -> None:
    module = importlib.import_module("etfh.dashboard.app")
    series = _sample_fund_series()

    concentration = module.concentration_chart(series).to_dict()
    assert concentration["encoding"]["x"]["field"] == "asof"
    assert concentration["encoding"]["y"]["field"] == "top10_weight"
    assert concentration["encoding"]["y"]["axis"]["format"] == ".0%"

    turnover = module.turnover_chart(series).to_dict()
    values = turnover["datasets"][turnover["data"]["name"]]
    assert len(values) == 2
    assert all(row["turnover"] is not None for row in values)

    pair = module.pair_overlap_chart(_sample_pair_series(), title="Overlap").to_dict()
    assert pair["encoding"]["y"]["field"] == "overlap"
    assert pair["title"] == "Overlap"


def test_trends_tab_shows_fund_and_pair_series_on_the_synthetic_store(
    monkeypatch: pytest.MonkeyPatch, synthetic_db: Path
) -> None:
    app = _run_app(monkeypatch, synthetic_db)

    assert not app.exception
    assert app.selectbox(key="trends_compare_SYNA").value == "SYNB"
    assert app.selectbox(key="trends_window").value == "Last 30 days"
    subheaders = [subheader.value for subheader in app.subheader]
    assert "Fund trends — SYNA" in subheaders
    assert "Pair overlap — SYNA vs SYNB" in subheaders
    metrics = {metric.label: metric.value for metric in app.metric}
    assert metrics["Fund holdings"] == "24"
    assert metrics["Fund top 10 weight"] == "58.95%"
    assert metrics["Fund HHI"] == "0.0485"
    assert metrics["Fund turnover"] == "29.91%"
    assert metrics["Pair overlap"] == "24.84%"
    assert metrics["Common holdings"] == "8"
    assert len(app.get("vega_lite_chart")) == 6

    fund_table = _frame_with_columns(app, FUND_COLUMNS).to_dict("records")
    assert len(fund_table) == 5
    assert fund_table[0]["As of"] == "2026-10-29"
    assert fund_table[0]["Turnover"] == "-"
    assert fund_table[-1] == {
        "As of": "2026-11-02",
        "Portfolio date": "2026-11-02",
        "Holdings": "24",
        "Top 10 weight": "58.95%",
        "HHI": "0.0485",
        "Turnover": "29.91%",
        "Coverage": "Full portfolio",
    }
    pair_table = _frame_with_columns(app, PAIR_COLUMNS).to_dict("records")
    assert len(pair_table) == 5
    assert pair_table[-1] == {
        "As of": "2026-11-02",
        "Portfolio date A": "2026-11-02",
        "Portfolio date B": "2026-11-02",
        "Overlap": "24.84%",
        "Common holdings": "8",
        "Coverage": "Full portfolio",
    }


def test_trends_tab_explains_a_first_day_without_turnover(
    monkeypatch: pytest.MonkeyPatch, synthetic_db: Path
) -> None:
    app = _run_app(monkeypatch, synthetic_db, asof=date(2026, 10, 29))

    assert not app.exception
    metrics = {metric.label: metric.value for metric in app.metric}
    assert metrics["Fund turnover"] == "-"
    assert any(
        "Turnover needs two complete consecutive portfolios." in caption.value
        for caption in app.caption
    )
    fund_table = _frame_with_columns(app, FUND_COLUMNS).to_dict("records")
    assert len(fund_table) == 1
    assert fund_table[0]["Turnover"] == "-"
    pair_table = _frame_with_columns(app, PAIR_COLUMNS).to_dict("records")
    assert len(pair_table) == 1
    assert pair_table[0]["Overlap"] == "27.25%"


def test_trends_tab_flags_partial_lists_separately(
    monkeypatch: pytest.MonkeyPatch, quality_db: Path
) -> None:
    app = _run_app(monkeypatch, quality_db, asof=QUALITY_AS_OF)
    app.selectbox(key="fund").select("QTR").run()

    assert not app.exception
    metrics = {metric.label: metric.value for metric in app.metric}
    assert metrics["Fund turnover"] == "-"
    assert any(
        "Top holdings only: partial quarterly or partial daily lists are flagged" in info.value
        for info in app.info
    )
    assert any(
        "Turnover needs two complete consecutive portfolios." in caption.value
        for caption in app.caption
    )
    fund_table = _frame_with_columns(app, FUND_COLUMNS).to_dict("records")
    assert {row["Coverage"] for row in fund_table} == {"Top holdings only"}
    assert {row["Turnover"] for row in fund_table} == {"-"}

    app.selectbox(key="trends_compare_QTR").select("QTR").run()
    assert not app.exception
    assert any("Select a different fund to compare." in info.value for info in app.info)


def test_trends_tab_reports_a_database_without_tables(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db = make_empty_db(tmp_path / "etfh.duckdb")
    with install_fake_analytics():
        app = _run_app(monkeypatch, db)

    assert not app.exception
    assert any(
        "No trend data is available in this database yet" in caption.value
        for caption in app.caption
    )
