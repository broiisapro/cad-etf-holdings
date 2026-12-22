"""Tests for due-only quarterly polling and the collection time budget (#246)."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from typer.testing import CliRunner

from etfh.cli import app
from etfh.collect.registry import CollectError
from etfh.http import HTTPRetryError
from etfh.quarterly import (
    CheckLog,
    CheckRecord,
    check_log_path,
    expected_quarter_end,
    has_disclosure,
    not_due_reason,
)
from etfh.storage import RawStore
from etfh.types import RawFile

runner = CliRunner()

_Q3 = date(2026, 9, 30)
_DUE_FROM = date(2026, 11, 29)  # Q3 end + 60 days
_DAY = date(2026, 12, 22)


def _store_disclosure(
    store: RawStore,
    ticker: str,
    stated: date | None,
    *,
    fetched: date = date(2026, 12, 1),
    source_id: str = "fake_qpd",
) -> RawFile:
    return store.write(
        f"disclosure {ticker} {stated} {fetched}".encode(),
        source_id=source_id,
        issuer="fake",
        fund_ticker=ticker,
        url=f"https://example.test/{ticker}.pdf",
        fetched_at=datetime(fetched.year, fetched.month, fetched.day, 12, tzinfo=UTC),
        ext="pdf",
        as_of_hint=stated,
    )


# ---------------------------------------------------------------------------
# The due rule
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("day", "expected"),
    [
        (_DUE_FROM - timedelta(days=1), date(2026, 6, 30)),
        (_DUE_FROM, _Q3),
        (_DUE_FROM + timedelta(days=1), _Q3),
        (date(2027, 2, 28), _Q3),
        (date(2027, 3, 1), date(2026, 12, 31)),
    ],
)
def test_expected_quarter_end_moves_sixty_days_after_the_quarter(day: date, expected: date) -> None:
    assert expected_quarter_end(day) == expected


def test_a_stored_june_disclosure_is_enough_until_september_is_expected(tmp_path: Path) -> None:
    raws = [_store_disclosure(RawStore(tmp_path / "raw"), "AAA", date(2026, 6, 30))]
    assert not_due_reason(raws, None, _DUE_FROM - timedelta(days=1)) == (
        "2026-06-30 disclosure stored"
    )
    assert not_due_reason(raws, None, _DUE_FROM) is None


def test_a_missing_disclosure_is_rechecked_only_after_seven_days() -> None:
    record = CheckRecord(last_attempted=_DAY, last_checked=_DAY)
    for age in (0, 1, 7):
        reason = not_due_reason([], record, _DAY + timedelta(days=age))
        assert reason is not None
        assert "last checked 2026-12-22" in reason
    assert not_due_reason([], record, _DAY + timedelta(days=8)) is None


def test_a_check_from_before_the_disclosure_was_expected_does_not_count() -> None:
    early = CheckRecord(last_attempted=date(2026, 11, 28), last_checked=date(2026, 11, 28))
    assert not_due_reason([], early, _DUE_FROM) is None


def test_an_unanswered_attempt_leaves_the_fund_due() -> None:
    assert not_due_reason([], CheckRecord(last_attempted=_DAY), _DAY) is None


def test_the_stated_date_counts_not_the_fetch_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = RawStore(tmp_path / "raw")
    raw = _store_disclosure(store, "AAA", None)
    opened: list[Path] = []

    def stated(answer: date | None) -> Callable[[RawFile], date | None]:
        def read(raw: RawFile) -> date | None:
            opened.append(raw.path)
            return answer

        return read

    monkeypatch.setattr("etfh.quarterly.disclosure_as_of", stated(date(2026, 6, 30)))
    assert not has_disclosure([raw], _Q3)
    monkeypatch.setattr("etfh.quarterly.disclosure_as_of", stated(None))
    assert not has_disclosure([raw], _Q3)
    # The last business day of a quarter may be a few days before its end.
    monkeypatch.setattr("etfh.quarterly.disclosure_as_of", stated(date(2026, 9, 28)))
    assert has_disclosure([raw], _Q3)

    opened.clear()
    old = _store_disclosure(store, "AAA", None, fetched=date(2026, 8, 1))
    assert not has_disclosure([old], _Q3)
    assert opened == []  # fetched before the quarter ended, so never opened


def test_an_unreadable_stored_pdf_counts_as_missing(tmp_path: Path) -> None:
    raw = _store_disclosure(RawStore(tmp_path / "raw"), "AAA", None)
    assert not has_disclosure([raw], _Q3)


# ---------------------------------------------------------------------------
# The check log
# ---------------------------------------------------------------------------


def test_check_log_survives_a_reload_next_to_the_raw_store(tmp_path: Path) -> None:
    path = check_log_path(tmp_path / "data" / "raw")
    assert path == tmp_path / "data" / ".etfh" / "quarterly_checks.json"
    log = CheckLog(path)
    log.record("fake_qpd", "AAA", _DAY, answered=True)
    log.record("fake_qpd", "BBB", _DAY, answered=False)
    # A later run for an older date must not move the dates backwards.
    log.record("fake_qpd", "AAA", _DAY - timedelta(days=30), answered=True)

    reloaded = CheckLog(path)
    assert reloaded.get("fake_qpd", "AAA") == CheckRecord(_DAY, _DAY)
    assert reloaded.get("fake_qpd", "BBB") == CheckRecord(_DAY, None)
    assert reloaded.get("fake_qpd", "CCC") is None
    assert [entry.name for entry in path.parent.iterdir()] == ["quarterly_checks.json"]


@pytest.mark.parametrize("text", ["", "[]", '{"checks": {"a/b": {}}}', '{"checks": {"a/b": 1}}'])
def test_an_unreadable_check_log_is_treated_as_empty(tmp_path: Path, text: str) -> None:
    path = tmp_path / "quarterly_checks.json"
    path.write_text(text, encoding="utf-8")
    log = CheckLog(path)
    assert log.get("a", "b") is None
    log.record("a", "b", _DAY, answered=True)
    assert CheckLog(path).get("a", "b") == CheckRecord(_DAY, _DAY)


# ---------------------------------------------------------------------------
# etfh collect
# ---------------------------------------------------------------------------


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now


class _Collector:
    """Each fetch takes ``minutes`` on the fake clock and returns ``outcome``."""

    def __init__(self, clock: _Clock, minutes: float = 1.0) -> None:
        self.clock = clock
        self.minutes = minutes
        self.calls: list[str] = []
        self.errors: dict[str, Exception] = {}

    def fetch(self, fund: Any, day: date, client: Any, store: Any) -> list[RawFile]:
        self.calls.append(fund.ticker)
        self.clock.now += self.minutes * 60
        if fund.ticker in self.errors:
            raise self.errors[fund.ticker]
        return []


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr("etfh.cli.time", fake)
    monkeypatch.setenv("ETFH_USER_AGENT", "etfh-tests/1 (tests@example.com)")
    return fake


@pytest.fixture
def collector(clock: _Clock, monkeypatch: pytest.MonkeyPatch) -> _Collector:
    fake = _Collector(clock)
    monkeypatch.setattr("etfh.cli.collector_for", lambda source: fake)
    return fake


def _source(source_id: str, kind: str, decision: str = "allowed") -> dict[str, Any]:
    return {
        "id": source_id,
        "issuer": "fake",
        "kind": kind,
        "format": "csv" if kind == "daily_holdings" else "pdf",
        "url_patterns": ["https://example.test/<TICKER>"],
        "update_frequency": "daily" if kind == "daily_holdings" else "quarterly",
        "supported": True,
        "terms": {
            "url": "https://example.test/terms",
            "reviewer": "unit test",
            "reviewed_on": "2026-10-16",
            "decision": decision,
        },
    }


def _config(tmp_path: Path, funds: dict[str, str]) -> Path:
    config = tmp_path / "config"
    config.mkdir()
    sources = [
        _source("fake_daily", "daily_holdings"),
        _source("fake_qpd", "quarterly_disclosure"),
        _source("refused_qpd", "quarterly_disclosure", decision="not_allowed"),
    ]
    (config / "sources.yaml").write_text(yaml.safe_dump({"sources": sources}), encoding="utf-8")
    rows = [
        f"{ticker},fake,Fake {ticker},equity,{ids},XTSE," for ticker, ids in sorted(funds.items())
    ]
    (config / "funds.csv").write_text(
        "\n".join(["ticker,issuer,name,asset_class,source_ids,exchange,params", *rows]) + "\n",
        encoding="utf-8",
    )
    return config


def _collect(tmp_path: Path, config: Path, *args: str, day: date = _DAY) -> list[str]:
    result = runner.invoke(
        app,
        ["collect", "--date", day.isoformat(), "--raw", str(tmp_path / "raw")]
        + ["--config", str(config), *args],
    )
    assert result.exit_code == 0, result.output
    return result.output.strip().splitlines()


def test_a_quarterly_source_that_is_not_due_gets_one_line_and_no_request(
    tmp_path: Path, collector: _Collector
) -> None:
    config = _config(tmp_path, {"AAA": "fake_qpd", "BBB": "fake_qpd", "CCC": "refused_qpd"})
    _store_disclosure(RawStore(tmp_path / "raw"), "AAA", _Q3)
    assert _collect(tmp_path, config) == [
        "skipped: terms source=refused_qpd fund=CCC decision=not_allowed",
        "skipped: not due source=fake_qpd fund=AAA (2026-09-30 disclosure stored)",
        "unchanged source=fake_qpd fund=BBB",
        "quarterly: 1 checked, 0 unanswered, 0 left, 1 not due",
        "summary: source=fake_qpd attempted=1 new=0 unchanged=1 failed=0 skipped=1",
        "summary: source=refused_qpd attempted=0 new=0 unchanged=0 failed=0 skipped=1",
    ]
    assert collector.calls == ["BBB"]

    # The next day the still-missing disclosure is not asked for again ...
    collector.calls.clear()
    lines = _collect(tmp_path, config, day=_DAY + timedelta(days=1))
    assert "quarterly: 0 checked, 0 unanswered, 0 left, 2 not due" in lines
    assert collector.calls == []
    # ... but more than a week later it is.
    _collect(tmp_path, config, day=_DAY + timedelta(days=8))
    assert collector.calls == ["BBB"]


def test_kind_selects_the_pass_and_daily_comes_first(tmp_path: Path, collector: _Collector) -> None:
    config = _config(tmp_path, {"AAA": "fake_qpd;fake_daily", "BBB": "fake_daily"})
    assert _collect(tmp_path, config, "--kind", "daily") == [
        "unchanged source=fake_daily fund=AAA",
        "unchanged source=fake_daily fund=BBB",
        "summary: source=fake_daily attempted=2 new=0 unchanged=2 failed=0 skipped=0",
    ]
    assert not check_log_path(tmp_path / "raw").exists()
    assert _collect(tmp_path, config)[:3] == [
        "unchanged source=fake_daily fund=AAA",
        "unchanged source=fake_daily fund=BBB",
        "unchanged source=fake_qpd fund=AAA",
    ]
    assert _collect(tmp_path, config, "--kind", "quarterly", day=_DAY + timedelta(days=8)) == [
        "unchanged source=fake_qpd fund=AAA",
        "quarterly: 1 checked, 0 unanswered, 0 left, 0 not due",
        "summary: source=fake_qpd attempted=1 new=0 unchanged=1 failed=0 skipped=0",
    ]


def test_an_unknown_kind_is_a_usage_error(tmp_path: Path, collector: _Collector) -> None:
    result = runner.invoke(app, ["collect", "--kind", "weekly", "--raw", str(tmp_path / "raw")])
    assert result.exit_code == 2
    assert collector.calls == []


def test_the_budget_stops_before_the_next_fund_and_reports_the_rest(
    tmp_path: Path, collector: _Collector
) -> None:
    config = _config(tmp_path, {ticker: "fake_qpd" for ticker in ("AAA", "BBB", "CCC", "DDD")})
    lines = _collect(tmp_path, config, "--kind", "quarterly", "--max-minutes", "1.5")
    assert collector.calls == ["AAA", "BBB"]
    assert lines[-3:] == [
        "stopped: time budget of 1.5 min used up; 2 quarterly fund(s) left",
        "quarterly: 2 checked, 0 unanswered, 2 left, 0 not due",
        "summary: source=fake_qpd attempted=2 new=0 unchanged=2 failed=0 skipped=2",
    ]


def test_the_budget_also_stops_the_daily_pass(tmp_path: Path, collector: _Collector) -> None:
    config = _config(
        tmp_path, {"AAA": "fake_daily", "BBB": "fake_daily", "CCC": "fake_daily;fake_qpd"}
    )
    assert _collect(tmp_path, config, "--max-minutes", "1") == [
        "unchanged source=fake_daily fund=AAA",
        "stopped: time budget of 1 min used up; 2 daily fund(s) left",
        "stopped: time budget of 1 min used up; 1 quarterly fund(s) left",
        "quarterly: 0 checked, 0 unanswered, 1 left, 0 not due",
        "summary: source=fake_daily attempted=1 new=0 unchanged=1 failed=0 skipped=2",
        "summary: source=fake_qpd attempted=0 new=0 unchanged=0 failed=0 skipped=1",
    ]
    assert collector.calls == ["AAA"]


def test_successive_budgeted_runs_cover_every_fund_least_recently_checked_first(
    tmp_path: Path, collector: _Collector
) -> None:
    tickers = ("AAA", "BBB", "CCC", "DDD", "EEE")
    config = _config(tmp_path, {ticker: "fake_qpd" for ticker in tickers})
    for offset in range(3):
        _collect(tmp_path, config, "--max-minutes", "2", day=_DAY + timedelta(days=offset))
    assert collector.calls == ["AAA", "BBB", "CCC", "DDD", "EEE"]

    log = CheckLog(check_log_path(tmp_path / "raw"))
    for ticker, age in (("AAA", 1), ("BBB", 4), ("CCC", 2), ("DDD", 5), ("EEE", 3)):
        log.record("fake_qpd", ticker, _DAY + timedelta(days=20 - age), answered=True)
    collector.calls.clear()
    _collect(tmp_path, config, day=_DAY + timedelta(days=40))
    assert collector.calls == ["DDD", "BBB", "EEE", "CCC", "AAA"]


def test_an_unanswered_check_stays_due_but_goes_to_the_back(
    tmp_path: Path, collector: _Collector
) -> None:
    config = _config(tmp_path, {ticker: "fake_qpd" for ticker in ("AAA", "BBB", "CCC", "DDD")})
    refused = CollectError("fake_qpd", "AAA", "HTTP 429 for https://example.test/AAA")
    refused.__cause__ = HTTPRetryError("https://example.test/AAA", 429)
    collector.errors = {
        "AAA": refused,
        "BBB": httpx.ConnectTimeout("timed out"),
        # The issuer answered: the page simply lists no disclosure.
        "CCC": CollectError("fake_qpd", "CCC", "no disclosure link on the page"),
    }
    lines = _collect(tmp_path, config, "--max-minutes", "3")
    assert "error source=fake_qpd fund=BBB: ConnectTimeout: timed out" in lines
    assert lines[-2] == "quarterly: 1 checked, 2 unanswered, 1 left, 0 not due"
    assert collector.calls == ["AAA", "BBB", "CCC"]

    collector.calls.clear()
    _collect(tmp_path, config, day=_DAY + timedelta(days=1))
    assert collector.calls == ["DDD", "AAA", "BBB"]
    saved = json.loads(check_log_path(tmp_path / "raw").read_text(encoding="utf-8"))
    assert saved["checks"]["fake_qpd/AAA"] == {
        "last_attempted": "2026-12-23",
        "last_checked": None,
    }
