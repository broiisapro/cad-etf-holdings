"""Collector for BMO ETF factsheet PDFs (fund metrics).

The factsheet lives at a stable path whose middle segment is the name BMO
itself publishes in the file name:
``https://df.bmogam.com/assets/static/etf-profiles-pdfs/<Fund Name>_Factsheet_EN_<TICKER>.pdf``.
That name is normally the fund's display name, but not always: ZQQ's asset path
still says ``BMO NASDAQ 100 Equity Hedged to CAD Index ETF`` after the fund was
renamed to "Nasdaq", so the display name 404s. A fund may therefore record the
published stem in ``Fund.params["bmo_factsheet"]`` (``config/funds.csv``); the
value is what BMO's own file path carries, verified against the asset itself,
never a guessed spelling.

The profile endpoint named in the issue serves a JavaScript shell without fund
values (verified 2026-10-23), so the static factsheet is used instead. The page
is fetched conditionally; an unchanged factsheet produces a 304 and no new raw
file. The factsheet's stated date is extracted from its text and stored as the
raw file's as-of hint.

A response that is not a factsheet with a stated date and at least one usable
figure (for example the blank template BMO briefly served for a fund) is a
:class:`CollectError` and is never written to the raw store: storing it would
leave an unparseable file in the store and make every later build fail QA.
"""

from __future__ import annotations

import io
from datetime import UTC, date, datetime
from pathlib import Path
from urllib.parse import quote

import httpx
import pdfplumber

from etfh.collect.registry import CollectError
from etfh.http import HTTPRetryError, PoliteClient, RobotsDisallowedError
from etfh.parse.bmo_metrics import metrics_from_text
from etfh.registry import Fund, Source, load_sources
from etfh.storage import RawStore
from etfh.types import RawFile

__all__ = ["COLLECTORS", "BmoMetricsCollector", "factsheet_stem", "factsheet_url"]

_SOURCE_ID = "bmo_metrics"
_BASE = "https://df.bmogam.com/assets/static/etf-profiles-pdfs/"
#: ``Fund.params`` key holding the fund name BMO uses in its factsheet file
#: path when it differs from the fund's display name.
_STEM_PARAM = "bmo_factsheet"
_CONFIG_PATH = Path("config/sources.yaml")


def factsheet_stem(fund: Fund) -> str:
    """The fund name BMO publishes in the factsheet file path for ``fund``."""
    return fund.params.get(_STEM_PARAM) or fund.name


def factsheet_url(fund: Fund) -> str:
    """The static factsheet URL for ``fund`` with BMO's published stem encoded."""
    name = quote(factsheet_stem(fund), safe="")
    ticker = quote(fund.ticker.upper(), safe="")
    return f"{_BASE}{name}_Factsheet_EN_{ticker}.pdf"


class BmoMetricsCollector:
    """Fetch the static factsheet that carries net assets and shares outstanding."""

    source_id = _SOURCE_ID
    source: Source | None = None

    def fetch(
        self,
        fund: Fund,
        day: date,
        client: PoliteClient,
        store: RawStore,
    ) -> list[RawFile]:
        """Fetch the current factsheet for ``fund`` into ``store``."""
        source = self._resolve_source(fund)
        url = factsheet_url(fund)
        etag, last_modified = _conditional_headers(store, self.source_id, fund.ticker, url)
        try:
            response = client.get(url, source=source, etag=etag, last_modified=last_modified)
        except (HTTPRetryError, RobotsDisallowedError, httpx.HTTPError) as exc:
            raise CollectError(self.source_id, fund, str(exc)) from exc
        if response.status_code == 304:
            return []
        if response.status_code == 404:
            raise CollectError(
                self.source_id,
                fund,
                f"no factsheet at {url}; set {_STEM_PARAM} in funds.csv to the "
                "name BMO publishes in the factsheet file path",
            )
        if response.status_code != 200:
            raise CollectError(
                self.source_id,
                fund,
                f"unexpected HTTP status {response.status_code} for {url}",
            )
        content_type = response.headers.get("content-type", "")
        if "pdf" not in content_type.lower() or not response.content.startswith(b"%PDF"):
            raise CollectError(
                self.source_id,
                fund,
                f"expected a PDF from {url}, got content-type {content_type!r}",
            )
        as_of_hint = _factsheet_as_of(response.content, fund, url)
        raw = store.write(
            response.content,
            source_id=source.id,
            issuer=source.issuer,
            fund_ticker=fund.ticker,
            url=str(response.url),
            fetched_at=datetime.now(UTC),
            ext="pdf",
            content_type=content_type or "application/pdf",
            as_of_hint=as_of_hint,
            http_status=response.status_code,
            etag=response.headers.get("etag"),
            last_modified=response.headers.get("last-modified"),
        )
        return [raw]

    def _resolve_source(self, fund: Fund) -> Source:
        if self.source is not None:
            return self.source
        sources = load_sources(_CONFIG_PATH)
        if self.source_id not in sources:
            raise CollectError(self.source_id, fund, f"source {self.source_id!r} not in config")
        return sources[self.source_id]


def _factsheet_as_of(content: bytes, fund: Fund, url: str) -> date:
    """The factsheet's stated date; a placeholder or unreadable PDF is an error.

    The factsheet parser already treats a document with no stated date or no
    usable figures as unusable. Checking it here, before :meth:`RawStore.write`,
    keeps a blank template served by the issuer out of the raw store; the next
    run can then fetch the real document without poisoning the build.
    """
    try:
        with pdfplumber.open(io.BytesIO(content)) as pdf:
            text = "\n".join(page.extract_text() or "" for page in pdf.pages)
        return metrics_from_text(text)[0]
    except Exception as exc:
        raise CollectError(
            _SOURCE_ID,
            fund,
            f"unusable factsheet PDF from {url}: {exc}",
        ) from exc


def _conditional_headers(
    store: RawStore, source_id: str, fund_ticker: str, url: str
) -> tuple[str | None, str | None]:
    """ETag/Last-Modified only when the newest stored version has this URL."""
    raws = [
        raw
        for raw in store.iter_raw()
        if raw.source_id == source_id and raw.fund_ticker == fund_ticker
    ]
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


COLLECTORS = [BmoMetricsCollector()]
