"""Plan the price requests of a live run before spending any of them (D84).

The plan is computed from the events alone plus two local reads, the raw store
and the budget file, so showing it costs nothing. A live run then asks its
source for exactly the planned ranges, in the planned order; what is already in
the raw store is read back without a request, which is how a run that stopped
at the budget resumes.

Ranges are merged per symbol when they overlap or nearly do
(:data:`MERGE_GAP_DAYS`), and never extend past yesterday (UTC): a later day is
not final, and a response that claimed to cover it would be reused after the
real prices appeared. A range that is still open therefore grows from one day to
the next and is then requested again.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Literal, Protocol

import polars as pl

from etfh.prices.budget import PriceBudget, PriceBudgetUsage
from etfh.prices.frames import closes_frame

__all__ = [
    "MERGE_GAP_DAYS",
    "BudgetSchedule",
    "PlannedPrices",
    "PricePlan",
    "PriceRequest",
    "build_plan",
    "merge_windows",
]

CacheStatus = Literal["data", "no_data"]

#: Ranges this many calendar days apart, or closer, are one request. It equals
#: the longest step the event study still reads as one day's return
#: (``eventstudy.MAX_DAY0_LAG``), so two separate ranges are never joined by one.
MERGE_GAP_DAYS = 10


@dataclass(frozen=True, slots=True)
class PriceRequest:
    """One request: the closes of ``symbol`` from ``start`` to ``end``."""

    symbol: str
    start: date
    end: date


@dataclass(frozen=True, slots=True)
class BudgetSchedule:
    """The fewest budget windows the pending requests fit into."""

    next_run: int  #: requests a run started now can make
    runs: int  #: runs, at most one per hourly window
    days: int
    months: int


@dataclass(frozen=True)
class PricePlan:
    """What a live run would fetch, and what the budget allows."""

    requests: tuple[PriceRequest, ...]  #: in fetch order, the benchmark first
    cached: dict[PriceRequest, CacheStatus]
    per_hour: int
    per_day: int
    symbols_per_month: int
    used: PriceBudgetUsage
    new_month_symbols: int  #: pending symbols not yet counted this month
    schedule: BudgetSchedule

    @property
    def pending(self) -> tuple[PriceRequest, ...]:
        """The requests the raw store cannot answer."""
        return tuple(request for request in self.requests if request not in self.cached)


def merge_windows(windows: Iterable[tuple[date, date]]) -> list[tuple[date, date]]:
    """Union of inclusive date ranges at most :data:`MERGE_GAP_DAYS` apart."""
    merged: list[tuple[date, date]] = []
    for start, end in sorted(windows):
        if merged and (start - merged[-1][1]).days <= MERGE_GAP_DAYS:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def build_plan(
    needs: Sequence[tuple[str, date, date]],
    *,
    benchmark: str,
    budget: PriceBudget,
    cache_status: Callable[[PriceRequest], CacheStatus | None],
    now: datetime,
) -> PricePlan:
    """Turn ``(symbol, start, end)`` needs into the requests of a live run.

    The benchmark is needed wherever any event is; with no needs at all nothing
    is requested, not even the benchmark. Symbols already counted this month
    come before new ones, so a run stopped by the monthly symbol limit has made
    every request it could.
    """
    benchmark = benchmark.strip().upper()
    windows: dict[str, list[tuple[date, date]]] = {}
    for symbol, start, end in needs:
        windows.setdefault(symbol.strip().upper(), []).append((start, end))
        if symbol.strip().upper() != benchmark:
            windows.setdefault(benchmark, []).append((start, end))

    last_day = now.astimezone(UTC).date() - timedelta(days=1)
    month_symbols = budget.month_symbols(now=now)
    requests = [
        PriceRequest(symbol, start, min(end, last_day))
        for symbol, ranges in windows.items()
        for start, end in merge_windows(ranges)
        if start <= last_day
    ]
    requests.sort(
        key=lambda request: (
            request.symbol != benchmark,
            request.symbol not in month_symbols,
            request.symbol,
            request.start,
        )
    )
    cached: dict[PriceRequest, CacheStatus] = {}
    for request in requests:
        status = cache_status(request)
        if status is not None:
            cached[request] = status
    pending = [request for request in requests if request not in cached]
    used = budget.usage(now=now)
    return PricePlan(
        requests=tuple(requests),
        cached=cached,
        per_hour=budget.per_hour,
        per_day=budget.per_day,
        symbols_per_month=budget.symbols_per_month,
        used=used,
        new_month_symbols=len({request.symbol for request in pending} - month_symbols),
        schedule=_schedule(pending, budget, used, month_symbols),
    )


def _schedule(
    pending: Sequence[PriceRequest],
    budget: PriceBudget,
    used: PriceBudgetUsage,
    month_symbols: frozenset[str],
) -> BudgetSchedule:
    """Replay the pending requests against the limits, waiting when one is hit."""
    hour, day, symbols = used.hour_requests, used.day_requests, set(month_symbols)
    run_id = day_id = month_id = 0
    runs: set[int] = set()
    days: set[int] = set()
    months: set[int] = set()
    next_run = 0
    for request in pending:
        if request.symbol not in symbols and len(symbols) >= budget.symbols_per_month:
            run_id, day_id, month_id = run_id + 1, day_id + 1, month_id + 1
            hour, day, symbols = 0, 0, set()
        elif day >= budget.per_day:
            run_id, day_id = run_id + 1, day_id + 1
            hour, day = 0, 0
        elif hour >= budget.per_hour:
            run_id += 1
            hour = 0
        symbols.add(request.symbol)
        hour, day = hour + 1, day + 1
        runs.add(run_id)
        days.add(day_id)
        months.add(month_id)
        if run_id == 0:
            next_run += 1
    return BudgetSchedule(next_run=next_run, runs=len(runs), days=len(days), months=len(months))


class _Closes(Protocol):
    def daily_closes(self, symbols: Sequence[str], start: date, end: date) -> pl.DataFrame: ...


class PlannedPrices:
    """A price source that asks ``source`` for the planned ranges and no others.

    The range a caller passes only filters the result. Requests are made in the
    plan's order, one symbol and range at a time, so whatever stops the run
    (the budget, a failed request) leaves every earlier response stored.
    """

    def __init__(self, requests: Sequence[PriceRequest], source: _Closes) -> None:
        self._requests = tuple(requests)
        self._source = source

    def daily_closes(self, symbols: Sequence[str], start: date, end: date) -> pl.DataFrame:
        wanted = {symbol.strip().upper() for symbol in symbols}
        frames = [
            self._source.daily_closes([request.symbol], request.start, request.end)
            for request in self._requests
            if request.symbol in wanted
        ]
        if not frames:
            return closes_frame([])
        return (
            pl.concat(frames).filter(pl.col("date").is_between(start, end)).sort(["symbol", "date"])
        )
