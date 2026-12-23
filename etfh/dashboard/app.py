"""Streamlit dashboard for the point-in-time Canadian ETF holdings dataset.

The app opens the DuckDB file named by ``ETFH_DB`` (default
``./build/etfh.duckdb``) in read-only mode, through :func:`etfh.build.connect`
so ``ETFH_DUCKDB_THREADS`` applies, and delegates every query to
:mod:`etfh.analytics` and :mod:`etfh.qa`; it never issues SQL itself.
"""

from __future__ import annotations

import os
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import altair as alt
import duckdb
import polars as pl
import streamlit as st
from streamlit.delta_generator import DeltaGenerator

from etfh import analytics
from etfh import ownership as ownership_engine
from etfh import trends as trends_engine
from etfh.build import connect
from etfh.dashboard import demo, owners, quality, trends, weekly
from etfh.dashboard.format import (
    format_amount,
    format_count,
    format_number,
    fund_dates_label,
    percent,
)

DEFAULT_DB_PATH = "./build/etfh.duckdb"
CHANGE_WINDOWS: dict[str, int] = {
    "Last 7 days": 7,
    "Last 30 days": 30,
    "Last 90 days": 90,
}


def db_path() -> Path:
    """Return the DuckDB path from ``ETFH_DB`` (default ``./build/etfh.duckdb``)."""
    return Path(os.environ.get("ETFH_DB", DEFAULT_DB_PATH)).expanduser()


def today() -> date:
    """Current date in America/Toronto (the dataset's reference timezone)."""
    return datetime.now(tz=ZoneInfo("America/Toronto")).date()


def open_database(path: Path) -> duckdb.DuckDBPyConnection:
    """Open ``path`` read-only, honouring ``ETFH_DUCKDB_THREADS`` (D49)."""
    return connect(path, read_only=True)


def breakdown_chart(data: pl.DataFrame, title: str) -> alt.Chart:
    """Horizontal bar chart of a sector or country breakdown frame."""
    chart: alt.Chart = (
        alt.Chart(data)
        .mark_bar()
        .encode(
            x=alt.X("weight:Q", title="Weight", axis=alt.Axis(format=".0%")),
            y=alt.Y("key:N", title=None, sort="-x"),
            tooltip=[
                alt.Tooltip("key:N", title=title),
                alt.Tooltip("weight:Q", title="Weight", format=".2%"),
            ],
        )
        .properties(title=title)
    )
    return chart


def flows_chart(flows: pl.DataFrame) -> alt.Chart:
    """Bar chart of estimated daily flows; rows without an estimate are omitted."""
    data = flows.filter(pl.col("flow_estimate").is_not_null())
    chart: alt.Chart = (
        alt.Chart(data)
        .mark_bar()
        .encode(
            x=alt.X("as_of_date:T", title=None),
            y=alt.Y("flow_estimate:Q", title="Estimated flow", axis=alt.Axis(format="~s")),
            tooltip=[
                alt.Tooltip("as_of_date:T", title="Date"),
                alt.Tooltip("flow_estimate:Q", title="Estimated flow", format=",.0f"),
                alt.Tooltip("prev_as_of_date:T", title="Previous date"),
                alt.Tooltip("gap_days:Q", title="Business days since previous"),
            ],
        )
        .properties(title="Estimated daily flows")
    )
    return chart


def ownership_history_chart(
    history: pl.DataFrame,
    *,
    title: str = "Combined weight across owners",
) -> alt.Chart:
    """Line chart of a security's summed weight across complete owner funds."""
    chart: alt.Chart = (
        alt.Chart(history)
        .mark_line(point=True)
        .encode(
            x=alt.X("asof:T", title=None),
            y=alt.Y(
                "total_weight:Q",
                title="Combined weight",
                axis=alt.Axis(format=".1%"),
            ),
            tooltip=[
                alt.Tooltip("asof:T", title="As of"),
                alt.Tooltip("n_funds:Q", title="Funds"),
                alt.Tooltip("total_weight:Q", title="Total weight", format=".2%"),
                alt.Tooltip("total_value:Q", title="Total value", format=",.2f"),
            ],
        )
        .properties(title=title, height=260)
    )
    return chart


def concentration_chart(series: pl.DataFrame) -> alt.Chart:
    """Line chart of a fund's top-10 weight over the selected window."""
    chart: alt.Chart = (
        alt.Chart(series)
        .mark_line(point=True)
        .encode(
            x=alt.X("asof:T", title=None),
            y=alt.Y("top10_weight:Q", title="Top 10 weight", axis=alt.Axis(format=".0%")),
            tooltip=[
                alt.Tooltip("asof:T", title="As of"),
                alt.Tooltip("as_of_date:T", title="Portfolio date"),
                alt.Tooltip("n_holdings:Q", title="Holdings"),
                alt.Tooltip("top10_weight:Q", title="Top 10 weight", format=".2%"),
                alt.Tooltip("hhi:Q", title="HHI", format=".4f"),
            ],
        )
        .properties(title="Top 10 weight", height=240)
    )
    return chart


def turnover_chart(series: pl.DataFrame) -> alt.Chart:
    """Bar chart of a fund's daily turnover; rows without a value are omitted."""
    data = series.filter(pl.col("turnover").is_not_null())
    chart: alt.Chart = (
        alt.Chart(data)
        .mark_bar()
        .encode(
            x=alt.X("asof:T", title=None),
            y=alt.Y("turnover:Q", title="Turnover", axis=alt.Axis(format=".1%")),
            tooltip=[
                alt.Tooltip("asof:T", title="As of"),
                alt.Tooltip("as_of_date:T", title="Portfolio date"),
                alt.Tooltip("turnover:Q", title="Turnover", format=".2%"),
            ],
        )
        .properties(title="Daily turnover (0.5 × Σ|Δw|)", height=240)
    )
    return chart


def pair_overlap_chart(series: pl.DataFrame, *, title: str) -> alt.Chart:
    """Line chart of a fund pair's overlap over the selected window."""
    chart: alt.Chart = (
        alt.Chart(series)
        .mark_line(point=True)
        .encode(
            x=alt.X("asof:T", title=None),
            y=alt.Y("overlap:Q", title="Overlap", axis=alt.Axis(format=".0%")),
            tooltip=[
                alt.Tooltip("asof:T", title="As of"),
                alt.Tooltip("as_of_date_a:T", title="Portfolio date A"),
                alt.Tooltip("as_of_date_b:T", title="Portfolio date B"),
                alt.Tooltip("overlap:Q", title="Overlap", format=".2%"),
                alt.Tooltip("n_common:Q", title="Common holdings"),
            ],
        )
        .properties(title=title, height=240)
    )
    return chart


def heatmap_chart(matrix: pl.DataFrame) -> alt.LayerChart:
    """Overlap heatmap for a symmetric fund-by-fund matrix."""
    funds = matrix["fund_a"].unique(maintain_order=True).to_list()
    base = alt.Chart(matrix).encode(
        x=alt.X("fund_a:N", sort=funds, title=None),
        y=alt.Y("fund_b:N", sort=funds, title=None),
    )
    cells = base.mark_rect().encode(
        color=alt.Color(
            "overlap:Q",
            title="Overlap",
            # Two leveraged funds can overlap by more than 100 %; keep the darkest blue.
            scale=alt.Scale(domain=[0.0, 1.0], scheme="blues", clamp=True),
        ),
        tooltip=[
            alt.Tooltip("fund_a:N", title="Fund A"),
            alt.Tooltip("fund_b:N", title="Fund B"),
            alt.Tooltip("overlap:Q", title="Overlap", format=".2%"),
            alt.Tooltip("as_of_date_a:T", title="Portfolio date A"),
            alt.Tooltip("as_of_date_b:T", title="Portfolio date B"),
        ],
    )
    labels = base.mark_text(baseline="middle", align="center").encode(
        text=alt.Text("overlap:Q", format=".0%"),
        color=alt.condition(alt.datum.overlap >= 0.5, alt.value("white"), alt.value("#1f2937")),
    )
    chart: alt.LayerChart = cells + labels
    return chart


def render_breakdown(
    con: duckdb.DuckDBPyConnection,
    fund: str,
    asof: date,
    column: DeltaGenerator,
    by: Literal["sector", "country"],
) -> None:
    """Render one breakdown chart into ``column``."""
    data = analytics.breakdown(con, fund, asof, by)
    with column:
        if data.is_empty():
            st.caption(f"No {by} data as of this date.")
            return
        st.altair_chart(breakdown_chart(data, by.title()), width="stretch")


def render_quality(state: quality.FundQuality) -> None:
    """Data-quality panel: portfolio date, source, coverage and exclusions."""
    columns = st.columns(4)
    columns[0].metric(
        "Portfolio date",
        state.as_of_date.isoformat() if state.as_of_date is not None else "-",
    )
    columns[1].metric("Source", state.source_label)
    columns[2].metric("Coverage", state.coverage_label)
    columns[3].metric(
        "Unmatched weight share",
        "n/a" if state.unmatched_share is None else percent(state.unmatched_share),
    )
    if state.as_of_date is None:
        st.caption("No included file is known for this fund as of the selected date.")
    elif state.unmatched_share is None:
        st.caption("Unmatched weight is not measured for this fund version.")
    if state.excluded_files:
        for excluded in state.excluded_files:
            st.warning(
                f"Excluded file: {excluded.source_id} as of {excluded.as_of_label} "
                f"({excluded.reason})."
            )
    else:
        st.caption("No excluded files for this fund.")
    render_metrics_qa(state.metrics)


def render_metrics_qa(state: quality.MetricsQa) -> None:
    """Fund-metrics findings the QA report records, for this fund and overall."""
    if not (state.has_inputs or state.has_findings):
        return
    for finding in state.findings:
        st.warning(
            f"Fund metrics {finding.severity} {finding.check}: {finding.detail} "
            f"({finding.source_id})"
        )
    if state.has_findings:
        st.caption(f"Fund-metrics findings: {state.counts_label}.")
    else:
        st.caption("No fund-metrics findings.")


def flows_table(flows: pl.DataFrame) -> pl.DataFrame:
    """The flow columns shown in the dashboard table, with display names."""
    return flows.select(
        pl.col("as_of_date").alias("As of"),
        pl.col("prev_as_of_date").alias("Previous date"),
        pl.col("shares_outstanding").alias("Shares outstanding"),
        pl.col("nav_per_unit").alias("NAV per unit"),
        pl.col("flow_estimate").alias("Estimated flow"),
        pl.col("gap_days").alias("Business days gap"),
    )


def render_metrics(con: duckdb.DuckDBPyConnection, fund: str, asof: date) -> None:
    """Latest fund metrics, how stale they are, and the D67 flow estimates."""
    st.subheader("Fund metrics & flows")
    view = quality.fund_metrics(con, fund, asof)
    latest = view.latest
    if latest is None:
        st.caption(f"No fund metrics for {fund} yet.")
        st.caption(
            "`etfh collect-aum` records NAV per unit, shares outstanding and AUM "
            "when the issuer publishes them."
        )
        return
    columns = st.columns(3)
    columns[0].metric("NAV per unit", format_number(latest.nav_per_unit, 4))
    columns[1].metric("Shares outstanding", format_number(latest.shares_outstanding, 0))
    columns[2].metric("AUM", format_amount(latest.aum, latest.currency))
    st.caption(f"Latest figures as of {latest.as_of_date.isoformat()}; {view.staleness_label}.")
    if view.is_stale:
        st.warning(
            f"Fund metrics are {view.staleness_days} days old: the figures and flow "
            "estimates reflect the issuer's stated date, not the selected date."
        )
    if view.n_dates < 2:
        st.caption(
            "Flow estimates need at least two metrics dates with share counts; only one "
            "date is known as of this date, so no flow is shown."
        )
    else:
        st.dataframe(flows_table(view.flows), width="stretch", hide_index=True)
        if view.can_estimate_flows:
            st.altair_chart(flows_chart(view.flows), width="stretch")
        else:
            st.caption("No flow estimate yet: the known dates do not carry two share counts.")
    st.caption(f"Method: {view.method}")
    render_flow_checks(view.flow_checks)


def render_flow_checks(findings: tuple[quality.FlowFinding, ...]) -> None:
    """Flow-check warnings for the selected fund as of the selected date."""
    if not findings:
        st.caption("No flow-check warnings.")
        return
    for finding in findings:
        st.warning(
            f"Flow check {finding.check} as of {finding.as_of_date.isoformat()} "
            f"({finding.source_id}): {finding.detail}"
        )
    st.caption(f"Flow checks: {len(findings)} warning(s).")


def render_fund(con: duckdb.DuckDBPyConnection, fund: str, asof: date) -> None:
    """Holdings, data quality, breakdowns and recent changes for one fund."""
    metrics = analytics.concentration(con, fund, asof)
    heading = fund if metrics.as_of_date is None else f"{fund} — {metrics.as_of_date}"
    st.subheader(heading)
    if metrics.stale:
        st.warning(
            f"Stale portfolio: the last one known for {fund} is dated {metrics.as_of_date}, too "
            f"old to be current on {asof}. The figures below describe that date."
        )
    if metrics.partial:
        st.info("Top holdings only: this source publishes only part of the portfolio.")
    columns = st.columns(3)
    columns[0].metric("Holdings", metrics.n_holdings)
    columns[1].metric("Top 10 weight", percent(metrics.top10_weight))
    columns[2].metric("HHI", f"{metrics.hhi:.4f}")

    holdings = analytics.holdings_asof(con, fund, asof)
    st.subheader("Data quality")
    render_quality(quality.fund_quality(con, fund, asof, holdings=holdings))
    render_metrics(con, fund, asof)

    if holdings.is_empty():
        st.caption("No holdings known as of this date.")
    else:
        st.dataframe(holdings, width="stretch", hide_index=True)

    left, right = st.columns(2)
    render_breakdown(con, fund, asof, left, "sector")
    render_breakdown(con, fund, asof, right, "country")

    window = st.selectbox("Change window", list(CHANGE_WINDOWS), index=1, key="change_window")
    start = asof - timedelta(days=CHANGE_WINDOWS[window])
    changes = analytics.changes(con, fund, start, asof)
    st.subheader("Recent changes")
    if changes.is_empty():
        st.caption(f"No changes recorded between {start} and {asof}.")
    else:
        st.dataframe(changes, width="stretch", hide_index=True)


@st.cache_data(show_spinner="Reading the weekly digest…")
def _cached_digest(
    db_file: str,
    db_modified_ns: int,
    end: date,
    public: bool,
    config_dir: str,
    is_demo: bool,
) -> dict[str, Any]:
    """One digest per database revision, week, policy and config directory.

    ``db_modified_ns`` only participates in the cache key, so a rebuilt
    database is read again while repeated interactions on the same file reuse
    the document (a real store takes a few seconds to compare every fund pair).
    """
    del db_modified_ns
    return weekly.digest_for_week(
        Path(db_file),
        end,
        public=public,
        config_dir=Path(config_dir),
        demo=is_demo,
    )


def render_week(db_file: Path, asof: date, *, demo_mode: bool) -> None:
    """The weekly digest for the week that contains ``asof`` (FR-3.1, D79).

    Publication policy follows the deployment: the public demo builds a public
    document, so security-level lines appear only for synthetic funds or for
    sources that allow redistribution; the local dashboard is internal and
    shows every fund's lines.
    """
    end = weekly.week_end(asof)
    st.subheader(f"Week ending {end.isoformat()}")
    public = demo_mode
    config = demo.DEMO_CONFIG_DIR if demo_mode else weekly.config_dir()
    try:
        modified_ns = db_file.stat().st_mtime_ns
    except OSError:
        modified_ns = 0
    try:
        document = _cached_digest(str(db_file), modified_ns, end, public, str(config), demo_mode)
    except duckdb.Error as exc:
        st.caption(
            f"No weekly digest is available in this database yet: {exc}. "
            "Build it with `etfh build` and check back."
        )
        return
    except OSError as exc:
        st.error(f"Could not read the digest configuration ({exc}).")
        return

    st.caption(
        f"Week {document['week_start']} to {document['week_end']}; "
        f"portfolios known by {document['known_by']}."
    )
    funds = weekly.fund_table(document)
    if funds.is_empty():
        st.caption("No fund has a comparable portfolio for this week yet.")
        return
    st.dataframe(funds, width="stretch", hide_index=True)
    stale = weekly.stale_label(document)
    if stale:
        st.warning(f"Stale portfolios, left out of the overlap shifts: {stale}.")

    st.subheader("Security changes")
    changes = weekly.changes_table(document)
    if changes.is_empty():
        st.caption("No security-level changes are available for this week.")
    else:
        st.dataframe(changes, width="stretch", hide_index=True)
    hidden = weekly.undisclosed_funds(document)
    if hidden:
        st.caption(
            "Security lines are hidden for funds whose sources do not allow "
            f"redistribution (D79): {', '.join(hidden)}."
        )

    st.subheader("Overlap shifts")
    shifts = weekly.overlap_table(document)
    if shifts.is_empty():
        st.caption("No fund pair moved its overlap by the reporting threshold this week.")
    else:
        st.dataframe(shifts, width="stretch", hide_index=True)

    st.caption(weekly.quality_label(document))


def _warn_stale(funds: list[tuple[str, date | None]], asof: date) -> None:
    """Warn that an overlap uses portfolios too old to be current, naming them."""
    if funds:
        st.warning(
            f"Stale portfolios, not current on {asof}: {fund_dates_label(funds)}. "
            "The overlap compares the portfolios of the dates shown."
        )


def render_overlap(con: duckdb.DuckDBPyConnection, funds: list[str], asof: date) -> None:
    """Pairwise overlap between two chosen funds and their common holdings."""
    left, right = st.columns(2)
    fund_a = left.selectbox("Fund A", funds, index=0, key="overlap_fund_a")
    fund_b = right.selectbox("Fund B", funds, index=min(1, len(funds) - 1), key="overlap_fund_b")
    if fund_a == fund_b:
        st.info("Select two different funds to compare.")
        return
    result = analytics.overlap(con, fund_a, fund_b, asof)
    st.metric("Overlap", percent(result.overlap))
    sides = [
        (fund_a, result.as_of_date_a, result.stale_a),
        (fund_b, result.as_of_date_b, result.stale_b),
    ]
    st.caption(f"Portfolio dates: {fund_dates_label((fund, day) for fund, day, _ in sides)}.")
    _warn_stale([(fund, day) for fund, day, stale in sides if stale], asof)
    if result.partial:
        st.info("Top holdings only: at least one fund publishes only part of its portfolio.")
    note = quality.understated_note(
        list(quality.fund_qualities(con, [fund_a, fund_b], asof).values())
    )
    if note:
        st.warning(note)
    st.subheader("Common holdings")
    if result.common.is_empty():
        st.caption("No common securities as of this date.")
    else:
        st.dataframe(result.common, width="stretch", hide_index=True)


def render_heatmap(con: duckdb.DuckDBPyConnection, funds: list[str], asof: date) -> None:
    """Overlap heatmap across a chosen set of funds."""
    chosen = st.multiselect(
        "Funds",
        funds,
        default=funds[:3],
        key="heatmap_funds",
        help="Pick two or more funds to compare.",
    )
    if len(chosen) < 2:
        st.info("Select at least two funds to build the overlap heatmap.")
        return
    matrix = analytics.overlap_matrix(con, chosen, asof)
    if matrix.is_empty():
        st.caption("No overlap data as of this date.")
        return
    portfolios = matrix.filter(pl.col("fund_a") == pl.col("fund_b"))
    _warn_stale(portfolios.filter(pl.col("stale")).select("fund_a", "as_of_date_a").rows(), asof)
    note = quality.understated_note(list(quality.fund_qualities(con, chosen, asof).values()))
    if note:
        st.warning(note)
    st.altair_chart(heatmap_chart(matrix), width="stretch")


def render_owners(con: duckdb.DuckDBPyConnection, asof: date) -> None:
    """Who holds a chosen security across tracked funds, and how that changed."""
    st.subheader("Security owners")
    st.caption(
        "Funds holding one security as of the selected date; values use each fund's "
        "published same-date AUM only. Top-holdings-only lists are excluded unless included. "
        "Funds with a stale portfolio are named but never counted."
    )
    query_column, partial_column, window_column = st.columns([2.8, 1.5, 1.2])
    query = query_column.text_input(
        "Security",
        value="",
        key="owners_query",
        placeholder="Ticker, MIC:TICKER, ISIN/CUSIP/FIGI or security name",
    )
    include_partial = partial_column.checkbox(
        "Include partial lists",
        value=False,
        key="owners_include_partial",
    )
    window_label = window_column.selectbox(
        "History window",
        list(owners.OWNERS_WINDOWS),
        index=0,
        key="owners_window",
    )
    if not query.strip():
        st.caption("Enter a ticker, MIC:TICKER (for example XTSE:MAPL), security id or name.")
        return
    try:
        candidates = ownership_engine.lookup_security(con, query)
    except duckdb.Error as exc:
        st.caption(f"Ownership data is not available in this database yet: {exc}")
        return
    if candidates.is_empty():
        st.warning(f"No security matches {query!r}.")
        return
    if candidates.height > 1:
        st.warning(f"{query!r} matches {candidates.height} securities; narrow the query.")
        st.dataframe(candidates, width="stretch", hide_index=True)
        return
    candidate = candidates.row(0, named=True)
    security_id = str(candidate["security_id"])
    name = None if candidate["security_name"] is None else str(candidate["security_name"])
    st.subheader(name if name else security_id)
    st.caption(f"Security id: {security_id}")
    start = owners.window_start(asof, owners.OWNERS_WINDOWS[window_label])
    try:
        known = ownership_engine.owners(
            con, security_id, asof, include_partial=include_partial, include_stale=True
        )
        history = ownership_engine.ownership_history(
            con, security_id, start, asof, include_partial=include_partial
        )
    except (ownership_engine.SecurityNotFoundError, ValueError, duckdb.Error) as exc:
        st.caption(
            f"Ownership data is not available for {security_id} as of {asof.isoformat()}: {exc}"
        )
        return

    snapshot = known.filter(~pl.col("stale"))
    stale = known.filter(pl.col("stale")).sort("fund")
    complete = snapshot.filter(~pl.col("partial"))
    totals = owners.owner_totals(complete)
    if snapshot.is_empty():
        st.caption(f"No owner of {security_id} is known as of {asof.isoformat()}.")
    else:
        metrics = st.columns(3)
        metrics[0].metric(
            "Owning funds" if not include_partial else "Complete owners",
            totals.funds_label,
        )
        metrics[1].metric("Combined weight", totals.weight_label)
        metrics[2].metric("Combined value", totals.value_label)
        if totals.n_funds and totals.n_funds_with_value < totals.n_funds:
            st.caption(
                f"Value known for {format_count(totals.n_funds_with_value)} of "
                f"{format_count(totals.n_funds)} owners (same-date published AUM only)."
            )
        partial_rows = snapshot.filter(pl.col("partial"))
        if include_partial and not partial_rows.is_empty():
            st.info(
                f"{partial_rows.height} top-holdings-only owner(s) are flagged in the table "
                "and excluded from the totals above."
            )
        st.dataframe(owners.owners_table(snapshot), width="stretch", hide_index=True)
    if not stale.is_empty():
        st.warning(
            "Not counted, because the last portfolio that held this security is stale: "
            f"{fund_dates_label(stale.select('fund', 'as_of_date').rows())}."
        )

    st.subheader("Ownership history")
    st.caption(f"{start.isoformat()} to {asof.isoformat()}; complete owners only in the chart.")
    if history.is_empty():
        st.caption("No ownership history is available for this window.")
        return
    st.altair_chart(ownership_history_chart(history), width="stretch")
    st.dataframe(
        owners.history_table(history, include_partial=include_partial),
        width="stretch",
        hide_index=True,
    )


def render_trends(
    con: duckdb.DuckDBPyConnection,
    funds: list[str],
    fund: str,
    asof: date,
) -> None:
    """Concentration and turnover for a fund, plus overlap against a peer."""
    st.subheader(f"Fund trends — {fund}")
    default_compare = next((ticker for ticker in funds if ticker != fund), fund)
    compare_index = funds.index(default_compare) if default_compare in funds else 0
    left, right = st.columns(2)
    compare = left.selectbox(
        "Compare with",
        funds,
        index=compare_index,
        key=f"trends_compare_{fund}",
    )
    window_label = right.selectbox(
        "Window",
        list(trends.TRENDS_WINDOWS),
        index=0,
        key="trends_window",
    )
    start = asof - timedelta(days=trends.TRENDS_WINDOWS[window_label])
    try:
        series = trends_engine.fund_trends(con, fund, start, asof)
    except (analytics.FundNotFoundError, ValueError, duckdb.Error) as exc:
        st.caption(f"No trend data is available in this database yet: {exc}")
        return
    if series.is_empty():
        st.caption(
            f"No portfolio for {fund} is known between {start.isoformat()} and {asof.isoformat()}."
        )
        return
    if series["stale"][-1]:
        st.warning(
            f"Stale portfolio: the last one known for {fund} is dated "
            f"{series['as_of_date'][-1]}, too old to be current on {asof}. "
            "The series stops where it went stale."
        )
    latest = trends.latest_fund_point(series)
    if latest is None:
        st.caption(f"No current portfolio for {fund} in this window.")
        return
    metrics = st.columns(4)
    metrics[0].metric("Fund holdings", format_count(latest.n_holdings))
    metrics[1].metric("Fund top 10 weight", percent(latest.top10_weight))
    metrics[2].metric("Fund HHI", format_number(latest.hhi, 4))
    metrics[3].metric("Fund turnover", percent(latest.turnover))
    st.caption(
        f"Latest portfolio date {latest.as_of_date.isoformat()}; "
        f"{format_count(series.height)} as-of date(s) in the window."
    )
    if latest.partial:
        st.info(
            "Top holdings only: partial quarterly or partial daily lists are flagged and "
            "never mixed into turnover."
        )
    chart_left, chart_right = st.columns(2)
    with chart_left:
        st.altair_chart(concentration_chart(series), width="stretch")
    with chart_right:
        if series["turnover"].is_not_null().any():
            st.altair_chart(turnover_chart(series), width="stretch")
        else:
            st.caption("Turnover needs two complete consecutive portfolios.")
    st.dataframe(trends.fund_trends_table(series), width="stretch", hide_index=True)

    st.subheader(f"Pair overlap — {fund} vs {compare}")
    if compare == fund:
        st.info("Select a different fund to compare.")
        return
    try:
        pair_series = trends_engine.pair_trends(con, fund, compare, start, asof)
    except (analytics.FundNotFoundError, ValueError, duckdb.Error) as exc:
        st.caption(f"Pair trend data is not available: {exc}")
        return
    if pair_series.is_empty():
        st.caption(f"No overlapping as-of dates for {fund} and {compare} in this window.")
        return
    if pair_series["stale"][-1]:
        st.warning(
            "Stale portfolio: the pair is last compared where both were current. Last dates: "
            f"{fund} {pair_series['as_of_date_a'][-1]}, "
            f"{compare} {pair_series['as_of_date_b'][-1]}."
        )
    latest_pair = trends.latest_pair_point(pair_series)
    if latest_pair is None:
        st.caption(f"{fund} and {compare} were never both current in this window.")
        return
    pair_metrics = st.columns(2)
    pair_metrics[0].metric("Pair overlap", percent(latest_pair.overlap))
    pair_metrics[1].metric("Common holdings", format_count(latest_pair.n_common))
    if latest_pair.partial:
        st.info("Top holdings only: at least one side is partial.")
    st.altair_chart(
        pair_overlap_chart(pair_series, title=f"Overlap: {fund} vs {compare}"),
        width="stretch",
    )
    st.dataframe(trends.pair_trends_table(pair_series), width="stretch", hide_index=True)


def render(con: duckdb.DuckDBPyConnection, *, db_file: Path, demo_mode: bool = False) -> None:
    """Render the whole dashboard against an open read-only connection."""
    try:
        funds = analytics.funds_available(con)
    except duckdb.Error as exc:
        st.error(f"Could not read the fund universe from the database: {exc}")
        return
    if not funds:
        st.warning("No funds are available in this database yet.")
        return

    with st.sidebar:
        st.header("Selection")
        fund = st.selectbox("Fund", funds, index=0, key="fund")
        reference = demo.DEMO_LATEST_ASOF if demo_mode else today()
        preview = analytics.concentration(con, fund, reference)
        latest = preview.as_of_date or today()
        picked = st.date_input("As of", value=latest, key="asof")
        asof: date = picked if isinstance(picked, date) else latest
        if preview.partial:
            st.caption("Top holdings only for this fund.")
        # The demo's reference date is far in the future, so everything is old there.
        if preview.stale and not demo_mode:
            st.warning(
                f"{fund} has no current portfolio: the newest is dated {preview.as_of_date}, "
                "which is the as-of date preselected here."
            )
        if demo_mode:
            st.caption("Database: synthetic demo (temporary build)")
        else:
            st.caption(f"Database: {db_path()}")

    fund_tab, week_tab, overlap_tab, heatmap_tab, owners_tab, trends_tab = st.tabs(
        ["Fund", "This week", "Overlap", "Heatmap", "Owners", "Trends"]
    )
    with fund_tab:
        render_fund(con, fund, asof)
    with week_tab:
        render_week(db_file, asof, demo_mode=demo_mode)
    with overlap_tab:
        render_overlap(con, funds, asof)
    with heatmap_tab:
        render_heatmap(con, funds, asof)
    with owners_tab:
        render_owners(con, asof)
    with trends_tab:
        render_trends(con, funds, fund, asof)


def main(*, force_demo: bool = False) -> None:
    """Entry point: check the database, open it read-only and render.

    ``force_demo`` is used by the repository-root ``streamlit_app.py`` entry
    point so the public Community Cloud deployment always runs on synthetic
    data without needing an environment variable.
    """
    st.set_page_config(page_title="Canadian ETF holdings", layout="wide")
    st.title("Canadian ETF holdings")
    st.caption("Point-in-time overlap and concentration across published ETF portfolios.")

    demo_mode = force_demo or demo.is_demo()
    if demo_mode:
        st.info(demo.DEMO_BANNER)
        try:
            path = demo.demo_database().db_path
        except demo.DemoError as exc:
            st.error(str(exc))
            st.stop()
            return
    else:
        path = db_path()

    if not path.is_file():
        st.error(
            f"Database not found: {path}. Build one first with "
            "`uv run etfh build --raw <raw dir> --out <out dir>` or point ETFH_DB "
            "at an existing etfh.duckdb file."
        )
        st.stop()

    try:
        con = open_database(path)
    except (duckdb.Error, ValueError) as exc:
        st.error(f"Could not open {path} read-only: {exc}")
        st.stop()

    try:
        render(con, demo_mode=demo_mode, db_file=path)
    finally:
        con.close()


if __name__ == "__main__":
    main()
