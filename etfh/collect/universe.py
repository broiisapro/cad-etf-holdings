"""Discovery of the ETF universe published by approved daily sources.

The discovery pass reads each approved daily source's own public fund list
through :class:`~etfh.http.PoliteClient` (the terms gate, robots rules and
per-host rate limits apply to every request), filters the list to ETFs that
``config/funds.csv`` does not track yet, and checks whether each candidate's
daily file URL resolves. It returns structured rows; it never edits
``config/funds.csv``.

Pure parsing helpers are kept here so discovery parsing can be tested against
small fictional fixtures, without network access:

- :func:`parse_bmo_fund_list` reads the ETF listing table on ``bmogam.com``.
- :func:`parse_evolve_products` and :func:`evolve_categories_from_html`
  combine the Evolve WordPress product feed with the product menu's own
  category labels.
- :func:`parse_purpose_funds` reads the Purpose fund list JSON.

Excluded candidates (mutual-fund series, delisted/inactive funds) are reported
separately so the live run can list them with reasons.
"""

from __future__ import annotations

import csv
import html as html_module
import json
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin

import httpx

from etfh.collect.bmo import candidate_days
from etfh.http import HTTPRetryError, PoliteClient, RobotsDisallowedError
from etfh.registry import Fund, Source, is_collectable
from etfh.secmaster.identifiers import normalize_exchange
from etfh.types import AssetClass, SourceKind

__all__ = [
    "BMO_LIST_URL",
    "BMO_QPD_LISTING_URL",
    "EVOLVE_HOLDINGS_URL",
    "EVOLVE_PRODUCTS_API",
    "EVOLVE_PRODUCTS_HTML",
    "GLOBALX_PRODUCTS_URL",
    "PURPOSE_FUNDS_API",
    "VANGUARD_PRODUCT_MARKER",
    "VANGUARD_SITEMAP_URL",
    "DiscoveryResult",
    "DiscoveredFund",
    "ExcludedFund",
    "GlobalXProduct",
    "ProposalRow",
    "SourceReport",
    "VanguardProduct",
    "discover_qpd_universe",
    "discover_universe",
    "evolve_categories_from_html",
    "exchange_mic",
    "parse_bmo_fund_list",
    "parse_bmo_qpd_listing",
    "parse_evolve_products",
    "parse_globalx_products",
    "parse_purpose_funds",
    "parse_vanguard_product",
    "proposal_csv_rows",
    "vanguard_product_urls",
    "write_proposal_csv",
]

BMO_LIST_URL = "https://bmogam.com/ca-en/products/exchange-traded-funds/find-an-etf/"
BMO_QPD_LISTING_URL = "https://bmogam.com/ca-en/investing-resources/legal-and-regulatory-documents/"
EVOLVE_PRODUCTS_API = "https://evolveetfs.com/wp-json/wp/v2/product?per_page=100"
EVOLVE_PRODUCTS_HTML = "https://evolveetfs.com/products/"
EVOLVE_HOLDINGS_URL = "https://evolveetfs.com/wp-content/uploads/holdings/{ticker}.csv"
GLOBALX_PRODUCTS_URL = "https://www.globalx.ca/products"
PURPOSE_FUNDS_API = "https://www.purposeinvest.com/api/funds"
VANGUARD_SITEMAP_URL = "https://www.vanguard.ca/en/sitemap.xml"
VANGUARD_PRODUCT_MARKER = "/product/etf/"

BMO_HOLDINGS_URL = (
    "https://df.bmogam.com/assets/static/reports/etf-funds-holdings/"
    "Holdings_Extract_en_US_{ticker}_{stamp}.xlsx"
)
PURPOSE_FUND_URL = "https://www.purposeinvest.com/api/funds/{slug}"

PROPOSAL_COLUMNS = (
    "ticker",
    "issuer",
    "name",
    "asset_class",
    "source_ids",
    "exchange",
    "params",
    "reason",
)

_DISCOVERY_URLS: dict[str, tuple[str, ...]] = {
    "bmo_daily": (BMO_LIST_URL,),
    "evolve_daily": (EVOLVE_PRODUCTS_API, EVOLVE_PRODUCTS_HTML),
    "purpose_daily": (PURPOSE_FUNDS_API,),
}

_SOURCE_KIND_ORDER = {
    SourceKind.daily_holdings: 0,
    SourceKind.quarterly_disclosure: 1,
    SourceKind.fund_metrics: 2,
}

_ANCHOR = re.compile(r"<a\b[^>]*href=\"([^\"]+)\"[^>]*>(.*?)</a>", re.IGNORECASE | re.DOTALL)
_TAG = re.compile(r"<[^>]+>")


class _BlockedProbe(Exception):
    """A source refused or could not be reached under the polite rules."""


class _ProbeError(Exception):
    """A source answered but its data could not be used."""


@dataclass(frozen=True)
class DiscoveredFund:
    """A candidate ETF from one issuer's public fund list."""

    ticker: str
    issuer: str
    name: str
    asset_class: AssetClass
    exchange: str
    params: dict[str, str] = field(default_factory=dict)
    source_id: str = ""


@dataclass(frozen=True)
class ExcludedFund:
    """A fund the issuer lists that is intentionally left out."""

    ticker: str
    issuer: str
    name: str
    reason: str


@dataclass(frozen=True)
class ProposalRow:
    """One proposal CSV row with its listing/file resolution result."""

    fund: DiscoveredFund
    source_ids: tuple[str, ...]
    file_url: str
    resolved: bool
    detail: str
    reason_override: str | None = None

    @property
    def reason(self) -> str:
        if self.reason_override is not None:
            return self.reason_override
        return "file URL resolved: yes" if self.resolved else "file URL resolved: no"


@dataclass(frozen=True)
class SourceReport:
    """Outcome of the discovery pass for one approved daily source."""

    source_id: str
    issuer: str
    status: str
    message: str = ""
    proposed: int = 0
    resolved: int = 0
    unresolved: int = 0
    excluded: int = 0


@dataclass(frozen=True)
class DiscoveryResult:
    """Everything one discovery run found."""

    rows: list[ProposalRow]
    excluded: list[ExcludedFund]
    source_reports: list[SourceReport]
    existing_skipped: int = 0


def _clean_text(value: str) -> str:
    text = html_module.unescape(_TAG.sub(" ", value))
    return " ".join(text.split())


def _detail_value(details: object, label: str) -> str | None:
    if not isinstance(details, list):
        return None
    wanted = label.strip().casefold()
    for entry in details:
        if not isinstance(entry, dict):
            continue
        key = str(entry.get("label") or "").strip().casefold()
        if key == wanted:
            value = entry.get("value")
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def _asset_class_from_label(label: str | None) -> AssetClass | None:
    if not label:
        return None
    lowered = label.casefold()
    if any(word in lowered for word in ("fixed income", "bond", "cash", "money market")):
        return AssetClass.fixed_income
    if "preferred share" in lowered:
        return AssetClass.fixed_income
    if any(word in lowered for word in ("commodit", "bullion")):
        return AssetClass.commodity
    if any(word in lowered for word in ("multi-asset", "balanced", "asset allocation")):
        return AssetClass.balanced
    if any(word in lowered for word in ("equit", "stock", "share")):
        return AssetClass.equity
    if any(word in lowered for word in ("crypto", "alternative", "digital asset")):
        return AssetClass.other
    return None


def _asset_class_from_name(name: str) -> AssetClass:
    lowered = name.casefold()
    if any(
        word in lowered
        for word in (
            "fixed income",
            "bond",
            "money market",
            "cash management",
            "high interest savings",
            "savings account",
            "preferred share",
        )
    ):
        return AssetClass.fixed_income
    if "balanced" in lowered or "asset allocation" in lowered:
        return AssetClass.balanced
    if any(word in lowered for word in ("gold", "bullion", "silver", "commodit")):
        return AssetClass.commodity
    if any(word in lowered for word in ("bitcoin", "ether", "crypto", "solana", "xrp")):
        return AssetClass.other
    return AssetClass.equity


def exchange_mic(label: str | None) -> str | None:
    """Map an issuer's exchange label to its ISO 10383 MIC, or ``None``."""
    if label is None:
        return None
    raw = " ".join(label.strip().split())
    if not raw:
        return None
    upper = raw.upper()
    if upper in {"CBOE", "NEO", "NEO EXCHANGE", "AEQUITAS NEO EXCHANGE INC."}:
        return "NEOE"
    if "CBOE" in upper:
        return "NEOE"
    if "AEQUITAS" in upper or "NEO EXCHANGE" in upper:
        return "NEOE"
    mic = normalize_exchange(raw)
    if mic is not None:
        return mic
    without_parenthetical = re.sub(r"\([^)]*\)", " ", raw).strip()
    mic = normalize_exchange(without_parenthetical)
    if mic is not None:
        return mic
    if "TORONTO STOCK EXCHANGE" in upper or "TSX" in upper:
        return "XTSE"
    return None


# ---------------------------------------------------------------------------
# BMO ETF listing


@dataclass(frozen=True)
class _BmoFund:
    ticker: str
    name: str
    asset_class: AssetClass
    exchange: str
    active: bool


_TR_ROW = re.compile(r"<tr\b([^>]*)>(.*?)</tr>", re.IGNORECASE | re.DOTALL)
_TD_CELL = re.compile(r"<td\b[^>]*>(.*?)</td>", re.IGNORECASE | re.DOTALL)
_TICKER_CELL = re.compile(r"^[A-Z][A-Z0-9]{0,7}(?:\.[A-Z])?$")
_BMO_FUND_HREF = re.compile(r"/products/exchange-traded-fund/([^\"'#?]+)/?", re.IGNORECASE)
_INACTIVE_CLASS = re.compile(r"\b(?:inactive|delisted|closed)\b", re.IGNORECASE)
_ASSET_CLASS_ATTR = re.compile(
    r"data-(?:asset[-_]?class|assetclass|category)\s*=\s*[\"']([^\"']+)[\"']",
    re.IGNORECASE,
)
_EXCHANGE_ATTR = re.compile(
    r"data-(?:exchange|listing[-_]?exchange)\s*=\s*[\"']([^\"']+)[\"']",
    re.IGNORECASE,
)
_ACTIVE_ATTR = re.compile(
    r"data-(?:active|fund[-_]?status)\s*=\s*[\"']([^\"']+)[\"']", re.IGNORECASE
)
_TICKER_ATTR = re.compile(r"data-ticker\s*=\s*[\"']([^\"']+)[\"']", re.IGNORECASE)
_ATTR_CLASS = re.compile(r"class\s*=\s*[\"']([^\"']*)[\"']", re.IGNORECASE)
_ASSET_CLASS_CELL = re.compile(
    r"<(?:td|span|div)\b[^>]*(?:class\s*=\s*[\"'][^\"']*asset[-_ ]?class[^\"']*[\"']|"
    r"data-column\s*=\s*[\"']asset[-_ ]?class[\"'])[^>]*>(.*?)</(?:td|span|div)>",
    re.IGNORECASE | re.DOTALL,
)


def _ticker_from_slug(slug: str) -> str:
    tail = slug.rstrip("/").rsplit("-", 1)[-1]
    return tail.upper()


def parse_bmo_fund_list(page: str) -> tuple[list[_BmoFund], list[ExcludedFund]]:
    """Parse the BMO ``Find an ETF`` listing table into ETF candidates.

    Each table row must link to an exchange-traded-fund product page. The
    ticker comes from the row's ticker cell (or a ``data-ticker`` attribute, or
    the last segment of the product URL). The issuer's asset-class label is
    read from ``data-asset-class`` / an ``asset-class`` cell when the row
    carries one; otherwise the fund name is classified. Rows marked inactive
    or delisted are returned as excluded.
    """
    funds: list[_BmoFund] = []
    excluded: list[ExcludedFund] = []
    seen: set[str] = set()
    for attrs, body in _TR_ROW.findall(page):
        anchor = None
        for match in _ANCHOR.finditer(body):
            href, text = match.group(1), match.group(2)
            if _BMO_FUND_HREF.search(href):
                anchor = (match.group(1), _clean_text(text))
                break
        if anchor is None:
            continue
        href, name = anchor
        if not name:
            continue
        ticker = ""
        ticker_attr = _TICKER_ATTR.search(attrs) or _TICKER_ATTR.search(body)
        if ticker_attr:
            ticker = ticker_attr.group(1).strip().upper()
        if not ticker:
            for cell in _TD_CELL.findall(body):
                text = _clean_text(cell).upper()
                if _TICKER_CELL.match(text):
                    ticker = text
                    break
        if not ticker:
            slug = _BMO_FUND_HREF.search(href)
            if slug:
                ticker = _ticker_from_slug(slug.group(1))
        if not ticker or ticker in seen:
            continue
        seen.add(ticker)
        class_attr = _ATTR_CLASS.search(attrs)
        active = True
        if class_attr and _INACTIVE_CLASS.search(class_attr.group(1)):
            active = False
        for status in _ACTIVE_ATTR.findall(attrs) + _ACTIVE_ATTR.findall(body):
            lowered = status.strip().casefold()
            if lowered in {"false", "inactive", "delisted", "closed"}:
                active = False
        if not active:
            excluded.append(
                ExcludedFund(
                    ticker=ticker,
                    issuer="bmo",
                    name=name,
                    reason="delisted or inactive in the issuer's listing",
                )
            )
            continue
        asset_label = None
        attr_match = _ASSET_CLASS_ATTR.search(attrs) or _ASSET_CLASS_ATTR.search(body)
        if attr_match:
            asset_label = html_module.unescape(attr_match.group(1)).strip()
        else:
            cell_match = _ASSET_CLASS_CELL.search(body)
            if cell_match:
                asset_label = _clean_text(cell_match.group(1))
        asset_class = _asset_class_from_label(asset_label) or _asset_class_from_name(name)
        exchange_label = None
        exchange_match = _EXCHANGE_ATTR.search(attrs) or _EXCHANGE_ATTR.search(body)
        if exchange_match:
            exchange_label = exchange_match.group(1)
        exchange = exchange_mic(exchange_label) or "XTSE"
        funds.append(
            _BmoFund(
                ticker=ticker,
                name=name,
                asset_class=asset_class,
                exchange=exchange,
                active=True,
            )
        )
    return funds, excluded


# ---------------------------------------------------------------------------
# Evolve product feed and category menu


@dataclass(frozen=True)
class _EvolveProduct:
    slug: str
    ticker: str
    name: str
    exchange: str
    file_ticker: str
    active: bool
    has_etf: bool
    inactive_reason: str = ""


_EVOLVE_MENU_TOKEN = re.compile(
    r"<h3\b[^>]*class=\"[^\"]*menu-title[^\"]*\"[^>]*>(.*?)</h3>"
    r"|<p\b[^>]*class=\"[^\"]*subheading[^\"]*\"[^>]*>(.*?)</p>"
    r"|<a\b[^>]*href=\"https://evolveetfs\.com/product/([^/\"]+)/\"[^>]*"
    r"class=\"[^\"]*single-product-container[^\"]*\"[^>]*>",
    re.IGNORECASE | re.DOTALL,
)


def evolve_categories_from_html(page: str) -> dict[str, tuple[str, ...]]:
    """Read each product slug's issuer category path from the products menu.

    The menu groups product cards under ``menu-title`` headings with optional
    ``subheading`` labels (for example ``Enhanced Yield`` / ``Equity`` or
    ``Cryptocurrency`` / ``Crypto with Modest Leverage``).
    """
    categories: dict[str, tuple[str, ...]] = {}
    group: str | None = None
    subgroup: str | None = None
    for match in _EVOLVE_MENU_TOKEN.finditer(page):
        if match.group(1) is not None:
            group = _clean_text(match.group(1)) or None
            subgroup = None
        elif match.group(2) is not None:
            subgroup = _clean_text(match.group(2)) or None
        else:
            slug = match.group(3).strip().lower()
            path = tuple(part for part in (group, subgroup) if part)
            if slug and slug not in categories:
                categories[slug] = path
    return categories


def evolve_asset_class(category_path: tuple[str, ...], name: str) -> AssetClass:
    """Map an Evolve menu path (issuer classification) to an asset class."""
    joined = " / ".join(category_path).casefold()
    if "crypto" in joined:
        return AssetClass.other
    if "cash" in joined or "fixed income" in joined or "preferred" in joined:
        return AssetClass.fixed_income
    if "commodit" in joined:
        return AssetClass.commodity
    if "all-in-one" in joined:
        return AssetClass.balanced if "balanced" in name.casefold() else AssetClass.equity
    if "balanced" in joined:
        return AssetClass.balanced
    label_class = _asset_class_from_label(joined)
    if label_class is not None:
        return label_class
    return _asset_class_from_name(name)


def _evolve_exchange(acf: dict[str, Any], detail_key: str, ticker: str) -> str:
    label = _detail_value(acf.get(detail_key), "listing exchange")
    mic = exchange_mic(label)
    if mic is not None:
        return mic
    display = acf.get("display_exchange_symbol")
    if acf.get("override_default_stock_exchange") and isinstance(display, str):
        override = exchange_mic(display)
        if override is not None:
            return override
    return "XTSE"


def parse_evolve_products(
    payload: object,
) -> tuple[list[_EvolveProduct], list[ExcludedFund]]:
    """Parse the Evolve WordPress product feed into primary ETF classes.

    The feed's ACF flags describe which series a fund has (``exclude_hedged_series``,
    ``include_unhedged_series``, ``include_usd_series``). Only the primary ETF
    series is a fund candidate; class A/F/L/V series are mutual-fund series and
    are not separate ETFs. Products with no ETF series and inactive products
    are returned as excluded.
    """
    if not isinstance(payload, list):
        raise ValueError("Evolve product feed must be a JSON list")
    products: list[_EvolveProduct] = []
    excluded: list[ExcludedFund] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        slug = str(item.get("slug") or "").strip().lower()
        title = item.get("title")
        raw_name = ""
        if isinstance(title, dict):
            raw_name = str(title.get("rendered") or "")
        name = _clean_text(raw_name)
        acf_any = item.get("acf")
        if not isinstance(acf_any, dict):
            continue
        acf: dict[str, Any] = acf_any
        base = str(acf.get("ticker_symbol") or "").strip().upper()
        if not base:
            continue
        include_hedged = not bool(acf.get("exclude_hedged_series", False))
        include_unhedged = bool(acf.get("include_unhedged_series", False))
        include_usd = bool(acf.get("include_usd_series", False))
        classes: list[tuple[str, str, str]] = []
        if include_hedged:
            classes.append(("H", base, "series_details"))
        if include_unhedged:
            ticker = base if not include_hedged else f"{base}.B"
            classes.append(("B", ticker, "series_b_details"))
        if include_usd:
            classes.append(("U", f"{base}.U", "series_u_details"))
        if not classes:
            excluded.append(
                ExcludedFund(
                    ticker=base or slug.upper(),
                    issuer="evolve",
                    name=name,
                    reason="mutual-fund series only (no ETF class)",
                )
            )
            continue
        active = acf.get("active_fund", True) is not False
        inactive_reason = ""
        if not active:
            inactive_reason = "delisted or inactive in the issuer's product feed"
        elif acf.get("coming_soon") is True:
            active = False
            inactive_reason = "not yet listed (coming soon)"
        _, ticker, detail_key = classes[0]
        exchange = _evolve_exchange(acf, detail_key, ticker)
        if not active:
            excluded.append(
                ExcludedFund(
                    ticker=ticker,
                    issuer="evolve",
                    name=name,
                    reason=inactive_reason,
                )
            )
            continue
        products.append(
            _EvolveProduct(
                slug=slug,
                ticker=ticker,
                name=name,
                exchange=exchange,
                file_ticker=base,
                active=True,
                has_etf=True,
            )
        )
    return products, excluded


def _evolve_funds(
    products: list[_EvolveProduct],
    categories: dict[str, tuple[str, ...]],
    *,
    source_id: str,
    source_ids: tuple[str, ...],
) -> list[DiscoveredFund]:
    funds: list[DiscoveredFund] = []
    for product in products:
        path = categories.get(product.slug, ())
        asset_class = evolve_asset_class(path, product.name)
        params: dict[str, str] = {}
        if product.file_ticker and product.file_ticker != product.ticker:
            params["evolve_file_ticker"] = product.file_ticker
        funds.append(
            DiscoveredFund(
                ticker=product.ticker,
                issuer="evolve",
                name=product.name,
                asset_class=asset_class,
                exchange=product.exchange,
                params=params,
                source_id=source_id,
            )
        )
    return funds


# ---------------------------------------------------------------------------
# Purpose fund list


@dataclass(frozen=True)
class _PurposeFund:
    ticker: str
    slug: str
    name: str
    asset_class: AssetClass
    exchange: str


def _purpose_asset_class(value: object) -> AssetClass | None:
    labels: list[str] = []

    def collect(node: object) -> None:
        if isinstance(node, str):
            if node.strip():
                labels.append(node.strip())
        elif isinstance(node, dict):
            fields = node.get("fields")
            if isinstance(fields, dict):
                for key in ("displayName", "className", "name"):
                    if isinstance(fields.get(key), str):
                        labels.append(fields[key].strip())
            for key in ("displayName", "className", "name", "slug"):
                if isinstance(node.get(key), str):
                    labels.append(node[key].strip())
        elif isinstance(node, list):
            for item in node:
                collect(item)

    collect(value)
    for label in labels:
        mapped = _asset_class_from_label(label)
        if mapped is not None:
            return mapped
    return None


def _purpose_exchange(item: dict[str, Any]) -> str | None:
    label = item.get("exchange")
    if isinstance(label, str) and label.strip():
        return exchange_mic(label)
    return "XTSE"


def parse_purpose_funds(
    payload: object, *, source_id: str = "purpose_daily"
) -> tuple[list[DiscoveredFund], list[ExcludedFund]]:
    """Parse a Purpose fund-list JSON response into ETF candidates.

    The response can be a list, an object wrapping a list under ``funds`` /
    ``data`` / ``items`` / ``results``, or a mapping of slug to fund object.
    Each fund's ``series`` entries with ``type == "etf"`` identify the ETF;
    funds with only mutual-fund series are excluded. ``urlName`` becomes the
    ``purpose_slug`` collector parameter.
    """
    items: list[tuple[str, object]] = []
    if isinstance(payload, list):
        items = [("", item) for item in payload]
    elif isinstance(payload, dict):
        wrapped = False
        for key in ("funds", "data", "items", "results"):
            value = payload.get(key)
            if isinstance(value, list):
                items = [
                    (str(item.get("slug") or ""), item) for item in value if isinstance(item, dict)
                ]
                wrapped = True
                break
        if not wrapped:
            items = [(str(key), value) for key, value in payload.items() if isinstance(value, dict)]
    else:
        raise ValueError("Purpose fund list must be a JSON list or object")
    funds: list[DiscoveredFund] = []
    excluded: list[ExcludedFund] = []
    for key, raw in items:
        if not isinstance(raw, dict):
            continue
        item: dict[str, Any] = raw
        name = str(item.get("name") or item.get("legalName") or "").strip()
        slug = ""
        for candidate in ("urlName", "url_name", "slug", "url"):
            value = item.get(candidate)
            if isinstance(value, str) and value.strip():
                slug = value.strip().strip("/").rsplit("/", 1)[-1]
                break
        if not slug:
            slug = key.strip().strip("/").rsplit("/", 1)[-1]
        if not name:
            continue
        series = item.get("series")
        ticker = ""
        has_etf = False
        if isinstance(series, dict) and series:
            etf_entries: list[tuple[str, dict[str, Any]]] = []
            for series_key, series_value in series.items():
                if not isinstance(series_value, dict):
                    continue
                if str(series_value.get("type") or "").casefold() == "etf":
                    etf_entries.append((str(series_key), series_value))
            if etf_entries:
                chosen = next(
                    (entry for entry in etf_entries if entry[0].strip().upper() == "ETF"),
                    etf_entries[0],
                )
                ticker = str(chosen[1].get("code") or "").strip().upper()
                has_etf = bool(ticker)
        else:
            ticker = str(item.get("code") or item.get("ticker") or "").strip().upper()
            has_etf = bool(ticker)
        if not ticker:
            ticker = str(item.get("code") or item.get("ticker") or "").strip().upper()
        if not has_etf:
            excluded.append(
                ExcludedFund(
                    ticker=ticker or slug.upper(),
                    issuer="purpose",
                    name=name,
                    reason="mutual-fund series only (no ETF class)",
                )
            )
            continue
        active = True
        status = str(item.get("status") or "").strip().casefold()
        if (
            item.get("active") is False
            or item.get("isActive") is False
            or status in {"inactive", "delisted", "closed"}
        ):
            active = False
        if not active:
            excluded.append(
                ExcludedFund(
                    ticker=ticker,
                    issuer="purpose",
                    name=name,
                    reason="delisted or inactive in the issuer's fund list",
                )
            )
            continue
        asset_class = _purpose_asset_class(item.get("assetClass")) or _asset_class_from_name(name)
        exchange = _purpose_exchange(item)
        if exchange is None:
            excluded.append(
                ExcludedFund(
                    ticker=ticker,
                    issuer="purpose",
                    name=name,
                    reason=f"unknown exchange label {item.get('exchange')!r}",
                )
            )
            continue
        funds.append(
            DiscoveredFund(
                ticker=ticker,
                issuer="purpose",
                name=name,
                asset_class=asset_class,
                exchange=exchange,
                params={"purpose_slug": slug},
                source_id=source_id,
            )
        )
    return funds, excluded


# ---------------------------------------------------------------------------
# Vanguard product listing and Global X/BMO quarterly-disclosure listings

_META_NAME_CONTENT = re.compile(
    r"<meta\b[^>]*\bname=[\"']([^\"']+)[\"'][^>]*\bcontent=[\"']([^\"']*)[\"']",
    re.IGNORECASE,
)
_META_CONTENT_NAME = re.compile(
    r"<meta\b[^>]*\bcontent=[\"']([^\"']*)[\"'][^>]*\bname=[\"']([^\"']+)[\"']",
    re.IGNORECASE,
)
_H1_TICKER = re.compile(r"<h1\b[^>]*>\(([^)]+)\)\s*([^<]+)</h1>", re.IGNORECASE)
_VANGUARD_QPD = re.compile(
    r"https://fund-docs\.vanguard\.com/qpd-([A-Za-z0-9.\-]+)-en\.pdf", re.IGNORECASE
)
_GLOBALX_FUNDS = re.compile(r"const\s+funds\s*=\s*(\[.*?\])\s*;", re.DOTALL)
_BMO_QPD_PDF = re.compile(r"(?:^|/)bmo([A-Za-z0-9.]+)_qpd-Eng\.pdf(?:$|\?)", re.IGNORECASE)


@dataclass(frozen=True)
class VanguardProduct:
    """One ETF product page on vanguard.ca."""

    ticker: str
    name: str
    asset_class: AssetClass
    disclosure_url: str | None


@dataclass(frozen=True)
class GlobalXProduct:
    """One ETF product from the Global X Canada product listing."""

    ticker: str
    name: str
    asset_class: AssetClass
    slug: str
    url: str


def _meta_tags(page: str) -> dict[str, str]:
    tags: dict[str, str] = {}
    for match in _META_NAME_CONTENT.finditer(page):
        name = match.group(1).strip().casefold()
        tags.setdefault(name, html_module.unescape(match.group(2)).strip())
    for match in _META_CONTENT_NAME.finditer(page):
        name = match.group(2).strip().casefold()
        tags.setdefault(name, html_module.unescape(match.group(1)).strip())
    return tags


def vanguard_product_urls(sitemap: str) -> list[str]:
    """Return the ETF product-page URLs listed in the issuer's sitemap."""
    urls = re.findall(r"<loc>\s*([^<]+?)\s*</loc>", sitemap)
    selected = [url.strip() for url in urls if VANGUARD_PRODUCT_MARKER in url]
    return sorted(dict.fromkeys(selected))


def parse_vanguard_product(page: str, url: str = "") -> VanguardProduct | None:
    """Parse one Vanguard ETF product page into its ticker, name and class."""
    tags = _meta_tags(page)
    ticker = tags.get("ticker", "").strip().upper()
    name = ""
    heading = _H1_TICKER.search(page)
    if heading:
        ticker = ticker or heading.group(1).strip().upper()
        name = _clean_text(heading.group(2))
    if not name:
        name = _clean_text(tags.get("og:title") or tags.get("twitter:title") or "")
    if not ticker or not name:
        return None
    asset_class = _asset_class_from_label(tags.get("asset-class")) or _asset_class_from_name(name)
    disclosure = _VANGUARD_QPD.search(page)
    disclosure_url = disclosure.group(0) if disclosure else None
    if (
        disclosure_url is not None
        and f"qpd-{ticker}-en".casefold() not in disclosure_url.casefold()
    ):
        disclosure_url = None
    return VanguardProduct(
        ticker=ticker,
        name=name,
        asset_class=asset_class,
        disclosure_url=disclosure_url,
    )


def _globalx_asset_class(item: dict[str, Any]) -> AssetClass:
    main = [str(value).strip().casefold() for value in (item.get("main_classes") or [])]
    asset = [str(value).strip().casefold() for value in (item.get("asset") or [])]
    name = str(item.get("name") or "").casefold()
    labels = " ".join(main + asset)
    if "bitcoin" in labels or "cryptocurrenc" in labels or "ether" in labels:
        return AssetClass.other
    if "multi-asset" in main:
        return AssetClass.balanced
    if "fixed income" in main:
        return AssetClass.fixed_income
    if "equity" in main:
        return AssetClass.equity
    if "currency" in labels:
        return AssetClass.other
    if any(
        phrase in name
        for phrase in (
            "miners",
            "producer equity",
            "uranium covered call",
        )
    ):
        return AssetClass.equity
    if any(
        phrase in name
        for phrase in (
            "gold etf",
            "silver etf",
            "silver covered call",
            "crude oil",
            "natural gas",
            "gold yield",
        )
    ):
        return AssetClass.commodity
    mapped = _asset_class_from_label(labels)
    if mapped is not None:
        return mapped
    return _asset_class_from_name(name)


def parse_globalx_products(page: str) -> list[GlobalXProduct]:
    """Parse the embedded fund array on ``globalx.ca/products``."""
    match = _GLOBALX_FUNDS.search(page)
    if not match:
        return []
    try:
        payload = json.loads(match.group(1))
    except ValueError:
        return []
    if not isinstance(payload, list):
        return []
    products: list[GlobalXProduct] = []
    seen: set[str] = set()
    for item in payload:
        if not isinstance(item, dict):
            continue
        ticker = str(item.get("ticker") or "").strip().upper()
        name = _clean_text(str(item.get("name") or ""))
        if not ticker or not name or ticker in seen:
            continue
        seen.add(ticker)
        url = str(item.get("url") or "").strip()
        slug = url.rstrip("/").rsplit("/", 1)[-1].strip().lower() if url else ""
        if not slug:
            slug = ticker.lower().replace(".", "-")
        if not url:
            url = f"https://www.globalx.ca/product/{slug}"
        products.append(
            GlobalXProduct(
                ticker=ticker,
                name=name,
                asset_class=_globalx_asset_class(item),
                slug=slug,
                url=url,
            )
        )
    return products


def parse_bmo_qpd_listing(page: str) -> list[tuple[str, str, str]]:
    """Return ``(ticker, name, pdf_url)`` from the BMO document listing.

    BMO names each English quarterly disclosure file ``bmo<TICKER>_qpd-Eng.pdf``;
    the ticker is read from that exact file name and the anchor text is used as
    the fund name when present.
    """
    entries: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for match in _ANCHOR.finditer(page):
        href = html_module.unescape(match.group(1)).strip()
        pdf = _BMO_QPD_PDF.search(href)
        if not pdf:
            continue
        ticker = pdf.group(1).strip().upper()
        if not ticker or ticker in seen:
            continue
        seen.add(ticker)
        text = _clean_text(match.group(2))
        name = text if text and text.upper() != ticker else f"BMO {ticker} ETF"
        entries.append((ticker, name, urljoin("https://bmogam.com/", href)))
    return entries


def _source_ids_for_issuer(issuer: str, sources: dict[str, Source]) -> tuple[str, ...]:
    related = [
        source
        for source in sources.values()
        if source.issuer == issuer and is_collectable(source) and source.kind in _SOURCE_KIND_ORDER
    ]
    related.sort(key=lambda source: (_SOURCE_KIND_ORDER[source.kind], source.id))
    return tuple(source.id for source in related)


def _get(client: PoliteClient, source: Source, url: str) -> httpx.Response:
    try:
        response = client.get(url, source=source)
    except RobotsDisallowedError as exc:
        raise _BlockedProbe(f"robots/terms gate refused {url}: {exc}") from exc
    except HTTPRetryError as exc:
        raise _BlockedProbe(f"HTTP retry exhausted for {url}: {exc}") from exc
    except httpx.HTTPError as exc:
        raise _BlockedProbe(f"{type(exc).__name__} for {url}: {exc}") from exc
    if response.status_code != 200:
        raise _ProbeError(f"HTTP {response.status_code} for {url}")
    return response


def _fetch_bmo(
    client: PoliteClient, source: Source, source_ids: tuple[str, ...]
) -> tuple[list[DiscoveredFund], list[ExcludedFund]]:
    response = _get(client, source, BMO_LIST_URL)
    bmo_funds, excluded = parse_bmo_fund_list(response.text)
    if not bmo_funds and not excluded:
        raise _ProbeError(f"no ETF rows parsed from {BMO_LIST_URL}")
    funds = [
        DiscoveredFund(
            ticker=item.ticker,
            issuer="bmo",
            name=item.name,
            asset_class=item.asset_class,
            exchange=item.exchange,
            params={},
            source_id=source.id,
        )
        for item in bmo_funds
    ]
    return funds, excluded


def _fetch_evolve(
    client: PoliteClient, source: Source, source_ids: tuple[str, ...]
) -> tuple[list[DiscoveredFund], list[ExcludedFund]]:
    response = _get(client, source, EVOLVE_PRODUCTS_API)
    try:
        payload: object = json.loads(response.text)
    except ValueError as exc:
        raise _ProbeError(f"invalid JSON from {EVOLVE_PRODUCTS_API}: {exc}") from exc
    products, excluded = parse_evolve_products(payload)
    menu = _get(client, source, EVOLVE_PRODUCTS_HTML)
    categories = evolve_categories_from_html(menu.text)
    if products and not categories:
        raise _ProbeError(f"no product categories parsed from {EVOLVE_PRODUCTS_HTML}")
    funds = _evolve_funds(products, categories, source_id=source.id, source_ids=source_ids)
    return funds, excluded


def _fetch_purpose(
    client: PoliteClient, source: Source, source_ids: tuple[str, ...]
) -> tuple[list[DiscoveredFund], list[ExcludedFund]]:
    response = _get(client, source, PURPOSE_FUNDS_API)
    try:
        payload: object = json.loads(response.text)
    except ValueError as exc:
        raise _ProbeError(f"invalid JSON from {PURPOSE_FUNDS_API}: {exc}") from exc
    return parse_purpose_funds(payload, source_id=source.id)


def _destination(
    fund: DiscoveredFund,
) -> str:
    if fund.issuer == "purpose":
        slug = fund.params.get("purpose_slug", "")
        return PURPOSE_FUND_URL.format(slug=quote(slug, safe="-"))
    if fund.issuer == "evolve":
        ticker = fund.params.get("evolve_file_ticker", fund.ticker)
        return EVOLVE_HOLDINGS_URL.format(ticker=quote(ticker.upper(), safe=".-_"))
    return ""


def _probe(
    client: PoliteClient, source: Source, url: str
) -> tuple[int | None, httpx.Response | None, str]:
    try:
        response = client.get(url, source=source)
    except (RobotsDisallowedError, HTTPRetryError, httpx.HTTPError, ValueError) as exc:
        return None, None, f"{type(exc).__name__}: {exc}"
    return response.status_code, response, ""


def _resolve_daily_file(
    client: PoliteClient, source: Source, fund: DiscoveredFund, today: date
) -> tuple[bool, str, str]:
    if source.id == "evolve_daily":
        url = _destination(fund)
        status, response, error = _probe(client, source, url)
        if error:
            return False, url, error
        if status != 200 or response is None:
            return False, url, f"HTTP {status}"
        content_type = response.headers.get("content-type", "")
        if "csv" not in content_type.casefold() and not response.content.startswith(b"TICKER"):
            return False, url, f"HTTP 200 but content-type {content_type!r}"
        return True, url, "HTTP 200 CSV"
    if source.id == "purpose_daily":
        url = _destination(fund)
        status, response, error = _probe(client, source, url)
        if error:
            return False, url, error
        if status != 200 or response is None:
            return False, url, f"HTTP {status}"
        content_type = response.headers.get("content-type", "")
        if "json" not in content_type.casefold():
            return False, url, f"HTTP 200 but content-type {content_type!r}"
        return True, url, "HTTP 200 JSON"
    if source.id == "bmo_daily":
        last_url = ""
        last_detail = "no candidate dates"
        ticker = quote(fund.ticker.upper(), safe=".-_")
        for day in candidate_days(today):
            url = BMO_HOLDINGS_URL.format(ticker=ticker, stamp=day.strftime("%Y%m%d"))
            last_url = url
            status, response, error = _probe(client, source, url)
            if error:
                return False, url, error
            if status == 404:
                last_detail = "HTTP 404 on candidate business days"
                continue
            if status != 200 or response is None:
                return False, url, f"HTTP {status}"
            if not response.content.startswith(b"PK"):
                return False, url, "HTTP 200 but response is not an XLSX archive"
            return True, url, "HTTP 200 XLSX"
        return False, last_url, last_detail
    return False, "", "no file URL rule for this source"


def discover_universe(
    client: PoliteClient,
    sources: dict[str, Source],
    existing_funds: list[Fund] | tuple[Fund, ...],
    *,
    today: date,
    only_sources: set[str] | None = None,
) -> DiscoveryResult:
    """Read every approved daily source's fund list and check candidate files.

    Only sources whose terms allow collection are contacted; a source that is
    not allowed is skipped without a request. Each candidate's daily file is
    fetched through the same polite client, subject to the source's per-host
    interval and robots rules.
    """
    existing = {fund.ticker.upper() for fund in existing_funds}
    seen: set[str] = set()
    rows: list[ProposalRow] = []
    excluded: list[ExcludedFund] = []
    reports: list[SourceReport] = []
    existing_skipped = 0
    daily_sources = sorted(
        (
            source
            for source in sources.values()
            if source.kind is SourceKind.daily_holdings and is_collectable(source)
        ),
        key=lambda source: source.id,
    )
    for source in daily_sources:
        if only_sources is not None and source.id not in only_sources:
            continue
        if source.id not in _DISCOVERY_URLS:
            reports.append(
                SourceReport(
                    source_id=source.id,
                    issuer=source.issuer,
                    status="error",
                    message="no discovery endpoint is known for this source",
                )
            )
            continue
        source_ids = _source_ids_for_issuer(source.issuer, sources)
        try:
            if source.id == "bmo_daily":
                funds, source_excluded = _fetch_bmo(client, source, source_ids)
            elif source.id == "evolve_daily":
                funds, source_excluded = _fetch_evolve(client, source, source_ids)
            elif source.id == "purpose_daily":
                funds, source_excluded = _fetch_purpose(client, source, source_ids)
            else:  # pragma: no cover - guarded by _DISCOVERY_URLS
                raise _ProbeError(f"unsupported discovery source {source.id}")
        except _BlockedProbe as exc:
            reports.append(
                SourceReport(
                    source_id=source.id,
                    issuer=source.issuer,
                    status="blocked",
                    message=str(exc),
                )
            )
            continue
        except _ProbeError as exc:
            reports.append(
                SourceReport(
                    source_id=source.id,
                    issuer=source.issuer,
                    status="error",
                    message=str(exc),
                )
            )
            continue
        source_excluded = [
            ExcludedFund(
                ticker=item.ticker,
                issuer=source.issuer,
                name=item.name,
                reason=item.reason,
            )
            for item in source_excluded
            if item.ticker.upper() not in existing
        ]
        excluded.extend(source_excluded)
        source_rows: list[ProposalRow] = []
        for fund in funds:
            ticker = fund.ticker.upper()
            if ticker in existing:
                existing_skipped += 1
                continue
            if ticker in seen:
                continue
            seen.add(ticker)
            resolved, file_url, detail = _resolve_daily_file(client, source, fund, today)
            source_rows.append(
                ProposalRow(
                    fund=fund,
                    source_ids=source_ids,
                    file_url=file_url,
                    resolved=resolved,
                    detail=detail,
                )
            )
        rows.extend(source_rows)
        resolved_count = sum(1 for row in source_rows if row.resolved)
        reports.append(
            SourceReport(
                source_id=source.id,
                issuer=source.issuer,
                status="ok",
                proposed=len(source_rows),
                resolved=resolved_count,
                unresolved=len(source_rows) - resolved_count,
                excluded=len(source_excluded),
            )
        )
    rows.sort(key=lambda row: (row.fund.issuer, row.fund.ticker))
    excluded.sort(key=lambda item: (item.issuer, item.ticker))
    return DiscoveryResult(
        rows=rows,
        excluded=excluded,
        source_reports=reports,
        existing_skipped=existing_skipped,
    )


def _fetch_vanguard_qpd(
    client: PoliteClient, source: Source, source_ids: tuple[str, ...]
) -> tuple[list[tuple[DiscoveredFund, str]], list[ExcludedFund]]:
    response = _get(client, source, VANGUARD_SITEMAP_URL)
    product_urls = vanguard_product_urls(response.text)
    if not product_urls:
        raise _ProbeError(f"no ETF product pages found in {VANGUARD_SITEMAP_URL}")
    funds: list[tuple[DiscoveredFund, str]] = []
    excluded: list[ExcludedFund] = []
    for product_url in product_urls:
        page = _get(client, source, product_url)
        product = parse_vanguard_product(page.text, product_url)
        if product is None:
            excluded.append(
                ExcludedFund(
                    ticker=product_url.rstrip("/").rsplit("/", 1)[-1],
                    issuer=source.issuer,
                    name=product_url,
                    reason="product page names no ETF ticker",
                )
            )
            continue
        fund = DiscoveredFund(
            ticker=product.ticker,
            issuer=source.issuer,
            name=product.name,
            asset_class=product.asset_class,
            exchange="XTSE",
            params={},
            source_id=source.id,
        )
        funds.append((fund, product.disclosure_url or product_url))
    return funds, excluded


def _fetch_globalx_qpd(
    client: PoliteClient, source: Source, source_ids: tuple[str, ...]
) -> tuple[list[tuple[DiscoveredFund, str]], list[ExcludedFund]]:
    response = _get(client, source, GLOBALX_PRODUCTS_URL)
    products = parse_globalx_products(response.text)
    if not products:
        raise _ProbeError(f"no ETF products parsed from {GLOBALX_PRODUCTS_URL}")
    funds = [
        (
            DiscoveredFund(
                ticker=product.ticker,
                issuer=source.issuer,
                name=product.name,
                asset_class=product.asset_class,
                exchange="XTSE",
                params={},
                source_id=source.id,
            ),
            product.url,
        )
        for product in products
    ]
    return funds, []


def _fetch_bmo_qpd(
    client: PoliteClient, source: Source, source_ids: tuple[str, ...]
) -> tuple[list[tuple[DiscoveredFund, str]], list[ExcludedFund]]:
    response = _get(client, source, BMO_QPD_LISTING_URL)
    entries = parse_bmo_qpd_listing(response.text)
    if not entries:
        raise _ProbeError(f"no English quarterly disclosures parsed from {BMO_QPD_LISTING_URL}")
    funds = [
        (
            DiscoveredFund(
                ticker=ticker,
                issuer=source.issuer,
                name=name,
                asset_class=_asset_class_from_name(name),
                exchange="XTSE",
                params={},
                source_id=source.id,
            ),
            pdf_url,
        )
        for ticker, name, pdf_url in entries
    ]
    return funds, []


def _fetch_purpose_qpd(
    client: PoliteClient, source: Source, source_ids: tuple[str, ...]
) -> tuple[list[tuple[DiscoveredFund, str]], list[ExcludedFund]]:
    response = _get(client, source, PURPOSE_FUNDS_API)
    try:
        payload: object = json.loads(response.text)
    except ValueError as exc:
        raise _ProbeError(f"invalid JSON from {PURPOSE_FUNDS_API}: {exc}") from exc
    parsed, excluded = parse_purpose_funds(payload, source_id=source.id)
    funds = [
        (
            fund,
            PURPOSE_FUND_URL.format(slug=quote(fund.params.get("purpose_slug", ""), safe="-")),
        )
        for fund in parsed
    ]
    return funds, excluded


def _fetch_evolve_qpd(
    client: PoliteClient, source: Source, source_ids: tuple[str, ...]
) -> tuple[list[tuple[DiscoveredFund, str]], list[ExcludedFund]]:
    parsed, excluded = _fetch_evolve(client, source, source_ids)
    funds: list[tuple[DiscoveredFund, str]] = []
    for fund in parsed:
        stem = fund.params.get("evolve_file_ticker", fund.ticker)
        funds.append((fund, f"https://evolveetfs.com/product/{stem.upper()}/"))
    return funds, excluded


_QPD_DISCOVERY = {
    "bmo_qpd": _fetch_bmo_qpd,
    "evolve_qpd": _fetch_evolve_qpd,
    "globalx_ca_qpd": _fetch_globalx_qpd,
    "purpose_qpd": _fetch_purpose_qpd,
    "vanguard_ca_qpd": _fetch_vanguard_qpd,
}


def discover_qpd_universe(
    client: PoliteClient,
    sources: dict[str, Source],
    existing_funds: list[Fund] | tuple[Fund, ...],
    *,
    only_sources: set[str] | None = None,
) -> DiscoveryResult:
    """Read every approved quarterly-disclosure listing and propose missing ETFs.

    Only collectable ``quarterly_disclosure`` sources with a known listing
    parser are contacted, through ``PoliteClient`` so the terms gate, robots
    rules and each issuer's recorded interval apply to every request.
    """
    existing = {fund.ticker.upper() for fund in existing_funds}
    seen: set[str] = set()
    rows: list[ProposalRow] = []
    excluded: list[ExcludedFund] = []
    reports: list[SourceReport] = []
    existing_skipped = 0
    disclosure_sources = sorted(
        (
            source
            for source in sources.values()
            if source.kind is SourceKind.quarterly_disclosure
            and is_collectable(source)
            and source.issuer != "synthetic"
        ),
        key=lambda source: source.id,
    )
    for source in disclosure_sources:
        if only_sources is not None and source.id not in only_sources:
            continue
        fetch = _QPD_DISCOVERY.get(source.id)
        if fetch is None:
            reports.append(
                SourceReport(
                    source_id=source.id,
                    issuer=source.issuer,
                    status="error",
                    message="no quarterly-disclosure listing parser is known for this source",
                )
            )
            continue
        source_ids = _source_ids_for_issuer(source.issuer, sources)
        try:
            listed, source_excluded = fetch(client, source, source_ids)
        except _BlockedProbe as exc:
            reports.append(
                SourceReport(
                    source_id=source.id,
                    issuer=source.issuer,
                    status="blocked",
                    message=str(exc),
                )
            )
            continue
        except _ProbeError as exc:
            reports.append(
                SourceReport(
                    source_id=source.id,
                    issuer=source.issuer,
                    status="error",
                    message=str(exc),
                )
            )
            continue
        source_excluded = [
            ExcludedFund(
                ticker=item.ticker,
                issuer=source.issuer,
                name=item.name,
                reason=item.reason,
            )
            for item in source_excluded
            if item.ticker.upper() not in existing
        ]
        excluded.extend(source_excluded)
        source_rows: list[ProposalRow] = []
        for fund, file_url in listed:
            ticker = fund.ticker.upper()
            if ticker in existing:
                existing_skipped += 1
                continue
            if ticker in seen:
                continue
            seen.add(ticker)
            source_rows.append(
                ProposalRow(
                    fund=fund,
                    source_ids=source_ids,
                    file_url=file_url,
                    resolved=True,
                    detail=f"listed by {source.id}",
                    reason_override="listed in issuer disclosure listing: yes",
                )
            )
        rows.extend(source_rows)
        reports.append(
            SourceReport(
                source_id=source.id,
                issuer=source.issuer,
                status="ok",
                proposed=len(source_rows),
                resolved=len(source_rows),
                unresolved=0,
                excluded=len(source_excluded),
            )
        )
    rows.sort(key=lambda row: (row.fund.issuer, row.fund.ticker))
    excluded.sort(key=lambda item: (item.issuer, item.ticker))
    return DiscoveryResult(
        rows=rows,
        excluded=excluded,
        source_reports=reports,
        existing_skipped=existing_skipped,
    )


def _params_text(params: dict[str, str]) -> str:
    return ";".join(f"{key}={value}" for key, value in params.items())


def proposal_csv_rows(rows: list[ProposalRow]) -> list[dict[str, str]]:
    """Return proposal rows in the exact CSV column order."""
    output: list[dict[str, str]] = []
    for row in rows:
        fund = row.fund
        output.append(
            {
                "ticker": fund.ticker,
                "issuer": fund.issuer,
                "name": fund.name,
                "asset_class": fund.asset_class.value,
                "source_ids": ";".join(row.source_ids),
                "exchange": fund.exchange,
                "params": _params_text(fund.params),
                "reason": row.reason,
            }
        )
    return output


def write_proposal_csv(path: Path, rows: list[ProposalRow]) -> None:
    """Write the proposal CSV; never touches ``config/funds.csv``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(PROPOSAL_COLUMNS))
        writer.writeheader()
        writer.writerows(proposal_csv_rows(rows))
