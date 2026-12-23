"""A source that stops delivering is noticed and not hammered (issue #250).

The collect tests run the real collectors and :class:`PoliteClient` over a fake
transport into a temporary raw store; nothing reaches an issuer. Every fund is
fictional.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import pytest
import yaml
from typer.testing import CliRunner

from etfh.cli import app
from etfh.http import PoliteClient
from etfh.quarterly import check_log_path
from etfh.registry import Fund, Source, load_funds, load_sources
from etfh.source_health import RunReport, business_days_since, health_lines, source_health
from etfh.storage import RawStore
from tests.conftest import FakeClock

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = REPO_ROOT / "config"
RAW_SYNTHETIC = REPO_ROOT / "tests" / "fixtures" / "raw_synthetic"
USER_AGENT = "etfh-tests/1 (tests@example.com)"
_DAY = "2026-12-22"
_TICKERS = ("PRPA", "PRPB", "PRPC", "PRPD", "PRPE")

runner = CliRunner()

Handler = Callable[[httpx.Request], httpx.Response]


def _config(tmp_path: Path, source_id: str = "purpose_daily") -> Path:
    """A config holding one real source record and five fictional funds."""
    entries = yaml.safe_load((CONFIG_DIR / "sources.yaml").read_text(encoding="utf-8"))["sources"]
    config = tmp_path / "config"
    config.mkdir(exist_ok=True)
    (config / "sources.yaml").write_text(
        yaml.safe_dump({"sources": [e for e in entries if e["id"] == source_id]}),
        encoding="utf-8",
    )
    rows = [
        f"{ticker},purpose,Fictional {ticker},equity,{source_id},XTSE,purpose_slug={ticker.lower()}"
        for ticker in _TICKERS
    ]
    (config / "funds.csv").write_text(
        "\n".join(["ticker,issuer,name,asset_class,source_ids,exchange,params", *rows]) + "\n",
        encoding="utf-8",
    )
    return config


class _Site:
    """A fake issuer site: ``answer`` decides per fund slug; robots.txt is absent."""

    def __init__(self, answer: Callable[[str], httpx.Response]) -> None:
        self.answer = answer
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        self.requests.append(request)
        return self.answer(request.url.path.rsplit("/", 1)[-1])

    @property
    def funds_asked(self) -> list[str]:
        return list(dict.fromkeys(r.url.path.rsplit("/", 1)[-1].upper() for r in self.requests))


def _serve(monkeypatch: pytest.MonkeyPatch, handler: Handler) -> None:
    clock = FakeClock()

    def client() -> PoliteClient:
        return PoliteClient(
            user_agent=USER_AGENT,
            client=httpx.Client(transport=httpx.MockTransport(handler)),
            clock=clock.time,
            sleep=clock.sleep,
        )

    monkeypatch.setattr("etfh.cli.PoliteClient", client)


def _document(slug: str) -> httpx.Response:
    return httpx.Response(200, json={"portfolio": {"dt": "2026-12-21"}, "slug": slug})


def _checkpoint_page(slug: str) -> httpx.Response:
    return httpx.Response(429, text="<html>Security checkpoint</html>")


def _collect(tmp_path: Path, config: Path, *args: str) -> list[str]:
    result = runner.invoke(
        app,
        ["collect", "--date", _DAY, "--raw", str(tmp_path / "raw"), "--config", str(config), *args],
    )
    assert result.exit_code == 0, result.output
    return result.output.strip().splitlines()


def _summary(
    source_id: str, attempted: int, new: int, unchanged: int, failed: int, left: int
) -> str:
    return (
        f"summary: source={source_id} attempted={attempted} new={new} "
        f"unchanged={unchanged} failed={failed} skipped={left}"
    )


# ---------------------------------------------------------------------------
# Stop early, politely
# ---------------------------------------------------------------------------


def test_three_refused_funds_end_the_source_for_this_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = _Site(_checkpoint_page)
    _serve(monkeypatch, site)

    lines = _collect(tmp_path, _config(tmp_path))

    assert site.funds_asked == ["PRPA", "PRPB", "PRPC"]
    assert len(site.requests) == 12  # the client's four attempts, then nothing more
    assert lines.count("skipped: source purpose_daily refused 3 funds in a row") == 1
    assert [line.split(":")[0] for line in lines[:3]] == [
        f"error source=purpose_daily fund={ticker}" for ticker in ("PRPA", "PRPB", "PRPC")
    ]
    assert lines[-1] == _summary("purpose_daily", 3, 0, 0, 3, 2)
    assert {request.headers["user-agent"] for request in site.requests} == {USER_AGENT}
    assert not any("cookie" in request.headers for request in site.requests)


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(403, text="Access Denied"),
        httpx.Response(429, headers={"Retry-After": "3600"}),
    ],
    ids=["forbidden", "retry-after-beyond-the-cap"],
)
def test_a_refusal_that_is_not_retried_counts_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: httpx.Response
) -> None:
    site = _Site(lambda slug: answer)
    _serve(monkeypatch, site)

    lines = _collect(tmp_path, _config(tmp_path))

    assert len(site.requests) == 3
    assert "skipped: source purpose_daily refused 3 funds in a row" in lines


def test_the_next_run_asks_again_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    _serve(monkeypatch, _Site(_checkpoint_page))
    _collect(tmp_path, config)

    site = _Site(_document)
    _serve(monkeypatch, site)
    lines = _collect(tmp_path, config)

    assert site.funds_asked == list(_TICKERS)
    assert lines[-1] == _summary("purpose_daily", 5, 5, 0, 0, 0)


@pytest.mark.parametrize("healthy", ["document", "not-modified"])
def test_one_healthy_answer_keeps_the_source_in_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, healthy: str
) -> None:
    def answer(slug: str) -> httpx.Response:
        if slug != "prpa":
            return _checkpoint_page(slug)
        return _document(slug) if healthy == "document" else httpx.Response(304)

    site = _Site(answer)
    _serve(monkeypatch, site)

    lines = _collect(tmp_path, _config(tmp_path))

    assert site.funds_asked == list(_TICKERS)
    new, unchanged = (1, 0) if healthy == "document" else (0, 1)
    assert lines[-1] == _summary("purpose_daily", 5, new, unchanged, 4, 0)


def test_another_kind_of_failure_breaks_the_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def answer(slug: str) -> httpx.Response:
        return httpx.Response(500) if slug == "prpc" else httpx.Response(403)

    site = _Site(answer)
    _serve(monkeypatch, site)

    lines = _collect(tmp_path, _config(tmp_path))

    assert site.funds_asked == list(_TICKERS)
    assert not any(line.startswith("skipped: source") for line in lines)


def test_the_same_bytes_again_are_not_counted_as_new(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    _serve(monkeypatch, _Site(_document))
    _collect(tmp_path, config)

    assert _collect(tmp_path, config)[-1] == _summary("purpose_daily", 5, 0, 5, 0, 0)


def test_a_fund_left_unasked_stays_due_in_the_quarterly_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = _Site(_checkpoint_page)
    _serve(monkeypatch, site)

    lines = _collect(tmp_path, _config(tmp_path, "purpose_qpd"), "--kind", "quarterly")

    assert "skipped: source purpose_qpd refused 3 funds in a row" in lines
    assert lines[-2] == "quarterly: 0 checked, 3 unanswered, 2 left, 0 not due"
    assert lines[-1] == _summary("purpose_qpd", 3, 0, 0, 3, 2)
    saved = json.loads(check_log_path(tmp_path / "raw").read_text(encoding="utf-8"))
    assert sorted(saved["checks"]) == [f"purpose_qpd/{ticker}" for ticker in _TICKERS[:3]]


def test_run_report_needs_three_in_a_row_and_no_answer() -> None:
    report = RunReport()
    for _ in range(2):
        report.failed("a", refused=True)
    assert not report.is_refusing("a")
    report.failed("a", refused=True)
    assert report.is_refusing("a")

    report.answered("b", new=False)
    for _ in range(3):
        report.failed("b", refused=True)
    assert not report.is_refusing("b")


# ---------------------------------------------------------------------------
# Freshness
# ---------------------------------------------------------------------------


def _sources() -> dict[str, Source]:
    return load_sources(CONFIG_DIR / "sources.yaml")


def _funds(tmp_path: Path, source_id: str = "purpose_daily") -> list[Fund]:
    return load_funds(_config(tmp_path, source_id) / "funds.csv", _sources())


def _store(raw: Path, ticker: str, day: str, source_id: str = "purpose_daily") -> None:
    RawStore(raw).write(
        f"{source_id} {ticker} {day}".encode(),
        source_id=source_id,
        issuer="purpose",
        fund_ticker=ticker,
        url=f"https://example.test/{ticker}",
        fetched_at=datetime.fromisoformat(f"{day}T22:00:00").replace(tzinfo=UTC),
        ext="json",
        as_of_hint=date.fromisoformat(day),
    )


@pytest.mark.parametrize(
    ("newest", "day", "expected"),
    [
        ("2026-12-18", "2026-12-18", 0),
        ("2026-12-18", "2026-12-20", 0),  # the weekend does not age data
        ("2026-12-18", "2026-12-21", 1),
        ("2026-12-15", "2026-12-22", 5),
        ("2026-10-28", "2026-12-22", 39),
    ],
)
def test_age_counts_business_days(newest: str, day: str, expected: int) -> None:
    assert business_days_since(date.fromisoformat(newest), date.fromisoformat(day)) == expected


@pytest.mark.parametrize(("newest", "status"), [("2026-12-15", "ok"), ("2026-12-14", "stale")])
def test_a_source_goes_stale_after_five_business_days(
    tmp_path: Path, newest: str, status: str
) -> None:
    _store(tmp_path / "raw", "PRPA", newest)
    _store(tmp_path / "raw", "PRPB", "2026-10-28")
    rows = source_health(
        _sources(), _funds(tmp_path), RawStore(tmp_path / "raw").iter_raw(), date(2026, 12, 22)
    )

    [purpose] = [row for row in rows if row.source_id == "purpose_daily"]
    assert purpose.newest == date.fromisoformat(newest)
    assert purpose.stale is (status == "stale")
    assert purpose.funds_total == 5
    assert purpose.funds_current == (1 if status == "ok" else 0)


def test_data_dated_after_the_day_is_ignored_and_no_data_is_stale(tmp_path: Path) -> None:
    _store(tmp_path / "raw", "PRPA", "2026-12-30")
    rows = source_health(
        _sources(), _funds(tmp_path), RawStore(tmp_path / "raw").iter_raw(), date(2026, 12, 22)
    )

    assert health_lines(rows) == [
        "health: source=purpose_daily newest=none age_business_days=none "
        "funds_current=0/5 funds_without_files=5 status=stale"
    ]


@pytest.mark.parametrize(
    ("current", "behind", "status"),
    [
        (4, 1, "ok"),  # exactly 80 %
        (3, 1, "partial"),
        (1, 4, "partial"),
        (1, 0, "ok"),  # the other four never had a file
        (0, 5, "stale"),
    ],
)
def test_a_source_is_partial_when_under_eighty_percent_of_its_funds_are_current(
    tmp_path: Path, current: int, behind: int, status: str
) -> None:
    for index, ticker in enumerate(_TICKERS[: current + behind]):
        day = "2026-12-21" if index < current else "2026-11-24"
        _store(tmp_path / "raw", ticker, day)

    [row] = source_health(
        _sources(), _funds(tmp_path), RawStore(tmp_path / "raw").iter_raw(), date(2026, 12, 22)
    )

    assert row.status == status
    assert (row.funds_current, row.funds_seen, row.funds_total) == (current, current + behind, 5)
    assert health_lines([row])[0].endswith(
        f" funds_current={current}/5 funds_without_files={5 - current - behind} status={status}"
    )


def test_a_fund_behind_over_christmas_is_still_current(tmp_path: Path) -> None:
    for ticker in _TICKERS:
        _store(tmp_path / "raw", ticker, "2026-12-23")

    [row] = source_health(
        _sources(), _funds(tmp_path), RawStore(tmp_path / "raw").iter_raw(), date(2026, 12, 29)
    )

    assert (row.age, row.status) == (4, "ok")


def test_only_daily_collectable_sources_with_their_own_files_are_listed() -> None:
    sources = _sources()
    funds = load_funds(CONFIG_DIR / "funds.csv", sources)
    rows = source_health(sources, funds, [], date(2026, 12, 22), derived=("purpose_metrics",))

    assert [row.source_id for row in rows] == [
        "bmo_daily",
        "evolve_daily",
        "evolve_metrics",
        "purpose_daily",
    ]


def _health(raw: Path, *args: str, day: str = _DAY) -> str:
    result = runner.invoke(
        app,
        ["sources", "--health", "--raw", str(raw), "--date", day]
        + ["--config", str(CONFIG_DIR), *args],
    )
    assert result.exit_code == 0, result.output
    return result.output


def test_health_command_reports_the_synthetic_store() -> None:
    lines = _health(RAW_SYNTHETIC, day="2026-11-06").strip().splitlines()

    assert (
        "health: source=syn_csv newest=2026-11-03 age_business_days=3 "
        "funds_current=1/2 funds_without_files=0 status=partial"
    ) in lines
    assert (
        "health: source=purpose_daily newest=none age_business_days=none "
        "funds_current=0/12 funds_without_files=12 status=stale"
    ) in lines
    assert not any("syn_pdf" in line or "syn_blocked" in line for line in lines)


def test_health_markdown_is_a_table_of_counts_and_dates(tmp_path: Path) -> None:
    _store(tmp_path / "raw", "PRP", "2026-10-28")

    text = _health(tmp_path / "raw", "--format", "markdown")

    assert text.startswith(f"## Source health as of {_DAY}\n")
    assert "| purpose_daily | 2026-10-28 | 39 | 0/12 | 11 | stale |" in text
    assert "partial when fewer than 80 % of its funds are current" in text
    assert "PRP " not in text


@pytest.mark.parametrize(
    "arguments",
    [
        ["sources"],
        ["sources", "--health", "--format", "xml"],
        ["sources", "--health", "--raw", "no-such-directory"],
    ],
)
def test_health_usage_errors(arguments: list[str]) -> None:
    result = runner.invoke(app, arguments)
    assert result.exit_code == 2
