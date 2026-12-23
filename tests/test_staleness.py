"""An old portfolio is never presented as current (issue #259).

``OLDCO`` published until ``STOP`` and then went silent; ``LIVEA`` and ``LIVEB``
kept publishing every business day. All data is fictional.
"""

from __future__ import annotations

import copy
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import polars as pl
import pytest
from streamlit.testing.v1 import AppTest
from typer.testing import CliRunner

from etfh import analytics, ownership
from etfh.analytics import is_stale, oldest_current_date
from etfh.cli import app
from etfh.dashboard import owners as owners_tab
from etfh.dashboard import trends as trends_tab
from etfh.dashboard import weekly
from etfh.dataset import STALENESS_RULE, build_dataset
from etfh.digest import build_digest, validate_digest
from etfh.export import export_aggregates
from etfh.quarterly import PUBLICATION_LAG_DAYS, RECHECK_DAYS
from etfh.site import render_site
from etfh.source_health import STALE_AFTER_BUSINESS_DAYS, business_days_since
from etfh.trends import fund_trends, pair_trends
from tests._dashboard_helpers import APP_PATH
from tests._digest_helpers import (
    DAILY,
    QUARTERLY,
    fund,
    holding,
    make_con,
    sources_registry,
)
from tests.test_site import parse_table

STOP = date(2026, 10, 28)  # Wednesday: the last portfolio OLDCO published
LAST_CURRENT = date(2026, 11, 4)  # five business days later
FIRST_STALE = date(2026, 11, 5)
WEEK_BEFORE = date(2026, 10, 30)  # a Friday on which OLDCO was still current
WEEK_AFTER = date(2026, 11, 20)  # a Friday on which it was not
END = date(2026, 11, 20)

SHARED = "ISIN:AA0000000001"
OTHER = "ISIN:AA0000000002"
FUNDS = ("LIVEA", "LIVEB", "OLDCO")
REGISTRY = sources_registry()
UNIVERSE = [fund(ticker) for ticker in FUNDS]


def _business_days(start: date, end: date) -> list[date]:
    days = [start + timedelta(days=offset) for offset in range((end - start).days + 1)]
    return [day for day in days if day.weekday() < 5]


def _snapshot(ticker: str, day: date, weight: float) -> list[dict[str, Any]]:
    return [
        holding(ticker, SHARED, weight, as_of=day, name="Shared Corp"),
        holding(ticker, OTHER, 1.0 - weight, as_of=day, name="Other Corp"),
    ]


def _rows(*, known_through: date = END, resume: date | None = None) -> list[dict[str, Any]]:
    """Every file published by ``known_through``; OLDCO optionally comes back."""
    rows: list[dict[str, Any]] = []
    for index, day in enumerate(_business_days(date(2026, 10, 19), known_through)):
        rows += _snapshot("LIVEA", day, 0.40 + index * 0.01)
        rows += _snapshot("LIVEB", day, 0.60 - index * 0.01)
        if day <= STOP:
            rows += _snapshot("OLDCO", day, 0.50 + index * 0.01)
        elif resume is not None and day >= resume:
            rows += _snapshot("OLDCO", day, 0.90)
    return rows


@pytest.fixture(scope="module")
def con() -> duckdb.DuckDBPyConnection:
    return make_con(_rows())


def _digest(con: duckdb.DuckDBPyConnection, week_end: date) -> dict[str, Any]:
    doc = build_digest(
        con, week_end, public=False, sources=REGISTRY, funds=UNIVERSE, overlap_threshold=0.0
    )
    validate_digest(doc)
    return doc


def _entry(doc: dict[str, Any], ticker: str) -> dict[str, Any]:
    return next(entry for entry in doc["funds"] if entry["ticker"] == ticker)


# ---------------------------------------------------------------------------
# The rule
# ---------------------------------------------------------------------------


def test_a_daily_portfolio_goes_stale_after_five_business_days() -> None:
    assert STALE_AFTER_BUSINESS_DAYS == 5
    assert business_days_since(STOP, LAST_CURRENT) == 5
    assert not is_stale(STOP, LAST_CURRENT)
    assert is_stale(STOP, FIRST_STALE)
    # A Friday portfolio is current through the whole following week and weekend.
    assert not is_stale(date(2026, 10, 30), date(2026, 11, 8))
    assert is_stale(date(2026, 10, 30), date(2026, 11, 9))


def test_the_daily_rule_equals_the_source_health_rule() -> None:
    for start in range(21):
        asof = date(2026, 12, 14) + timedelta(days=start)
        for age in range(20):
            day = asof - timedelta(days=age)
            expected = business_days_since(day, asof) > STALE_AFTER_BUSINESS_DAYS
            assert is_stale(day, asof) is expected, (day, asof)


@pytest.mark.parametrize(
    ("portfolio", "next_quarter_end"),
    [
        (date(2026, 3, 31), date(2026, 9, 30)),
        (date(2026, 9, 30), date(2027, 3, 31)),
    ],
)
def test_a_quarterly_list_goes_stale_when_the_next_one_is_overdue(
    portfolio: date, next_quarter_end: date
) -> None:
    due = next_quarter_end + timedelta(days=PUBLICATION_LAG_DAYS + RECHECK_DAYS)
    assert not is_stale(portfolio, due - timedelta(days=1), quarterly=True)
    assert is_stale(portfolio, due, quarterly=True)


def test_a_quarterly_list_dated_just_before_the_quarter_end_counts_as_that_quarter() -> None:
    oldest = oldest_current_date(date(2026, 12, 23), quarterly=True)
    assert oldest == date(2026, 6, 30) - timedelta(days=analytics.QUARTER_END_SLACK_DAYS)
    assert not is_stale(date(2026, 9, 25), date(2027, 5, 1), quarterly=True)


# ---------------------------------------------------------------------------
# Point in time (D7)
# ---------------------------------------------------------------------------


def _everything_at(con: duckdb.DuckDBPyConnection, asof: date) -> dict[str, Any]:
    start = asof - timedelta(days=7)
    return {
        "concentration": [analytics.concentration(con, name, asof) for name in FUNDS],
        "breakdown": [analytics.breakdown(con, name, asof, "sector").to_dicts() for name in FUNDS],
        "matrix": analytics.overlap_matrix(con, FUNDS, asof).to_dicts(),
        "owners": ownership.owners(con, SHARED, asof).to_dicts(),
        "history": ownership.ownership_history(con, SHARED, start, asof).to_dicts(),
        "trends": [fund_trends(con, name, start, asof).to_dicts() for name in FUNDS],
        "pair": pair_trends(con, "LIVEA", "OLDCO", start, asof).to_dicts(),
    }


@pytest.mark.parametrize("asof", [STOP, WEEK_BEFORE, LAST_CURRENT])
def test_a_past_asof_gives_the_same_result_after_the_fund_goes_stale(
    con: duckdb.DuckDBPyConnection, asof: date
) -> None:
    """What was computed on the day equals what is computed weeks later."""
    on_the_day = make_con(_rows(known_through=asof))
    then = _everything_at(on_the_day, asof)
    now = _everything_at(con, asof)
    assert now == then

    # And the fund that has since gone silent still counts there, as current.
    assert {row["fund"] for row in now["owners"]} == set(FUNDS)
    assert now["history"][-1]["n_funds"] == 3
    assert not any(row["stale"] for row in now["matrix"] + now["owners"] + now["pair"])
    # The same database, asked about a later date, no longer counts it.
    assert ownership.owners(con, SHARED, FIRST_STALE)["fund"].sort().to_list() == [
        "LIVEA",
        "LIVEB",
    ]


def test_a_past_weekly_digest_does_not_change_when_a_fund_goes_stale_later(
    con: duckdb.DuckDBPyConnection,
) -> None:
    then = _digest(make_con(_rows(known_through=WEEK_BEFORE)), WEEK_BEFORE)
    now = _digest(con, WEEK_BEFORE)
    # File counts describe the whole database, not the week.
    for doc in (then, now):
        doc["quality"].pop("files_included")
    assert now == then
    assert _entry(now, "OLDCO")["stale"] is False
    assert now["quality"]["stale_funds"] == []
    assert {row["n_funds_end"] for row in now["ownership"]["securities"]} == {3}


# ---------------------------------------------------------------------------
# Analytics and ownership
# ---------------------------------------------------------------------------


def test_single_fund_views_keep_the_old_portfolio_with_its_date_and_a_flag(
    con: duckdb.DuckDBPyConnection,
) -> None:
    before = analytics.concentration(con, "OLDCO", LAST_CURRENT)
    after = analytics.concentration(con, "OLDCO", FIRST_STALE)
    assert (before.as_of_date, before.stale) == (STOP, False)
    assert (after.as_of_date, after.stale) == (STOP, True)
    assert after.hhi == before.hhi

    sectors = analytics.breakdown(con, "OLDCO", FIRST_STALE, "sector")
    assert sectors.select("as_of_date", "stale").rows() == [(STOP, True)]

    result = analytics.overlap(con, "LIVEA", "OLDCO", FIRST_STALE)
    assert (result.as_of_date_a, result.stale_a) == (FIRST_STALE, False)
    assert (result.as_of_date_b, result.stale_b) == (STOP, True)
    assert result.stale is True


def test_the_overlap_matrix_flags_every_pair_with_a_stale_side(
    con: duckdb.DuckDBPyConnection,
) -> None:
    matrix = analytics.overlap_matrix(con, FUNDS, FIRST_STALE)
    flagged = {(a, b) for a, b in matrix.filter(pl.col("stale")).select("fund_a", "fund_b").rows()}
    assert flagged == {(a, b) for a in FUNDS for b in FUNDS if "OLDCO" in (a, b)}


def test_owners_leave_a_stale_fund_out_unless_asked(con: duckdb.DuckDBPyConnection) -> None:
    assert ownership.owners(con, SHARED, FIRST_STALE)["fund"].sort().to_list() == [
        "LIVEA",
        "LIVEB",
    ]
    known = ownership.owners(con, SHARED, FIRST_STALE, include_stale=True)
    assert known.filter(pl.col("stale")).select("fund", "as_of_date").rows() == [("OLDCO", STOP)]


def test_ownership_history_drops_and_names_the_fund_on_the_day_it_goes_stale(
    con: duckdb.DuckDBPyConnection,
) -> None:
    history = ownership.ownership_history(con, SHARED, LAST_CURRENT, FIRST_STALE)
    assert history.select("n_funds", "stale_funds").rows() == [(3, []), (2, ["OLDCO"])]
    counted = ownership.ownership_history(con, SHARED, FIRST_STALE, FIRST_STALE, include_stale=True)
    assert counted.select("n_funds", "stale_funds").rows() == [(3, ["OLDCO"])]


def test_a_quarterly_list_follows_its_own_cadence_among_the_owners() -> None:
    rows = [
        holding(
            "QTRF",
            SHARED,
            0.3,
            as_of=date(2026, 3, 31),
            source_id=QUARTERLY,
            known_at=datetime(2026, 5, 29, 12, tzinfo=UTC),
        )
    ]
    con = make_con(rows)
    for asof, stale in ((date(2026, 12, 5), False), (date(2026, 12, 6), True)):
        frame = ownership.owners(con, SHARED, asof, include_partial=True, include_stale=True)
        assert frame.select("partial", "stale").rows() == [(True, stale)]
        assert analytics.concentration(con, "QTRF", asof).stale is stale
        assert fund_trends(con, "QTRF", asof, asof)["stale"].to_list() == [stale]


# ---------------------------------------------------------------------------
# Trends
# ---------------------------------------------------------------------------


def test_trends_stop_instead_of_repeating_the_last_value(con: duckdb.DuckDBPyConnection) -> None:
    series = fund_trends(con, "OLDCO", STOP, date(2026, 11, 7))
    current = series.filter(~pl.col("stale"))
    stopped = series.filter(pl.col("stale"))
    assert current["asof"].to_list()[-1] == LAST_CURRENT
    assert current["turnover"].to_list()[1:] == [0.0] * (current.height - 1)
    assert stopped["asof"].to_list() == [FIRST_STALE + timedelta(days=n) for n in range(3)]
    assert stopped["as_of_date"].unique().to_list() == [STOP]
    for column in ("n_holdings", "top10_weight", "hhi", "turnover"):
        assert stopped[column].null_count() == stopped.height, column

    pair = pair_trends(con, "LIVEA", "OLDCO", LAST_CURRENT, FIRST_STALE)
    assert pair["stale"].to_list() == [False, True]
    assert pair["overlap"].null_count() == pair["n_common"].null_count() == 1
    assert pair["overlap"][1] is None


def test_trends_resume_without_a_turnover_for_the_gap() -> None:
    back = date(2026, 11, 17)
    con = make_con(_rows(resume=back))
    series = fund_trends(con, "OLDCO", back - timedelta(days=1), back + timedelta(days=1))
    assert series["stale"].to_list() == [True, False, False]
    assert series["turnover"].to_list() == [None, None, 0.0]
    assert series["top10_weight"].to_list() == [None, pytest.approx(1.0), pytest.approx(1.0)]
    # The same when the window itself starts on the first day back.
    assert fund_trends(con, "OLDCO", back, back)["turnover"].to_list() == [None]


# ---------------------------------------------------------------------------
# Digest, site and feed
# ---------------------------------------------------------------------------


def test_the_digest_marks_names_and_leaves_out_a_stale_fund(
    con: duckdb.DuckDBPyConnection,
) -> None:
    doc = _digest(con, WEEK_AFTER)
    entry = _entry(doc, "OLDCO")
    assert entry["stale"] is True
    assert entry["portfolio_date_end"] == STOP.isoformat()
    assert entry["turnover"] is None
    assert doc["quality"]["stale_funds"] == [
        {"ticker": "OLDCO", "portfolio_date": STOP.isoformat()}
    ]
    assert [(row["fund_a"], row["fund_b"]) for row in doc["overlap_shifts"]] == [("LIVEA", "LIVEB")]
    for row in doc["ownership"]["securities"]:
        # Not an owner, and not a sudden seller either.
        assert (row["n_funds_start"], row["n_funds_end"], row["delta"]) == (2, 2, 0)

    trend = {point["week_end"]: point for point in entry["trend"]}
    assert trend["2026-10-30"]["top10_weight"] is not None
    for week in ("2026-11-06", "2026-11-13", "2026-11-20"):
        assert trend[week]["top10_weight"] is None
        assert trend[week]["turnover"] is None


def test_the_week_a_fund_comes_back_is_not_a_shift() -> None:
    doc = _digest(make_con(_rows(resume=date(2026, 11, 17))), WEEK_AFTER)
    entry = _entry(doc, "OLDCO")
    assert entry["stale"] is False
    assert entry["portfolio_date_start"] == STOP.isoformat()
    assert doc["quality"]["stale_funds"] == []
    assert [(row["fund_a"], row["fund_b"]) for row in doc["overlap_shifts"]] == [("LIVEA", "LIVEB")]
    for row in doc["ownership"]["securities"]:
        assert (row["n_funds_start"], row["n_funds_end"]) == (3, 3)


def _shift(fund_a: str, fund_b: str) -> dict[str, Any]:
    return {
        "fund_a": fund_a,
        "fund_b": fund_b,
        "overlap_start": 0.1,
        "overlap_end": 0.9,
        "delta": 0.8,
    }


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (lambda doc: _entry(doc, "OLDCO").pop("stale"), "missing key 'stale'"),
        (lambda doc: _entry(doc, "OLDCO").update(turnover=0.0), "must be null for a stale fund"),
        (lambda doc: _entry(doc, "LIVEA").update(turnover=None), "turnover"),
        (lambda doc: doc["quality"].pop("stale_funds"), "missing key 'stale_funds'"),
        (lambda doc: doc["quality"]["stale_funds"].clear(), "quality.stale_funds"),
        (
            lambda doc: doc["quality"]["stale_funds"][0].update(portfolio_date="2026-10-27"),
            "quality.stale_funds",
        ),
        (
            lambda doc: doc["overlap_shifts"].insert(0, _shift("LIVEA", "OLDCO")),
            "is stale and must be left out",
        ),
        (
            lambda doc: _entry(doc, "OLDCO")["trend"][-1].update(top10_weight=1.0, turnover=0.0),
            "trend",
        ),
        (
            lambda doc: doc["ownership"]["securities"][0].update(n_funds_end=3, delta=1),
            "ownership.securities[0].n_funds_end",
        ),
    ],
)
def test_the_validator_rejects_a_stale_fund_presented_as_current(
    con: duckdb.DuckDBPyConnection, mutate: Any, expected: str
) -> None:
    doc = copy.deepcopy(_digest(con, WEEK_AFTER))
    mutate(doc)
    with pytest.raises(ValueError) as error:
        validate_digest(doc)
    assert expected in str(error.value)


def test_the_site_shows_the_portfolio_date_and_marks_the_stale_fund(
    con: duckdb.DuckDBPyConnection, tmp_path: Path
) -> None:
    render_site([_digest(con, WEEK_AFTER)], tmp_path, base_url="https://example.org/etf/")
    page = (tmp_path / "index.html").read_text(encoding="utf-8")
    header, *rows = parse_table(page, "changes").rows
    old = dict(zip(header, next(row for row in rows if row[0] == "OLDCO"), strict=True))
    assert old["Status"] == "Stale"
    assert old["Portfolio date"] == STOP.isoformat()
    assert old["Turnover"] == "—"
    live = dict(zip(header, next(row for row in rows if row[0] == "LIVEA"), strict=True))
    assert (live["Status"], live["Portfolio date"]) == ("OK", WEEK_AFTER.isoformat())

    assert "describes the portfolio of the date shown and has no turnover" in page
    assert f"last portfolio is stale: <code>OLDCO</code> ({STOP.isoformat()})" in page
    # The sparkline covers only the weeks that had a current portfolio.
    assert "Top-10 weight for OLDCO over 2 weeks: 100.00% to 100.00%" in page
    feed = (tmp_path / "feed.xml").read_text(encoding="utf-8")
    assert "Not counted: 1 with a stale portfolio." in feed


def test_a_sparkline_is_broken_where_the_series_was_stale(tmp_path: Path) -> None:
    doc = _digest(make_con(_rows(resume=date(2026, 11, 17))), WEEK_AFTER)
    render_site([doc], tmp_path)
    page = (tmp_path / "index.html").read_text(encoding="utf-8")
    chart = page.split('aria-label="Top-10 weight for OLDCO')[1].split("</svg>")[0]
    # Two current weeks, two stale ones, then one more: a line and a lone dot.
    assert chart.count("<polyline") == 1
    assert len(chart.split('points="')[1].split('"')[0].split()) == 2
    assert chart.count("<circle") == 1


# ---------------------------------------------------------------------------
# Exports, dataset and command line
# ---------------------------------------------------------------------------


def _csv(path: Path) -> pl.DataFrame:
    return pl.read_csv(path, try_parse_dates=True)


def test_exports_and_dataset_flag_stale_rows(
    con: duckdb.DuckDBPyConnection, tmp_path: Path
) -> None:
    export_aggregates(con, tmp_path / "exports", asof=FIRST_STALE)
    build_dataset(con, tmp_path / "dataset", asof=FIRST_STALE)
    for folder in ("exports", "dataset"):
        concentration = _csv(tmp_path / folder / "concentration.csv")
        assert dict(concentration.select("fund", "stale").rows()) == {
            "LIVEA": False,
            "LIVEB": False,
            "OLDCO": True,
        }
        matrix = _csv(tmp_path / folder / "overlap_matrix.csv")
        pair = matrix.filter((pl.col("fund_a") == "LIVEA") & (pl.col("fund_b") == "OLDCO"))
        assert pair.select("as_of_date_a", "as_of_date_b", "stale").rows() == [
            (FIRST_STALE, STOP, True)
        ]
        breakdown = _csv(tmp_path / folder / "sector_breakdown.csv")
        assert breakdown.filter(pl.col("stale"))["fund"].unique().to_list() == ["OLDCO"]
        trends = _csv(tmp_path / folder / "trends.csv")
        assert trends.filter(pl.col("stale")).select(
            "fund", "asof", "top10_weight", "turnover"
        ).rows() == [("OLDCO", FIRST_STALE, None, None)]

    manifest = json.loads((tmp_path / "dataset" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["versions"]["dataset_schema"] == 2
    assert manifest["staleness_rule"] == STALENESS_RULE


@pytest.fixture(scope="module")
def db_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The same store on disk, for the command line and the dashboard."""
    path = tmp_path_factory.mktemp("stale") / "etfh.duckdb"
    memory = make_con(_rows())
    memory.execute(f"ATTACH '{path}' AS disk")
    memory.execute("COPY FROM DATABASE memory TO disk")
    memory.execute("DETACH disk")
    memory.close()
    return path


def _cli(db_path: Path, *args: str) -> str:
    result = CliRunner().invoke(app, [*args, "--db", str(db_path)], env={"COLUMNS": "200"})
    assert result.exit_code == 0, result.output
    return result.output


def test_cli_overlap_warns_and_names_the_stale_fund(db_path: Path) -> None:
    args = ("overlap", "LIVEA", "OLDCO", "--asof")
    text = _cli(db_path, *args, FIRST_STALE.isoformat())
    assert "portfolio dates: LIVEA 2026-11-05, OLDCO 2026-10-28" in text
    assert "warning: stale portfolio, not current: OLDCO (portfolio 2026-10-28)" in text
    assert "warning" not in _cli(db_path, *args, LAST_CURRENT.isoformat())

    payload = json.loads(_cli(db_path, *args, FIRST_STALE.isoformat(), "--json"))
    assert (payload["as_of_date_b"], payload["stale_a"], payload["stale_b"]) == (
        "2026-10-28",
        False,
        True,
    )


def test_cli_owners_name_the_stale_fund_and_leave_it_out_of_the_totals(db_path: Path) -> None:
    args = ("owners", SHARED, "--asof", FIRST_STALE.isoformat())
    text = _cli(db_path, *args)
    assert "warning: stale portfolio, not current: OLDCO (portfolio 2026-10-28" in text
    payload = json.loads(_cli(db_path, *args, "--json"))
    assert {row["fund"] for row in payload["owners"]} == {"LIVEA", "LIVEB"}
    assert [(row["fund"], row["stale"]) for row in payload["stale_owners"]] == [("OLDCO", True)]
    assert payload["totals"]["n_funds"] == 2

    window = ("--from", LAST_CURRENT.isoformat(), "--to", FIRST_STALE.isoformat())
    assert "stale, not counted: OLDCO" in _cli(db_path, "owners", SHARED, *window)


def test_cli_trends_print_no_figures_once_stale(db_path: Path) -> None:
    window = ("--from", LAST_CURRENT.isoformat(), "--to", FIRST_STALE.isoformat())
    last = _cli(db_path, "trends", "--fund", "OLDCO", *window).strip().splitlines()[-1]
    assert "holdings=-  top10=-  hhi=-  turnover=-  [stale]" in last
    rows = json.loads(_cli(db_path, "trends", "--fund", "OLDCO", *window, "--json"))["rows"]
    assert [(row["stale"], row["turnover"]) for row in rows] == [(False, "0.000000"), (True, None)]
    pair = _cli(db_path, "trends", "--pair", "LIVEA,OLDCO", *window).strip().splitlines()[-1]
    assert "overlap=-  common=-  [stale]" in pair


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------


def test_dashboard_tables_mark_stale_rows(con: duckdb.DuckDBPyConnection) -> None:
    document = _digest(con, WEEK_AFTER)
    row = weekly.fund_table(document).filter(pl.col("Fund") == "OLDCO").to_dicts()[0]
    assert (row["Status"], row["Portfolio date"], row["Turnover"]) == ("Stale", "2026-10-28", "-")
    assert weekly.stale_label(document) == "OLDCO (2026-10-28)"

    history = ownership.ownership_history(con, SHARED, LAST_CURRENT, FIRST_STALE)
    assert owners_tab.history_table(history)["Stale funds"].to_list() == ["-", "OLDCO"]

    series = fund_trends(con, "OLDCO", LAST_CURRENT, FIRST_STALE)
    table = trends_tab.fund_trends_table(series).to_dicts()
    assert table[-1]["Coverage"] == "Full portfolio (stale)"
    assert table[-1]["Holdings"] == table[-1]["Turnover"] == "-"
    point = trends_tab.latest_fund_point(series)
    assert point is not None and point.asof == LAST_CURRENT
    assert trends_tab.latest_fund_point(series.filter(pl.col("stale"))) is None


def _dashboard(monkeypatch: pytest.MonkeyPatch, db_path: Path, asof: date) -> AppTest:
    monkeypatch.setenv("ETFH_DB", str(db_path))
    page = AppTest.from_file(str(APP_PATH), default_timeout=120).run()
    page.selectbox(key="fund").select("OLDCO").run()
    page.date_input(key="asof").set_value(asof).run()
    page.text_input(key="owners_query").input(SHARED).run()
    assert not page.exception
    return page


def test_dashboard_warns_about_a_stale_fund_and_does_not_count_it(
    monkeypatch: pytest.MonkeyPatch, db_path: Path
) -> None:
    page = _dashboard(monkeypatch, db_path, FIRST_STALE)
    warnings = "\n".join(warning.value for warning in page.warning)
    assert "Stale portfolio: the last one known for OLDCO is dated 2026-10-28" in warnings
    assert "Stale portfolios, not current on 2026-11-05: " in warnings
    assert "Not counted, because the last portfolio that held this security is stale" in warnings
    assert "The series stops where it went stale." in warnings
    metrics = {metric.label: metric.value for metric in page.metric}
    assert metrics["Owning funds"] == "2"


def test_dashboard_has_no_stale_warning_while_the_fund_was_current(
    monkeypatch: pytest.MonkeyPatch, db_path: Path
) -> None:
    page = _dashboard(monkeypatch, db_path, LAST_CURRENT)
    assert not [warning.value for warning in page.warning if "tale" in warning.value]
    metrics = {metric.label: metric.value for metric in page.metric}
    assert metrics["Owning funds"] == "3"


def test_the_fixture_uses_daily_sources() -> None:
    assert {row["source_id"] for row in _rows()} == {DAILY}
