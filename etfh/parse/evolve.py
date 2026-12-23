"""Parser for Evolve ETFs daily holdings CSV.

The static download (``/wp-content/uploads/holdings/<TICKER>.csv``) has a
single header row and no preamble:

``TICKER,PORTFOLIO_MWEIGHT,POSITION,SECURITY_NAME,...``

``PORTFOLIO_MWEIGHT`` is a fraction (sometimes rendered in scientific
notation, e.g. ``3.19E-02``). ``TICKER`` is a Bloomberg-style identifier:
``<symbol> <market> EQUITY`` plus, for derivatives, an expiry and option code
(``GOOG US 10/16/26 C360 EQUITY``). Derivative rows keep that whole descriptor
in ``security_ticker`` so two options on the same underlying (e.g. GOOG and
GOOGL calls both named "Alphabet Inc - CALL Option") stay distinguishable for
the security master's ``DERIV:`` ids. The raw market codes are passed through
to ``normalize_exchange`` unchanged (never guessed here) and listed in the
``exchange_codes=`` note so the mapping table can be extended from real
evidence.

Only ``EQUITY`` lines and exchange-listed preferreds (``NRTH/PA CN PFD``) carry a
market. The bond and savings funds use other shapes, where the second token is
not a market:

- ``NRTH 3.411 06/12/29``, ``NRTH 4 1/2 PERP`` — a bond. ``SECURITY_NAME`` holds the
  issuer alone, so every bond of one bank would share the bank's name and could
  be taken for its common stock. The coupon and maturity are therefore written
  into the name the way other issuers print them (``Northgate Bank 3.411%
  06/12/2029``).
- ``NQCLO 2024-1 A1`` — a securitisation tranche — and ``11271Z545 PFD`` — a
  preferred share identified by number: the descriptor is appended to the name.
- ``NORTHGATE CASH``, ``KESTREL CASH USD`` — a bank deposit, which is cash.

The crypto funds hold the asset itself: ``BITCOIN EQUITY`` named "Physical
Bitcoin". It is not a security, so the row is classed ``crypto`` and listed in
the ``physical_crypto=`` note (D107). Units of another crypto ETF and shares of
crypto companies are ordinary ``EQUITY`` lines and stay securities.

Market codes follow D57: a code that names one venue becomes the exchange MIC
and the bare symbol stays the ticker; a Bloomberg country-composite code
(``US``, ``CN``, ``JP``, ...) aggregates several venues, so the row keeps
``exchange = null`` and ``security_ticker = "<TICKER> <CODE>"`` for the
security master's composite-code split and optional FIGI lookup.

The note ``weight_decimals=<n>`` records the finest precision printed for a
weight in this file (scientific notation counts mantissa decimals minus the
exponent), so validation can derive a rounding-aware weight-sum tolerance
(D56).

The file states no portfolio date; the fund page states "Holdings As at
<date>", which the collector records as the raw file's as-of hint. The parser
therefore uses ``raw.as_of_hint`` and refuses to guess a date.

Files mix encodings: the HTTP header says UTF-8, but French accents in the
real files are latin-1. The parser tries UTF-8 first and falls back to
latin-1.
"""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Iterable
from decimal import Decimal
from pathlib import Path
from typing import Any

import polars as pl

from etfh.parse._physical import CRYPTO_CLASS, crypto_note, is_physical_crypto
from etfh.secmaster.identifiers import composite_code, normalize_exchange
from etfh.types import FileFormat, ParsedFile, RawFile
from etfh.units import WeightUnit, check_unit, normalize_weights, parse_number

__all__ = ["PARSERS", "EvolveParser"]

_SOURCE_ID = "evolve_daily"
_COLUMNS = [
    "fund_ticker",
    "as_of_date",
    "security_name",
    "security_ticker",
    "exchange",
    "isin",
    "cusip",
    "asset_class",
    "sector",
    "country",
    "currency",
    "weight",
    "shares",
    "market_value",
    "source_id",
    "raw_file_sha256",
]

# Whole words only: "Warranty Corp" and "Brightstone" are companies, not
# derivatives.
_DERIVATIVE_WORD = re.compile(r"\b(?:option|futures?|forwards?|swaps?|warrants?)\b", re.IGNORECASE)
# Bloomberg derivative tickers carry "<expiry> C|P<strike>" after the symbol,
# e.g. "GOOG US 10/16/26 C360". Some files name the row without the word
# "Option", so the ticker shape is checked as well.
_OPTION_TICKER = re.compile(r"\b\d{1,2}/\d{1,2}/\d{2,4}\s+[CP]\d", re.IGNORECASE)
# "<symbol> [coupon] <maturity>" or "<symbol> <coupon> PERP". The coupon is a
# decimal, a whole number with a fraction ("6 7/8"), "Float", or absent (a
# treasury bill). Years are two digits up to 2079 and four digits after that.
_BOND_TICKER = re.compile(
    r"^\S+(?:\s+(?P<coupon>FLOAT|\d+(?:\.\d+)?(?:\s+\d+/\d+)?))?"
    r"\s+(?:(?P<month>\d{1,2})/(?P<day>\d{1,2})/(?P<year>\d{4}|\d{2})|(?P<perp>PERP))$",
    re.IGNORECASE,
)
# "<deal> <series> <class>", e.g. "NQCLO 2024-35X A1R".
_TRANCHE_TICKER = re.compile(r"^\S+\s+(?=\S*\d)\S+\s+[A-Z][A-Z0-9]{0,2}$", re.IGNORECASE)
_NUMBERED_PREFERRED = re.compile(r"^(?=\S*\d)\S+\s+PFD$", re.IGNORECASE)
# Bloomberg sector words that end a descriptor and are never a market code.
# Futures and currency contracts are listed under the first three.
_CONTRACT_WORDS = frozenset({"COMDTY", "INDEX", "CURNCY"})
_SECTOR_WORDS = _CONTRACT_WORDS | {"PFD", "CORP", "GOVT", "CASH"}
_CURRENCIES = {
    "CAD",
    "USD",
    "EUR",
    "GBP",
    "JPY",
    "CHF",
    "AUD",
    "HKD",
    "KRW",
    "DKK",
    "SEK",
    "NOK",
    "ILS",
}

# A printed number as this file writes weights: optional sign, digits with an
# optional fraction, and an optional exponent. Captures the fraction digits
# and the exponent so scientific notation can be converted to decimal places.
_PRINTED_NUMBER = re.compile(r"^[+-]?(?:\d+(?:\.(\d*))?|\.(\d+))(?:[eE]([+-]?\d+))?$")


def _printed_decimals(value: object) -> int | None:
    """Decimal places printed for one weight value, or ``None`` if not numeric."""
    if value is None:
        return None
    text = str(value).strip().replace(",", "")
    if text.endswith("%"):
        text = text[:-1].strip()
    match = _PRINTED_NUMBER.fullmatch(text)
    if match is None:
        return None
    fraction = match.group(1) or match.group(2) or ""
    exponent = int(match.group(3) or 0)
    return max(len(fraction) - exponent, 0)


def _weight_decimals(values: Iterable[object]) -> int:
    """Finest number of decimals printed for the weights in one file (D56)."""
    printed = [decimals for decimals in map(_printed_decimals, values) if decimals is not None]
    return max(printed) if printed else 0


def _read_text(path: Path) -> str:
    data = Path(path).read_bytes()
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _split_ticker(value: str) -> tuple[str | None, str | None, str | None]:
    """Split ``<symbol> <market> [expiry option] EQUITY``.

    Returns the symbol, the market code and the full descriptor (symbol plus
    any expiry/strike tokens, without the trailing ``EQUITY``).
    """
    parts = value.split()
    if parts and parts[-1].upper() == "EQUITY":
        parts = parts[:-1]
    if not parts:
        return None, None, None
    symbol = parts[0].upper() or None
    market = parts[1].upper() if len(parts) >= 2 else None
    descriptor = " ".join(parts).upper() or None
    return symbol, market, descriptor


def _bond_terms(ticker: str) -> str | None:
    """The coupon and maturity in a bond ticker as ``"3.411% 06/12/2029"``."""
    match = _BOND_TICKER.match(ticker)
    if match is None:
        return None
    terms: list[str] = []
    coupon = match.group("coupon")
    if coupon is not None and coupon.upper() == "FLOAT":
        terms.append("Float")
    elif coupon is not None:
        whole, _, fraction = coupon.partition(" ")
        value = Decimal(whole)
        if fraction:
            numerator, denominator = fraction.split("/")
            if int(denominator) == 0:
                return None
            value += Decimal(numerator) / Decimal(denominator)
        terms.append(f"{value.normalize():f}%")
    if match.group("perp") is not None:
        terms.append("PERP")
    else:
        year = match.group("year")
        terms.append(
            f"{int(match.group('month')):02d}/{int(match.group('day')):02d}/"
            f"{year if len(year) == 4 else '20' + year}"
        )
    return " ".join(terms)


def _asset_class(name: str, ticker: str) -> str:
    if is_physical_crypto(name):
        return CRYPTO_CLASS
    tokens = ticker.upper().split()
    last = tokens[-1] if tokens else ""
    # A listed fund may have "Cash" in its name or ticker; a deposit or a cash
    # line is never an EQUITY line.
    if last != "EQUITY" and (ticker.upper().startswith("CASH") or "CASH" in tokens):
        return "cash"
    if last != "EQUITY" and "cash" in name.lower():
        return "cash"
    if last in _CONTRACT_WORDS or _DERIVATIVE_WORD.search(name) or _OPTION_TICKER.search(ticker):
        return "derivative"
    if _BOND_TICKER.match(ticker) or (last not in _SECTOR_WORDS and _TRANCHE_TICKER.match(ticker)):
        return "fixed_income"
    return "equity"


def _full_name(name: str, ticker: str, asset_class: str) -> str:
    """The issuer's name plus the terms only the ticker column states."""
    if asset_class == "fixed_income":
        return f"{name} {_bond_terms(ticker) or ticker}"
    if asset_class == "equity" and _NUMBERED_PREFERRED.match(ticker):
        return f"{name} {ticker}"
    return name


def _cash_currency(name: str, raw_ticker: str) -> str | None:
    tokens = [str(token) for token in re.findall(r"\b[A-Z]{3}\b", f"{name} {raw_ticker}".upper())]
    for token in tokens:
        if token in _CURRENCIES:
            return token
    return None


class EvolveParser:
    """Parse an Evolve daily holdings CSV into fraction weights."""

    source_id = _SOURCE_ID
    formats = frozenset({FileFormat.csv})

    def can_parse(self, raw: RawFile) -> bool:
        return raw.source_id == self.source_id and raw.ext.lower() == "csv"

    def parse(self, raw: RawFile) -> ParsedFile:
        as_of_date = raw.as_of_hint
        if as_of_date is None:
            raise ValueError(
                f"{raw.path}: no as-of date; the collector records it from the fund page"
            )
        text = _read_text(Path(raw.path))
        reader = csv.DictReader(io.StringIO(text))
        if reader.fieldnames is None or "TICKER" not in reader.fieldnames:
            raise ValueError(f"{raw.path}: unexpected Evolve header {reader.fieldnames!r}")
        rows: list[dict[str, Any]] = []
        exchange_codes: set[str] = set()
        weight_cells: list[object] = []
        for record in reader:
            raw_ticker = _text(record.get("TICKER")) or ""
            name = _text(record.get("SECURITY_NAME"))
            if name is None:
                continue
            weight_cell = record.get("PORTFOLIO_MWEIGHT")
            weight = parse_number(_text(weight_cell))
            if weight is None:
                continue
            weight_cells.append(weight_cell)
            symbol, market, descriptor = _split_ticker(raw_ticker)
            asset_class = _asset_class(name, raw_ticker)
            if asset_class == "fixed_income" or market in _SECTOR_WORDS:
                market = None
            derivative = asset_class == "derivative"
            if market is not None and asset_class != "cash":
                exchange_codes.add(market)
            if derivative or asset_class == "fixed_income":
                exchange = normalize_exchange(market)
                security_ticker = descriptor
            else:
                exchange = normalize_exchange(market)
                code = composite_code(market)
                if code is not None:
                    # A country-composite code is not a venue (D57): keep it on
                    # the ticker for the security master's composite split and
                    # leave the exchange unknown.
                    exchange = None
                    security_ticker = f"{symbol} {code}"
                else:
                    security_ticker = symbol
            rows.append(
                {
                    "security_name": _full_name(name, raw_ticker, asset_class),
                    "security_ticker": security_ticker,
                    # Cash rows carry a currency where equities carry a market.
                    "exchange": None if asset_class == "cash" else exchange,
                    "isin": _text(record.get("ISIN")),
                    "cusip": _text(record.get("CUSIP")),
                    "asset_class": asset_class,
                    "sector": _text(record.get("GICS_SECTOR_NAME")) or "Unknown",
                    "country": _text(record.get("COUNTRY")) or "Unknown",
                    "currency": (
                        _cash_currency(name, raw_ticker) if asset_class == "cash" else None
                    ),
                    "weight": weight,
                    "shares": parse_number(_text(record.get("POSITION"))),
                    "market_value": parse_number(_text(record.get("VALUE"))),
                }
            )
        if not rows:
            raise ValueError(f"{raw.path}: no holdings rows found")
        declared = WeightUnit.fraction
        weights = [row["weight"] for row in rows]
        unit_check = check_unit(pl.Series("weight", weights, dtype=pl.Float64), declared)
        notes = [
            f"declared_unit={declared.value}",
            f"weight_decimals={_weight_decimals(weight_cells)}",
        ]
        if unit_check.suggested is not None:
            notes.append(f"unit_check={unit_check.detail()}")
        if exchange_codes:
            notes.append(f"exchange_codes={','.join(sorted(exchange_codes))}")
        crypto = crypto_note(
            [row["security_name"] for row in rows], [row["asset_class"] for row in rows]
        )
        if crypto is not None:
            notes.append(crypto)
        count = len(rows)
        frame = pl.DataFrame(
            {
                "fund_ticker": pl.Series([raw.fund_ticker] * count, dtype=pl.String),
                "as_of_date": pl.Series([as_of_date] * count, dtype=pl.Date),
                "security_name": pl.Series([row["security_name"] for row in rows], dtype=pl.String),
                "security_ticker": pl.Series(
                    [row["security_ticker"] for row in rows], dtype=pl.String
                ),
                "exchange": pl.Series([row["exchange"] for row in rows], dtype=pl.String),
                "isin": pl.Series([row["isin"] for row in rows], dtype=pl.String),
                "cusip": pl.Series([row["cusip"] for row in rows], dtype=pl.String),
                "asset_class": pl.Series([row["asset_class"] for row in rows], dtype=pl.String),
                "sector": pl.Series([row["sector"] for row in rows], dtype=pl.String),
                "country": pl.Series([row["country"] for row in rows], dtype=pl.String),
                "currency": pl.Series([row["currency"] for row in rows], dtype=pl.String),
                "weight": normalize_weights(weights, declared),
                "shares": pl.Series([row["shares"] for row in rows], dtype=pl.Float64),
                "market_value": pl.Series([row["market_value"] for row in rows], dtype=pl.Float64),
                "source_id": pl.Series([raw.source_id] * count, dtype=pl.String),
                "raw_file_sha256": pl.Series([raw.sha256] * count, dtype=pl.String),
            }
        )
        return ParsedFile(
            raw=raw,
            as_of_date=as_of_date,
            published_at=None,
            frame=frame.select(_COLUMNS),
            notes=notes,
        )


PARSERS = [EvolveParser()]
