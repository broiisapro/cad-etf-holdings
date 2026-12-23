"""The "Owners" tab: who holds a security across tracked funds, over time.

Every number comes from :mod:`etfh.ownership`, which applies the point-in-time
rule (only versions known before the as-of cutoff) and keeps top-holdings-only
lists separate from complete daily portfolios (D7, D52). The table builders
and small view helpers here are pure functions over those results, so they can
be tested without a Streamlit runtime, and all numbers use the shared
formatting helpers in :mod:`etfh.dashboard.format`.

This is an internal research view; the public demo only ever builds the
synthetic fixture store (D62), so it can never show real issuer holdings.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, cast

import polars as pl
from polars.datatypes import DataType, DataTypeClass

from etfh.dashboard.format import MISSING, format_amount, format_count, format_number, percent

__all__ = [
    "DEFAULT_WINDOW",
    "OWNERS_WINDOWS",
    "OwnerTotals",
    "history_table",
    "owner_totals",
    "owners_table",
    "window_start",
]

OWNERS_WINDOWS: dict[str, int] = {
    "Last 7 days": 7,
    "Last 30 days": 30,
    "Last 90 days": 90,
}
"""History windows offered by the Owners tab, measured backwards from the as-of date."""

DEFAULT_WINDOW = "Last 7 days"

_OWNERS_SCHEMA: dict[str, DataTypeClass | DataType] = {
    "Fund": pl.String,
    "As of": pl.String,
    "Weight": pl.String,
    "AUM": pl.String,
    "Value": pl.String,
    "Source": pl.String,
    "Coverage": pl.String,
}

_HISTORY_SCHEMA: dict[str, DataTypeClass | DataType] = {
    "As of": pl.String,
    "Funds": pl.String,
    "Total weight": pl.String,
    "Funds with value": pl.String,
    "Total value": pl.String,
    "Partial funds": pl.String,
    "Partial weight": pl.String,
    "Stale funds": pl.String,
}

_BASE_HISTORY_COLUMNS = ("As of", "Funds", "Total weight", "Funds with value", "Total value")
_PARTIAL_HISTORY_COLUMNS = ("Partial funds", "Partial weight")


@dataclass(frozen=True, slots=True)
class OwnerTotals:
    """Complete-owner totals of one snapshot, formatted the same way everywhere."""

    n_funds: int
    weight: float
    value: float | None
    n_funds_with_value: int
    currency: str | None

    @property
    def funds_label(self) -> str:
        """Owning-fund count with thousands separators."""
        return format_count(self.n_funds)

    @property
    def weight_label(self) -> str:
        """Combined weight as a percentage."""
        return percent(self.weight)

    @property
    def value_label(self) -> str:
        """Combined value with its currency when every contributing fund agrees."""
        if self.value is None:
            return MISSING
        if self.currency is not None:
            return format_amount(self.value, self.currency)
        return f"{format_number(self.value, 0)} (mixed currencies)"


def window_start(asof: date, days: int) -> date:
    """First date of a history window ending on ``asof``."""
    return asof - timedelta(days=days)


def _number(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    return float(cast(float, value))


def _coverage(partial: bool) -> str:
    return "Top holdings only" if partial else "Full portfolio"


def owners_table(frame: pl.DataFrame) -> pl.DataFrame:
    """One row per owner with display names and the shared formatting rules."""
    rows: list[dict[str, Any]] = []
    for row in frame.iter_rows(named=True):
        currency = None if row["currency"] is None else str(row["currency"])
        partial = bool(row["partial"])
        rows.append(
            {
                "Fund": str(row["fund"]),
                "As of": cast(date, row["as_of_date"]).isoformat(),
                "Weight": percent(_number(row["weight"])),
                "AUM": format_amount(_number(row["aum"]), currency),
                "Value": format_amount(_number(row["value"]), currency),
                "Source": str(row["source_id"]),
                "Coverage": _coverage(partial),
            }
        )
    return pl.DataFrame(rows, schema=_OWNERS_SCHEMA)


def owner_totals(frame: pl.DataFrame) -> OwnerTotals:
    """Sum the current complete-owner rows of one snapshot (never partial or stale ones)."""
    if frame.is_empty():
        return OwnerTotals(
            n_funds=0,
            weight=0.0,
            value=None,
            n_funds_with_value=0,
            currency=None,
        )
    weights = [float(value) for value in frame["weight"].to_list()]
    valued = frame.filter(pl.col("value").is_not_null())
    if valued.is_empty():
        return OwnerTotals(
            n_funds=frame.height,
            weight=sum(weights),
            value=None,
            n_funds_with_value=0,
            currency=None,
        )
    values = [float(value) for value in valued["value"].to_list()]
    currencies = sorted({str(value) for value in valued["currency"].to_list() if value is not None})
    return OwnerTotals(
        n_funds=frame.height,
        weight=sum(weights),
        value=sum(values),
        n_funds_with_value=valued.height,
        currency=currencies[0] if len(currencies) == 1 else None,
    )


def history_table(frame: pl.DataFrame, *, include_partial: bool = False) -> pl.DataFrame:
    """Daily ownership summary; partial columns appear only when requested.

    ``Stale funds`` names the funds left out of a day's totals and appears only
    when there is one in the window.
    """
    show_stale = bool(frame["stale_funds"].list.len().sum())
    rows: list[dict[str, Any]] = []
    for row in frame.iter_rows(named=True):
        entry: dict[str, Any] = {
            "As of": cast(date, row["asof"]).isoformat(),
            "Funds": format_count(int(row["n_funds"])),
            "Total weight": percent(_number(row["total_weight"])),
            "Funds with value": format_count(int(row["n_funds_with_value"])),
            "Total value": format_number(_number(row["total_value"]), 2),
        }
        if include_partial:
            entry["Partial funds"] = format_count(int(row["n_partial_funds"]))
            entry["Partial weight"] = percent(_number(row["partial_weight"]))
        if show_stale:
            entry["Stale funds"] = ", ".join(row["stale_funds"]) or MISSING
        rows.append(entry)
    columns = (
        _BASE_HISTORY_COLUMNS + _PARTIAL_HISTORY_COLUMNS
        if include_partial
        else _BASE_HISTORY_COLUMNS
    ) + (("Stale funds",) if show_stale else ())
    schema = {name: _HISTORY_SCHEMA[name] for name in columns}
    return pl.DataFrame(rows, schema=schema)
