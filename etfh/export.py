"""Derived-aggregates export (FR-1.12, D9).

Only aggregates leave this module: pairwise fund overlap, concentration
metrics, sector breakdowns and fund trend time series. No holdings rows,
security names, identifiers or individual security weights are ever written,
so the output can be shared even when a source's terms forbid redistributing
its holdings.

Every table carries a ``stale`` column (:func:`etfh.analytics.is_stale`): the row
then describes a portfolio too old to be current at the as-of date, and anything
summed or ranked across funds should leave it out.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from pathlib import Path

import duckdb
import polars as pl
from polars.datatypes import DataType, DataTypeClass

from etfh import analytics
from etfh.asof import cutoff_utc
from etfh.trends import fund_trends

__all__ = ["export_aggregates"]

_CONCENTRATION_SCHEMA: dict[str, DataTypeClass | DataType] = {
    "fund": pl.String,
    "as_of_date": pl.Date,
    "n_holdings": pl.Int64,
    "top10_weight": pl.Float64,
    "hhi": pl.Float64,
    "partial": pl.Boolean,
    "stale": pl.Boolean,
}

_BREAKDOWN_SCHEMA: dict[str, DataTypeClass | DataType] = {
    "fund": pl.String,
    "as_of_date": pl.Date,
    "sector": pl.String,
    "weight": pl.Float64,
    "stale": pl.Boolean,
}

_TRENDS_SCHEMA: dict[str, DataTypeClass | DataType] = {
    "fund": pl.String,
    "asof": pl.Date,
    "as_of_date": pl.Date,
    "n_holdings": pl.Int64,
    "top10_weight": pl.Float64,
    "hhi": pl.Float64,
    "turnover": pl.Float64,
    "partial": pl.Boolean,
    "stale": pl.Boolean,
}


def export_aggregates(
    con: duckdb.DuckDBPyConnection,
    out_dir: Path,
    *,
    asof: date,
    funds: Sequence[str] | None = None,
    trend_start: date | None = None,
) -> list[Path]:
    """Write the aggregate CSVs, including the fund trend series.

    Writes ``overlap_matrix.csv``, ``concentration.csv``,
    ``sector_breakdown.csv`` and ``trends.csv``. ``funds`` defaults to every
    fund in the database; the input order is kept in the overlap matrix, which
    carries both portfolio dates. The sector breakdown carries only the fund, the
    selected as-of date, the sector key, the sector's summed weight and the stale
    flag. ``trends.csv`` carries one row per fund
    and calendar as-of date from ``trend_start`` (default: the earliest
    portfolio date visible by ``asof``) through ``asof``, with the concentration
    metrics and turnover described in :mod:`etfh.trends`; partial lists stay
    flagged and are never mixed into turnover, and the figures of a stale row are
    empty.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    fund_list = list(funds) if funds is not None else analytics.funds_available(con)
    matrix = analytics.overlap_matrix(con, fund_list, asof)
    matrix_path = out_dir / "overlap_matrix.csv"
    matrix.write_csv(matrix_path)
    concentration_rows: list[dict[str, object]] = []
    breakdown_rows: list[dict[str, object]] = []
    for fund in fund_list:
        metrics = analytics.concentration(con, fund, asof)
        concentration_rows.append(
            {
                "fund": metrics.fund,
                "as_of_date": metrics.as_of_date,
                "n_holdings": metrics.n_holdings,
                "top10_weight": metrics.top10_weight,
                "hhi": metrics.hhi,
                "partial": metrics.partial,
                "stale": metrics.stale,
            }
        )
        for row in analytics.breakdown(con, fund, asof, "sector").iter_rows(named=True):
            breakdown_rows.append(
                {
                    "fund": fund,
                    "as_of_date": metrics.as_of_date,
                    "sector": row["key"],
                    "weight": row["weight"],
                    "stale": row["stale"],
                }
            )
    concentration = pl.DataFrame(concentration_rows, schema=_CONCENTRATION_SCHEMA)
    concentration_path = out_dir / "concentration.csv"
    concentration.write_csv(concentration_path)
    breakdown = pl.DataFrame(breakdown_rows, schema=_BREAKDOWN_SCHEMA)
    if breakdown.height:
        breakdown = breakdown.sort(["fund", "weight"], descending=[False, True])
    breakdown_path = out_dir / "sector_breakdown.csv"
    breakdown.write_csv(breakdown_path)
    trends_path = out_dir / "trends.csv"
    _export_trends(con, trends_path, asof, fund_list, trend_start)
    return [matrix_path, concentration_path, breakdown_path, trends_path]


def _trend_start(con: duckdb.DuckDBPyConnection, asof: date) -> date | None:
    row = con.execute(
        "SELECT min(as_of_date) FROM holdings WHERE known_at < ?",
        [cutoff_utc(asof)],
    ).fetchone()
    if row is None or row[0] is None:
        return None
    value = row[0]
    return value if isinstance(value, date) else None


def _export_trends(
    con: duckdb.DuckDBPyConnection,
    path: Path,
    asof: date,
    funds: Sequence[str],
    trend_start: date | None,
) -> None:
    start = trend_start if trend_start is not None else _trend_start(con, asof)
    if start is None or start > asof:
        pl.DataFrame(schema=_TRENDS_SCHEMA).write_csv(path)
        return
    rows: list[dict[str, object]] = []
    for fund in funds:
        series = fund_trends(con, fund, start, asof)
        for row in series.iter_rows(named=True):
            rows.append(
                {
                    "fund": fund,
                    "asof": row["asof"],
                    "as_of_date": row["as_of_date"],
                    "n_holdings": row["n_holdings"],
                    "top10_weight": row["top10_weight"],
                    "hhi": row["hhi"],
                    "turnover": row["turnover"],
                    "partial": row["partial"],
                    "stale": row["stale"],
                }
            )
    trends = pl.DataFrame(rows, schema=_TRENDS_SCHEMA)
    if trends.height:
        trends = trends.sort(["fund", "asof"])
    trends.write_csv(path)
