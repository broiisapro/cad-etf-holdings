"""The two Evolve daily passes share one product page request (issue #255).

The real collectors and :class:`PoliteClient` run over a fake transport that
records every request; nothing reaches an issuer. Every fund is fictional.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from typer.testing import CliRunner

from etfh.cli import app
from etfh.collect._evolve_page import load_product_page, product_page_url, save_product_page
from etfh.collect.evolve import EvolveCollector
from etfh.collect.evolve_metrics import EvolveMetricsCollector
from etfh.collect.registry import CollectError
from etfh.http import PoliteClient
from etfh.parse.evolve_metrics import EvolveMetricsParser
from etfh.rawcheck import verify_raw_store
from etfh.registry import Fund, Source, TermsNotAllowedError, load_sources
from etfh.storage import RawStore
from etfh.types import Decision, RawFile
from tests._metrics_helpers import EVOLVE_PAGE, FIXTURES
from tests.conftest import FakeClock

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"
USER_AGENT = "etfh-tests/1 (tests@example.com)"
CSV_BYTES = (FIXTURES / "evolve" / "lookalike.csv").read_bytes()
# The metrics look-alike with the holdings heading the daily pass reads.
PAGE = EVOLVE_PAGE.read_text(encoding="utf-8").replace(
    "</main>", "<h4>Holdings As at October 22, 2026.</h4>\n</main>"
)
DAY = date(2026, 10, 23)
PAGE_DATE = date(2026, 10, 22)
SOURCE_IDS = ("evolve_daily", "evolve_metrics")
# (listed ticker, published stem): the third fund is a USD class (HISU.U style).
FUNDS = (("EVLA", "EVLA"), ("EVLB", "EVLB"), ("EVLC.U", "EVLC"))

runner = CliRunner()


class _Site:
    """A fake Evolve site counting requests; robots.txt is absent."""

    def __init__(self, page: str = PAGE, headers: dict[str, str] | None = None) -> None:
        self.page = page
        self.headers = headers or {}
        self.paths: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/robots.txt":
            return httpx.Response(404)
        self.paths.append(path)
        if path.startswith("/product/") and not path.endswith("/"):
            return httpx.Response(301, headers={"Location": f"{path}/"})
        if path.startswith("/product/"):
            headers = {"content-type": "text/html; charset=UTF-8", **self.headers}
            return httpx.Response(200, content=self.page.encode(), headers=headers)
        return httpx.Response(200, content=CSV_BYTES, headers={"content-type": "text/csv"})

    @property
    def page_requests(self) -> Counter[str]:
        return Counter(path for path in self.paths if path.startswith("/product/"))


def _client(site: Callable[[httpx.Request], httpx.Response]) -> PoliteClient:
    clock = FakeClock()
    return PoliteClient(
        user_agent=USER_AGENT,
        client=httpx.Client(transport=httpx.MockTransport(site)),
        clock=clock.time,
        sleep=clock.sleep,
    )


def _source(source_id: str) -> Source:
    return load_sources(CONFIG_DIR / "sources.yaml")[source_id]


def _fund(ticker: str = "EVLA", stem: str = "EVLA") -> Fund:
    return Fund.model_validate(
        {
            "ticker": ticker,
            "issuer": "evolve",
            "name": f"Fictional {ticker}",
            "asset_class": "equity",
            "source_ids": SOURCE_IDS,
            "params": {"evolve_file_ticker": stem},
        }
    )


def _daily(site: _Site, store: RawStore, day: date = DAY) -> list[RawFile]:
    collector = EvolveCollector()
    collector.source = _source("evolve_daily")
    with _client(site) as client:
        return collector.fetch(_fund(), day, client, store)


def _metrics(
    site: _Site, store: RawStore, day: date = DAY, source: Source | None = None
) -> list[RawFile]:
    collector = EvolveMetricsCollector()
    collector.source = source if source is not None else _source("evolve_metrics")
    with _client(site) as client:
        return collector.fetch(_fund(), day, client, store)


def _stored(store: RawStore, source_id: str) -> list[RawFile]:
    return [raw for raw in store.iter_raw() if raw.source_id == source_id]


def _meta(store: RawStore, raw: RawFile) -> dict[str, Any]:
    return store.read_meta(raw.path.parent / f"{raw.path.stem}.meta.json")


def _saved_meta(tmp_path: Path) -> Path:
    return tmp_path / ".etfh" / "pages" / "raw" / "evla.json"


def _edit_saved(tmp_path: Path, **changes: str) -> None:
    path = _saved_meta(tmp_path)
    meta = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**meta, **changes}), encoding="utf-8")


# ---------------------------------------------------------------------------
# The two commands
# ---------------------------------------------------------------------------


def _config(tmp_path: Path) -> Path:
    entries = yaml.safe_load((CONFIG_DIR / "sources.yaml").read_text(encoding="utf-8"))["sources"]
    config = tmp_path / "config"
    config.mkdir()
    (config / "sources.yaml").write_text(
        yaml.safe_dump({"sources": [e for e in entries if e["id"] in SOURCE_IDS]}),
        encoding="utf-8",
    )
    rows = [
        f"{ticker},evolve,Fictional {ticker},equity,{';'.join(SOURCE_IDS)},XTSE,"
        f"evolve_file_ticker={stem}"
        for ticker, stem in FUNDS
    ]
    (config / "funds.csv").write_text(
        "\n".join(["ticker,issuer,name,asset_class,source_ids,exchange,params", *rows]) + "\n",
        encoding="utf-8",
    )
    return config


def _run(monkeypatch: pytest.MonkeyPatch, site: _Site, tmp_path: Path, command: str) -> list[str]:
    """One command with its own client, as its own process would have."""
    monkeypatch.setattr("etfh.cli.PoliteClient", lambda: _client(site))
    config = tmp_path / "config"
    if not config.exists():
        _config(tmp_path)
    extra = ["--kind", "daily"] if command == "collect" else []
    result = runner.invoke(
        app,
        [command, *extra, "--date", DAY.isoformat()]
        + ["--raw", str(tmp_path / "raw"), "--config", str(config)],
    )
    assert result.exit_code == 0, result.output
    return result.output.strip().splitlines()


_ONE_EACH = Counter({f"/product/{stem.lower()}/": 1 for _, stem in FUNDS})


def test_both_passes_request_each_product_page_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = _Site()
    _run(monkeypatch, site, tmp_path, "collect")
    between = datetime.now(UTC)
    lines = _run(monkeypatch, site, tmp_path, "collect-aum")

    assert site.page_requests == _ONE_EACH
    assert len(site.paths) == 2 * len(FUNDS)  # a page and a CSV per fund, nothing else
    assert lines[-1] == (
        "summary: source=evolve_metrics attempted=3 new=3 unchanged=0 failed=0 skipped=0"
    )
    store = RawStore(tmp_path / "raw")
    metrics = _stored(store, "evolve_metrics")
    assert [raw.fund_ticker for raw in metrics] == [ticker for ticker, _ in FUNDS]
    assert {raw.as_of_hint for raw in metrics} == {PAGE_DATE}
    # Fetched when the holdings pass asked (at most a stamp clash later).
    assert all(raw.fetched_at < between + timedelta(seconds=2) for raw in metrics)
    assert len(_stored(store, "evolve_daily")) == len(FUNDS)
    assert verify_raw_store(store.root).ok


def test_the_slashless_page_url_costs_two_requests_and_ours_one(tmp_path: Path) -> None:
    before, after = _Site(), _Site()
    url = product_page_url(_fund())
    with _client(before) as client:
        client.get(url.rstrip("/"), source=_source("evolve_daily"))
    with _client(after) as client:
        response = client.get(url, source=_source("evolve_daily"))

    assert before.paths == ["/product/evla", "/product/evla/"]
    assert after.paths == ["/product/evla/"]
    assert str(response.url) == url


def test_the_saved_page_is_keyed_by_fund_and_keeps_the_final_url(tmp_path: Path) -> None:
    store = RawStore(tmp_path / "raw")
    _daily(_Site(), store)

    assert _saved_meta(tmp_path).is_file()
    [page] = _metrics(_Site(), store)
    assert page.url == "https://evolveetfs.com/product/evla/"
    assert _meta(store, page)["url"] == page.url


def test_the_holdings_pass_alone_stores_no_metrics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _run(monkeypatch, _Site(), tmp_path, "collect")

    assert {raw.source_id for raw in RawStore(tmp_path / "raw").iter_raw()} == {"evolve_daily"}


def test_the_metrics_pass_alone_requests_each_page_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = _Site()
    lines = _run(monkeypatch, site, tmp_path, "collect-aum")

    assert site.page_requests == _ONE_EACH
    assert site.paths == list(_ONE_EACH)
    assert lines[-1] == (
        "summary: source=evolve_metrics attempted=3 new=3 unchanged=0 failed=0 skipped=0"
    )


def test_a_repeated_metrics_pass_asks_and_stores_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = _Site()
    _run(monkeypatch, site, tmp_path, "collect")
    _run(monkeypatch, site, tmp_path, "collect-aum")
    before = RawStore(tmp_path / "raw").iter_raw()
    lines = _run(monkeypatch, site, tmp_path, "collect-aum")

    assert site.page_requests == _ONE_EACH
    assert RawStore(tmp_path / "raw").iter_raw() == before
    assert lines[-1] == (
        "summary: source=evolve_metrics attempted=3 new=0 unchanged=3 failed=0 skipped=0"
    )


# ---------------------------------------------------------------------------
# Same stored result as a request of its own
# ---------------------------------------------------------------------------


def test_the_stored_page_is_what_its_own_request_would_have_stored(tmp_path: Path) -> None:
    headers = {"last-modified": "Thu, 22 Oct 2026 22:00:00 GMT", "etag": '"p1"'}
    alone = RawStore(tmp_path / "alone" / "raw")
    [requested] = _metrics(_Site(headers=headers), alone)

    shared = RawStore(tmp_path / "shared" / "raw")
    before = datetime.now(UTC)
    _daily(_Site(headers=headers), shared)
    after = datetime.now(UTC)
    site = _Site()
    [reused] = _metrics(site, shared)

    assert site.paths == []
    assert before <= reused.fetched_at <= after + timedelta(seconds=1)
    own, saved = _meta(alone, requested), _meta(shared, reused)
    assert own.pop("fetched_at") != ""
    assert saved.pop("fetched_at") == reused.fetched_at.isoformat()
    assert saved == own
    assert reused.path.read_bytes() == requested.path.read_bytes()
    assert reused.path.relative_to(shared.root).parts[:3] == ("evolve", "EVLA", "2026-10-22")
    assert (
        EvolveMetricsParser()
        .parse(reused)
        .frame.equals(EvolveMetricsParser().parse(requested).frame)
    )


@pytest.mark.parametrize(
    "headers",
    [{"etag": '"p1"'}, {"last-modified": "Thu, 22 Oct 2026 22:00:00 GMT"}],
    ids=["etag", "last-modified"],
)
def test_a_page_the_server_would_answer_304_for_is_not_stored_again(
    tmp_path: Path, headers: dict[str, str]
) -> None:
    store = RawStore(tmp_path / "raw")
    store.write(
        PAGE.encode(),
        source_id="evolve_metrics",
        issuer="evolve",
        fund_ticker="EVLA",
        url=product_page_url(_fund()),
        fetched_at=datetime.now(UTC) - timedelta(days=1),
        ext="html",
        as_of_hint=PAGE_DATE,
        etag=headers.get("etag"),
        last_modified=headers.get("last-modified"),
    )
    # Same validators, different bytes: a 304 would have left the old version.
    _daily(_Site(page=PAGE + "<!-- later -->", headers=headers), store)

    assert _metrics(_Site(), store) == []
    assert len(_stored(store, "evolve_metrics")) == 1


def test_a_shared_fetch_second_keeps_both_sidecars(tmp_path: Path) -> None:
    store = RawStore(tmp_path / "raw")
    moment = datetime.now(UTC).replace(microsecond=0)
    csv = store.write(
        CSV_BYTES,
        source_id="evolve_daily",
        issuer="evolve",
        fund_ticker="EVLA",
        url="https://evolveetfs.com/wp-content/uploads/holdings/EVLA.csv",
        fetched_at=moment,
        ext="csv",
        as_of_hint=PAGE_DATE,
    )
    url = product_page_url(_fund())
    response = httpx.Response(
        200,
        content=PAGE.encode(),
        headers={"content-type": "text/html"},
        request=httpx.Request("GET", url),
    )
    save_product_page(store, response, url=url, day=DAY, fetched_at=moment)

    [page] = _metrics(_Site(), store)

    assert page.fetched_at == moment + timedelta(seconds=1)
    assert _meta(store, csv)["source_id"] == "evolve_daily"
    assert verify_raw_store(store.root).ok


# ---------------------------------------------------------------------------
# When the saved page does not count
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "changes",
    [
        {"day": "2026-10-22"},
        {"fetched_at": (datetime.now(UTC) - timedelta(hours=25)).isoformat()},
        {"sha256": "0" * 64},
        {"url": "https://evolveetfs.com/product/other/"},
        {"fetched_at": "yesterday"},
    ],
    ids=["another-day", "too-old", "damaged", "another-page", "unreadable"],
)
def test_an_unusable_saved_page_is_requested_again(tmp_path: Path, changes: dict[str, str]) -> None:
    store = RawStore(tmp_path / "raw")
    _daily(_Site(), store)
    _edit_saved(tmp_path, **changes)

    assert load_product_page(store, product_page_url(_fund()), DAY) is None
    site = _Site()
    assert len(_metrics(site, store)) == 1
    assert site.paths == ["/product/evla/"]


def test_a_page_the_holdings_pass_could_not_fetch_is_requested_again(tmp_path: Path) -> None:
    store = RawStore(tmp_path / "raw")
    collector = EvolveCollector()
    collector.source = _source("evolve_daily")
    with (
        _client(lambda request: httpx.Response(404 if "robots" in str(request.url) else 500)) as c,
        pytest.raises(CollectError),
    ):
        collector.fetch(_fund(), DAY, c, store)

    site = _Site()
    assert len(_metrics(site, store)) == 1
    assert site.paths == ["/product/evla/"]


def test_a_page_that_cannot_be_saved_does_not_cost_the_holdings_file(tmp_path: Path) -> None:
    (tmp_path / ".etfh").write_text("a file where the directory belongs", encoding="utf-8")
    store = RawStore(tmp_path / "raw")

    assert len(_daily(_Site(), store)) == 1
    site = _Site()
    assert len(_metrics(site, store)) == 1
    assert site.paths == ["/product/evla/"]


def test_a_not_allowed_metrics_source_stores_nothing_from_a_saved_page(tmp_path: Path) -> None:
    store = RawStore(tmp_path / "raw")
    _daily(_Site(), store)
    source = _source("evolve_metrics")
    terms = source.terms.model_copy(update={"decision": Decision.not_allowed, "conditions": []})

    with pytest.raises(TermsNotAllowedError):
        _metrics(_Site(), store, source=source.model_copy(update={"terms": terms}))
    assert _stored(store, "evolve_metrics") == []


def test_a_saved_page_without_the_cards_is_the_same_collect_error(tmp_path: Path) -> None:
    store = RawStore(tmp_path / "raw")
    _daily(_Site(page=PAGE.replace('data-key="aum"', 'data-key="gone"')), store)
    site = _Site()

    with pytest.raises(CollectError, match="no NAV/AUM cards"):
        _metrics(site, store)
    assert site.paths == []
    assert _stored(store, "evolve_metrics") == []
