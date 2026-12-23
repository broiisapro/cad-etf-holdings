"""Whether each source is still delivering, in one run and over time (issue #250).

Two questions, both answered with source ids, counts and dates only, never
holdings (D77, D79):

- **Within one collect run:** :class:`RunReport` tallies every fund/source pair
  and says when a source has refused :data:`REFUSAL_LIMIT` funds in a row with
  none answering, so the run stops asking it. Nothing is stored: the next run
  tries again. :class:`StatusWatch` supplies the HTTP status behind a failure.
  A refusal is never worked around (D104).
- **Across runs:** :func:`source_health` reads the raw store and marks a daily
  source stale once its newest data date is more than
  :data:`STALE_AFTER_BUSINESS_DAYS` business days old. Business days are
  Monday to Friday; the limit absorbs market holidays. A source that is not
  stale is partial when fewer than :data:`PARTIAL_BELOW_PERCENT` percent of its
  funds are that current (issue #261); a fund that never had a file does not
  count, because it has not stopped delivering.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

import httpx

from etfh.http import HTTPRetryError, PoliteClient
from etfh.registry import Fund, Source, funds_for_source, is_collectable
from etfh.types import RawFile, SourceKind

__all__ = [
    "PARTIAL_BELOW_PERCENT",
    "REFUSAL_LIMIT",
    "STALE_AFTER_BUSINESS_DAYS",
    "RunReport",
    "SourceHealth",
    "StatusWatch",
    "business_days_since",
    "health_lines",
    "health_markdown",
    "source_health",
]

REFUSAL_LIMIT = 3
STALE_AFTER_BUSINESS_DAYS = 5
PARTIAL_BELOW_PERCENT = 80
_REFUSAL_STATUSES = frozenset({403, 429})
_HEALTH_KINDS = (SourceKind.daily_holdings, SourceKind.fund_metrics, SourceKind.synthetic)


class StatusWatch:
    """Stands in for :class:`PoliteClient` and remembers how the last request ended.

    It only observes: every request goes to the wrapped client unchanged.
    """

    def __init__(self, client: PoliteClient) -> None:
        self._client = client
        self._last_status: int | None = None

    def get(self, url: str, **kwargs: Any) -> httpx.Response:
        self.reset()
        try:
            response = self._client.get(url, **kwargs)
        except HTTPRetryError as error:
            self._last_status = error.status_code
            raise
        self._last_status = response.status_code
        return response

    def reset(self) -> None:
        self._last_status = None

    @property
    def refused(self) -> bool:
        """True when the last request ended in a 403 or a given-up 429."""
        return self._last_status in _REFUSAL_STATUSES


@dataclass(slots=True)
class _Tally:
    attempted: int = 0
    new: int = 0
    unchanged: int = 0
    failed: int = 0
    skipped: int = 0
    refusals_in_a_row: int = 0
    announced: bool = False


class RunReport:
    """Per-source counts of one collect command."""

    def __init__(self) -> None:
        self._tallies: dict[str, _Tally] = {}

    def _tally(self, source_id: str) -> _Tally:
        return self._tallies.setdefault(source_id, _Tally())

    def answered(self, source_id: str, *, new: bool) -> None:
        """One fund answered: with a new file version, or with nothing new."""
        tally = self._tally(source_id)
        tally.attempted += 1
        tally.refusals_in_a_row = 0
        if new:
            tally.new += 1
        else:
            tally.unchanged += 1

    def failed(self, source_id: str, *, refused: bool) -> None:
        tally = self._tally(source_id)
        tally.attempted += 1
        tally.failed += 1
        tally.refusals_in_a_row = tally.refusals_in_a_row + 1 if refused else 0

    def skipped(self, source_id: str) -> None:
        self._tally(source_id).skipped += 1

    def is_refusing(self, source_id: str) -> bool:
        """True once the source refused enough funds in a row and none answered."""
        tally = self._tally(source_id)
        answered = tally.new + tally.unchanged
        return answered == 0 and tally.refusals_in_a_row >= REFUSAL_LIMIT

    def skip_refusing(self, source_id: str) -> str | None:
        """Count one fund left unasked; the line to log, only the first time."""
        tally = self._tally(source_id)
        tally.skipped += 1
        if tally.announced:
            return None
        tally.announced = True
        return f"skipped: source {source_id} refused {REFUSAL_LIMIT} funds in a row"

    def summary_lines(self) -> list[str]:
        return [
            f"summary: source={source_id} attempted={tally.attempted} new={tally.new} "
            f"unchanged={tally.unchanged} failed={tally.failed} skipped={tally.skipped}"
            for source_id, tally in sorted(self._tallies.items())
        ]


@dataclass(frozen=True, slots=True)
class SourceHealth:
    """How current one source is on a given day."""

    source_id: str
    newest: date | None
    age: int | None
    funds_current: int
    funds_seen: int
    """Funds with at least one file up to that day."""
    funds_total: int

    @property
    def stale(self) -> bool:
        return self.age is None or self.age > STALE_AFTER_BUSINESS_DAYS

    @property
    def partial(self) -> bool:
        """True when the source delivers, but for too few of its funds."""
        too_few = self.funds_current * 100 < self.funds_seen * PARTIAL_BELOW_PERCENT
        return not self.stale and too_few

    @property
    def status(self) -> str:
        if self.stale:
            return "stale"
        return "partial" if self.partial else "ok"


def business_days_since(newest: date, day: date) -> int:
    """Weekdays after ``newest`` up to and including ``day``."""
    return sum(
        (newest + timedelta(days=offset)).weekday() < 5
        for offset in range(1, (day - newest).days + 1)
    )


def _data_date(raw: RawFile) -> date:
    """The date the raw store files the version under (D20)."""
    return raw.as_of_hint if raw.as_of_hint is not None else raw.fetched_at.date()


def source_health(
    sources: Mapping[str, Source],
    funds: Sequence[Fund],
    raw_files: Sequence[RawFile],
    day: date,
    *,
    derived: Collection[str] = (),
) -> list[SourceHealth]:
    """The health of every daily source on ``day``, ordered by source id.

    A source is listed when it publishes daily, its terms allow collection and
    configured funds use it. ``derived`` names sources that fetch nothing of
    their own. Synthetic sources are never collected, so one is listed only
    when the store holds its files. Data dated after ``day`` is ignored.
    """
    report: list[SourceHealth] = []
    for source_id, source in sorted(sources.items()):
        if (
            source_id in derived
            or source.kind not in _HEALTH_KINDS
            or source.update_frequency != "daily"
            or not is_collectable(source)
        ):
            continue
        tickers = {fund.ticker for fund in funds_for_source(funds, source_id)}
        newest_by_fund: dict[str, date] = {}
        for raw in raw_files:
            if raw.source_id != source_id or raw.fund_ticker not in tickers:
                continue
            dated = _data_date(raw)
            if dated <= day:
                previous = newest_by_fund.get(raw.fund_ticker, dated)
                newest_by_fund[raw.fund_ticker] = max(previous, dated)
        if not tickers or (source.kind is SourceKind.synthetic and not newest_by_fund):
            continue
        newest = max(newest_by_fund.values(), default=None)
        report.append(
            SourceHealth(
                source_id=source_id,
                newest=newest,
                age=None if newest is None else business_days_since(newest, day),
                funds_current=sum(
                    business_days_since(dated, day) <= STALE_AFTER_BUSINESS_DAYS
                    for dated in newest_by_fund.values()
                ),
                funds_seen=len(newest_by_fund),
                funds_total=len(tickers),
            )
        )
    return report


def _cells(row: SourceHealth) -> tuple[str, str, str, str, str]:
    return (
        "none" if row.newest is None else row.newest.isoformat(),
        "none" if row.age is None else str(row.age),
        f"{row.funds_current}/{row.funds_total}",
        str(row.funds_total - row.funds_seen),
        row.status,
    )


def health_lines(rows: Sequence[SourceHealth]) -> list[str]:
    """One ``key=value`` line per source; ``ops/actions_collect.sh`` reads them."""
    lines = []
    for row in rows:
        newest, age, funds, never, status = _cells(row)
        lines.append(
            f"health: source={row.source_id} newest={newest} age_business_days={age} "
            f"funds_current={funds} funds_without_files={never} status={status}"
        )
    return lines


def health_markdown(rows: Sequence[SourceHealth], day: date) -> str:
    """The same report as a table for a job summary."""
    lines = [f"## Source health as of {day.isoformat()}", ""]
    if not rows:
        lines.append("No daily source to report.")
        return "\n".join(lines) + "\n"
    lines += [
        "| Source | Newest data date | Age (business days) | Funds current | No files | Status |",
        "| --- | --- | ---: | ---: | ---: | --- |",
    ]
    lines += [f"| {row.source_id} | {' | '.join(_cells(row))} |" for row in rows]
    lines += [
        "",
        f"A daily source is stale after {STALE_AFTER_BUSINESS_DAYS} business days "
        f"without newer data, and partial when fewer than {PARTIAL_BELOW_PERCENT} % of "
        "its funds are current (funds that never had a file do not count).",
    ]
    return "\n".join(lines) + "\n"
