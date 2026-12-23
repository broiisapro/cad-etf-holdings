"""The Evolve product page, requested once a day for the Evolve passes.

``etfh collect`` (for the holdings date, then the quarterly disclosure links)
and ``etfh collect-aum`` (for NAV and net assets) read the same page, partly
from separate processes. The holdings pass saves the response it received
beside the raw store; the metrics and quarterly collectors then use it instead
of asking again. Only the metrics collector writes ``evolve_metrics`` files, so
its terms gate and page checks apply to a saved page as they do to a live one.

A saved page lives in ``<raw parent>/.etfh/pages/<raw name>/``, outside the raw
layout (D20): it is a hand-over between collectors, not a stored version.
The next fetch of the same page overwrites it.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx

from etfh.registry import Fund
from etfh.storage import RawStore

__all__ = ["SavedPage", "load_product_page", "product_page_url", "save_product_page"]

_LOGGER = logging.getLogger(__name__)

# The final URL: without the trailing slash the site answers 301, which would
# cost a second request and its 10 s interval.
_PRODUCT_PAGE = "https://evolveetfs.com/product/{slug}/"
# A backstop for a run repeated with an old --date: never reuse a page this old.
_REUSE_LIMIT = timedelta(hours=24)
_HEADERS = ("content-type", "etag", "last-modified")


@dataclass(frozen=True, slots=True)
class SavedPage:
    """A response received earlier, and when it was received."""

    response: httpx.Response
    fetched_at: datetime


def product_page_url(fund: Fund) -> str:
    """The product page URL for ``fund``.

    USD-only Evolve funds list a class ticker such as ``HISU.U`` but publish
    the product page and files under the base stem ``HISU`` recorded in
    ``evolve_file_ticker``.
    """
    stem = fund.params.get("evolve_file_ticker") or fund.ticker
    return _PRODUCT_PAGE.format(slug=stem.lower())


def _paths(store: RawStore, url: str) -> tuple[Path, Path]:
    root = store.root.expanduser().absolute()
    directory = root.parent / ".etfh" / "pages" / root.name
    slug = url.rstrip("/").rsplit("/", 1)[-1]
    return directory / f"{slug}.html", directory / f"{slug}.json"


def _replace(path: Path, content: bytes) -> None:
    temp = path.with_name(f".{path.name}.tmp")
    temp.write_bytes(content)
    os.replace(temp, path)


def save_product_page(
    store: RawStore,
    response: httpx.Response,
    *,
    url: str,
    day: date,
    fetched_at: datetime,
) -> None:
    """Keep the ``200`` response to a request for ``url`` made collecting ``day``.

    A failed write is only logged: the metrics pass then requests the page
    itself, whereas an error here would cost the day's holdings files.
    """
    if response.status_code != 200:
        return
    body_path, meta_path = _paths(store, url)
    meta = {
        "url": url,
        "response_url": str(response.url),
        "day": day.isoformat(),
        "fetched_at": fetched_at.astimezone(UTC).isoformat(),
        "sha256": hashlib.sha256(response.content).hexdigest(),
        "headers": {name: response.headers[name] for name in _HEADERS if name in response.headers},
    }
    try:
        body_path.parent.mkdir(parents=True, exist_ok=True)
        _replace(body_path, response.content)
        _replace(meta_path, (json.dumps(meta, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    except OSError as error:
        _LOGGER.warning("product page not saved for reuse: %s", error)


def load_product_page(store: RawStore, url: str, day: date) -> SavedPage | None:
    """The response to ``url`` saved while collecting ``day``, if still usable.

    Anything missing, unreadable or inconsistent means ``None``: the caller then
    requests the page itself.
    """
    body_path, meta_path = _paths(store, url)
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        content = body_path.read_bytes()
        fetched_at = datetime.fromisoformat(meta["fetched_at"])
        if (
            meta["url"] != url
            or meta["day"] != day.isoformat()
            or meta["sha256"] != hashlib.sha256(content).hexdigest()
            or datetime.now(UTC) - fetched_at >= _REUSE_LIMIT
        ):
            return None
        response = httpx.Response(
            200,
            content=content,
            headers=meta["headers"],
            request=httpx.Request("GET", meta["response_url"]),
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return SavedPage(response=response, fetched_at=fetched_at)
