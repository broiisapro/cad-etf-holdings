"""As-of-aware analytics over the tables written by :mod:`etfh.build`.

Every function takes an open DuckDB connection to a built database and an
``asof`` date, and uses only file versions whose ``known_at`` is strictly
before ``cutoff_utc(asof)`` (D30, D7, D53). There is no lookahead: the version
is selected from the rows already filtered by ``known_at``.

Version selection per fund (D42, D53):

1. only versions known before the cutoff compete;
2. the source kind recorded in the build's ``sources`` table decides priority:
   ``daily_holdings`` and synthetic daily files win over
   ``quarterly_disclosure`` (and synthetic PDFs), so a fund's daily holdings
   are used whenever any daily version is known;
3. among the winners, the latest ``as_of_date``, then the highest
   ``file_version``, then the lowest ``source_id``.

A fund whose selected version is a quarterly disclosure, or a daily file the
build flagged with a ``partial_list`` info event, is reported with
``partial=True``; the dashboard labels it "top holdings only". The flag never
comes from a weight-sum heuristic.

A selected portfolio can also be **stale**: the as-of rule picks the newest
version known by ``asof`` however old it is, so a fund whose source stopped
delivering would otherwise look current for ever. :func:`is_stale` is the one
definition every module uses (see :func:`oldest_current_date` for the two
cadences). It depends only on the portfolio date and ``asof``, never on today's
date, so a fund that was current on a past date still counts there (D7).
Functions about named funds return the old portfolio with its date and a
``stale`` flag; totals and rankings across funds leave stale funds out.

Non-security lines (``CASH:``, ``DERIV:``) and unmatched rows (null
``security_id``) never enter overlap, because an overlap needs a shared
identity. Concentration counts every security row, including unmatched ones:
they are securities with an unknown identifier, and leaving them out would
report a names-only quarterly disclosure as an empty portfolio.

Fund metrics (D66, D67) live in their own table and get their own as-of
functions: ``metrics_asof`` returns the latest known version of each as-of date
and ``flows`` turns consecutive share counts into estimated flows. They never
borrow a figure from another date: a missing NAV or shares figure stays null.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from functools import lru_cache
from typing import Literal

import duckdb
import polars as pl

from etfh.asof import cutoff_utc
from etfh.backfill import quarter_ends
from etfh.quarterly import RECHECK_DAYS, expected_quarter_end
from etfh.source_health import STALE_AFTER_BUSINESS_DAYS, business_days_since
from etfh.types import FileFormat, SourceKind

__all__ = [
    "FLOW_METHOD",
    "QUARTER_END_SLACK_DAYS",
    "Concentration",
    "FundNotFoundError",
    "OverlapResult",
    "breakdown",
    "changes",
    "concentration",
    "flows",
    "funds_available",
    "holdings_asof",
    "is_stale",
    "metrics_asof",
    "oldest_current_date",
    "overlap",
    "overlap_matrix",
]

#: Label every flow row carries (D67). A flow estimate is not an official
#: creation/redemption figure: it ignores distributions and in-kind activity.
FLOW_METHOD = "Δshares × NAV (estimate; ignores distributions and in-kind effects)"

#: A quarterly disclosure may be dated on the last business day of its quarter
#: instead of the calendar quarter-end; collection allows the same slack.
QUARTER_END_SLACK_DAYS = 7

_NON_SECURITY_PREFIXES = ("CASH:", "DERIV:")
_NON_SECURITY_CLASSES = ("cash", "fx", "derivative")

_FLOW_COLUMNS: tuple[str, ...] = (
    "as_of_date",
    "shares_outstanding",
    "nav_per_unit",
    "prev_as_of_date",
    "prev_shares",
    "gap_days",
    "flow_estimate",
    "method",
)

_FLOW_SCHEMA = {
    "as_of_date": pl.Date,
    "shares_outstanding": pl.Float64,
    "nav_per_unit": pl.Float64,
    "prev_as_of_date": pl.Date,
    "prev_shares": pl.Float64,
    "gap_days": pl.Int32,
    "flow_estimate": pl.Float64,
    "method": pl.String,
}


class FundNotFoundError(KeyError):
    """Raised when a fund has no rows at all in the built database."""

    def __init__(self, fund: str) -> None:
        self.fund = fund
        super().__init__(fund)


@lru_cache(maxsize=4096)
def oldest_current_date(asof: date, *, quarterly: bool = False) -> date:
    """The oldest portfolio date that still counts as current at ``asof``.

    - **Daily sources** (synthetic daily files and ``partial_list`` files
      included): a portfolio is current while ``business_days_since(as_of_date,
      asof)`` is at most :data:`~etfh.source_health.STALE_AFTER_BUSINESS_DAYS`,
      the limit ``etfh sources --health`` reports a source by.
    - **Quarterly disclosures** (``quarterly``): a list is current until a newer
      one should have been published *and* collected. Issuers must publish these
      lists for the first and third fiscal quarters only (every list collected so
      far follows that), so the list after 31 March is the one for 30 September,
      two quarter-ends later. Publication takes up to
      :data:`~etfh.quarterly.PUBLICATION_LAG_DAYS` days, and collection asks an
      issuer again within :data:`~etfh.quarterly.RECHECK_DAYS` days of an
      unanswered check: the March list goes stale 67 days after 30 September, on
      6 December. A list dated up to :data:`QUARTER_END_SLACK_DAYS` days before a
      quarter-end counts as that quarter's.
    """
    if quarterly:
        newest_due = expected_quarter_end(asof - timedelta(days=RECHECK_DAYS))
        previous = quarter_ends(1, newest_due)[0]  # strictly before newest_due
        return previous - timedelta(days=QUARTER_END_SLACK_DAYS)
    oldest = asof
    while business_days_since(oldest - timedelta(days=1), asof) <= STALE_AFTER_BUSINESS_DAYS:
        oldest -= timedelta(days=1)
    return oldest


def is_stale(as_of_date: date, asof: date, *, quarterly: bool = False) -> bool:
    """Whether a portfolio dated ``as_of_date`` is too old to be current at ``asof``."""
    return as_of_date < oldest_current_date(asof, quarterly=quarterly)


@dataclass(frozen=True)
class OverlapResult:
    """Pairwise overlap of two funds as of one date.

    ``overlap`` is ``sum(min(w_a, w_b))`` over common security ids; unmatched
    rows and non-security ids (``CASH:``, ``DERIV:``) are excluded. ``common``
    has one row per common security with columns ``security_id``,
    ``security_name``, ``weight_a``, ``weight_b``. ``partial`` is true when
    either fund's selected version is a quarterly top-holdings list.

    ``as_of_date_a`` and ``as_of_date_b`` are the portfolio dates compared
    (``None`` when nothing is known by ``asof``); ``stale_a`` and ``stale_b``
    say which side is too old to be current at ``asof``.
    """

    fund_a: str
    fund_b: str
    asof: date
    overlap: float
    common: pl.DataFrame
    partial: bool
    as_of_date_a: date | None = None
    as_of_date_b: date | None = None
    stale_a: bool = False
    stale_b: bool = False

    @property
    def stale(self) -> bool:
        """True when either side is stale."""
        return self.stale_a or self.stale_b


@dataclass(frozen=True)
class Concentration:
    """Concentration metrics for one fund as of one date.

    ``as_of_date`` is the portfolio date of the version used, or ``None`` when
    nothing is known by ``asof``; the metric fields are zero in that case.
    Metrics cover real security rows only (unmatched rows included, non-security
    lines excluded), and ``partial`` is true for a quarterly top-holdings list.
    ``stale`` is true when that portfolio is too old to be current at ``asof``
    (:func:`is_stale`); the metrics still describe it.
    """

    fund: str
    asof: date
    as_of_date: date | None
    n_holdings: int
    top10_weight: float
    hhi: float
    partial: bool
    stale: bool = False


@dataclass(frozen=True)
class _Selection:
    as_of_date: date
    file_version: int
    source_id: str
    partial: bool
    quarterly: bool

    def stale(self, asof: date) -> bool:
        return is_stale(self.as_of_date, asof, quarterly=self.quarterly)


def holdings_asof(con: duckdb.DuckDBPyConnection, fund: str, asof: date) -> pl.DataFrame:
    """Rows of ``holdings`` for ``fund`` from the version known by ``asof``.

    Returns an empty frame (with the ``holdings`` columns) when the fund exists
    but no version is known by ``asof``.
    """
    selection = _select_version(con, fund, asof)
    if selection is None:
        return _empty_holdings(con)
    rows = _selected_rows(con, fund, selection)
    return rows.sort(["weight", "security_id", "security_name"], descending=[True, False, False])


def overlap(con: duckdb.DuckDBPyConnection, fund_a: str, fund_b: str, asof: date) -> OverlapResult:
    """Pairwise overlap between two funds as of ``asof``.

    A fund known by ``asof`` but with no data at all outweighs nothing: the
    overlap is 0.0 and ``common`` is empty. A stale side is still compared,
    because the caller named the fund, and is flagged on the result.
    """
    selection_a, securities_a = _securities(con, fund_a, asof)
    selection_b, securities_b = _securities(con, fund_b, asof)
    common = (
        securities_a.join(securities_b, on="security_id", how="inner", suffix="_b")
        .select(
            "security_id",
            "security_name",
            pl.col("weight").alias("weight_a"),
            pl.col("weight_b").alias("weight_b"),
        )
        .sort("security_id")
    )
    value = 0.0
    if not common.is_empty():
        value = float(common.select(pl.min_horizontal("weight_a", "weight_b").sum()).item())
    partial = any(
        selection is not None and selection.partial for selection in (selection_a, selection_b)
    )
    return OverlapResult(
        fund_a=fund_a,
        fund_b=fund_b,
        asof=asof,
        overlap=value,
        common=common,
        partial=partial,
        as_of_date_a=None if selection_a is None else selection_a.as_of_date,
        as_of_date_b=None if selection_b is None else selection_b.as_of_date,
        stale_a=selection_a is not None and selection_a.stale(asof),
        stale_b=selection_b is not None and selection_b.stale(asof),
    )


def concentration(con: duckdb.DuckDBPyConnection, fund: str, asof: date) -> Concentration:
    """Top-10 weight, Herfindahl index and holding count for ``fund``.

    Every security row of the selected version counts, including rows whose
    ``security_id`` is null (unmatched securities are still holdings); cash, fx
    and derivative rows are excluded because their weights are not securities.
    """
    selection = _select_version(con, fund, asof)
    if selection is None:
        return Concentration(
            fund=fund,
            asof=asof,
            as_of_date=None,
            n_holdings=0,
            top10_weight=0.0,
            hhi=0.0,
            partial=False,
        )
    weights = _security_weights(_selected_rows(con, fund, selection))
    top10 = float(weights.sort(descending=True).head(10).sum()) if weights.len() else 0.0
    hhi = float((weights**2).sum()) if weights.len() else 0.0
    return Concentration(
        fund=fund,
        asof=asof,
        as_of_date=selection.as_of_date,
        n_holdings=weights.len(),
        top10_weight=top10,
        hhi=hhi,
        partial=selection.partial,
        stale=selection.stale(asof),
    )


def _security_weights(rows: pl.DataFrame) -> pl.Series:
    """Weights of the rows that are securities (not cash, fx or derivatives)."""
    if rows.is_empty():
        return pl.Series("weight", [], dtype=pl.Float64)
    non_security = rows["asset_class"].str.to_lowercase().is_in(_NON_SECURITY_CLASSES)
    return rows.filter(~non_security)["weight"]


def breakdown(
    con: duckdb.DuckDBPyConnection,
    fund: str,
    asof: date,
    by: Literal["sector", "country"],
) -> pl.DataFrame:
    """Weight per ``sector`` or ``country`` for ``fund`` as of ``asof``.

    Columns are ``key``, ``weight``, ``as_of_date`` (the portfolio date) and
    ``stale`` (:func:`is_stale`), the last two the same on every row. Every row
    of the selected version counts, including non-security lines. Sorted by
    weight descending.
    """
    selection = _select_version(con, fund, asof)
    if selection is None:
        return pl.DataFrame(
            schema={
                "key": pl.String,
                "weight": pl.Float64,
                "as_of_date": pl.Date,
                "stale": pl.Boolean,
            }
        )
    rows = _selected_rows(con, fund, selection)
    return (
        rows.group_by(pl.col(by).alias("key"))
        .agg(pl.col("weight").sum())
        .with_columns(
            pl.lit(selection.as_of_date, dtype=pl.Date).alias("as_of_date"),
            pl.lit(selection.stale(asof)).alias("stale"),
        )
        .sort(["weight", "key"], descending=[True, False])
    )


def overlap_matrix(
    con: duckdb.DuckDBPyConnection, funds: Sequence[str], asof: date
) -> pl.DataFrame:
    """All pairwise overlaps among ``funds`` as of ``asof``.

    Every ordered pair is present, including the diagonal; the input order of
    ``funds`` is preserved in ``fund_a`` and ``fund_b``. ``as_of_date_a`` and
    ``as_of_date_b`` are the portfolio dates behind each value, and ``stale`` is
    true when either is too old to be current at ``asof`` (:func:`is_stale`).
    """
    selections: dict[str, _Selection | None] = {}
    securities: dict[str, pl.DataFrame] = {}
    for fund in funds:
        selections[fund], securities[fund] = _securities(con, fund, asof)
    dates = {
        fund: None if selection is None else selection.as_of_date
        for fund, selection in selections.items()
    }
    stale = {
        fund: selection is not None and selection.stale(asof)
        for fund, selection in selections.items()
    }
    rows: list[dict[str, object]] = []
    for fund_a in funds:
        for fund_b in funds:
            common = securities[fund_a].join(
                securities[fund_b], on="security_id", how="inner", suffix="_b"
            )
            value = 0.0
            if not common.is_empty():
                value = float(common.select(pl.min_horizontal("weight", "weight_b").sum()).item())
            rows.append(
                {
                    "fund_a": fund_a,
                    "fund_b": fund_b,
                    "overlap": value,
                    "as_of_date_a": dates[fund_a],
                    "as_of_date_b": dates[fund_b],
                    "stale": stale[fund_a] or stale[fund_b],
                }
            )
    return pl.DataFrame(
        rows,
        schema={
            "fund_a": pl.String,
            "fund_b": pl.String,
            "overlap": pl.Float64,
            "as_of_date_a": pl.Date,
            "as_of_date_b": pl.Date,
            "stale": pl.Boolean,
        },
    )


def metrics_asof(con: duckdb.DuckDBPyConnection, fund: str, asof: date) -> pl.DataFrame:
    """Fund-metrics history for ``fund`` as known on ``asof``.

    One row per ``as_of_date``: the latest known version of that date (highest
    ``known_at``, then ``file_version``, then lowest ``source_id``, then lowest
    SHA-256, so the choice never depends on database row order). Rows are
    ordered by ``as_of_date`` and keep the ``fund_metrics`` columns, so callers
    can read ``nav_per_unit``, ``shares_outstanding``, ``aum`` and ``currency``
    exactly as the source published them (nulls stay null, D67). Only versions
    with ``known_at`` strictly before ``cutoff_utc(asof)`` are visible (D30).

    Raises :class:`FundNotFoundError` when the database has no metrics rows for
    ``fund`` at all; returns an empty frame when the fund exists but nothing is
    known by ``asof``.
    """
    exists = con.execute(
        "SELECT 1 FROM fund_metrics WHERE fund_ticker = ? LIMIT 1", [fund]
    ).fetchone()
    if exists is None:
        raise FundNotFoundError(fund)
    cutoff = cutoff_utc(asof)
    rows = con.execute(
        "SELECT * FROM fund_metrics WHERE fund_ticker = ? AND known_at < ?",
        [fund, cutoff],
    ).pl()
    if rows.is_empty():
        return con.execute("SELECT * FROM fund_metrics LIMIT 0").pl()
    return (
        rows.sort(
            ["as_of_date", "known_at", "file_version", "source_id", "raw_file_sha256"],
            descending=[False, True, True, False, False],
        )
        .unique(subset=["as_of_date"], keep="first", maintain_order=True)
        .sort("as_of_date")
    )


def flows(
    con: duckdb.DuckDBPyConnection,
    fund: str,
    start: date,
    end: date,
    *,
    asof: date | None = None,
) -> pl.DataFrame:
    """Estimated daily creation/redemption flows for ``fund`` (D67, FR-2.1).

    Columns, one row per metrics date in ``[start, end]``:

    - ``as_of_date``, ``shares_outstanding``, ``nav_per_unit`` — the figures of
      that date, from the same row (never mixed across dates);
    - ``prev_as_of_date``, ``prev_shares`` — the previous as-of date that has a
      shares figure; dates without one are skipped when looking back, never
      forward-filled;
    - ``gap_days`` — business days (Mon–Fri) between the two dates, so a normal
      weekend is 1 and a missing business day is more than 1;
    - ``flow_estimate`` — ``(shares - prev_shares) * nav_per_unit``, null when
      any input is missing;
    - ``method`` — :data:`FLOW_METHOD` on every row.

    ``asof`` defaults to ``end``: the result uses only versions known by then,
    so a republished metrics file becomes visible only on its own ``known_at``.
    Raises :class:`FundNotFoundError` when the fund has no metrics rows at all.
    """
    if asof is None:
        asof = end
    history = metrics_asof(con, fund, asof)
    if history.is_empty():
        return pl.DataFrame(schema=_FLOW_SCHEMA)
    share_points = history.filter(pl.col("shares_outstanding").is_not_null()).select(
        pl.col("as_of_date").alias("prev_as_of_date"),
        pl.col("shares_outstanding").alias("prev_shares"),
    )
    window = history.filter(pl.col("as_of_date").is_between(start, end)).select(
        "as_of_date", "shares_outstanding", "nav_per_unit"
    )
    joined = window.join_asof(
        share_points,
        left_on="as_of_date",
        right_on="prev_as_of_date",
        strategy="backward",
        allow_exact_matches=False,
    )
    result = joined.with_columns(
        _business_day_gap().alias("gap_days"),
        ((pl.col("shares_outstanding") - pl.col("prev_shares")) * pl.col("nav_per_unit")).alias(
            "flow_estimate"
        ),
        pl.lit(FLOW_METHOD).alias("method"),
    ).select(list(_FLOW_COLUMNS))
    return result.sort("as_of_date")


def _business_day_gap() -> pl.Expr:
    """Weekdays in ``(prev_as_of_date, as_of_date]``; null without a previous date."""
    weekdays = (
        pl.date_ranges(pl.col("prev_as_of_date"), pl.col("as_of_date"), closed="right")
        .list.eval(pl.element().dt.weekday().is_between(1, 5))
        .list.sum()
    )
    return (
        pl.when(pl.col("prev_as_of_date").is_null())
        .then(pl.lit(None, dtype=pl.Int32))
        .otherwise(weekdays)
        .cast(pl.Int32)
        .alias("gap_days")
    )


def changes(con: duckdb.DuckDBPyConnection, fund: str, start: date, end: date) -> pl.DataFrame:
    """Rows of ``holdings_changes`` observed within ``[start, end]``.

    A change is observed on its ``to_as_of`` date, so its ``from_as_of`` must be
    at or after ``start`` and its ``to_as_of`` at or before ``end``.
    """
    return con.execute(
        """
        SELECT fund_ticker, from_as_of, to_as_of, security_id, change_type,
               weight_before, weight_after, delta
        FROM holdings_changes
        WHERE fund_ticker = ? AND from_as_of >= ? AND to_as_of <= ?
        ORDER BY from_as_of, to_as_of, change_type, security_id
        """,
        [fund, start, end],
    ).pl()


def funds_available(con: duckdb.DuckDBPyConnection) -> list[str]:
    """Fund tickers present in the database, sorted."""
    frame = con.execute("SELECT DISTINCT fund_ticker FROM holdings ORDER BY fund_ticker").pl()
    return [str(value) for value in frame["fund_ticker"].to_list()]


def _select_version(con: duckdb.DuckDBPyConnection, fund: str, asof: date) -> _Selection | None:
    exists = con.execute("SELECT 1 FROM holdings WHERE fund_ticker = ? LIMIT 1", [fund]).fetchone()
    if exists is None:
        raise FundNotFoundError(fund)
    cutoff = cutoff_utc(asof)
    versions = con.execute(
        """
        SELECT h.as_of_date, h.file_version, h.source_id, h.raw_file_sha256,
               s.kind AS kind, s.format AS format
        FROM holdings h
        LEFT JOIN sources s ON s.source_id = h.source_id
        WHERE h.fund_ticker = ? AND h.known_at < ?
        GROUP BY 1, 2, 3, 4, 5, 6
        """,
        [fund, cutoff],
    ).pl()
    if versions.is_empty():
        return None
    ranked = versions.with_columns(_source_priority_expr().alias("_priority")).sort(
        ["_priority", "as_of_date", "file_version", "source_id"],
        descending=[False, True, True, False],
    )
    row = ranked.row(0, named=True)
    quarterly = bool(row["_priority"] == 1)
    partial = quarterly or row["raw_file_sha256"] in _partial_list_shas(con)
    return _Selection(
        as_of_date=row["as_of_date"],
        file_version=row["file_version"],
        source_id=row["source_id"],
        partial=partial,
        quarterly=quarterly,
    )


def _source_priority_expr() -> pl.Expr:
    """0 for daily holdings, 1 for quarterly disclosures and synthetic PDFs (D53)."""
    quarterly = pl.col("kind") == SourceKind.quarterly_disclosure.value
    synthetic_pdf = (pl.col("kind") == SourceKind.synthetic.value) & (
        pl.col("format") == FileFormat.pdf.value
    )
    return pl.when(quarterly | synthetic_pdf).then(1).otherwise(0)


def _partial_list_shas(con: duckdb.DuckDBPyConnection) -> frozenset[str]:
    """SHAs the build flagged with a ``partial_list`` info event (D52)."""
    frame = con.execute(
        'SELECT DISTINCT raw_file_sha256 FROM qa_events WHERE "check" = ?',
        ["partial_list"],
    ).pl()
    return frozenset(str(sha) for sha in frame["raw_file_sha256"].to_list())


def _selected_rows(
    con: duckdb.DuckDBPyConnection, fund: str, selection: _Selection
) -> pl.DataFrame:
    return con.execute(
        """
        SELECT * FROM holdings
        WHERE fund_ticker = ? AND as_of_date = ? AND file_version = ? AND source_id = ?
        """,
        [fund, selection.as_of_date, selection.file_version, selection.source_id],
    ).pl()


def _empty_holdings(con: duckdb.DuckDBPyConnection) -> pl.DataFrame:
    return con.execute("SELECT * FROM holdings LIMIT 0").pl()


def _securities(
    con: duckdb.DuckDBPyConnection, fund: str, asof: date
) -> tuple[_Selection | None, pl.DataFrame]:
    selection = _select_version(con, fund, asof)
    if selection is None:
        return None, pl.DataFrame(
            schema={"security_id": pl.String, "weight": pl.Float64, "security_name": pl.String}
        )
    rows = _selected_rows(con, fund, selection)
    securities = (
        rows.filter(pl.col("security_id").is_not_null())
        .filter(
            ~pl.col("security_id").str.starts_with("CASH:")
            & ~pl.col("security_id").str.starts_with("DERIV:")
        )
        .group_by("security_id")
        .agg(pl.col("weight").sum(), pl.col("security_name").sort().first())
        .select("security_id", "weight", "security_name")
    )
    return selection, securities
