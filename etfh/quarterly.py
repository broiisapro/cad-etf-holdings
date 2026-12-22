"""When a quarterly disclosure is due, and the record of when it was last checked.

A quarterly disclosure changes four times a year, so asking every issuer for
every fund every day wastes requests and, at the recorded per-host intervals,
does not fit in a scheduled run. ``etfh collect`` polls a fund's quarterly
source only when it is **due**:

- the newest quarter-end the issuer should have published by now is the newest
  one at least :data:`PUBLICATION_LAG_DAYS` old;
- a fund is due when the raw store has no disclosure for that quarter-end (or a
  later one) and the issuer has not answered a check for it in the last
  :data:`RECHECK_DAYS` days.

The last-check dates live in ``<raw>/../.etfh/quarterly_checks.json``: next to
the raw store but never inside it, because they are command state and not
collected files. In the scheduled workflow that is the private data repository,
where ``ops/actions_collect.sh`` commits the file together with the raw files
(D77), so it survives between runs. Losing it is harmless: every fund without a
stored disclosure is simply due again.

Each fund/source pair records two dates. ``last_attempted`` moves on every
attempt and orders the queue (least recently attempted first), so a fund whose
host is down cannot block the others. ``last_checked`` moves only when the
issuer answered; a refused, rate-limited or unreachable request leaves the fund
due for the next run instead of hiding it for a week.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from etfh.backfill import quarter_ends
from etfh.parse.qpd_pdf import disclosure_as_of
from etfh.types import RawFile

__all__ = [
    "PUBLICATION_LAG_DAYS",
    "RECHECK_DAYS",
    "CheckLog",
    "CheckRecord",
    "check_log_path",
    "expected_quarter_end",
    "has_disclosure",
    "not_due_reason",
]

_LOGGER = logging.getLogger(__name__)

PUBLICATION_LAG_DAYS = 60
RECHECK_DAYS = 7

# A disclosure may be dated on the last business day of the quarter instead of
# the calendar quarter-end; the backfill allows the same slack.
_REPORT_TOLERANCE = timedelta(days=7)
_STATE_VERSION = 1


def expected_quarter_end(day: date) -> date:
    """The newest quarter-end whose disclosure should be published by ``day``."""
    # quarter_ends() looks strictly before the date it is given.
    return quarter_ends(1, day - timedelta(days=PUBLICATION_LAG_DAYS - 1))[0]


def _stated_date(raw: RawFile) -> date | None:
    if raw.as_of_hint is not None:
        return raw.as_of_hint
    try:
        return disclosure_as_of(raw)
    except Exception as exc:  # an unreadable stored file must not stop the run
        _LOGGER.info("cannot read the portfolio date of %s: %s", raw.path, exc)
        return None


def has_disclosure(raws: Iterable[RawFile], quarter_end: date) -> bool:
    """Whether ``raws`` hold a disclosure for ``quarter_end`` or a later quarter.

    ``raws`` are the stored files of one fund/source pair. The date is the one
    the document states, not the fetch date: an issuer that still serves last
    quarter's PDF has not published this quarter's. Files fetched before the
    quarter ended cannot cover it, so they are never opened.
    """
    earliest = quarter_end - _REPORT_TOLERANCE
    candidates = [
        raw for raw in raws if raw.ext.lower() == "pdf" and raw.fetched_at.date() >= earliest
    ]
    for raw in sorted(candidates, key=lambda raw: raw.fetched_at, reverse=True):
        stated = _stated_date(raw)
        if stated is not None and stated >= earliest:
            return True
    return False


@dataclass(frozen=True, slots=True)
class CheckRecord:
    """The last attempt and the last answered check of one fund/source pair."""

    last_attempted: date
    last_checked: date | None = None


def not_due_reason(raws: Sequence[RawFile], record: CheckRecord | None, day: date) -> str | None:
    """Why a fund's quarterly source is not due on ``day``, or None when it is."""
    quarter_end = expected_quarter_end(day)
    if has_disclosure(raws, quarter_end):
        return f"{quarter_end.isoformat()} disclosure stored"
    if record is None or record.last_checked is None:
        return None
    # A check made before the disclosure was expected says nothing about it.
    if record.last_checked < quarter_end + timedelta(days=PUBLICATION_LAG_DAYS):
        return None
    if (day - record.last_checked).days > RECHECK_DAYS:
        return None
    return (
        f"{quarter_end.isoformat()} disclosure not published yet, "
        f"last checked {record.last_checked.isoformat()}"
    )


def check_log_path(raw: Path) -> Path:
    """The last-check file that belongs to the raw store at ``raw``."""
    return Path(raw).expanduser().absolute().parent / ".etfh" / "quarterly_checks.json"


def _optional_date(value: object) -> date | None:
    return date.fromisoformat(value) if isinstance(value, str) else None


class CheckLog:
    """The last-check dates of every quarterly fund/source pair, on disk.

    :meth:`record` writes the file after every pair, so a run that is stopped
    half-way keeps the checks it made. An unreadable file is reported and
    treated as empty; it only decides what is polled first.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._records = self._load(path)

    @staticmethod
    def _load(path: Path) -> dict[str, CheckRecord]:
        records: dict[str, CheckRecord] = {}
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            for key, entry in payload["checks"].items():
                records[str(key)] = CheckRecord(
                    last_attempted=date.fromisoformat(entry["last_attempted"]),
                    last_checked=_optional_date(entry.get("last_checked")),
                )
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            _LOGGER.warning("ignoring unreadable quarterly check log %s: %s", path, exc)
            return {}
        return records

    @staticmethod
    def _key(source_id: str, fund_ticker: str) -> str:
        return f"{source_id}/{fund_ticker}"

    def get(self, source_id: str, fund_ticker: str) -> CheckRecord | None:
        return self._records.get(self._key(source_id, fund_ticker))

    def queue_key(self, source_id: str, fund_ticker: str) -> tuple[date, str, str]:
        """Sort key: never attempted first, then least recently attempted."""
        record = self.get(source_id, fund_ticker)
        attempted = record.last_attempted if record is not None else date.min
        return attempted, fund_ticker, source_id

    def record(self, source_id: str, fund_ticker: str, day: date, *, answered: bool) -> None:
        """Record an attempt on ``day``; dates never move backwards."""
        previous = self.get(source_id, fund_ticker)
        attempted = day if previous is None else max(day, previous.last_attempted)
        checked = previous.last_checked if previous is not None else None
        if answered:
            checked = day if checked is None else max(day, checked)
        self._records[self._key(source_id, fund_ticker)] = CheckRecord(attempted, checked)
        self._write()

    def _write(self) -> None:
        payload = {
            "version": _STATE_VERSION,
            "checks": {
                key: {
                    "last_attempted": record.last_attempted.isoformat(),
                    "last_checked": (
                        record.last_checked.isoformat() if record.last_checked is not None else None
                    ),
                }
                for key, record in sorted(self._records.items())
            },
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, name = tempfile.mkstemp(dir=self.path.parent, prefix=".quarterly_checks.")
        temp_path = Path(name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, indent=2) + "\n")
            os.replace(temp_path, self.path)
        except BaseException:
            temp_path.unlink(missing_ok=True)
            raise
