"""Collector for Evolve ETFs daily holdings CSV.

The static download URL never changes, and the CSV itself has no date. The
fund page states the holdings date ("Holdings As at October 07, 2026"), so the
collector fetches the page first and records that date as the raw file's
as-of hint. The page is saved for the metrics pass, which reads the same one
(``_evolve_page``). The CSV request is conditional so an unchanged file
produces a 304 and no new version. The source's recorded minimum interval is
10 seconds; ``PoliteClient`` enforces it and tests use the injectable clock.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from pathlib import Path

import httpx

from etfh.collect._evolve_page import product_page_url, save_product_page
from etfh.collect.registry import CollectError
from etfh.http import HTTPRetryError, PoliteClient, RobotsDisallowedError
from etfh.registry import Fund, Source, load_sources
from etfh.storage import RawStore
from etfh.types import RawFile

__all__ = ["COLLECTORS", "EvolveCollector", "holdings_date_from_page", "holdings_file_ticker"]

_SOURCE_ID = "evolve_daily"
_FILE_URL = "https://evolveetfs.com/wp-content/uploads/holdings/{ticker}.csv"
_CONFIG_PATH = Path("config/sources.yaml")
_DATE_FORMATS = ("%B %d, %Y", "%b %d, %Y")
_TAGS = re.compile(r"<[^>]+>")
_HOLDINGS_DATE = re.compile(
    r"Holdings\s+As at\s+([A-Za-z]+ \d{1,2},\s*\d{4})",
    re.IGNORECASE,
)
_HOLDINGS_TABLE_DATE = re.compile(
    r"<p\b[^>]*>\s*As at\s+([A-Za-z]+ \d{1,2},\s*\d{4})\s*</p>\s*"
    r"<table\b[^>]*\bid=[\"']portfolio-holdings[\"']",
    re.IGNORECASE | re.DOTALL,
)


def holdings_file_ticker(fund: Fund) -> str:
    """The fund's published holdings-file stem (and product-page slug base).

    Evolve names a fund's CSV and product page after the product ticker, which
    differs from the listed class ticker for USD-only funds (``HISU.U`` ->
    ``HISU.csv`` and ``/product/hisu``); such a fund records the published stem
    in ``evolve_file_ticker``.
    """
    return fund.params.get("evolve_file_ticker") or fund.ticker.upper()


def _date_from_phrase(candidate: str) -> date | None:
    normalized = re.sub(r"\s+", " ", candidate).strip()
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(normalized, fmt).date()  # noqa: DTZ007
        except ValueError:
            continue
    return None


def holdings_date_from_page(html: str) -> date | None:
    """Extract the holdings as-of date stated on an Evolve fund page.

    Older pages say "Holdings As at <date>"; the current product template puts
    "As at <date>" in the paragraph immediately before the
    ``portfolio-holdings`` table. The explicit holdings-table date is checked
    first so the NAV or distribution "As at" dates can never be mistaken for
    the holdings date.
    """
    table_match = _HOLDINGS_TABLE_DATE.search(html)
    if table_match is not None:
        parsed = _date_from_phrase(table_match.group(1))
        if parsed is not None:
            return parsed
    text = _TAGS.sub(" ", html)
    match = _HOLDINGS_DATE.search(text)
    if match is None:
        return None
    return _date_from_phrase(match.group(1))


class EvolveCollector:
    """Fetch the holdings CSV and the fund page that dates it.

    The registry binds the source the CLI passes (``--config DIR``) by setting
    ``source`` on a fresh copy; only when it is ``None`` does the collector
    fall back to the default config. Every request is gated with that
    source, so the terms gate always checks the config the CLI selected.
    """

    source_id = _SOURCE_ID
    source: Source | None = None

    def fetch(
        self,
        fund: Fund,
        day: date,
        client: PoliteClient,
        store: RawStore,
    ) -> list[RawFile]:
        """Fetch the page's holdings date, then the CSV it links to."""
        source = self._resolve_source(fund)
        stem = holdings_file_ticker(fund)
        page_url = product_page_url(fund)
        file_url = _FILE_URL.format(ticker=stem)
        page = self._get(client, source, page_url, fund)
        save_product_page(store, page, url=page_url, day=day, fetched_at=datetime.now(UTC))
        as_of_hint = holdings_date_from_page(page.text)
        if as_of_hint is None:
            raise CollectError(
                self.source_id,
                fund,
                f"no holdings 'As at' date found on {page_url}",
            )
        etag, last_modified = _conditional_headers(store, self.source_id, fund.ticker)
        file_response = self._get(
            client,
            source,
            file_url,
            fund,
            etag=etag,
            last_modified=last_modified,
        )
        if file_response.status_code == 304:
            return []
        content_type = file_response.headers.get("content-type", "")
        if "csv" not in content_type.lower():
            raise CollectError(
                self.source_id,
                fund,
                f"expected CSV from {file_url}, got content-type {content_type!r}",
            )
        raw = store.write(
            file_response.content,
            source_id=source.id,
            issuer=source.issuer,
            fund_ticker=fund.ticker,
            url=str(file_response.url),
            fetched_at=datetime.now(UTC),
            ext="csv",
            content_type=content_type or "text/csv",
            as_of_hint=as_of_hint,
            http_status=file_response.status_code,
            etag=file_response.headers.get("etag"),
            last_modified=file_response.headers.get("last-modified"),
        )
        return [raw]

    def _get(
        self,
        client: PoliteClient,
        source: Source,
        url: str,
        fund: Fund,
        *,
        etag: str | None = None,
        last_modified: str | None = None,
    ) -> httpx.Response:
        try:
            response = client.get(
                url,
                source=source,
                etag=etag,
                last_modified=last_modified,
            )
        except (HTTPRetryError, RobotsDisallowedError, httpx.HTTPError) as exc:
            raise CollectError(self.source_id, fund, str(exc)) from exc
        if response.status_code not in (200, 304):
            raise CollectError(
                self.source_id,
                fund,
                f"unexpected HTTP status {response.status_code} for {url}",
            )
        return response

    def _resolve_source(self, fund: Fund) -> Source:
        if self.source is not None:
            return self.source
        sources = load_sources(_CONFIG_PATH)
        if self.source_id not in sources:
            raise CollectError(self.source_id, fund, f"source {self.source_id!r} not in config")
        return sources[self.source_id]


def _conditional_headers(
    store: RawStore, source_id: str, fund_ticker: str
) -> tuple[str | None, str | None]:
    """ETag and Last-Modified of the newest stored version, if any."""
    raws = [
        raw
        for raw in store.iter_raw()
        if raw.source_id == source_id and raw.fund_ticker == fund_ticker
    ]
    if not raws:
        return None, None
    latest = max(raws, key=lambda raw: raw.fetched_at)
    meta = store.read_meta(latest.path.parent / f"{latest.path.stem}.meta.json")
    etag = meta.get("etag")
    last_modified = meta.get("last_modified")
    return (
        str(etag) if etag is not None else None,
        str(last_modified) if last_modified is not None else None,
    )


COLLECTORS = [EvolveCollector()]
