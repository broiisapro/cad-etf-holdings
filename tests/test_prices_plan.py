"""Price planning: merged ranges, budget windows, stored responses, resume."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import polars as pl
import pytest
from polars.testing import assert_frame_equal

from etfh.eventstudy import MAX_DAY0_LAG, price_needs, price_window, run_event_study
from etfh.http import PoliteClient
from etfh.prices import (
    BudgetExceededError,
    PlannedPrices,
    PriceBudget,
    PriceFetchError,
    PricePlan,
    PriceRequest,
    SyntheticPrices,
    TiingoPrices,
    build_plan,
    cached_status,
    closes_frame,
    merge_windows,
)
from etfh.prices.plan import MERGE_GAP_DAYS
from etfh.registry import load_sources
from tests.conftest import FakeClock
from tests.test_eventstudy import EVENT_SCHEMA
from tests.test_prices import CONFIG_DIR

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
YESTERDAY = date(2026, 11, 30)
START = date(2026, 10, 19)
END = date(2026, 10, 23)


def _budget(tmp_path: Path, **limits: int) -> PriceBudget:
    return PriceBudget(tmp_path / "budget.json", clock=lambda: NOW, **limits)


def _plan(
    needs: list[tuple[str, date, date]],
    budget: PriceBudget,
    *,
    cached: frozenset[str] = frozenset(),
    now: datetime = NOW,
) -> PricePlan:
    return build_plan(
        needs,
        benchmark="SPY",
        budget=budget,
        cache_status=lambda request: "data" if request.symbol in cached else None,
        now=now,
    )


def _needs(*symbols: str) -> list[tuple[str, date, date]]:
    return [(symbol, START, END) for symbol in symbols]


class TestRanges:
    def test_overlapping_and_nearby_windows_merge(self) -> None:
        windows = [
            (date(2026, 3, 3), date(2026, 3, 31)),
            (date(2026, 1, 1), date(2026, 1, 31)),
            (date(2026, 1, 15), date(2026, 2, 10)),
            (date(2026, 2, 20), date(2026, 2, 20)),
            (date(2026, 1, 20), date(2026, 1, 25)),
        ]
        assert merge_windows(windows) == [
            (date(2026, 1, 1), date(2026, 2, 20)),
            (date(2026, 3, 3), date(2026, 3, 31)),
        ]

    def test_separate_ranges_are_further_apart_than_the_study_reads_as_one_day(self) -> None:
        assert MERGE_GAP_DAYS == MAX_DAY0_LAG

    def test_the_benchmark_covers_every_symbols_windows_and_disjoint_ones_stay_apart(
        self, tmp_path: Path
    ) -> None:
        early = (date(2023, 1, 1), date(2023, 2, 1))
        late = (date(2026, 1, 1), date(2026, 2, 1))
        plan = _plan([("bbb", *late), ("AAA", *early)], _budget(tmp_path))
        assert plan.requests == (
            PriceRequest("SPY", *early),
            PriceRequest("SPY", *late),
            PriceRequest("AAA", *early),
            PriceRequest("BBB", *late),
        )

    def test_no_range_reaches_past_yesterday(self, tmp_path: Path) -> None:
        needs = [
            ("AAA", date(2026, 11, 1), date(2027, 1, 1)),
            ("LATER", date(2026, 12, 1), date(2027, 1, 1)),
        ]
        plan = _plan(needs, _budget(tmp_path))
        assert [(r.symbol, r.end) for r in plan.requests] == [
            ("SPY", YESTERDAY),
            ("AAA", YESTERDAY),
        ]

    def test_nothing_to_price_means_no_benchmark_request_either(self, tmp_path: Path) -> None:
        plan = _plan([], _budget(tmp_path))
        assert plan.requests == ()
        assert plan.schedule.runs == 0
        assert not (tmp_path / "budget.json").exists()


class TestSchedule:
    def test_everything_fits_in_one_run(self, tmp_path: Path) -> None:
        plan = _plan(_needs("AAA", "BBB"), _budget(tmp_path))
        assert (plan.schedule.next_run, plan.schedule.runs, plan.schedule.days) == (3, 1, 1)
        assert plan.new_month_symbols == 3

    def test_hour_and_day_limits_split_the_requests(self, tmp_path: Path) -> None:
        budget = _budget(tmp_path, per_hour=2, per_day=4)
        plan = _plan(_needs("A", "B", "C", "D", "E", "F", "G", "H"), budget)
        schedule = plan.schedule
        # 9 requests: hours of 2, days of 4.
        assert (schedule.next_run, schedule.runs, schedule.days) == (2, 5, 3)
        assert schedule.month_waits == 0

    def test_what_is_already_used_counts(self, tmp_path: Path) -> None:
        budget = _budget(tmp_path, per_hour=3)
        budget.consume(["X", "Y", "Z"])
        plan = _plan(_needs("AAA"), budget)
        assert plan.used.hour_requests == 3
        assert plan.schedule.next_run == 0
        assert plan.schedule.runs == 1

    def test_counted_symbols_go_first_and_new_ones_wait_for_next_month(
        self, tmp_path: Path
    ) -> None:
        budget = _budget(tmp_path, symbols_per_month=3)
        budget.consume(["ZZZ"])
        plan = _plan(_needs("AAA", "BBB", "ZZZ"), budget)
        assert [r.symbol for r in plan.requests] == ["SPY", "ZZZ", "AAA", "BBB"]
        assert plan.new_month_symbols == 3
        assert (plan.schedule.next_run, plan.schedule.month_waits) == (3, 1)

    def test_stored_requests_cost_nothing(self, tmp_path: Path) -> None:
        plan = _plan(_needs("AAA", "BBB"), _budget(tmp_path), cached=frozenset({"SPY", "AAA"}))
        assert [r.symbol for r in plan.pending] == ["BBB"]
        assert plan.new_month_symbols == 1
        assert plan.schedule.next_run == 1


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, date, date]] = []

    def daily_closes(self, symbols: Sequence[str], start: date, end: date) -> pl.DataFrame:
        self.calls.extend((symbol, start, end) for symbol in symbols)
        return closes_frame((symbol, start, 1.0) for symbol in symbols)


class TestPlannedPrices:
    def test_only_planned_ranges_are_asked_for_in_plan_order(self) -> None:
        inner = _Recorder()
        requests = [
            PriceRequest("SPY", START, END),
            PriceRequest("ZZZ", START, END),
            PriceRequest("AAA", START, END),
        ]
        source = PlannedPrices(requests, inner)
        frame = source.daily_closes(
            ["AAA", "SPY", "ZZZ", "UNLISTED"], date(2000, 1, 1), date(2099, 1, 1)
        )
        assert inner.calls == [(r.symbol, r.start, r.end) for r in requests]
        assert frame["symbol"].to_list() == ["AAA", "SPY", "ZZZ"]

    def test_no_planned_request_gives_an_empty_frame(self) -> None:
        inner = _Recorder()
        frame = PlannedPrices([], inner).daily_closes(["AAA"], START, END)
        assert frame.is_empty()
        assert inner.calls == []


def _events(*rows: tuple[str, date]) -> pl.DataFrame:
    return pl.DataFrame(
        [
            {
                "fund_ticker": "FUND",
                "security_id": f"TKR:XNYS:{symbol}",
                "security_name": symbol,
                "security_ticker": symbol,
                "exchange": "XNYS",
                "event_type": "add",
                "portfolio_date": known,
                "known_date": known,
                "weight_before": 0.0,
                "weight_after": 0.02,
                "delta": 0.02,
                "source_kind": "daily",
                "window_note": None,
            }
            for symbol, known in rows
        ],
        schema=EVENT_SCHEMA,
    )


def _ticker(_id: str | None, ticker: str | None, _exchange: str | None) -> str | None:
    return ticker


class TestStudyOverPlannedRanges:
    def test_needs_are_the_study_window_of_each_resolved_event(self) -> None:
        events = _events(("AAA", date(2026, 3, 2)), ("BBB", date(2026, 4, 1)))
        needs = price_needs(
            events, symbol_for=lambda i, t, e: None if t == "BBB" else _ticker(i, t, e)
        )
        assert needs == [("AAA", *price_window(date(2026, 3, 2)))]

    def test_events_years_apart_measure_the_same_as_on_an_unbroken_grid(
        self, tmp_path: Path
    ) -> None:
        events = _events(("AAA", date(2022, 3, 1)), ("BBB", date(2026, 3, 2)))
        plan = _plan(price_needs(events, symbol_for=_ticker), _budget(tmp_path))
        assert len([r for r in plan.requests if r.symbol == "SPY"]) == 2
        whole = run_event_study(events, SyntheticPrices(), symbol_for=_ticker)
        planned = run_event_study(
            events, PlannedPrices(plan.requests, SyntheticPrices()), symbol_for=_ticker
        )
        assert planned.summary["n_used"] == 2
        assert_frame_equal(planned.per_event, whole.per_event)
        assert_frame_equal(planned.car_by_day, whole.car_by_day)

    def test_the_step_across_a_gap_is_not_a_daily_return(self) -> None:
        def weekdays(first: date, last: date) -> list[date]:
            days = (first + timedelta(days=n) for n in range((last - first).days + 1))
            return [day for day in days if day.weekday() < 5]

        early = weekdays(date(2026, 1, 1), date(2026, 3, 31))
        late = weekdays(date(2026, 6, 1), date(2026, 8, 31))

        class Jump:
            def daily_closes(self, symbols: Sequence[str], start: date, end: date) -> pl.DataFrame:
                return closes_frame(
                    (symbol, day, 1000.0 if symbol == "AAA" and day in late else 100.0)
                    for symbol in symbols
                    for day in [*early, *late]
                )

        result = run_event_study(
            _events(("AAA", date(2026, 2, 16))), Jump(), symbol_for=_ticker, placebo=500
        )
        window = result.summary["placebo"]["windows"]["[-5,5]"]
        assert window["n_pseudo"] == 500
        assert window["sd_car"] == 0.0


class FakeApi:
    """Tiingo over a mock transport: one row per requested range end."""

    def __init__(
        self, *, not_found: frozenset[str] = frozenset(), empty: frozenset[str] = frozenset()
    ) -> None:
        self.not_found = not_found
        self.empty = empty
        self.asked: list[tuple[str, str, str]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        symbol = request.url.path.strip("/").split("/")[2]
        params = request.url.params
        self.asked.append((symbol, params["startDate"], params["endDate"]))
        if symbol in self.not_found:
            return httpx.Response(404, json={"detail": "Error: Ticker not found"})
        if symbol in self.empty:
            return httpx.Response(200, json=[])
        row: dict[str, Any] = {"date": f"{params['endDate']}T00:00:00.000Z", "adjClose": 10.0}
        return httpx.Response(200, json=[row])


def _tiingo(
    tmp_path: Path,
    fake_clock: FakeClock,
    handler: Any,
    *,
    now: datetime = NOW,
    budget: PriceBudget | None = None,
) -> TiingoPrices:
    return TiingoPrices(
        "offline-test-key",
        tmp_path / "raw",
        sources=load_sources(CONFIG_DIR / "sources.yaml"),
        budget=budget if budget is not None else _budget(tmp_path),
        client=PoliteClient(
            user_agent="cad-etf-holdings-tests (https://example.com)",
            client=httpx.Client(transport=httpx.MockTransport(handler)),
            clock=fake_clock.time,
            sleep=fake_clock.sleep,
        ),
        clock=lambda: now,
    )


def _status(tmp_path: Path, symbol: str, start: date, end: date) -> str | None:
    source = load_sources(CONFIG_DIR / "sources.yaml")["tiingo_prices"]
    return cached_status(tmp_path / "raw", source, symbol, start, end)


class TestStoredResponses:
    def test_status_of_a_stored_request(self, tmp_path: Path, fake_clock: FakeClock) -> None:
        api = FakeApi(not_found=frozenset({"GONE"}), empty=frozenset({"BARE"}))
        prices = _tiingo(tmp_path, fake_clock, api.handler)
        assert _status(tmp_path, "AAA", START, END) is None
        prices.daily_closes(["AAA", "GONE", "BARE"], START, END)
        assert _status(tmp_path, "AAA", START, END) == "data"
        assert _status(tmp_path, "GONE", START, END) == "no_data"
        assert _status(tmp_path, "BARE", START, END) == "no_data"
        assert _status(tmp_path, "AAA", START, END + timedelta(days=1)) is None

    def test_an_unknown_ticker_is_paid_for_once(
        self, tmp_path: Path, fake_clock: FakeClock
    ) -> None:
        api = FakeApi(not_found=frozenset({"GONE"}))
        prices = _tiingo(tmp_path, fake_clock, api.handler)
        assert prices.daily_closes(["GONE"], START, END).is_empty()
        assert prices.daily_closes(["GONE"], START, END).is_empty()
        assert len(api.asked) == 1

    def test_identical_answers_still_record_the_wider_range(
        self, tmp_path: Path, fake_clock: FakeClock
    ) -> None:
        api = FakeApi(empty=frozenset({"BARE"}))
        prices = _tiingo(tmp_path, fake_clock, api.handler)
        prices.daily_closes(["BARE"], START, END)
        wider = START - timedelta(days=30)
        prices.daily_closes(["BARE"], wider, END)
        prices.daily_closes(["BARE"], wider, END)
        assert len(api.asked) == 2

    def test_an_unchanged_answer_refetched_after_the_range_ended_is_kept(
        self, tmp_path: Path, fake_clock: FakeClock
    ) -> None:
        api = FakeApi(empty=frozenset({"BARE"}))
        during = datetime(2026, 10, 23, 12, 0, tzinfo=UTC)
        _tiingo(tmp_path, fake_clock, api.handler, now=during).daily_closes(["BARE"], START, END)
        later = _tiingo(tmp_path, fake_clock, api.handler)
        later.daily_closes(["BARE"], START, END)
        later.daily_closes(["BARE"], START, END)
        assert len(api.asked) == 2

    def test_a_response_does_not_answer_for_days_that_were_not_over(
        self, tmp_path: Path, fake_clock: FakeClock
    ) -> None:
        api = FakeApi()
        early = datetime(2026, 10, 21, 12, 0, tzinfo=UTC)
        _tiingo(tmp_path, fake_clock, api.handler, now=early).daily_closes(["AAA"], START, END)
        assert _status(tmp_path, "AAA", START, date(2026, 10, 20)) == "data"
        assert _status(tmp_path, "AAA", START, date(2026, 10, 21)) is None

    @pytest.mark.parametrize("status", [429, 500])
    def test_a_request_that_keeps_failing_is_a_fetch_error(
        self, tmp_path: Path, fake_clock: FakeClock, status: int
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(404 if request.url.path == "/robots.txt" else status)

        prices = _tiingo(tmp_path, fake_clock, handler)
        with pytest.raises(PriceFetchError, match="request failed"):
            prices.daily_closes(["AAA"], START, END)

    def test_a_run_stopped_by_the_budget_resumes_where_it_left_off(
        self, tmp_path: Path, fake_clock: FakeClock
    ) -> None:
        api = FakeApi()
        hours = [NOW, NOW + timedelta(hours=1)]
        requests = [PriceRequest(symbol, START, END) for symbol in ("SPY", "AAA", "BBB")]

        def run(now: datetime) -> pl.DataFrame:
            budget = PriceBudget(tmp_path / "budget.json", per_hour=2, clock=lambda: now)
            live = _tiingo(tmp_path, fake_clock, api.handler, now=now, budget=budget)
            return PlannedPrices(requests, live).daily_closes(["SPY", "AAA", "BBB"], START, END)

        with pytest.raises(BudgetExceededError):
            run(hours[0])
        assert [symbol for symbol, _, _ in api.asked] == ["SPY", "AAA"]
        frame = run(hours[1])
        assert [symbol for symbol, _, _ in api.asked] == ["SPY", "AAA", "BBB"]
        assert frame["symbol"].to_list() == ["AAA", "BBB", "SPY"]
