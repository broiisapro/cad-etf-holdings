"""Collector for Evolve ETF product pages (fund metrics).

The product page states the NAV per unit and the fund's total net assets in
static HTML, so no JavaScript execution is needed. The page is fetched
conditionally; an unchanged page produces a 304 and no new raw file. The NAV
card's "As at" date is stored as the raw file's as-of hint so the raw store is
dated by the figure, not by the fetch.

When the holdings pass already requested the page that day (``_evolve_page``),
the saved response is stored instead of requesting the page again, with the URL,
fetch time and headers of that request.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx

from etfh.collect._evolve_page import load_product_page
from etfh.collect._evolve_page import product_page_url as metrics_page_url
from etfh.collect.registry import CollectError
from etfh.http import HTTPRetryError, PoliteClient, RobotsDisallowedError
from etfh.registry import Fund, Source, load_sources, require_collectable
from etfh.storage import RawStore
from etfh.types import RawFile

__all__ = ["COLLECTORS", "EvolveMetricsCollector", "metrics_page_url", "nav_date_from_html"]

_SOURCE_ID = "evolve_metrics"
_CONFIG_PATH = Path("config/sources.yaml")
_DATE_FORMATS = ("%B %d, %Y", "%b %d, %Y")
_DATE = re.compile(r"As at\s+([A-Za-z]+ \d{1,2},\s*\d{4})", re.IGNORECASE)
_NAV = re.compile(r"data-key=\"nav\"", re.IGNORECASE)
_AUM = re.compile(r"data-key=\"aum\"", re.IGNORECASE)


def nav_date_from_html(html: str) -> date | None:
    """The first "As at <date>" on an Evolve product page, if present."""
    for match in _DATE.finditer(html):
        candidate = re.sub(r"\s+", " ", match.group(1)).strip()
        for fmt in _DATE_FORMATS:
            try:
                return datetime.strptime(candidate, fmt).date()  # noqa: DTZ007
            except ValueError:
                continue
    return None


class EvolveMetricsCollector:
    """Fetch the product page that carries NAV per unit and total net assets."""

    source_id = _SOURCE_ID
    source: Source | None = None
    #: The last fetch used a saved page, so a file it returned is new in this run
    #: although its fetch time is that of the earlier request.
    reused_page = False

    def fetch(
        self,
        fund: Fund,
        day: date,
        client: PoliteClient,
        store: RawStore,
    ) -> list[RawFile]:
        """Store the current product page for ``fund``, requesting it if needed."""
        source = self._resolve_source(fund)
        url = metrics_page_url(fund)
        held = [
            raw
            for raw in store.iter_raw()
            if raw.issuer == source.issuer and raw.fund_ticker == fund.ticker
        ]
        etag, last_modified = _conditional_headers(store, held, self.source_id, url)
        saved = load_product_page(store, url, day)
        self.reused_page = saved is not None
        if saved is None:
            try:
                response = client.get(url, source=source, etag=etag, last_modified=last_modified)
            except (HTTPRetryError, RobotsDisallowedError, httpx.HTTPError) as exc:
                raise CollectError(self.source_id, fund, str(exc)) from exc
        else:
            require_collectable(source)
            response = saved.response
            # The holdings pass asked without validators; answer as the server
            # would have answered this pass's conditional request.
            if _not_modified(response, etag, last_modified):
                return []
        if response.status_code == 304:
            return []
        if response.status_code != 200:
            raise CollectError(
                self.source_id,
                fund,
                f"unexpected HTTP status {response.status_code} for {url}",
            )
        content_type = response.headers.get("content-type", "")
        if "html" not in content_type.lower():
            raise CollectError(
                self.source_id,
                fund,
                f"expected HTML from {url}, got content-type {content_type!r}",
            )
        body = response.text
        if _NAV.search(body) is None or _AUM.search(body) is None:
            raise CollectError(
                self.source_id,
                fund,
                f"no NAV/AUM cards found on {url}; the page may be JavaScript-only",
            )
        as_of_hint = nav_date_from_html(body)
        if saved is None:
            fetched_at = datetime.now(UTC)
        else:
            fetched_at = _unused_fetch_time(held, saved.fetched_at, as_of_hint)
        raw = store.write(
            response.content,
            source_id=source.id,
            issuer=source.issuer,
            fund_ticker=fund.ticker,
            url=str(response.url),
            fetched_at=fetched_at,
            ext="html",
            content_type=content_type,
            as_of_hint=as_of_hint,
            http_status=response.status_code,
            etag=response.headers.get("etag"),
            last_modified=response.headers.get("last-modified"),
        )
        # A saved page can be read twice; identical bytes are not a new version.
        if saved is not None and raw.path in {known.path for known in held}:
            return []
        return [raw]

    def _resolve_source(self, fund: Fund) -> Source:
        if self.source is not None:
            return self.source
        sources = load_sources(_CONFIG_PATH)
        if self.source_id not in sources:
            raise CollectError(self.source_id, fund, f"source {self.source_id!r} not in config")
        return sources[self.source_id]


def _conditional_headers(
    store: RawStore, held: list[RawFile], source_id: str, url: str
) -> tuple[str | None, str | None]:
    """ETag/Last-Modified only when the newest stored version has this URL."""
    raws = [raw for raw in held if raw.source_id == source_id]
    if not raws:
        return None, None
    latest = max(raws, key=lambda raw: raw.fetched_at)
    if latest.url != url:
        return None, None
    meta = store.read_meta(latest.path.parent / f"{latest.path.stem}.meta.json")
    etag = meta.get("etag")
    last_modified = meta.get("last_modified")
    return (
        str(etag) if etag is not None else None,
        str(last_modified) if last_modified is not None else None,
    )


def _not_modified(response: httpx.Response, etag: str | None, last_modified: str | None) -> bool:
    """True when a server would have sent ``304`` for these validators."""
    if etag is not None:
        return bool(response.headers.get("etag") == etag)
    if last_modified is None:
        return False
    return bool(response.headers.get("last-modified") == last_modified)


def _unused_fetch_time(held: list[RawFile], fetched_at: datetime, as_of: date | None) -> datetime:
    """``fetched_at``, moved later while another of the fund's files has its stamp.

    The holdings CSV is stored under the same fund and, usually, the same date,
    and the sidecar is named after the fetch second alone. The page is stored
    after the CSV was, so a shared second would overwrite the CSV's sidecar.
    Later, never earlier: ``known_at`` must not precede the fetch (D7).
    """
    directory = (as_of if as_of is not None else fetched_at.date()).isoformat()
    taken = {raw.path.stem for raw in held if raw.path.parent.name == directory}
    while fetched_at.strftime("%Y%m%dT%H%M%SZ") in taken:
        fetched_at += timedelta(seconds=1)
    return fetched_at


COLLECTORS = [EvolveMetricsCollector()]
