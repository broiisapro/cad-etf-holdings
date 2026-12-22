"""``etfh event-study --plan`` and the live run that follows it, offline."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from etfh.cli import app
from etfh.http import PoliteClient
from etfh.prices import SyntheticPrices
from tests._events_helpers import D0, D1, K0, K1, holding, make_con, portfolio
from tests.conftest import FakeClock

runner = CliRunner()

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
KEY = "offline-test-key-never-printed"


class FakeApi:
    """Tiingo over a mock transport, priced by :class:`SyntheticPrices`."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, str, str]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        symbol = request.url.path.strip("/").split("/")[2]
        start = date.fromisoformat(request.url.params["startDate"])
        end = date.fromisoformat(request.url.params["endDate"])
        self.asked.append((symbol, start.isoformat(), end.isoformat()))
        closes = SyntheticPrices().daily_closes([symbol], start, end)
        return httpx.Response(
            200,
            json=[
                {"date": f"{day.isoformat()}T00:00:00.000Z", "adjClose": close}
                for _, day, close in closes.iter_rows()
            ],
        )


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> FakeApi:
    """Route every price request to a fake and pin the clock."""
    fake = FakeApi()
    clock = FakeClock()

    def polite() -> PoliteClient:
        return PoliteClient(
            client=httpx.Client(transport=httpx.MockTransport(fake.handler)),
            clock=clock.time,
            sleep=clock.sleep,
        )

    monkeypatch.setattr("etfh.prices.tiingo.PoliteClient", polite)
    monkeypatch.setattr("etfh.prices.tiingo._utc_now", lambda: NOW)
    monkeypatch.setattr("etfh.cli._utc_now", lambda: NOW)
    monkeypatch.setenv("ETFH_USER_AGENT", "cad-etf-holdings-tests (https://example.com)")
    monkeypatch.setenv("TIINGO_API_KEY", KEY)
    return fake


def _database(tmp_path: Path) -> Path:
    """Three additions: two with US tickers, one listed in Toronto only."""
    path = tmp_path / "etfh.duckdb"
    base = holding("TKR:XNAS:BASE", 0.90, ticker="BASE", exchange="XNAS")
    make_con(
        [
            portfolio("FUND", D0, K0, [base]),
            portfolio(
                "FUND",
                D1,
                K1,
                [
                    base,
                    holding("TKR:XNAS:AAA", 0.03, ticker="AAA", exchange="XNAS"),
                    holding("TKR:XNYS:BBB", 0.03, ticker="BBB", exchange="XNYS"),
                    holding("TKR:XTSE:NOPE", 0.04, ticker="NOPE", exchange="XTSE"),
                ],
            ),
        ],
        path=path,
    ).close()
    return path


def _arguments(tmp_path: Path, *extra: str) -> list[str]:
    return [
        "event-study",
        "--db",
        str(tmp_path / "etfh.duckdb"),
        "--raw",
        str(tmp_path / "raw"),
        "--out",
        str(tmp_path / "out"),
        "--figi-cache",
        str(tmp_path / "figi"),
        *extra,
    ]


def _budget_file(tmp_path: Path) -> Path:
    return tmp_path / ".etfh" / "price_budget.json"


def _use_this_hour(tmp_path: Path, requests: int) -> None:
    path = _budget_file(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"hour": NOW.strftime("%Y-%m-%dT%H"), "hour_requests": requests}),
        encoding="utf-8",
    )


def _planned(output: str) -> list[tuple[str, str, str]]:
    """``(symbol, start, end)`` of every listed request."""
    lines = output.split("requests, in fetch order:\n")[1].split("\nrequests: ")[0]
    rows = [line.split() for line in lines.splitlines()]
    return [(row[0], *row[1].split("..")) for row in rows]


def test_plan_lists_requests_without_network_key_or_writes(
    tmp_path: Path, api: FakeApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    _database(tmp_path)
    monkeypatch.delenv("TIINGO_API_KEY")
    result = runner.invoke(app, _arguments(tmp_path, "--plan"))
    assert result.exit_code == 0, result.output
    assert api.asked == []
    assert not (tmp_path / "raw").exists()
    assert not (tmp_path / "out").exists()
    assert not _budget_file(tmp_path).exists()
    assert "TIINGO_API_KEY not set" in result.output
    assert "2 of 3 event(s) resolved (2 by ticker" in result.output
    assert "unresolved securities (1): TKR:XTSE:NOPE" in result.output
    assert "`etfh build --openfigi` fills the cache" in result.output
    assert [row[0] for row in _planned(result.output)] == ["SPY", "AAA", "BBB"]
    assert {row[2] for row in _planned(result.output)} == {"2026-11-01"}
    assert "requests this hour: 0 + 3 / 50 (headroom 47)" in result.output
    assert "symbols this month: 0 + 3 / 500 (headroom 497)" in result.output
    assert "a run now can fetch 3" in result.output


def test_plan_shows_the_wait_when_the_hour_is_nearly_used(tmp_path: Path, api: FakeApi) -> None:
    _database(tmp_path)
    _use_this_hour(tmp_path, 49)
    result = runner.invoke(app, _arguments(tmp_path, "--plan"))
    assert result.exit_code == 0, result.output
    assert "requests this hour: 49 + 3 / 50 (over by 2)" in result.output
    assert "at least 2 run(s) over 1 day(s)" in result.output
    assert "a run now can fetch 1" in result.output
    assert KEY not in result.output


def test_plan_says_when_the_symbol_limit_means_waiting_a_month(
    tmp_path: Path, api: FakeApi
) -> None:
    _database(tmp_path)
    path = _budget_file(tmp_path)
    path.parent.mkdir(parents=True)
    used = [f"S{number}" for number in range(500)]
    path.write_text(
        json.dumps({"month": NOW.strftime("%Y-%m"), "month_symbols": used}), encoding="utf-8"
    )
    result = runner.invoke(app, _arguments(tmp_path, "--plan"))
    assert result.exit_code == 0, result.output
    assert "symbols this month: 500 + 3 / 500 (over by 3)" in result.output
    assert "waiting 1 calendar month(s) for the symbol limit" in result.output
    assert "a run now can fetch 0" in result.output


def test_plan_with_nothing_resolvable_requests_nothing(tmp_path: Path, api: FakeApi) -> None:
    make_con([], path=tmp_path / "etfh.duckdb").close()
    result = runner.invoke(app, _arguments(tmp_path, "--plan"))
    assert result.exit_code == 0, result.output
    assert "requests: none" in result.output
    assert api.asked == []


def test_live_run_fetches_exactly_the_plan_then_reuses_it(tmp_path: Path, api: FakeApi) -> None:
    _database(tmp_path)
    planned = _planned(runner.invoke(app, _arguments(tmp_path, "--plan")).output)

    first = runner.invoke(app, _arguments(tmp_path))
    assert first.exit_code == 0, first.output
    assert api.asked == planned
    assert "daily events 3: used 2" in first.output
    assert KEY not in first.output

    again = runner.invoke(app, _arguments(tmp_path))
    assert again.exit_code == 0, again.output
    assert api.asked == planned
    assert "3 already in the raw store, 0 to fetch" in again.output
    after = runner.invoke(app, _arguments(tmp_path, "--plan"))
    assert "nothing to fetch" in after.output


def test_live_run_stops_at_the_budget_and_resumes(
    tmp_path: Path, api: FakeApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    _database(tmp_path)
    _use_this_hour(tmp_path, 48)

    stopped = runner.invoke(app, _arguments(tmp_path))
    assert stopped.exit_code == 2, stopped.output
    assert [row[0] for row in api.asked] == ["SPY", "AAA"]
    assert "price budget exceeded: hourly requests" in stopped.output
    assert "2 of 3 planned request(s) are in the raw store, 1 left" in stopped.output
    assert not (tmp_path / "out").exists()
    assert "Traceback" not in stopped.output

    later = NOW + timedelta(hours=1)
    monkeypatch.setattr("etfh.prices.tiingo._utc_now", lambda: later)
    monkeypatch.setattr("etfh.cli._utc_now", lambda: later)
    resumed = runner.invoke(app, _arguments(tmp_path))
    assert resumed.exit_code == 0, resumed.output
    assert [row[0] for row in api.asked] == ["SPY", "AAA", "BBB"]
    assert (tmp_path / "out" / "summary.json").is_file()
