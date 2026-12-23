"""Per-fund weekly trend points for the digest (schema v2).

Each point is one week end: the fund's top-10 weight at that week's end cutoff
and its turnover for that week (``0.5 * sum(|delta weight|)`` between the
week-start and week-end snapshots), computed by
:func:`etfh.digest.compare.compare_week`, so every point equals what the digest
of that week reports. Quarterly lists are excluded as in the weekly comparison,
and weeks before the fund's first comparable portfolio are left out rather than
shown as zero. A week in which nothing new was published has zero turnover; a
week that ends with a stale portfolio (:func:`etfh.analytics.is_stale`) keeps its
point with both values null, so the series stops instead of repeating itself.

The series has at most :data:`etfh.digest.schema.TREND_WEEKS` points, the digest
week last. All values are aggregates (D79).
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import duckdb

from etfh.digest.compare import WeekComparison, compare_week
from etfh.digest.schema import TREND_WEEKS, round_value
from etfh.digest.window import iso_date, week_start

__all__ = ["trend_points"]


def trend_points(
    con: duckdb.DuckDBPyConnection,
    fund: str,
    week_end: date,
    current: WeekComparison | None = None,
    *,
    top_n: int = 10,
) -> list[dict[str, Any]]:
    """Weekly trend points for ``fund`` ending on ``week_end``, oldest first.

    ``current`` is the already computed comparison for ``week_end`` when the
    caller has one; without it the week is compared here, and an empty list is
    returned when the fund has no comparable portfolio.
    """
    points: list[dict[str, Any]] = []
    for offset in range(TREND_WEEKS - 1, 0, -1):
        end = week_end - timedelta(days=7 * offset)
        comparison = compare_week(con, fund, week_start(end), end, top_n=top_n)
        if comparison is not None:
            points.append(_point(end, comparison))
    if current is None:
        current = compare_week(con, fund, week_start(week_end), week_end, top_n=top_n)
    if current is not None:
        points.append(_point(week_end, current))
    return points


def _point(week_end: date, comparison: WeekComparison) -> dict[str, Any]:
    stale = comparison.stale_end
    return {
        "week_end": iso_date(week_end),
        "top10_weight": None if stale else round_value(comparison.top_weight_end),
        "turnover": None if stale else round_value(comparison.turnover),
    }
