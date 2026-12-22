"""Tests for approved-source universe discovery (``scripts/discover_universe.py``).

All issuer pages are small fictional look-alikes served through an in-memory
``MockTransport``; no test contacts a live issuer.
"""

from __future__ import annotations

import csv
import json
import re
from collections.abc import Callable
from datetime import date
from pathlib import Path

import httpx

from etfh.collect.universe import (
    EVOLVE_HOLDINGS_URL,
    PROPOSAL_COLUMNS,
    discover_universe,
    evolve_categories_from_html,
    parse_bmo_fund_list,
    parse_evolve_products,
    parse_purpose_funds,
    proposal_csv_rows,
    write_proposal_csv,
)
from etfh.http import PoliteClient
from etfh.registry import Fund, Source, load_funds, load_sources
from etfh.types import AssetClass
from tests.conftest import FakeClock

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = REPO_ROOT / "config"
FIXTURE_DIR = REPO_ROOT / "tests" / "fixtures" / "issuers"
BMO_HTML = (FIXTURE_DIR / "bmo" / "discovery_fund_list.html").read_bytes()
EVOLVE_PRODUCTS = (FIXTURE_DIR / "evolve" / "discovery_products.json").read_bytes()
EVOLVE_MENU = (FIXTURE_DIR / "evolve" / "discovery_menu.html").read_bytes()
PURPOSE_FUNDS = (FIXTURE_DIR / "purpose" / "discovery_funds.json").read_bytes()
USER_AGENT = "cad-etf-holdings-tests (https://example.com)"
TODAY = date(2026, 10, 19)

EVOLVE_UNRESOLVED = {"CBOEX"}
PURPOSE_UNRESOLVED = {"purpose-fictional-cash-fund"}
BMO_UNRESOLVED = {"FCSH"}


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
        if host == "evolveetfs.com":
            if path == "/wp-json/wp/v2/product":
                return httpx.Response(
                    200, content=EVOLVE_PRODUCTS, headers={"content-type": "application/json"}
                )
            if path == "/products/":
                return httpx.Response(
                    200, content=EVOLVE_MENU, headers={"content-type": "text/html"}
                )
            if path.startswith("/wp-content/uploads/holdings/"):
                ticker = path.rsplit("/", 1)[-1].removesuffix(".csv")
                if ticker in EVOLVE_UNRESOLVED:
                    return httpx.Response(
                        404, content=b"not found", headers={"content-type": "text/html"}
                    )
                return httpx.Response(
                    200,
                    content=b"TICKER,PORTFOLIO_MWEIGHT\nFICT,1.00\n",
                    headers={"content-type": "text/csv; charset=utf-8"},
                )
        if host == "www.purposeinvest.com":
            if path == "/api/funds":
                return httpx.Response(
                    200, content=PURPOSE_FUNDS, headers={"content-type": "application/json"}
                )
            if path.startswith("/api/funds/"):
                slug = path.removeprefix("/api/funds/").strip("/")
                if slug in PURPOSE_UNRESOLVED:
                    return httpx.Response(404, content=b"not found")
                return httpx.Response(
                    200, content=b"{}", headers={"content-type": "application/json"}
                )
        if host == "bmogam.com" and path == "/ca-en/products/exchange-traded-funds/find-an-etf/":
            return httpx.Response(200, content=BMO_HTML, headers={"content-type": "text/html"})
        if host == "df.bmogam.com":
            match = re.search(r"Holdings_Extract_en_US_([A-Z0-9.]+)_(\d{8})\.xlsx", path)
            if match:
                ticker = match.group(1)
                if ticker in BMO_UNRESOLVED:
                    return httpx.Response(404, content=b"not found")
                return httpx.Response(
                    200,
                    content=b"PK\x03\x04fictional-xlsx",
                    headers={
                        "content-type": (
                            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                        )
                    },
                )
        return httpx.Response(404, content=b"not found")

    return handler


def _load_config() -> tuple[dict[str, Source], list[Fund]]:
    sources = load_sources(CONFIG_DIR / "sources.yaml")
    funds = load_funds(CONFIG_DIR / "funds.csv", sources)
    return sources, funds


def test_parse_evolve_products_and_menu_categories() -> None:
    products, excluded = parse_evolve_products(json.loads(EVOLVE_PRODUCTS))
    categories = evolve_categories_from_html(EVOLVE_MENU.decode("utf-8"))
    assert {product.ticker for product in products} == {
        "EQFX",
        "BDNF",
        "CASHU.U",
        "CBOEX",
        "MIXF",
        "SECF",
        "CRYPT",
        "EDGE",
    }
    by_ticker = {product.ticker: product for product in products}
    assert by_ticker["EQFX"].file_ticker == "EQFX"
    assert by_ticker["CASHU.U"].file_ticker == "CASHU"
    assert by_ticker["CBOEX"].exchange == "NEOE"
    assert [item.ticker for item in excluded] == ["MUTF", "OLDF", "SOON"]
    assert "mutual-fund series" in excluded[0].reason
    assert "delisted" in excluded[1].reason
    assert "coming soon" in excluded[2].reason
    assert categories["eqfx"] == ("Enhanced Yield", "Equity")
    assert categories["bdnf"] == ("Enhanced Yield", "Fixed Income")
    assert categories["cashu"] == ("Cash Solutions",)
    assert categories["mixf"] == ("All-in-One Dividend Portfolios",)


def test_parse_purpose_fund_list() -> None:
    funds, excluded = parse_purpose_funds(json.loads(PURPOSE_FUNDS))
    by_ticker = {fund.ticker: fund for fund in funds}
    assert set(by_ticker) == {"PAAA", "PBND", "PCMF", "PGOL", "PMIX", "PALT"}
    assert by_ticker["PAAA"].asset_class is AssetClass.equity
    assert by_ticker["PAAA"].params == {"purpose_slug": "purpose-fictional-dividend-fund"}
    assert by_ticker["PBND"].asset_class is AssetClass.fixed_income
    assert by_ticker["PBND"].exchange == "NEOE"
    assert by_ticker["PCMF"].asset_class is AssetClass.fixed_income
    assert by_ticker["PGOL"].asset_class is AssetClass.commodity
    assert by_ticker["PMIX"].asset_class is AssetClass.balanced
    assert by_ticker["PALT"].asset_class is AssetClass.other
    assert [item.ticker for item in excluded] == ["PMUT", "POLD"]
    assert "mutual-fund series" in excluded[0].reason
    assert "delisted" in excluded[1].reason
    # A mapping keyed by slug and a plain list are both accepted shapes.
    payload = json.loads(PURPOSE_FUNDS)
    first = payload["funds"][0]
    mapped, _ = parse_purpose_funds({first["urlName"]: first})
    assert [fund.ticker for fund in mapped] == ["PAAA"]
    listed, _ = parse_purpose_funds([first])
    assert [fund.ticker for fund in listed] == ["PAAA"]


def test_parse_bmo_fund_list() -> None:
    funds, excluded = parse_bmo_fund_list(BMO_HTML.decode("utf-8"))
    by_ticker = {fund.ticker: fund for fund in funds}
    assert set(by_ticker) == {"FEQ", "FBD", "FBAL", "FGLD", "FCSH", "FEQ.F"}
    assert by_ticker["FEQ"].asset_class is AssetClass.equity
    assert by_ticker["FBD"].asset_class is AssetClass.fixed_income
    assert by_ticker["FBAL"].asset_class is AssetClass.balanced
    assert by_ticker["FGLD"].asset_class is AssetClass.commodity
    assert by_ticker["FCSH"].asset_class is AssetClass.fixed_income
    assert by_ticker["FEQ"].exchange == "XTSE"
    assert [item.ticker for item in excluded] == ["FOLD"]
    assert "delisted" in excluded[0].reason


def test_discover_universe_writes_proposals_without_touching_funds_csv(
    tmp_path: Path, fake_clock: FakeClock
) -> None:
    sources, existing = _load_config()
    requests: list[httpx.Request] = []
    with _client(_handler(requests), fake_clock) as client:
        result = discover_universe(
            client,
            sources,
            existing,
            today=TODAY,
        )
    assert [report.source_id for report in result.source_reports] == [
        "bmo_daily",
        "evolve_daily",
        "purpose_daily",
    ]
    assert all(report.status == "ok" for report in result.source_reports)
    assert result.existing_skipped == 1  # EDGE is already in funds.csv

    rows = {row.fund.ticker: row for row in result.rows}
    assert rows["EQFX"].resolved is True
    assert rows["EQFX"].reason == "file URL resolved: yes"
    assert rows["CBOEX"].resolved is False
    assert rows["CBOEX"].reason == "file URL resolved: no"
    assert rows["CBOEX"].file_url == EVOLVE_HOLDINGS_URL.format(ticker="CBOEX")
    assert rows["CASHU.U"].fund.params == {"evolve_file_ticker": "CASHU"}
    assert rows["CASHU.U"].file_url == EVOLVE_HOLDINGS_URL.format(ticker="CASHU")
    assert rows["CASHU.U"].fund.exchange == "XTSE"
    assert rows["CBOEX"].fund.exchange == "NEOE"
    assert rows["CASHU.U"].fund.name == "Evolve Fictional USD Cash Fund"
    assert rows["MIXF"].fund.asset_class is AssetClass.balanced
    assert rows["SECF"].fund.asset_class is AssetClass.equity
    assert rows["CRYPT"].fund.asset_class is AssetClass.other
    assert rows["EQFX"].source_ids == ("evolve_daily", "evolve_qpd", "evolve_metrics")

    assert rows["PAAA"].fund.params == {"purpose_slug": "purpose-fictional-dividend-fund"}
    assert rows["PCMF"].resolved is False
    assert rows["PGOL"].fund.asset_class is AssetClass.commodity
    assert rows["PAAA"].source_ids == ("purpose_daily", "purpose_qpd", "purpose_metrics")

    assert rows["FEQ"].resolved is True
    assert rows["FBD"].fund.asset_class is AssetClass.fixed_income
    assert rows["FGLD"].fund.asset_class is AssetClass.commodity
    assert rows["FCSH"].resolved is False
    assert rows["FEQ.F"].fund.ticker == "FEQ.F"
    assert rows["FEQ"].source_ids == ("bmo_daily", "bmo_qpd", "bmo_metrics")

    excluded = {(item.issuer, item.ticker): item.reason for item in result.excluded}
    assert set(excluded) == {
        ("bmo", "FOLD"),
        ("evolve", "MUTF"),
        ("evolve", "OLDF"),
        ("evolve", "SOON"),
        ("purpose", "PMUT"),
        ("purpose", "POLD"),
    }
    assert all(reason for reason in excluded.values())

    # Not-allowed sources (and other issuers' hosts) were never contacted.
    visited = {(request.url.host or "") for request in requests}
    assert visited == {"evolveetfs.com", "www.purposeinvest.com", "bmogam.com", "df.bmogam.com"}
    for request in requests:
        assert "blackrock" not in str(request.url)
        assert "vanguard" not in str(request.url)
        assert "globalx" not in str(request.url)
    # Evolve's 10-second recorded interval and the other hosts' 1-second floor.
    assert any(sleep >= 10.0 for sleep in fake_clock.sleeps)
    # Existing funds are never fetched or proposed again.
    assert not any("EDGE.csv" in str(request.url) for request in requests)

    out = tmp_path / "proposals" / "universe.csv"
    funds_path = CONFIG_DIR / "funds.csv"
    before = funds_path.read_bytes()
    write_proposal_csv(out, result.rows)
    assert funds_path.read_bytes() == before
    with out.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        assert reader.fieldnames == list(PROPOSAL_COLUMNS)
        written = list(reader)
    assert len(written) == 19
    by_ticker = {row["ticker"]: row for row in written}
    assert by_ticker["CASHU.U"]["params"] == "evolve_file_ticker=CASHU"
    assert by_ticker["PAAA"]["params"] == "purpose_slug=purpose-fictional-dividend-fund"
    assert by_ticker["CBOEX"]["reason"] == "file URL resolved: no"
    assert by_ticker["EQFX"]["reason"] == "file URL resolved: yes"
    assert [row["issuer"] for row in written] == sorted(row["issuer"] for row in written)
    assert proposal_csv_rows(result.rows) == written


def test_discover_universe_reports_blocked_sources_and_continues(
    tmp_path: Path, fake_clock: FakeClock
) -> None:
    sources, existing = _load_config()
    requests: list[httpx.Request] = []
    with _client(
        _handler(requests, blocked_hosts={"bmogam.com", "www.purposeinvest.com"}),
        fake_clock,
    ) as client:
        result = discover_universe(
            client,
            sources,
            existing,
            today=TODAY,
        )
    reports = {report.source_id: report for report in result.source_reports}
    assert reports["evolve_daily"].status == "ok"
    assert reports["bmo_daily"].status == "blocked"
    assert reports["purpose_daily"].status == "blocked"
    assert "robots" in reports["bmo_daily"].message.casefold()
    assert all(row.fund.issuer == "evolve" for row in result.rows)
    assert {row.fund.ticker for row in result.rows} == {
        "EQFX",
        "BDNF",
        "CASHU.U",
        "CBOEX",
        "MIXF",
        "SECF",
        "CRYPT",
    }
    assert not any("bmogam.com/ca-en" in str(request.url) for request in requests)
    assert not any("purposeinvest.com/api" in str(request.url) for request in requests)
    out = tmp_path / "proposals.csv"
    write_proposal_csv(out, result.rows)
    assert out.exists()
