"""Point-in-time time series of fund concentration, turnover and pair overlap.

``fund_trends(con, fund, start, end)`` and ``pair_trends(con, a, b, start, end)``
turn the accumulated snapshots into daily series. Each row is computed with the
as-of rule for its own calendar date (D7, D30, D53): only file versions whose
``known_at`` is strictly before ``cutoff_utc(asof)`` compete, daily holdings
rank above quarterly disclosures (and synthetic PDFs), and among the winners
the latest ``as_of_date``, the highest ``file_version``, the lowest ``source_id``
and finally the lowest SHA-256 decide.

One row is emitted per calendar as-of date in ``[start, end]`` on which a
portfolio is known; a weekend or holiday repeats the latest version known by
then. Days before a fund's first known version are omitted, so a range before
any data is empty rather than a series of fabricated zeros.

A series stops when its portfolio goes stale (:func:`etfh.analytics.is_stale`,
judged on each row's own date): the row stays, with its portfolio date and
``stale`` true, but every figure is null instead of repeating the last value.
The series resumes with the next current portfolio.

Per-fund columns:

- ``asof`` — the query date of the row;
- ``as_of_date`` — the portfolio date of the selected version;
- ``n_holdings`` — security rows in the selected version (unmatched rows count,
  cash/fx/derivative rows do not), matching :func:`etfh.analytics.concentration`;
- ``top10_weight`` — sum of the ten largest security weights;
- ``hhi`` — Herfindahl index ``sum(w**2)`` over security rows;
- ``turnover`` — ``0.5 * sum(|w_t - w_prev|)`` against the selected portfolio of
  the previous calendar day, over securities only (cash, fx and derivatives
  excluded, duplicate lines summed, unmatched rows matched by name/ticker/
  currency). It is null on the first known day, and null whenever either the
  current or previous selection is partial so partial quarterly lists never mix
  into the daily turnover series (D52). It is also null once stale and on the
  first current day after a stale stretch, because that change took weeks;
- ``partial`` — true when the selected version is a quarterly disclosure, a
  synthetic PDF or a daily file the build flagged as ``partial_list``;
- ``stale`` — true when the selected portfolio is too old to be current; the
  four figures are null on such a row.

Per-pair columns: ``asof``, ``as_of_date_a``, ``as_of_date_b``, ``overlap``
(``sum(min(w_a, w_b))`` over common security ids, excluding cash/derivatives
and unmatched rows), ``n_common``, ``partial`` (true when either selection is
partial) and ``stale`` (true when either is stale; ``overlap`` and ``n_common``
are then null). Rows start on the first date both funds have a known portfolio.

``ValueError`` is raised when ``start > end``; an unknown fund raises
:class:`etfh.analytics.FundNotFoundError`. Outputs are aggregates only (D79).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

import duckdb
import polars as pl

from etfh.analytics import FundNotFoundError, is_stale
from etfh.asof import cutoff_utc
from etfh.types import FileFormat, SourceKind

__all__ = [
    "FUND_TRENDS_COLUMNS",
    "PAIR_TRENDS_COLUMNS",
    "fund_trends",
    "pair_trends",
]

_FUND_SCHEMA: dict[str, Any] = {
    "asof": pl.Date,
    "as_of_date": pl.Date,
    "n_holdings": pl.Int64,
    "top10_weight": pl.Float64,
    "hhi": pl.Float64,
    "turnover": pl.Float64,
    "partial": pl.Boolean,
    "stale": pl.Boolean,
}

FUND_TRENDS_COLUMNS: tuple[str, ...] = tuple(_FUND_SCHEMA)

_PAIR_SCHEMA: dict[str, Any] = {
    "asof": pl.Date,
    "as_of_date_a": pl.Date,
    "as_of_date_b": pl.Date,
    "overlap": pl.Float64,
    "n_common": pl.Int64,
    "partial": pl.Boolean,
    "stale": pl.Boolean,
}

PAIR_TRENDS_COLUMNS: tuple[str, ...] = tuple(_PAIR_SCHEMA)

_VERSION_SCHEMA: dict[str, Any] = {
    "fund_ticker": pl.String,
    "as_of_date": pl.Date,
    "file_version": pl.Int32,
    "source_id": pl.String,
    "raw_file_sha256": pl.String,
    "known_us": pl.Int64,
    "kind": pl.String,
    "format": pl.String,
}

_HOLDING_COLUMNS = (
    "fund_ticker",
    "as_of_date",
    "file_version",
    "source_id",
    "security_id",
    "security_name",
    "security_ticker",
    "currency",
    "asset_class",
    "weight",
)

_NON_SECURITY_PREFIXES = ("CASH:", "DERIV:")
_NON_SECURITY_CLASSES = ("cash", "fx", "derivative")


@dataclass(frozen=True)
class _Selection:
    as_of_date: date
    file_version: int
    source_id: str
    raw_file_sha256: str
    priority: int
    partial: bool

    def stale(self, asof: date) -> bool:
        return is_stale(self.as_of_date, asof, quarterly=self.priority == 1)


def fund_trends(
    con: duckdb.DuckDBPyConnection,
    fund: str,
    start: date,
    end: date,
) -> pl.DataFrame:
    """Daily concentration and turnover series for ``fund`` over ``[start, end]``."""
    _check_range(start, end)
    _require_fund(con, fund)
    versions = _load_versions(con, [fund])
    if versions.is_empty():
        return pl.DataFrame(schema=_FUND_SCHEMA)
    holdings_rows = _load_rows(con, [fund])
    selection_row_cache: dict[_Selection, pl.DataFrame] = {}
    metrics_cache: dict[_Selection, tuple[int, float, float]] = {}
    result: list[dict[str, object]] = []
    previous: _Selection | None = None
    previous_stale = False
    if start > date.min:
        previous = _select_at(versions, start - timedelta(days=1))
        previous_stale = previous is not None and previous.stale(start - timedelta(days=1))
    day = start
    while day <= end:
        selected = _select_at(versions, day)
        if selected is not None:
            stale = selected.stale(day)
            n_holdings: int | None = None
            top10_weight: float | None = None
            hhi: float | None = None
            turnover: float | None = None
            if not stale:
                current_rows = _rows_for(holdings_rows, fund, selected, selection_row_cache)
                if selected not in metrics_cache:
                    metrics_cache[selected] = _concentration(current_rows)
                n_holdings, top10_weight, hhi = metrics_cache[selected]
                if previous is None or previous_stale or selected.partial or previous.partial:
                    turnover = None
                elif selected == previous:
                    turnover = 0.0
                else:
                    previous_rows = _rows_for(holdings_rows, fund, previous, selection_row_cache)
                    turnover = _turnover(previous_rows, current_rows)
            result.append(
                {
                    "asof": day,
                    "as_of_date": selected.as_of_date,
                    "n_holdings": n_holdings,
                    "top10_weight": top10_weight,
                    "hhi": hhi,
                    "turnover": turnover,
                    "partial": selected.partial,
                    "stale": stale,
                }
            )
            previous = selected
            previous_stale = stale
        day += timedelta(days=1)
    return pl.DataFrame(result, schema=_FUND_SCHEMA).select(list(FUND_TRENDS_COLUMNS))


def pair_trends(
    con: duckdb.DuckDBPyConnection,
    a: str,
    b: str,
    start: date,
    end: date,
) -> pl.DataFrame:
    """Daily overlap series for the pair ``a``/``b`` over ``[start, end]``."""
    _check_range(start, end)
    _require_fund(con, a)
    _require_fund(con, b)
    funds = [a, b] if a != b else [a]
    versions = _load_versions(con, funds)
    if versions.is_empty():
        return pl.DataFrame(schema=_PAIR_SCHEMA)
    holdings_rows = _load_rows(con, funds)
    versions_a = versions.filter(pl.col("fund_ticker") == a)
    versions_b = versions_a if a == b else versions.filter(pl.col("fund_ticker") == b)
    row_cache_a: dict[_Selection, pl.DataFrame] = {}
    row_cache_b: dict[_Selection, pl.DataFrame] = {}
    overlap_cache: dict[tuple[_Selection, _Selection], tuple[float, int]] = {}
    result: list[dict[str, object]] = []
    day = start
    while day <= end:
        selected_a = _select_at(versions_a, day)
        selected_b = selected_a if a == b else _select_at(versions_b, day)
        if selected_a is not None and selected_b is not None:
            stale = selected_a.stale(day) or selected_b.stale(day)
            overlap: float | None = None
            n_common: int | None = None
            if not stale:
                rows_a = _rows_for(holdings_rows, a, selected_a, row_cache_a)
                rows_b = rows_a if a == b else _rows_for(holdings_rows, b, selected_b, row_cache_b)
                key = (selected_a, selected_b)
                if key not in overlap_cache:
                    overlap_cache[key] = _overlap(rows_a, rows_b)
                overlap, n_common = overlap_cache[key]
            result.append(
                {
                    "asof": day,
                    "as_of_date_a": selected_a.as_of_date,
                    "as_of_date_b": selected_b.as_of_date,
                    "overlap": overlap,
                    "n_common": n_common,
                    "partial": selected_a.partial or selected_b.partial,
                    "stale": stale,
                }
            )
        day += timedelta(days=1)
    return pl.DataFrame(result, schema=_PAIR_SCHEMA).select(list(PAIR_TRENDS_COLUMNS))


def _check_range(start: date, end: date) -> None:
    if start > end:
        raise ValueError("start must not be after end")


def _require_fund(con: duckdb.DuckDBPyConnection, fund: str) -> None:
    row = con.execute("SELECT 1 FROM holdings WHERE fund_ticker = ? LIMIT 1", [fund]).fetchone()
    if row is None:
        raise FundNotFoundError(fund)


def _load_versions(con: duckdb.DuckDBPyConnection, funds: list[str]) -> pl.DataFrame:
    placeholders = ", ".join("?" for _ in funds)
    frame = con.execute(
        f"""
        SELECT DISTINCT h.fund_ticker, h.as_of_date, h.file_version, h.source_id,
               h.raw_file_sha256, epoch_us(h.known_at) AS known_us,
               COALESCE(s.kind, '') AS kind, COALESCE(s.format, '') AS format
        FROM holdings h
        LEFT JOIN sources s ON s.source_id = h.source_id
        WHERE h.fund_ticker IN ({placeholders})
        """,
        list(funds),
    ).pl()
    if frame.is_empty():
        return pl.DataFrame(schema=_VERSION_SCHEMA)
    partial_shas = _partial_list_shas(con)
    frame = frame.with_columns(
        pl.col("known_us").cast(pl.Int64),
        pl.col("file_version").cast(pl.Int32),
    )
    quarterly = (pl.col("kind") == SourceKind.quarterly_disclosure.value) | (
        (pl.col("kind") == SourceKind.synthetic.value) & (pl.col("format") == FileFormat.pdf.value)
    )
    partial_sha = pl.col("raw_file_sha256").is_in(partial_shas) if partial_shas else pl.lit(False)
    return frame.with_columns(
        pl.when(quarterly.fill_null(False))
        .then(pl.lit(1, dtype=pl.Int32))
        .otherwise(pl.lit(0, dtype=pl.Int32))
        .alias("priority")
    ).with_columns(((pl.col("priority") == 1) | partial_sha).alias("partial"))


def _partial_list_shas(con: duckdb.DuckDBPyConnection) -> list[str]:
    try:
        frame = con.execute(
            'SELECT DISTINCT raw_file_sha256 FROM qa_events WHERE "check" = ?',
            ["partial_list"],
        ).pl()
    except duckdb.CatalogException:
        return []
    return sorted(str(sha) for sha in frame["raw_file_sha256"].to_list())


def _load_rows(con: duckdb.DuckDBPyConnection, funds: list[str]) -> pl.DataFrame:
    placeholders = ", ".join("?" for _ in funds)
    columns = ", ".join(_HOLDING_COLUMNS)
    return con.execute(
        f"""
        SELECT {columns}
        FROM holdings
        WHERE fund_ticker IN ({placeholders})
        """,
        list(funds),
    ).pl()


def _cutoff_us(asof: date) -> int:
    return int(cutoff_utc(asof).timestamp()) * 1_000_000


def _select_at(versions: pl.DataFrame, asof: date) -> _Selection | None:
    if versions.is_empty():
        return None
    visible = versions.filter(pl.col("known_us") < _cutoff_us(asof))
    if visible.is_empty():
        return None
    row = visible.sort(
        ["priority", "as_of_date", "file_version", "source_id", "raw_file_sha256"],
        descending=[False, True, True, False, False],
    ).row(0, named=True)
    return _Selection(
        as_of_date=row["as_of_date"],
        file_version=int(row["file_version"]),
        source_id=str(row["source_id"]),
        raw_file_sha256=str(row["raw_file_sha256"]),
        priority=int(row["priority"]),
        partial=bool(row["partial"]),
    )


def _rows_for(
    holdings_rows: pl.DataFrame,
    fund: str,
    selection: _Selection,
    cache: dict[_Selection, pl.DataFrame],
) -> pl.DataFrame:
    cached = cache.get(selection)
    if cached is not None:
        return cached
    rows = holdings_rows.filter(
        (pl.col("fund_ticker") == fund)
        & (pl.col("as_of_date") == selection.as_of_date)
        & (pl.col("file_version") == selection.file_version)
        & (pl.col("source_id") == selection.source_id)
    )
    cache[selection] = rows
    return rows


def _concentration(rows: pl.DataFrame) -> tuple[int, float, float]:
    weights = _security_weights(rows)
    if weights.len() == 0:
        return 0, 0.0, 0.0
    top10 = float(weights.sort(descending=True).head(10).sum())
    hhi = float((weights**2).sum())
    return weights.len(), top10, hhi


def _security_weights(rows: pl.DataFrame) -> pl.Series:
    """Weights of security rows, exactly as :mod:`etfh.analytics` counts them."""
    if rows.is_empty():
        return pl.Series("weight", [], dtype=pl.Float64)
    non_security = rows["asset_class"].str.to_lowercase().is_in(_NON_SECURITY_CLASSES)
    return rows.filter(~non_security)["weight"]


def _turnover(previous: pl.DataFrame, current: pl.DataFrame) -> float:
    before = _keyed(previous).rename({"weight": "weight_before"})
    after = _keyed(current).rename({"weight": "weight_after"})
    joined = before.join(after, on="_key", how="full", coalesce=True).with_columns(
        pl.col("weight_before").fill_null(0.0),
        pl.col("weight_after").fill_null(0.0),
    )
    if joined.is_empty():
        return 0.0
    delta = joined["weight_after"] - joined["weight_before"]
    return 0.5 * float(delta.abs().sum())


def _keyed(rows: pl.DataFrame) -> pl.DataFrame:
    """Sum weights per security identifier after dropping non-security lines."""
    securities = _turnover_securities(rows)
    schema: dict[str, Any] = {"_key": pl.String, "weight": pl.Float64}
    if securities.is_empty():
        return pl.DataFrame(schema=schema)
    fallback = pl.concat_str(
        [pl.col("security_name"), pl.col("security_ticker"), pl.col("currency")],
        separator="|",
        ignore_nulls=True,
    )
    key = pl.coalesce([pl.col("security_id"), pl.lit("name:") + fallback])
    return (
        securities.with_columns(key.alias("_key"))
        .group_by("_key")
        .agg(pl.col("weight").sum().alias("weight"))
        .select(["_key", "weight"])
        .sort("_key")
    )


def _turnover_securities(rows: pl.DataFrame) -> pl.DataFrame:
    if rows.is_empty():
        return rows
    non_security = pl.col("asset_class").str.to_lowercase().is_in(_NON_SECURITY_CLASSES)
    for prefix in _NON_SECURITY_PREFIXES:
        non_security = non_security | (pl.col("security_id").fill_null("").str.starts_with(prefix))
    return rows.filter(~non_security)


def _overlap(rows_a: pl.DataFrame, rows_b: pl.DataFrame) -> tuple[float, int]:
    securities_a = _overlap_securities(rows_a)
    securities_b = _overlap_securities(rows_b)
    if securities_a.is_empty() or securities_b.is_empty():
        return 0.0, 0
    common = securities_a.join(securities_b, on="security_id", how="inner", suffix="_b")
    if common.is_empty():
        return 0.0, 0
    value = float(common.select(pl.min_horizontal("weight", "weight_b").sum()).item())
    return value, common.height


def _overlap_securities(rows: pl.DataFrame) -> pl.DataFrame:
    schema: dict[str, Any] = {"security_id": pl.String, "weight": pl.Float64}
    if rows.is_empty():
        return pl.DataFrame(schema=schema)
    securities = rows.filter(
        pl.col("security_id").is_not_null()
        & ~pl.col("security_id").str.starts_with("CASH:")
        & ~pl.col("security_id").str.starts_with("DERIV:")
    )
    if securities.is_empty():
        return pl.DataFrame(schema=schema)
    return (
        securities.group_by("security_id")
        .agg(pl.col("weight").sum().alias("weight"))
        .select(["security_id", "weight"])
    )
