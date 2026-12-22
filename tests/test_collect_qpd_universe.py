"""Tests for quarterly-disclosure universe discovery.

Every issuer page is a small fictional look-alike served through an in-memory
``MockTransport``; no test contacts a live issuer.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import httpx

from etfh.collect.universe import (
    BMO_QPD_LISTING_URL,
    GLOBALX_PRODUCTS_URL,
    VANGUARD_SITEMAP_URL,
    discover_qpd_universe,
    parse_bmo_qpd_listing,
    parse_globalx_products,
    parse_vanguard_product,
    vanguard_product_urls,
)
from etfh.http import PoliteClient
from etfh.registry import Fund, Source, load_funds, load_sources
from etfh.types import AssetClass, Decision
from tests.conftest import FakeClock

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = REPO_ROOT / "config"
FIXTURE_DIR = REPO_ROOT / "tests" / "fixtures" / "issuers"
VANGUARD_SITEMAP = (FIXTURE_DIR / "vanguard" / "discovery_sitemap.xml").read_bytes()
VANGUARD_NORTH = (FIXTURE_DIR / "vanguard" / "product_north.html").read_bytes()
VANGUARD_BOND = (FIXTURE_DIR / "vanguard" / "product_bond.html").read_bytes()
VANGUARD_BALANCED = (FIXTURE_DIR / "vanguard" / "product_balanced.html").read_bytes()
GLOBALX_PRODUCTS = (FIXTURE_DIR / "globalx" / "discovery_products.html").read_bytes()
BMO_QPD_LISTING = (FIXTURE_DIR / "bmo" / "discovery_qpd_listing.html").read_bytes()
PURPOSE_FUNDS = (FIXTURE_DIR / "purpose" / "discovery_funds.json").read_bytes()
EVOLVE_PRODUCTS = (FIXTURE_DIR / "evolve" / "discovery_products.json").read_bytes()
EVOLVE_MENU = (FIXTURE_DIR / "evolve" / "discovery_menu.html").read_bytes()
USER_AGENT = "cad-etf-holdings-tests (https://example.com)"


def _client(
    handler: Callable[[httpx.Request], httpx.Response], fake_clock: FakeClock
) -> PoliteClient:
    return PoliteClient(
        user_agent=USER_AGENT,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        clock=fake_clock.time,
        sleep=fake_clock.sleep,
    )


def _handler(
    requests: list[httpx.Request],
    *,
    blocked_hosts: set[str] | None = None,
) -> Callable[[httpx.Request], httpx.Response]:
    blocked = blocked_hosts or set()

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host or ""
        path = request.url.path
        if path == "/robots.txt":
            if host in blocked:
                return httpx.Response(503)
            return httpx.Response(404)
        requests.append(request)
        if host == "www.vanguard.ca":
            if path == "/en/sitemap.xml":
                return httpx.Response(200, content=VANGUARD_SITEMAP)
            if path.endswith("vanguard-fictional-north-index-etf"):
                return httpx.Response(200, content=VANGUARD_NORTH)
            if path.endswith("vanguard-fictional-bond-index-etf"):
                return httpx.Response(200, content=VANGUARD_BOND)
            if path.endswith("vanguard-fictional-balanced-portfolio"):
                return httpx.Response(200, content=VANGUARD_BALANCED)
        if host == "www.globalx.ca" and path == "/products":
            return httpx.Response(200, content=GLOBALX_PRODUCTS)
        if (
            host == "bmogam.com"
            and path == "/ca-en/investing-resources/legal-and-regulatory-documents/"
        ):
            return httpx.Response(200, content=BMO_QPD_LISTING)
        if host == "www.purposeinvest.com" and path == "/api/funds":
            return httpx.Response(200, content=PURPOSE_FUNDS)
        if host == "evolveetfs.com":
            if path == "/wp-json/wp/v2/product":
                return httpx.Response(200, content=EVOLVE_PRODUCTS)
            if path == "/products/":
                return httpx.Response(200, content=EVOLVE_MENU)
        return httpx.Response(404, content=b"not found")

    return handler


def _load_config() -> tuple[dict[str, Source], list[Fund]]:
    sources = load_sources(CONFIG_DIR / "sources.yaml")
    funds = load_funds(CONFIG_DIR / "funds.csv", sources)
    return sources, funds


def test_vanguard_sitemap_lists_only_etf_products() -> None:
    urls = vanguard_product_urls(VANGUARD_SITEMAP.decode("utf-8"))
    assert len(urls) == 3
    assert all("/product/etf/" in url for url in urls)
    assert not any("/product/fund/" in url for url in urls)


def test_parse_vanguard_product_reads_meta_and_optional_disclosure() -> None:
    north = parse_vanguard_product(VANGUARD_NORTH.decode("utf-8"))
    assert north is not None
    assert north.ticker == "NRTH"
    assert north.name == "Vanguard Fictional North Index ETF"
    assert north.asset_class is AssetClass.equity
    assert north.disclosure_url == "https://fund-docs.vanguard.com/qpd-NRTH-en.pdf"

    bond = parse_vanguard_product(VANGUARD_BOND.decode("utf-8"))
    assert bond is not None
    assert bond.ticker == "BNDX"
    assert bond.asset_class is AssetClass.fixed_income
    assert bond.disclosure_url is None

    balanced = parse_vanguard_product(VANGUARD_BALANCED.decode("utf-8"))
    assert balanced is not None
    assert balanced.asset_class is AssetClass.balanced


def test_parse_globalx_products_reads_tickers_names_and_asset_classes() -> None:
    products = parse_globalx_products(GLOBALX_PRODUCTS.decode("utf-8"))
    by_ticker = {product.ticker: product for product in products}
    assert set(by_ticker) == {"GXF", "GXC.U", "GBND", "GSIL", "GBAL", "GBTC"}
    assert by_ticker["GXF"].asset_class is AssetClass.equity
    assert by_ticker["GXF"].slug == "gxf"
    assert by_ticker["GXC.U"].asset_class is AssetClass.equity
    assert by_ticker["GXC.U"].slug == "gxc-u"
    assert by_ticker["GBND"].asset_class is AssetClass.fixed_income
    assert by_ticker["GSIL"].asset_class is AssetClass.commodity
    assert by_ticker["GBAL"].asset_class is AssetClass.balanced
    assert by_ticker["GBTC"].asset_class is AssetClass.other
    assert parse_globalx_products("<html>no funds here</html>") == []


def test_parse_bmo_qpd_listing_reads_english_files_only() -> None:
    entries = parse_bmo_qpd_listing(BMO_QPD_LISTING.decode("utf-8"))
    by_ticker = {ticker: (name, url) for ticker, name, url in entries}
    assert set(by_ticker) == {"FEQ", "FBD"}
    assert by_ticker["FEQ"][0] == "BMO Fictional Equity ETF"
    assert by_ticker["FEQ"][1].endswith("/bmoFEQ_qpd-Eng.pdf")


def test_discover_qpd_universe_proposes_every_listed_etf(
    fake_clock: FakeClock,
) -> None:
    sources, existing = _load_config()
    requests: list[httpx.Request] = []
    with _client(_handler(requests), fake_clock) as client:
        result = discover_qpd_universe(client, sources, existing)
    assert [report.source_id for report in result.source_reports] == [
        "bmo_qpd",
        "evolve_qpd",
        "globalx_ca_qpd",
        "purpose_qpd",
        "vanguard_ca_qpd",
    ]
    assert all(report.status == "ok" for report in result.source_reports)
    rows = {row.fund.ticker: row for row in result.rows}
    assert {"NRTH", "BNDX", "BALX"} <= set(rows)
    assert {"GXF", "GXC.U", "GBND", "GSIL", "GBAL", "GBTC"} <= set(rows)
    assert {"FEQ", "FBD"} <= set(rows)
    assert {"PAAA", "PBND"} <= set(rows)
    assert "EQFX" in rows

    assert rows["NRTH"].source_ids == ("vanguard_ca_qpd",)
    assert rows["NRTH"].fund.asset_class is AssetClass.equity
    assert rows["BNDX"].fund.asset_class is AssetClass.fixed_income
    assert rows["BALX"].fund.asset_class is AssetClass.balanced
    assert rows["GXC.U"].fund.exchange == "XTSE"
    assert rows["GSIL"].fund.asset_class is AssetClass.commodity
    assert rows["GBAL"].fund.asset_class is AssetClass.balanced
    assert rows["GBTC"].fund.asset_class is AssetClass.other
    assert rows["PAAA"].source_ids == ("purpose_daily", "purpose_qpd", "purpose_metrics")
    assert rows["FEQ"].source_ids == ("bmo_daily", "bmo_qpd", "bmo_metrics")
    assert rows["NRTH"].reason == "listed in issuer disclosure listing: yes"

    excluded = {(item.issuer, item.ticker) for item in result.excluded}
    assert ("evolve", "MUTF") in excluded
    assert ("purpose", "PMUT") in excluded
    assert ("bmo", "FOLD") not in excluded  # not named by the QPD listing
    assert result.existing_skipped >= 1  # EDGE is already in funds.csv
    assert not any("/product/fund/" in str(request.url) for request in requests)
    assert any(sleep >= 10.0 for sleep in fake_clock.sleeps)


def test_discover_qpd_universe_reports_blocked_sources(fake_clock: FakeClock) -> None:
    sources, existing = _load_config()
    requests: list[httpx.Request] = []
    with _client(
        _handler(requests, blocked_hosts={"www.vanguard.ca", "www.globalx.ca"}),
        fake_clock,
    ) as client:
        result = discover_qpd_universe(client, sources, existing)
    reports = {report.source_id: report for report in result.source_reports}
    assert reports["vanguard_ca_qpd"].status == "blocked"
    assert reports["globalx_ca_qpd"].status == "blocked"
    assert reports["bmo_qpd"].status == "ok"
    assert not any("www.vanguard.ca/en" in str(request.url) for request in requests)
    assert not any("www.globalx.ca/products" in str(request.url) for request in requests)


def test_discover_qpd_universe_skips_a_not_allowed_source(
    fake_clock: FakeClock,
) -> None:
    sources, existing = _load_config()
    globalx = sources["globalx_ca_qpd"]
    denied = globalx.model_copy(
        update={"terms": globalx.terms.model_copy(update={"decision": Decision.not_allowed})}
    )
    sources = {**sources, "globalx_ca_qpd": denied}
    requests: list[httpx.Request] = []
    with _client(_handler(requests), fake_clock) as client:
        result = discover_qpd_universe(client, sources, existing, only_sources={"globalx_ca_qpd"})
    assert result.rows == []
    assert result.source_reports == []
    assert requests == []


def test_qpd_discovery_urls_are_the_issuer_listings() -> None:
    assert VANGUARD_SITEMAP_URL == "https://www.vanguard.ca/en/sitemap.xml"
    assert GLOBALX_PRODUCTS_URL == "https://www.globalx.ca/products"
    assert BMO_QPD_LISTING_URL.endswith("/legal-and-regulatory-documents/")
