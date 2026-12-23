"""The "Trends" tab: concentration, turnover and pair overlap over time.

Every series comes from :mod:`etfh.trends`, which applies the as-of rule for
each calendar date and never mixes top-holdings-only lists into daily turnover
or complete overlap trends (D7, D52). The table builders and latest-point
helpers are pure functions so the tab can be tested without a Streamlit
runtime, and every number uses :mod:`etfh.dashboard.format`.

The tab runs on whatever database the app opened; the public demo builds the
committed synthetic store only (D62), so it shows synthetic data only.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any, cast

import polars as pl
from polars.datatypes import DataType, DataTypeClass

from etfh.dashboard.format import format_count, format_number, percent

__all__ = [
    "DEFAULT_WINDOW",
    "TRENDS_WINDOWS",
    "FundTrendPoint",
    "PairTrendPoint",
    "fund_trends_table",
    "latest_fund_point",
    "latest_pair_point",
    "pair_trends_table",
]

TRENDS_WINDOWS: dict[str, int] = {
    "Last 30 days": 30,
    "Last 90 days": 90,
    "Last 365 days": 365,
}
"""History windows offered by the Trends tab, measured backwards from the as-of date."""

DEFAULT_WINDOW = "Last 30 days"

_FUND_SCHEMA: dict[str, DataTypeClass | DataType] = {
    "As of": pl.String,
    "Portfolio date": pl.String,
    "Holdings": pl.String,
    "Top 10 weight": pl.String,
    "HHI": pl.String,
    "Turnover": pl.String,
    "Coverage": pl.String,
}

_PAIR_SCHEMA: dict[str, DataTypeClass | DataType] = {
    "As of": pl.String,
    "Portfolio date A": pl.String,
    "Portfolio date B": pl.String,
    "Overlap": pl.String,
    "Common holdings": pl.String,
    "Coverage": pl.String,
}


@dataclass(frozen=True, slots=True)
class FundTrendPoint:
    """The latest current row of a fund's concentration and turnover series."""

    asof: date
    as_of_date: date
    n_holdings: int
    top10_weight: float
    hhi: float
    turnover: float | None
    partial: bool


@dataclass(frozen=True, slots=True)
class PairTrendPoint:
    """The latest current row of a pair's overlap series."""

    asof: date
    as_of_date_a: date
    as_of_date_b: date
    overlap: float
    n_common: int
    partial: bool


def _coverage(row: dict[str, Any]) -> str:
    label = "Top holdings only" if row["partial"] else "Full portfolio"
    return f"{label} (stale)" if row["stale"] else label


def _optional_count(value: object) -> int | None:
    return None if value is None else int(cast(int, value))


def _optional_number(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    return float(cast(float, value))


def latest_fund_point(frame: pl.DataFrame) -> FundTrendPoint | None:
    """The last row of ``fund_trends`` output that is not stale, or ``None``."""
    current = [row for row in frame.iter_rows(named=True) if not row["stale"]]
    if not current:
        return None
    row = current[-1]
    return FundTrendPoint(
        asof=cast(date, row["asof"]),
        as_of_date=cast(date, row["as_of_date"]),
        n_holdings=int(row["n_holdings"]),
        top10_weight=float(row["top10_weight"]),
        hhi=float(row["hhi"]),
        turnover=_optional_number(row["turnover"]),
        partial=bool(row["partial"]),
    )


def latest_pair_point(frame: pl.DataFrame) -> PairTrendPoint | None:
    """The last row of ``pair_trends`` output that is not stale, or ``None``."""
    current = [row for row in frame.iter_rows(named=True) if not row["stale"]]
    if not current:
        return None
    row = current[-1]
    return PairTrendPoint(
        asof=cast(date, row["asof"]),
        as_of_date_a=cast(date, row["as_of_date_a"]),
        as_of_date_b=cast(date, row["as_of_date_b"]),
        overlap=float(row["overlap"]),
        n_common=int(row["n_common"]),
        partial=bool(row["partial"]),
    )


def fund_trends_table(frame: pl.DataFrame) -> pl.DataFrame:
    """One row per as-of date with concentration, turnover and coverage labels."""
    rows: list[dict[str, Any]] = []
    for row in frame.iter_rows(named=True):
        rows.append(
            {
                "As of": cast(date, row["asof"]).isoformat(),
                "Portfolio date": cast(date, row["as_of_date"]).isoformat(),
                "Holdings": format_count(_optional_count(row["n_holdings"])),
                "Top 10 weight": percent(_optional_number(row["top10_weight"])),
                "HHI": format_number(_optional_number(row["hhi"]), 4),
                "Turnover": percent(_optional_number(row["turnover"])),
                "Coverage": _coverage(row),
            }
        )
    return pl.DataFrame(rows, schema=_FUND_SCHEMA)


def pair_trends_table(frame: pl.DataFrame) -> pl.DataFrame:
    """One row per as-of date with the pair's overlap and common-holding count."""
    rows: list[dict[str, Any]] = []
    for row in frame.iter_rows(named=True):
        rows.append(
            {
                "As of": cast(date, row["asof"]).isoformat(),
                "Portfolio date A": cast(date, row["as_of_date_a"]).isoformat(),
                "Portfolio date B": cast(date, row["as_of_date_b"]).isoformat(),
                "Overlap": percent(_optional_number(row["overlap"])),
                "Common holdings": format_count(_optional_count(row["n_common"])),
                "Coverage": _coverage(row),
            }
        )
    return pl.DataFrame(rows, schema=_PAIR_SCHEMA)
