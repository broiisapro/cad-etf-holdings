"""Map dataset security rows to US ticker symbols for the price source.

Only US-listed venues are in scope (D78: Tiingo's free plan covers US-listed
securities), so the function is deliberately total and conservative: anything
that is not a US venue, or that has no ticker, returns ``None`` and the row is
simply left out of a price request.

Issuers that identify holdings by ISIN or composite FIGI (BMO, Purpose) carry
no ticker at all, so :func:`symbol_for` alone cannot price them. The optional
:func:`cached_figi_resolver` adds the offline fallback D90a allows: it reads the
OpenFIGI cache the build already wrote (D47/D55), including the per-listing rows
of each answer, and resolves the ticker of a US listing of the same security
(including Canadian securities cross-listed on a US exchange). It never
contacts the network and never writes to the cache — a missing or unreadable
cache simply leaves the row unresolved.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from etfh.secmaster.identifiers import normalize_exchange, normalize_ticker
from etfh.secmaster.openfigi import FigiLookup, Listing

__all__ = ["cached_figi_resolver", "symbol_for"]

#: MICs of the US venues the free price plan covers: the five venues named in
#: the wave-08 interface (``XNYS``, ``XNAS``, ``XASE``, ``ARCX``, ``BATS``).
#: ``etfh.secmaster`` maps the Bloomberg labels for most of them onto these
#: codes (D22); ``XASE`` is accepted as a raw MIC because the alias table does
#: not list it yet.
_US_MICS = frozenset({"XNYS", "XNAS", "XASE", "ARCX", "BATS"})

_ID_PREFIX = "TKR:"
_FIGI_PREFIX = "FIGI:"

#: Security-id prefixes that name an OpenFIGI identifier, with the cache's
#: ``id_type`` for each. A ``CUSIP:`` id is only resolved when the cache holds a
#: CUSIP lookup (D23/D55 store CUSIP-derived ids as ``ISIN:``), so nothing is
#: derived here: the resolver never guesses a country.
_CACHE_ID_TYPES = (("ISIN:", "ID_ISIN"), ("CUSIP:", "ID_CUSIP"))

#: OpenFIGI exchange code of the US country composite (``exchCode`` "US").
_US_COMPOSITE = "US"

_TICKER_SEPARATORS = {ord("/"): "-", ord("."): "-"}


def _mic(label: str | None) -> str | None:
    """Normalize an exchange label or raw MIC to a MIC, or ``None``."""
    if label is None:
        return None
    normalized = normalize_exchange(label)
    if normalized is not None:
        return normalized
    cleaned = label.strip().upper()
    return cleaned if cleaned in _US_MICS else None


def symbol_for(
    security_id: str | None,
    security_ticker: str | None,
    exchange: str | None,
) -> str | None:
    """Return the Tiingo symbol for a security row, or ``None``.

    ``exchange`` may be a MIC or any label ``etfh.secmaster`` understands
    (``NYSE``, ``NASDAQ GS``, ...). When the row has no exchange label but its
    D23 security id is exchange-qualified (``TKR:<MIC>:<TICKER>``), the id
    supplies both. Class shares use ``-`` for Tiingo (``BRK.B`` → ``BRK-B``).

    ISIN-only, CUSIP-only, name-only, non-US and id-less rows return ``None``:
    the event study then reports them as skipped instead of guessing a symbol.
    """
    mic = _mic(exchange)
    ticker = normalize_ticker(security_ticker)

    if security_id is not None and security_id.startswith(_ID_PREFIX):
        parts = security_id.split(":", 2)
        if len(parts) == 3:
            if mic is None:
                mic = _mic(parts[1])
            if ticker is None:
                ticker = normalize_ticker(parts[2])

    if mic is None or mic not in _US_MICS:
        return None
    if ticker is None:
        return None
    return ticker.replace(".", "-")


def cached_figi_resolver(cache_dir: Path) -> _CachedFigiResolver:
    """Build a symbol resolver that falls back to the cached OpenFIGI mappings.

    The returned callable first tries :func:`symbol_for`; when that returns
    ``None`` it reads the JSON cache written by
    :class:`etfh.secmaster.openfigi.FigiLookup` (read-only) and returns the
    ticker of the security's US listing: by ``ISIN:``/``CUSIP:``/``FIGI:``
    security id, or for a non-US ticker row (``TKR:<MIC>:<TICKER>`` or ticker
    plus exchange) through the cached ``TICKER`` entries.

    The primary evidence is the per-listing rows of each cached answer, exposed
    by :meth:`etfh.secmaster.openfigi.FigiLookup.listings_for`: exactly one
    listing on a US venue (``exchCode`` ``US`` or a venue that maps to a US MIC)
    yields its ticker in Tiingo form (``BRK/B`` and ``BRK.B`` → ``BRK-B``);
    several US listings are ambiguous and resolve to ``None``. The same rows
    answer a non-US ticker row (``TKR:<MIC>:<TICKER>`` or ticker + exchange)
    through cached ``TICKER`` entries, which is how a TSX-listed security that
    also trades in the US gets a symbol. A composite with no US listing falls
    back to the pre-#214 two-step cache (the security id's cached composite
    FIGI, then a cached ``TICKER`` entry for that composite), so old cache files
    stay usable.

    The cache index and every answer are kept in memory for the lifetime of the
    resolver, so a run reads the cache once. A missing directory, an unreadable
    file or a cache entry that does not match the documented shape is ignored:
    without usable evidence the resolver behaves exactly like :func:`symbol_for`.
    Ambiguous US listings return ``None`` and increment
    :attr:`_CachedFigiResolver.ambiguous_count` (once per resolved call, like the
    other resolution counters in the event study).
    """

    return _CachedFigiResolver(_FigiCache(Path(cache_dir)))


class _CachedFigiResolver:
    """Callable symbol resolver over one read-only OpenFIGI cache snapshot."""

    def __init__(self, cache: _FigiCache) -> None:
        self._cache = cache
        self._answers: dict[tuple[str | None, str | None, str | None], tuple[str | None, bool]] = {}
        #: Calls where the cached evidence had several US listings.
        self.ambiguous_count = 0

    def __call__(
        self,
        security_id: str | None,
        security_ticker: str | None,
        exchange: str | None,
    ) -> str | None:
        key = (security_id, security_ticker, exchange)
        answer = self._answers.get(key)
        if answer is None:
            symbol = symbol_for(security_id, security_ticker, exchange)
            if symbol is not None:
                answer = (symbol, False)
            else:
                answer = self._cache.symbol_for_security_id(security_id, security_ticker, exchange)
            self._answers[key] = answer
        symbol, ambiguous = answer
        if ambiguous:
            self.ambiguous_count += 1
        return symbol


class _FigiCache:
    """Read-only, lazily loaded index over a ``FigiLookup`` cache directory."""

    def __init__(self, cache_dir: Path) -> None:
        self.cache_dir = cache_dir
        self._loaded = False
        #: ``(id_type, value)`` → composite FIGI, for the non-ticker lookups.
        self._composites: dict[tuple[str, str], str] = {}
        #: composite FIGI → the US tickers cached for it (old cache format).
        self._tickers: dict[str, set[str]] = {}
        #: ``(id_type, value)`` → listings read through ``listings_for``.
        self._listings: dict[tuple[str, str], tuple[Listing, ...]] = {}
        #: chosen composite FIGI → listings of its cached answer.
        self._listings_by_composite: dict[str, tuple[Listing, ...]] = {}

    def symbol_for_security_id(
        self,
        security_id: str | None,
        security_ticker: str | None = None,
        exchange: str | None = None,
    ) -> tuple[str | None, bool]:
        """The US ticker cached for one security row, or ``None``.

        Returns ``(symbol, ambiguous)``; ``ambiguous`` is true when several US
        listings (or several distinct US tickers) match the same security.
        """
        del exchange  # the cached rows carry the venue, not the row label
        if security_id is not None:
            if security_id.startswith(_FIGI_PREFIX):
                composite = security_id[len(_FIGI_PREFIX) :].strip().upper() or None
                if composite is None:
                    return None, False
                self._load()
                listings = self._listings_by_composite.get(composite)
                if listings:
                    symbol, ambiguous = _symbol_from_listings(listings)
                    if symbol is not None or ambiguous:
                        return symbol, ambiguous
                return self._legacy_ticker(composite)
            for prefix, id_type in _CACHE_ID_TYPES:
                if not security_id.startswith(prefix):
                    continue
                value = security_id[len(prefix) :].strip().upper()
                if not value:
                    return None, False
                self._load()
                listings = self._listings.get((id_type, value))
                if listings:
                    symbol, ambiguous = _symbol_from_listings(listings)
                    if symbol is not None or ambiguous:
                        return symbol, ambiguous
                composite = self._composites.get((id_type, value))
                if composite is None:
                    return None, False
                return self._legacy_ticker(composite)
        ticker = _ticker_from_row(security_id, security_ticker)
        if ticker is None:
            return None, False
        self._load()
        listings = self._listings.get(("TICKER", ticker))
        if not listings:
            return None, False
        return _symbol_from_listings(listings)

    def _legacy_ticker(self, composite: str) -> tuple[str | None, bool]:
        tickers = self._tickers.get(composite)
        if not tickers:
            return None, False
        if len(tickers) > 1:
            return None, True
        return next(iter(tickers)), False

    def _load(self) -> None:
        """Index every cache file once; unreadable or odd files are skipped."""
        if self._loaded:
            return
        self._loaded = True
        if not self.cache_dir.is_dir():
            return
        lookup = FigiLookup(self.cache_dir)
        unfiltered_found: set[tuple[str, str]] = set()
        filtered: dict[tuple[str, str], list[Listing]] = {}
        by_composite: dict[str, list[Listing]] = {}
        for path in sorted(self.cache_dir.glob("*.json")):
            entry = _read_entry(path)
            if entry is None:
                continue
            id_type, value, mic, exch_code, composite, has_listings = entry
            if id_type == "TICKER":
                if composite is not None and _is_us_listing(mic, exch_code):
                    ticker = _tiingo_symbol(value)
                    if ticker is not None:
                        self._tickers.setdefault(composite, set()).add(ticker)
            elif composite is not None and value:
                self._composites[(id_type, value)] = composite
            if not has_listings:
                continue
            exact = lookup.listings_for(id_type, value, mic=mic, exch_code=exch_code)
            if not exact:
                continue
            if composite is not None:
                _extend_unique(by_composite.setdefault(composite, []), exact)
            key = (id_type, value)
            if mic is None and exch_code is None:
                unfiltered_found.add(key)
                self._listings[key] = exact
            else:
                _extend_unique(filtered.setdefault(key, []), exact)
        for key, rows in filtered.items():
            if key not in unfiltered_found:
                self._listings[key] = tuple(rows)
        for composite, rows in by_composite.items():
            self._listings_by_composite[composite] = tuple(rows)


def _extend_unique(target: list[Listing], rows: tuple[Listing, ...]) -> None:
    for listing in rows:
        if listing not in target:
            target.append(listing)


def _ticker_from_row(security_id: str | None, security_ticker: str | None) -> str | None:
    """The ticker to look up in the cached ``TICKER`` entries, or ``None``."""
    if security_id is not None and security_id.startswith(_ID_PREFIX):
        parts = security_id.split(":", 2)
        if len(parts) == 3:
            ticker = normalize_ticker(parts[2])
            if ticker is not None:
                return ticker
    return normalize_ticker(security_ticker)


def _symbol_from_listings(listings: tuple[Listing, ...]) -> tuple[str | None, bool]:
    """The single US listing's ticker, or ``(None, ambiguous)``.

    A listing is US when its ``exch_code`` is OpenFIGI's US country composite
    (``US``) or a venue that maps to a US MIC. Several US listing rows are
    ambiguous even if they happen to print the same ticker: the resolver never
    chooses among venues.
    """
    us = [listing for listing in listings if _is_us_listing(None, listing.exch_code)]
    if len(us) > 1:
        return None, True
    if not us:
        return None, False
    ticker = us[0].ticker
    if ticker is None:
        return None, False
    return _tiingo_symbol(ticker), False


def _read_entry(
    path: Path,
) -> tuple[str, str, str | None, str | None, str | None, bool] | None:
    """One cache file as ``(id_type, value, mic, exch_code, composite, listings)``.

    Mirrors :meth:`etfh.secmaster.openfigi.FigiLookup._read_cache`: a file that
    is not JSON, not an object, or that says ``ambiguous`` with a composite is
    not evidence. The cached key is upper-cased the way ``FigiLookup`` writes
    it, so lookups match without case folding at every call. The last flag says
    whether the payload carries usable per-listing rows (new cache format).
    """
    try:
        payload: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    id_type = payload.get("id_type")
    value = payload.get("value")
    if not isinstance(id_type, str) or not isinstance(value, str) or not value:
        return None
    composite = payload.get("composite_figi")
    if composite is not None and not isinstance(composite, str):
        return None
    if payload.get("ambiguous") is True and composite is not None:
        return None
    mic = payload.get("mic")
    exch_code = payload.get("exch_code")
    cleaned_mic = mic.strip().upper() if isinstance(mic, str) and mic.strip() else None
    cleaned_exch = (
        exch_code.strip().upper() if isinstance(exch_code, str) and exch_code.strip() else None
    )
    listings = payload.get("listings")
    has_listings = isinstance(listings, list) and any(isinstance(item, dict) for item in listings)
    return (
        id_type.strip().upper(),
        value.strip().upper(),
        cleaned_mic,
        cleaned_exch,
        composite.strip().upper() if isinstance(composite, str) and composite.strip() else None,
        has_listings,
    )


def _is_us_listing(mic: str | None, exch_code: str | None) -> bool:
    """True when a cached entry or listing names a US listing.

    ``exchCode`` ``US`` is OpenFIGI's US country composite; a single-venue entry
    carries either the venue code (``UN``, ``UW``, ``UP``) or the MIC itself, and
    both go through the same alias table as :func:`symbol_for`.
    """
    if exch_code is not None and exch_code.strip().upper() == _US_COMPOSITE:
        return True
    return any(label is not None and _mic(label) in _US_MICS for label in (mic, exch_code))


def _tiingo_symbol(ticker: str) -> str | None:
    """A cached ticker in Tiingo form: ``BRK/B`` and ``BRK.B`` → ``BRK-B``."""
    cleaned = ticker.strip().upper().translate(_TICKER_SEPARATORS)
    return cleaned or None
