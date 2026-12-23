"""Generic parser for quarterly portfolio disclosure PDFs.

Canadian ETF issuers publish a quarterly "Summary of Investment Portfolio" (or
quarterly portfolio disclosure) as a PDF. Those documents list the fund's top
holdings with a percent-of-NAV weight and state the total weight of the listed
holdings. This module extracts that table into the normalized holdings frame.

The parser is deliberately table-extraction agnostic: it reads positioned
words with pdfplumber and reconstructs rows from horizontal gaps, so it works
for ruled tables, unruled tables, and two side-by-side column layouts. When no
rows are found at all it falls back to pdfplumber's table extraction and then
to camelot 2.x (``stream`` then ``lattice``), as required by D17.

Issuer-specific quirks live in :class:`QpdRules` instances registered in
:data:`QPD_RULES` by source id, so a new issuer format does not require a new
parser class.

The parser only claims PDFs from sources registered as quarterly disclosures
(plus the synthetic PDF source, which mirrors one). Any other PDF — a BMO
metrics factsheet, an unrelated document in the raw store — is left to the
parser that owns it instead of being read as a holdings table.

One layout detail is worth stating up front. Some issuers (Global X) list the
fund's complete portfolio under "Top Holdings" rather than a top-N selection.
That list holds gross assets, while the document's asset mix prints a separate
balancing line ("Other Assets less Liabilities") before the stated 100.00%
total, and a currency-hedged fund prints its "Currency Forward Hedge" there
too. Such a list sums to 100% minus those lines, so the rule carries each
printed line the list leaves out into the frame: the file then ties exactly to
the total the document states. A numbered "top N holdings" table is a selection
and never gets the lines.

A holding that is physical bullion ("Gold Bars", "Silver Bullion (1,250 oz)")
is classed ``commodity``, and the file records the same ``commodity_quantity=``
note as a daily commodity feed, listing those holdings as printed. QA then
reports the lines as physical commodities, not as unmatched securities (D82).
A crypto asset held directly ("Physical Bitcoin") is handled the same way, as
class ``crypto`` with a ``physical_crypto=`` note (D107).
"""

from __future__ import annotations

import math
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pdfplumber
import polars as pl

from etfh.parse._physical import CRYPTO_CLASS, crypto_note, is_physical_crypto
from etfh.registry import Source, load_sources
from etfh.schema import WEIGHT_BOUND
from etfh.types import FileFormat, ParsedFile, RawFile, SourceKind
from etfh.units import WeightUnit, check_unit, normalize_weights

__all__ = [
    "DEFAULT_RULES",
    "PARSERS",
    "QPD_RULES",
    "QpdPdfError",
    "QpdPdfParser",
    "QpdRules",
    "configured_sources",
    "disclosure_source_ids",
    "disclosure_as_of",
    "parse_qpd_date",
]

_TORONTO = ZoneInfo("America/Toronto")
_WHITESPACE = re.compile(r"\s+")
_NBSP = "\u00a0"
_NARROW_NBSP = "\u202f"
_NULL_SEGMENTS = {"-", "\u2212", "\u2013", "\u2014"}

_DATE_FORMATS = (
    "%B %d, %Y",
    "%B %d %Y",
    "%b %d, %Y",
    "%b %d %Y",
    "%d %B %Y",
    "%d %b %Y",
    "%Y-%m-%d",
    "%m/%d/%Y",
    "%d/%m/%Y",
)
_MONTHS = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "sept": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
    "janvier": 1,
    "février": 2,
    "fevrier": 2,
    "mars": 3,
    "avril": 4,
    "mai": 5,
    "juin": 6,
    "juillet": 7,
    "août": 8,
    "aout": 8,
    "septembre": 9,
    "octobre": 10,
    "novembre": 11,
    "décembre": 12,
    "decembre": 12,
}
_DATE_TOKEN = r"\d{1,2}\s+\w+\s+\d{4}|\w+\s+\d{1,2},?\s+\d{4}|\d{4}-\d{2}-\d{2}"

# The whole name has to be a metal together with a sign that the metal itself is
# held: "physical", a bar or bullion form, or a weight. Companies, trusts and
# funds named after a metal ("... Silver Trust") therefore stay securities.
_WEIGHT_UNIT = r"(?:(?:troy\s+)?(?:oz\.?|ounces?)|grams?|g|kilograms?|kilos?|kg)"
_METAL_WEIGHT = rf"\d[\d,. ]*\s*{_WEIGHT_UNIT}"
_BULLION_NAME = re.compile(
    r"(?P<physical>(?:physical|allocated|unallocated)\s+)?"
    rf"(?P<lead>{_METAL_WEIGHT}\s+(?:of\s+)?)?"
    r"(?:gold|silver|platinum|palladium)"
    r"(?P<form>\s+(?:bullion|bars?|ingots?))?"
    rf"(?P<tail>\s*[,:\u2013\u2014-]?\s*"
    rf"(?:\(\s*(?:{_METAL_WEIGHT}|{_WEIGHT_UNIT})\s*\)|{_METAL_WEIGHT}))?",
    re.IGNORECASE,
)
_NOTE_MARKS = re.compile(r"(?:\s*(?:\*|\u2020|\u2021|\(\d{1,2}\)|[\u00b9\u00b2\u00b3]))+$")


class QpdPdfError(ValueError):
    """Raised when a disclosure PDF cannot be interpreted."""


@dataclass(frozen=True, slots=True)
class QpdRules:
    """Format hints for one issuer's quarterly portfolio disclosure.

    The defaults cover the common "Holding / % of net asset value" layout.
    Issuer rules are allowed to narrow or extend any pattern; the extraction
    core itself never changes.
    """

    name: str = "generic"
    wrapped_names: bool = False
    # Largest number read as a weight from a weight cell. A leveraged or hedged
    # fund prints a single position above 100%, so it follows the schema bound.
    max_weight_percent: float = WEIGHT_BOUND * 100.0
    as_of_patterns: tuple[str, ...] = (
        rf"\bas\s+(?:at|of)\s+({_DATE_TOKEN})",
        rf"\bfor\s+the\s+(?:quarter|period|year|six\s+months)\s+ended\s+({_DATE_TOKEN})",
        rf"\bau\s+({_DATE_TOKEN})",
        rf"\ben\s+date\s+du\s+({_DATE_TOKEN})",
    )
    published_patterns: tuple[str, ...] = (
        rf"\bpublished\s+(?:on\s+)?({_DATE_TOKEN})",
        rf"\bdate\s+(?:of\s+)?publication\s*:?\s*({_DATE_TOKEN})",
        rf"\bpublication\s+date\s*:?\s*({_DATE_TOKEN})",
        rf"\bpubli[ée]\s+le\s+({_DATE_TOKEN})",
    )
    total_patterns: tuple[str, ...] = (
        r"total\s+of\s+the\s+holdings\s+listed\s+above\s*:?\s*"
        r"([<>]?\s*-?\d[\d\s.,]*\s*%)",
        r"total\s+(?:investments?|portfolio|holdings)\s*:?\s*([<>]?\s*-?\d[\d\s.,]*\s*%)",
        r"total\s*:?\s*([<>]?\s*-?\d[\d\s.,]*\s*%)",
        r"total\s+des\s+titres\s+[ée]num[ée]r[ée]s\s+ci-dessus\s*:?\s*"
        r"([<>]?\s*-?\d[\d\s.,]*\s*%)",
    )
    header_patterns: tuple[str, ...] = (
        r"^(?:holding|holdings|security|securities|description|investment|name)\b"
        r".*(?:%|weight|value|nav|net\s+asset)",
        r"^(?:%|percentage)\s+(?:of|weight)",
        r"^(?:weight|weighting|market\s+value|shares?|quantity)\b",
        r"^(?:name|description)\s+(?:%|weight)",
    )
    skip_patterns: tuple[str, ...] = (
        r"^(?:sub-?total|grand\s+total)\b",
        r"^total\s*:?\s*%?$",
        r"^total\s+(?:of\s+the\s+holdings|investments?|portfolio|net\s+assets?)\b",
        r"^page\s+\d+\s*(?:of\s+\d+)?$",
        r"^\d+\s*$",
        r"^(?:sector|industry|asset\s+class)\s*:",
    )
    sector_grouping: bool = True
    column_gap: float = 10.0
    two_column: bool = False
    column_scope: str = "both"
    column_split: float = 0.0
    x_tolerance: float = 3.0
    # Points by which the baselines of one printed row may differ. Some
    # documents set the weight, the name and a superscript note mark of the
    # same row a fraction of a point apart; 0 keeps every baseline separate.
    line_tolerance: float = 0.0
    orphan_weight_join: bool = False
    section_start_patterns: tuple[str, ...] = ()
    section_end_patterns: tuple[str, ...] = ()
    ignored_segment_patterns: tuple[str, ...] = ()
    name_cleanup_patterns: tuple[str, ...] = ()
    partial_section_pattern: str = ""
    stated_total_applies_to_partial: bool = True
    # Named groups ``name`` and ``value``, one pattern per portfolio line the
    # issuer prints outside the holdings table ("Other Assets less
    # Liabilities  -0.94%"). Each line is carried into the frame when the
    # holdings section is a complete list that does not hold it already, so the
    # file ties to the document's stated total; a "top N" section never gets it.
    balance_line_patterns: tuple[str, ...] = ()
    table_settings: dict[str, Any] | None = None


DEFAULT_RULES = QpdRules()

QPD_RULES: dict[str, QpdRules] = {}

# Vanguard Canada's disclosure is a two-column page: sector allocation on the
# left, the Top 25 Holdings on the right. The document's font kerning makes
# pdfplumber merge adjacent words at the default tolerance, so the rules lower
# it to 1. The sum of the listed holdings is printed unlabelled at the bottom
# of the right column, just above "Total net asset value". Long fund names wrap
# above their weight line (VXC), so the wrapped-name pass is enabled; the prose
# and footnotes outside the table are skipped explicitly.
VANGUARD_RULES = replace(
    DEFAULT_RULES,
    name="vanguard_ca",
    x_tolerance=1.0,
    column_scope="right",
    wrapped_names=True,
    sector_grouping=False,
    section_start_patterns=(r"^%\s+of\b",),
    skip_patterns=(
        r"^net\s+asset\s+value$",
        r"^underlying\s+fund$",
        r"^total\s+net\s+asset\s+value\b",
        r"^\d+(?:\.\d+)?%?$",
        r"^\*",
        r"^portfolio\s+transactions\b",
        r"^[A-Z]{1,6}\s+\d{6}$",
        *DEFAULT_RULES.skip_patterns,
    ),
    total_patterns=(
        r"([<>]?\s*-?\d[\d.,]*)\s*\n\s*total\s+net\s+asset\s+value",
        r"total\s+investments?\s*:?\s*([<>]?\s*-?\d[\d\s.,]*\s*%)",
        *DEFAULT_RULES.total_patterns,
    ),
)

# Global X prints an asset mix, a sector mix and then the holdings, each with a
# right-aligned percent column. A long name wraps above the line that carries
# its weight, a fund that holds one leveraged or hedged position prints it
# above 100%, and "Long Positions"/"Short Positions" are captions, not sectors.
# The swap-based funds add a second list with the *index* constituents ("Top 25
# Securities", "Top Securities", "Top Security"); the fund does not hold those,
# so the section ends there.
GLOBALX_RULES = replace(
    DEFAULT_RULES,
    name="globalx_ca",
    wrapped_names=True,
    sector_grouping=False,
    line_tolerance=2.5,
    section_start_patterns=(r"^top\s+(?:\d+\s+)?holdings\b",),
    partial_section_pattern=r"^top\s+\d+\s+holdings\b",
    stated_total_applies_to_partial=False,
    section_end_patterns=(
        r"^top\s+(?:\d+\s+)?securit(?:y|ies)\b",
        # Some documents lose the spaces of this footer in extraction.
        r"^the\s*summar(?:y|ies)\s*of\s*investment",
    ),
    skip_patterns=(
        r"^(?:long|short)\s+positions$",
        r"^\*",
        r"^\(\d+\)",
        *DEFAULT_RULES.skip_patterns,
    ),
    ignored_segment_patterns=(
        r"^\$\s*[\d,]+",
        r"^\(notional\b",
    ),
    name_cleanup_patterns=(
        r"\s*\((?:net\s+)?notional\s+value\s*$",
        r"\s*\((?:net\s+)?notional\s+value\s+[^)]*\)(?:\s*\(\d+\))?",
    ),
    total_patterns=(
        # Some documents print the amount with a gap after its first digits
        # ("$ 5 ,489,487,478 100.00%"), so spaces are allowed inside it.
        r"\$[ \t]*\d[\d, \t]*[ \t]([<>]?[ \t]*-?\d{1,3}(?:\.\d+)?[ \t]*%)",
        *DEFAULT_RULES.total_patterns,
    ),
    # A complete "Top Holdings" list holds gross assets and stops short of the
    # lines only the asset mix prints above it, so the two only agree once
    # those are carried too (older and current quarters alike).
    balance_line_patterns=(
        r"^(?P<name>currency\s+forward\s+hedge)\b[^\n]*?"
        r"(?P<value>\(?\s*-?\d[\d,.]*\s*%\)?)\s*$",
        r"^(?P<name>other\s+assets?\s+less\s+liabilities)\b[^\n]*?"
        r"(?P<value>\(?\s*-?\d[\d,.]*\s*%\)?)\s*$",
    ),
)

BMO_RULES = replace(
    DEFAULT_RULES,
    name="bmo",
    total_patterns=(
        r"total\s+investments?\s*:?\s*([<>]?\s*-?\d[\d\s.,]*\s*%)",
        *DEFAULT_RULES.total_patterns,
    ),
    ignored_segment_patterns=(
        r"^\$.*",
        r"^\d{1,3}(?:,\d{3})+(?:\.\d+)?$",
        r"^\(\d{1,3}(?:,\d{3})+(?:\.\d+)?\)$",
    ),
)

# Purpose puts the Top 25 Holdings down the right column and the sector and
# asset mixes down the left. The listed holdings have no stated total, so the
# table is scoped to the "TOP 25 HOLDINGS" heading and treated as a partial
# list. Older documents use other Top N headings ("TOP 10 HOLDINGS"), so the
# heading pattern accepts any position count. Long bond and option names wrap
# over several lines and can push the weight onto its own line; the
# wrapped-name pass joins those fragments by column position so a strike price
# printed inside the name never becomes a weight.
PURPOSE_RULES = replace(
    DEFAULT_RULES,
    name="purpose",
    column_scope="right",
    orphan_weight_join=True,
    wrapped_names=True,
    sector_grouping=False,
    section_start_patterns=(r"^top\s*(?:\d+\s+)?holdings\b",),
    partial_section_pattern=r"^top\s*(?:\d+\s+)?holdings\b",
    stated_total_applies_to_partial=False,
    skip_patterns=(
        r"^asset\s+value$",
        r"^top\s+holdings\s+table\s+includes\b",
        r"^transactions\s+of\s+the\s+investment\b",
        r"^it\s+may\s+also\s+be\s+obtained\b",
        r"^and\s+cash\s+equivalents\b",
        r"^information\s+is\s+available\b",
        r"^quarterly\s+portfolio\s+disclosure$",
        *DEFAULT_RULES.skip_patterns,
    ),
)

# Evolve prints the Top 25 Positions on the left and a small sector mix on
# the right; the listed holdings' total ("Total 97.46%") is only printed at
# the foot of the left column, so the total pattern anchors at a line start
# and the extraction is scoped to the left column. A long name wraps below the
# line that carries its weight, so the wrapped-name pass joins the tail; the
# table is scoped to its heading ("Top 25 Positions" or "All Positions") and
# ends at the footer, whose lines must never be joined to the last name.
EVOLVE_RULES = replace(
    DEFAULT_RULES,
    name="evolve",
    column_scope="left",
    column_split=348.0,
    wrapped_names=True,
    sector_grouping=False,
    section_start_patterns=(r"^(?:top\s+\d+|all)\s+positions\b",),
    section_end_patterns=(r"^the\s+summary\s+of\s+investment\b",),
    skip_patterns=(
        r"^value$",
        *DEFAULT_RULES.skip_patterns,
    ),
    total_patterns=(
        r"(?m)^total\s*:?\s*([<>]?\s*-?\d[\d.,]*\s*%)",
        *DEFAULT_RULES.total_patterns,
    ),
)

QPD_RULES["vanguard_ca_qpd"] = VANGUARD_RULES
QPD_RULES["globalx_ca_qpd"] = GLOBALX_RULES
QPD_RULES["bmo_qpd"] = BMO_RULES
QPD_RULES["purpose_qpd"] = PURPOSE_RULES
QPD_RULES["evolve_qpd"] = EVOLVE_RULES


@dataclass(frozen=True, slots=True)
class _Row:
    """One holding row before unit conversion (weight still in percent)."""

    name: str
    weight: float
    sector: str
    decimals: int | None = None


@dataclass(frozen=True, slots=True)
class _Segment:
    """One horizontal run of words in a PDF line, with its position.

    ``top`` and ``x1`` are None for rows rebuilt from a table extractor, where
    no coordinates are available and the text-only heuristics apply.
    """

    text: str
    top: float | None = None
    x1: float | None = None


@dataclass(slots=True)
class _Extraction:
    """Rows found in a document plus whether they came from a partial section."""

    rows: list[_Row]
    partial_section: bool = False


def _clean(value: str) -> str:
    return _WHITESPACE.sub(" ", value.replace(_NBSP, " ").replace(_NARROW_NBSP, " ")).strip()


def _number_value(raw: str) -> float | None:
    """Parse a display number, treating a lone comma as a decimal separator.

    Canadian disclosures mix English (``12,345.6``) and French (``12 345,6``)
    conventions. A comma followed by one or two digits in a value below 1000 is
    read as a decimal comma; otherwise it is a thousands separator.
    """
    text = _clean(raw)
    if not text:
        return None
    text = text.replace("\u2212", "-")
    negative = text.startswith("(") and text.endswith(")")
    if negative:
        text = text[1:-1].strip()
    if text.endswith("%"):
        text = text[:-1].strip()
    text = text.replace(" ", "")
    if not text or not any(character.isdigit() for character in text):
        return None
    if "," in text and "." in text:
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        left, _, right = text.partition(",")
        text = f"{left}.{right}" if 1 <= len(right) <= 2 else text.replace(",", "")
    try:
        value = float(text)
    except ValueError:
        return None
    if not math.isfinite(value):
        return None
    return -value if negative else value


_NUMERIC_SEGMENT = re.compile(r"^\(?\s*-?\d[\d\s.,]*\s*%?\)?$")
_TRAILING_WEIGHT = re.compile(r"^(?P<name>.+?)\s+(?P<value>\(?\s*-?\d[\d\s.,]*\s*%?\)?)$")


def _float_text(text: str) -> str:
    """Normalize a display number to the form ``_number_value`` parses."""
    value = _clean(text).replace("\u2212", "-")
    if value.startswith("(") and value.endswith(")"):
        value = value[1:-1].strip()
    if value.endswith("%"):
        value = value[:-1].strip()
    return value.replace(" ", "")


def _decimal_places(text: str) -> int:
    """Number of decimals printed in a display number, 0 when it has none.

    A comma followed by one or two digits is a decimal comma; other commas are
    thousands separators (the same reading :func:`_number_value` uses).
    """
    value = _float_text(text).lstrip("-")
    if "." in value:
        return len(value.rsplit(".", 1)[1])
    if "," in value and not re.search(r",\d{3}(?:,|$)", value):
        return len(value.rsplit(",", 1)[1])
    return 0


def _weight_value(text: str) -> float | None:
    """Return a plausible percent weight from text, else None."""
    if not _NUMERIC_SEGMENT.match(text):
        return None
    value = _number_value(text)
    if value is None or abs(value) > 100.0:
        return None
    return value


def _split_trailing_weight(text: str) -> tuple[str, float | None]:
    match = _TRAILING_WEIGHT.match(text)
    if not match:
        return text, None
    value = _weight_value(match.group("value"))
    if value is None:
        return text, None
    name = match.group("name").strip()
    if not name:
        return text, None
    return name, value


def parse_qpd_date(text: str) -> date | None:
    """Parse a date written in the formats disclosures use."""
    candidate = _clean(text).strip(" .,;:")
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(candidate, fmt).replace(tzinfo=UTC).date()
        except ValueError:
            continue
    parts = candidate.replace(",", " ").split()
    if len(parts) == 3:
        day: int | None = None
        month: int | None = None
        year: int | None = None
        for part in parts:
            if part.isdigit() and len(part) == 4:
                year = int(part)
            elif part.isdigit():
                day = int(part)
            else:
                month = _MONTHS.get(part.lower().rstrip("."))
        if day is not None and month is not None and year is not None:
            try:
                return date(year, month, day)
            except ValueError:
                return None
    return None


def _first_match(text: str, patterns: Sequence[str]) -> re.Match[str] | None:
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            return match
    return None


def _stated_total(text: str, rules: QpdRules) -> float | None:
    """Return the last stated total on the page set, in percent.

    Patterns are tried in order and the first pattern that matches wins, so an
    issuer rule can put the exact total-line wording ahead of the generic
    fallbacks.
    """
    for pattern in rules.total_patterns:
        matches = [
            _number_value(match.group(1)) for match in re.finditer(pattern, text, re.IGNORECASE)
        ]
        values = [value for value in matches if value is not None]
        if values:
            return values[-1]
    return None


def _balance_rows(text: str, rules: QpdRules) -> list[_Row]:
    """The portfolio lines the issuer prints outside the holdings table.

    Global X prints "Other Assets less Liabilities", and for a hedged fund
    "Currency Forward Hedge", in the asset mix just above the stated 100.00%
    total, and then lists the rest of the portfolio under an unnumbered "Top
    Holdings" heading. The list alone therefore misses the total by exactly
    those lines; carrying them is what makes the parsed total equal the stated
    one. The last printed line wins, matching the total at the foot of the mix
    table. The value is always the line's own percent, never an amount read
    from another column.
    """
    rows: list[_Row] = []
    for pattern in rules.balance_line_patterns:
        matches = list(re.finditer(pattern, text, re.IGNORECASE | re.MULTILINE))
        if not matches:
            continue
        match = matches[-1]
        value = _number_value(match.group("value"))
        if value is None:
            continue
        rows.append(
            _Row(
                name=_clean(match.group("name")),
                weight=value,
                sector="Unknown",
                decimals=_decimal_places(match.group("value")),
            )
        )
    return rows


def _date_from_text(text: str, patterns: Sequence[str]) -> date | None:
    remaining = text
    for _ in range(2):
        match = _first_match(remaining, patterns)
        if match is None:
            return None
        parsed = parse_qpd_date(match.group(1))
        if parsed is not None:
            return parsed
        remaining = remaining[match.end() :]
    return None


def _published_at(text: str, patterns: Sequence[str]) -> datetime | None:
    stated = _date_from_text(text, patterns)
    if stated is None:
        return None
    return datetime.combine(stated, time.min, tzinfo=_TORONTO).astimezone(UTC)


def disclosure_as_of(raw: RawFile, rules: QpdRules | None = None) -> date | None:
    """Return the portfolio date a stored disclosure states, without parsing rows.

    The backfill uses this to recognise a quarter that is already in the raw
    store when the file was fetched before it had an as-of hint. The issuer's
    own rules choose where to look, so a date elsewhere on the page (a
    publication or copyright date) is not mistaken for the portfolio date.
    """
    active = rules if rules is not None else QPD_RULES.get(raw.source_id, DEFAULT_RULES)
    with pdfplumber.open(raw.path) as pdf:
        texts = [page.extract_text(x_tolerance=active.x_tolerance) or "" for page in pdf.pages]
    return _date_from_text("\n".join(texts), active.as_of_patterns)


def _is_header(text: str, rules: QpdRules) -> bool:
    return any(re.search(pattern, text, re.IGNORECASE) for pattern in rules.header_patterns)


def _is_skippable(text: str, rules: QpdRules) -> bool:
    return any(re.search(pattern, text, re.IGNORECASE) for pattern in rules.skip_patterns)


def _is_total_line(text: str, rules: QpdRules) -> bool:
    return any(re.search(pattern, text, re.IGNORECASE) for pattern in rules.total_patterns)


def _sector_candidate(text: str) -> bool:
    if not text or len(text) > 80:
        return False
    if any(character.isdigit() for character in text):
        return False
    if text.endswith((".", ",", ":", ";")):
        return False
    if re.search(
        r"\b(?:page|source|notes?|fund|portfolio|summary|published|report|quarter|"
        r"annual|management|as\s+at|as\s+of|net\s+asset)\b",
        text,
        re.IGNORECASE,
    ):
        return False
    return bool(re.fullmatch(r"[A-Za-z][A-Za-z &'()/.,-]*", text))


def _is_bullion(name: str) -> bool:
    match = _BULLION_NAME.fullmatch(_NOTE_MARKS.sub("", name))
    return match is not None and any(match.group("physical", "lead", "form", "tail"))


def _asset_class(name: str) -> str:
    if _is_bullion(name):
        return "commodity"
    if is_physical_crypto(_NOTE_MARKS.sub("", name)):
        return CRYPTO_CLASS
    lowered = name.lower()
    if re.match(r"^cash\b", lowered):
        return "cash"
    if re.match(r"^(?:other\s+net\s+assets?|net\s+other\s+assets?|other\s+assets?\b)", lowered):
        return "other"
    if re.search(r"\b(?:futures?|forwards?|swaps?|options?|warrants?|derivatives?)\b", lowered):
        return "derivative"
    if re.match(r"^(?:foreign\s+currenc|fx\b|currenc(?:y|ies)\s+(?:forward|contract))", lowered):
        return "fx"
    return "equity"


def _is_subtotal(name: str, current_sector: str | None) -> bool:
    lowered = _clean(name).lower()
    if lowered in {"total", "subtotal", "sub-total", "grand total"}:
        return True
    match = re.match(r"^(?:sub-?)?total\s+(.+)$", lowered)
    if match and current_sector is not None:
        remainder = match.group(1).strip()
        sector = current_sector.strip().lower()
        return remainder == sector
    return False


def _clean_name(name: str, rules: QpdRules) -> str:
    value = _clean(name)
    for pattern in rules.name_cleanup_patterns:
        value = re.sub(pattern, "", value, flags=re.IGNORECASE)
    return _clean(value)


def _ignored_segment(text: str, rules: QpdRules) -> bool:
    return any(
        re.search(pattern, text, re.IGNORECASE) for pattern in rules.ignored_segment_patterns
    )


def _segment_text(segment: _Segment | str) -> str:
    return segment.text if isinstance(segment, _Segment) else segment


def _line_text(segments: Sequence[_Segment]) -> str:
    return _clean(" ".join(segment.text for segment in segments))


def _line_top(segments: Sequence[_Segment]) -> float | None:
    tops = [segment.top for segment in segments if segment.top is not None]
    return min(tops) if tops else None


def _entries_from_segments(
    segments: Sequence[_Segment | str], sector: str, rules: QpdRules
) -> list[_Row]:
    """Parse name/weight segments left-to-right into rows.

    A segment that is only a number closes the accumulated name; a segment
    with a trailing number closes it too. Extra non-numeric columns (a ticker,
    a currency) stay part of the name, and two side-by-side lists on the same
    line naturally produce two rows.
    """
    rows: list[_Row] = []
    name_parts: list[str] = []
    cleaned = [_clean(_segment_text(raw_segment)) for raw_segment in segments]
    cleaned = [
        segment
        for segment in cleaned
        if segment and segment not in _NULL_SEGMENTS and not _ignored_segment(segment, rules)
    ]
    for index, segment in enumerate(cleaned):
        if name_parts:
            standalone = _weight_value(segment)
            if standalone is not None:
                rows.append(
                    _Row(
                        name=_clean_name(" ".join(name_parts), rules),
                        weight=standalone,
                        sector=sector,
                        decimals=_decimal_places(segment),
                    )
                )
                name_parts = []
                continue
        has_later_weight = any(_weight_value(later) is not None for later in cleaned[index + 1 :])
        name, trailing = _split_trailing_weight(segment)
        if trailing is not None and not has_later_weight:
            if name:
                name_parts.append(name)
            rows.append(
                _Row(
                    name=_clean_name(" ".join(name_parts), rules),
                    weight=trailing,
                    sector=sector,
                    decimals=_decimal_places(segment),
                )
            )
            name_parts = []
        else:
            name_parts.append(segment)
    return rows


def _segments_from_words(words: Sequence[dict[str, Any]], gap: float) -> list[_Segment]:
    segments: list[_Segment] = []
    current: list[dict[str, Any]] = []
    previous_x1: float | None = None
    for word in sorted(words, key=lambda item: float(item["x0"])):
        x0 = float(word["x0"])
        if current and previous_x1 is not None and x0 - previous_x1 > gap:
            segments.append(_segment_from_words(current))
            current = []
        current.append(word)
        previous_x1 = float(word["x1"])
    if current:
        segments.append(_segment_from_words(current))
    return segments


def _segment_from_words(words: Sequence[dict[str, Any]]) -> _Segment:
    return _Segment(
        text=" ".join(str(word["text"]) for word in words),
        top=min(float(word["top"]) for word in words),
        x1=max(float(word["x1"]) for word in words),
    )


def _group_page_lines(page: Any, gap: float) -> list[list[_Segment]]:
    words = page.extract_words(use_text_flow=False, keep_blank_chars=False)
    return _group_words(words, gap)


def _group_words(
    words: Sequence[dict[str, Any]], gap: float, line_tolerance: float = 0.0
) -> list[list[_Segment]]:
    """Group positioned words into lines and split each line into segments.

    Baselines within ``line_tolerance`` of the one above belong to the same
    printed row; the tolerance must stay well below the row pitch.
    """
    lines: dict[float, list[dict[str, Any]]] = {}
    for word in words:
        top = round(float(word["top"]), 1)
        lines.setdefault(top, []).append(word)
    grouped: list[list[_Segment]] = []
    row: list[dict[str, Any]] = []
    previous: float | None = None
    for top in sorted(lines):
        if previous is not None and top - previous > line_tolerance:
            grouped.append(_segments_from_words(row, gap))
            row = []
        row.extend(lines[top])
        previous = top
    if row:
        grouped.append(_segments_from_words(row, gap))
    return grouped


def _lines_from_page(page: Any, rules: QpdRules) -> list[list[_Segment]]:
    words = page.extract_words(
        use_text_flow=False,
        keep_blank_chars=False,
        x_tolerance=rules.x_tolerance,
    )
    if rules.column_scope in {"left", "right"}:
        split = rules.column_split if rules.column_split > 0 else float(page.width) / 2.0
        want_right = rules.column_scope == "right"
        selected = [word for word in words if (float(word["x0"]) >= split) is want_right]
        return _group_words(selected, rules.column_gap, rules.line_tolerance)
    if not rules.two_column:
        return _group_words(words, rules.column_gap, rules.line_tolerance)
    if not words:
        return []
    midpoint = float(page.width) / 2.0
    grouped: list[list[_Segment]] = []
    for side in (False, True):
        selected = [word for word in words if (float(word["x0"]) >= midpoint) is side]
        grouped.extend(_group_words(selected, rules.column_gap, rules.line_tolerance))
    return grouped


def _ends_with_weight(segments: Sequence[_Segment], rules: QpdRules) -> bool:
    cleaned = [_clean(segment.text) for segment in segments if _clean(segment.text)]
    if not cleaned:
        return False
    last = cleaned[-1]
    if _weight_value(last) is not None:
        return True
    _, trailing = _split_trailing_weight(last)
    return trailing is not None


def _join_orphan_weights(
    lines: Sequence[Sequence[_Segment]], rules: QpdRules
) -> list[list[_Segment]]:
    """Attach a weight printed alone on its own line to the name above it.

    Some issuers wrap a long security name so that the weight lands on its own
    line between the name and its continuation (Purpose bond funds). Merging
    that line back keeps the row and its weight instead of dropping both. The
    segment keeps its position so the wrapped-name pass can still tell a
    weight cell from a printed strike price.
    """
    merged: list[list[_Segment]] = []
    for segments in lines:
        cleaned = [segment for segment in segments if _clean(segment.text)]
        if (
            rules.orphan_weight_join
            and len(cleaned) == 1
            and _weight_value(cleaned[0].text) is not None
            and merged
            and not _ends_with_weight(merged[-1], rules)
        ):
            merged[-1] = [*merged[-1], cleaned[0]]
            continue
        merged.append(cleaned)
    return merged


def _weight_cell_value(text: str, rules: QpdRules) -> float | None:
    """Percent value of a weight cell, allowing positions above 100% of NAV."""
    if not _NUMERIC_SEGMENT.match(text):
        return None
    value = _number_value(text)
    if value is None or abs(value) > rules.max_weight_percent:
        return None
    return value


def _weight_column_x1(lines: Sequence[Sequence[_Segment]], rules: QpdRules) -> float | None:
    """Right edge of the weight cell column on one page, when it is printed.

    Weight cells are right-aligned, so the rightmost numeric segment that is a
    plausible weight marks the column. Continuation lines print strike prices
    and coupons inside the name column, well to the left of it. The cell edge
    moves by the width of a trailing ``%`` (about six points), so callers
    compare against it with a small tolerance.
    """
    edges = [
        segment.x1
        for line in lines
        for segment in line
        if segment.x1 is not None and _weight_cell_value(segment.text, rules) is not None
    ]
    return max(edges) if edges else None


def _is_weight_cell(segment: _Segment, column_x1: float, rules: QpdRules) -> bool:
    return (
        segment.x1 is not None
        and segment.x1 >= column_x1 - 8.0
        and _weight_cell_value(segment.text, rules) is not None
    )


def _line_has_weight(segments: Sequence[_Segment], column_x1: float, rules: QpdRules) -> bool:
    return any(_is_weight_cell(segment, column_x1, rules) for segment in segments)


def _weight_line_tops(
    lines: Sequence[Sequence[_Segment]], column_x1: float, rules: QpdRules
) -> list[float]:
    """Top positions of the weight cells themselves.

    An orphan weight that was merged back into its name line keeps the top it
    was printed at, which is what decides whether a later bare line is the
    tail of that row or the head of the next one.
    """
    tops: list[float] = []
    for segments in lines:
        tops.extend(
            segment.top
            for segment in segments
            if segment.top is not None and _is_weight_cell(segment, column_x1, rules)
        )
    return sorted(tops)


_SENTENCE_BREAK = re.compile(r"[.!?]\s+\w")
_INCOMPLETE_NAME_END = re.compile(
    r"(?:,|/|-|\u2013|\u2014|\b(?:at|of|and|the|on|for|to|in|with|due|callable|variable|"
    r"rate|class|series)|"
    r"\b(?:CAD|USD|EUR|GBP|JPY|AUD|CHF))$",
    re.IGNORECASE,
)


def _is_name_fragment(text: str) -> bool:
    """True when a bare line can be part of a security name.

    Wrapped names are short fragments. A sentence (two sentences on one line,
    or a long run of prose) is a footer or a note, not a name, and must never
    be glued to the row above it.
    """
    words = text.split()
    if _SENTENCE_BREAK.search(text) and len(words) > 4:
        return False
    return len(words) <= 12 or any(character.isdigit() for character in text)


def _looks_incomplete(name: str) -> bool:
    """True when a printed name ends mid-phrase and a wrapped tail may follow."""
    return bool(_INCOMPLETE_NAME_END.search(name.strip()))


def _weight_gaps(top: float, weight_tops: Sequence[float]) -> tuple[float | None, float | None]:
    """Distance to the closest weight cell below and above a bare line."""
    below = [candidate for candidate in weight_tops if candidate > top]
    above = [candidate for candidate in weight_tops if candidate < top]
    down = min(below) - top if below else None
    up = top - max(above) if above else None
    return down, up


def _is_prefix_line(top: float, weight_tops: Sequence[float], previous_name: str | None) -> bool:
    """True when a bare line starts the next row rather than ending the previous.

    A line without a weight cell is either the first part of a wrapped name
    (the weight follows on a later line) or the tail of the previous row (the
    weight was printed before it). The vertical distance to the adjacent weight
    cells decides. When the two are equally close, the previous name decides:
    a name ending mid-phrase (``..., Callable,`` or ``... at CAD``) is followed
    by its tail, while a complete name is followed by a new wrapped name.
    """
    down, up = _weight_gaps(top, weight_tops)
    if down is None:
        return False
    if up is None:
        return True
    if abs(down - up) <= 2.0:
        return previous_name is None or not _looks_incomplete(previous_name)
    return down < up


def _prepend_text(segments: Sequence[_Segment], prefix: str) -> list[_Segment]:
    if not segments:
        return []
    first, *rest = segments
    return [_Segment(f"{prefix} {first.text}".strip(), first.top, first.x1), *rest]


def _wrapped_rows(
    segments: Sequence[_Segment],
    column_x1: float,
    sector: str | None,
    rules: QpdRules,
) -> list[_Row]:
    """Build rows for a layout whose weight cells sit in a fixed column.

    In these layouts a holding is one name cell plus one weight cell, and a
    name may wrap over several lines (the caller joins those first). Reading
    the weight from the cell itself keeps a position printed above 100% of NAV
    (a fund with negative other net assets) from being mistaken for a
    continuation number. Lines with only a weight cell are the unlabelled
    listed total and produce no rows.
    """
    weight_cells = [segment for segment in segments if _is_weight_cell(segment, column_x1, rules)]
    if len(weight_cells) != 1:
        return _entries_from_segments(segments, sector or "Unknown", rules)
    weight_cell = weight_cells[0]
    weight = _weight_cell_value(weight_cell.text, rules)
    if weight is None:
        return []
    name_parts = [
        cleaned
        for segment in segments
        if segment is not weight_cell
        and (cleaned := _clean(segment.text))
        and not _ignored_segment(cleaned, rules)
    ]
    name = _clean_name(" ".join(name_parts), rules)
    if not name:
        return []
    return [
        _Row(
            name=name,
            weight=weight,
            sector=sector or "Unknown",
            decimals=_decimal_places(weight_cell.text),
        )
    ]


def _matches_any(text: str, patterns: Sequence[str]) -> bool:
    return any(re.search(pattern, text, re.IGNORECASE) for pattern in patterns)


def _section_lines(
    lines: Sequence[Sequence[_Segment]], rules: QpdRules
) -> list[Sequence[_Segment]]:
    """The lines between a section start and the next section end.

    The weight column is measured on these lines only: another table on the
    same page (an asset mix, an index constituent list) may print its numbers
    at a different right edge.
    """
    active = not rules.section_start_patterns
    selected: list[Sequence[_Segment]] = []
    for segments in lines:
        text = _line_text(segments)
        if _matches_any(text, rules.section_start_patterns):
            active = True
        elif active and _matches_any(text, rules.section_end_patterns):
            active = False
        elif active:
            selected.append(segments)
    return selected


def _rows_from_lines(lines: Sequence[Sequence[_Segment]], rules: QpdRules) -> _Extraction:
    rows: list[_Row] = []
    sector: str | None = None
    partial_section = False
    active = not rules.section_start_patterns
    if rules.orphan_weight_join:
        lines = _join_orphan_weights(lines, rules)
    section = _section_lines(lines, rules) if rules.wrapped_names else []
    weight_column = _weight_column_x1(section, rules)
    weight_tops = (
        _weight_line_tops(section, weight_column, rules) if weight_column is not None else []
    )
    pending_parts: list[str] = []
    for index, segments in enumerate(lines):
        text = _line_text(segments)
        if not text:
            continue
        if _matches_any(text, rules.section_start_patterns):
            active = True
            sector = None
            pending_parts = []
            if rules.partial_section_pattern and re.search(
                rules.partial_section_pattern, text, re.IGNORECASE
            ):
                partial_section = True
            continue
        if active and _matches_any(text, rules.section_end_patterns):
            active = False
            pending_parts = []
            continue
        if not active or _is_header(text, rules) or _is_skippable(text, rules):
            continue
        if _is_total_line(text, rules):
            continue
        if weight_column is not None and not _line_has_weight(segments, weight_column, rules):
            if rules.sector_grouping and _sector_candidate(text):
                has_following_holding = any(
                    _line_has_weight(following, weight_column, rules)
                    for following in lines[index + 1 : index + 3]
                )
                if has_following_holding:
                    sector = text
                    continue
            top = _line_top(segments)
            if not _is_name_fragment(text):
                continue
            previous_name = rows[-1].name if rows else None
            if top is not None and _is_prefix_line(top, weight_tops, previous_name):
                pending_parts.append(text)
            elif rows:
                rows[-1] = replace(rows[-1], name=_clean_name(f"{rows[-1].name} {text}", rules))
            continue
        if pending_parts:
            segments = _prepend_text(segments, " ".join(pending_parts))
            pending_parts = []
        if weight_column is not None:
            parsed = _wrapped_rows(segments, weight_column, sector, rules)
        else:
            parsed = _entries_from_segments(segments, sector or "Unknown", rules)
        if parsed:
            for row in parsed:
                if _is_subtotal(row.name, sector):
                    continue
                rows.append(replace(row, sector=sector or "Unknown"))
            continue
        if rules.sector_grouping and _sector_candidate(text):
            has_following_holding = any(
                _entries_from_segments(following, "Unknown", rules)
                for following in lines[index + 1 : index + 3]
            )
            if has_following_holding:
                sector = text
    return _Extraction(rows=rows, partial_section=partial_section)


def _rows_from_table(table: Sequence[Sequence[str | None]], rules: QpdRules) -> _Extraction:
    lines: list[list[_Segment]] = []
    for raw_row in table:
        segments = [_Segment(_clean(cell)) for cell in raw_row if cell is not None and _clean(cell)]
        if segments:
            lines.append(segments)
    return _rows_from_lines(lines, rules)


def _pdfplumber_rows(path: Any, rules: QpdRules) -> tuple[list[_Row], str, bool]:
    rows: list[_Row] = []
    texts: list[str] = []
    partial = False
    with pdfplumber.open(path) as pdf:
        for page in pdf.pages:
            page_text = page.extract_text(x_tolerance=rules.x_tolerance) or ""
            texts.append(page_text)
            extraction = _rows_from_lines(_lines_from_page(page, rules), rules)
            rows.extend(extraction.rows)
            partial = partial or extraction.partial_section
        if not rows:
            for page in pdf.pages:
                for table in page.extract_tables(table_settings=rules.table_settings):
                    extraction = _rows_from_table(table, rules)
                    rows.extend(extraction.rows)
                    partial = partial or extraction.partial_section
    return rows, "\n".join(texts), partial


def _camelot_rows(path: Any) -> tuple[list[_Row], bool]:
    from camelot.io import read_pdf as camelot_read_pdf

    for flavor in ("stream", "lattice"):
        try:
            tables = camelot_read_pdf(str(path), pages="all", flavor=flavor, suppress_stdout=True)
        except Exception:
            continue
        rows: list[_Row] = []
        partial = False
        for table in tables:
            extraction = _rows_from_table(table.data, DEFAULT_RULES)
            rows.extend(extraction.rows)
            partial = partial or extraction.partial_section
        if rows:
            return rows, partial
    return [], False


_SOURCES_CACHE: dict[str, tuple[tuple[int, int], dict[str, Source]]] = {}


def configured_sources() -> dict[str, Source]:
    """Sources from ``ETFH_CONFIG_DIR`` (default ``config``), keyed by id.

    The cache is keyed on the file's modification stamp so a rewritten config
    is picked up; a missing file means no source can be claimed. Parsing
    errors propagate, because an invalid registry must fail loudly (D25).
    """
    path = Path(os.environ.get("ETFH_CONFIG_DIR", "config")) / "sources.yaml"
    key = str(path)
    try:
        stat = path.stat()
    except OSError:
        return {}
    stamp = (stat.st_mtime_ns, stat.st_size)
    cached = _SOURCES_CACHE.get(key)
    if cached is not None and cached[0] == stamp:
        return cached[1]
    sources = load_sources(path)
    _SOURCES_CACHE[key] = (stamp, sources)
    return sources


def disclosure_source_ids() -> frozenset[str]:
    """Ids of the configured sources this parser may claim.

    Quarterly disclosures, plus the synthetic PDF source that mirrors one so
    the committed synthetic store exercises the same code path.
    """
    return frozenset(
        source.id
        for source in configured_sources().values()
        if source.kind is SourceKind.quarterly_disclosure
        or (source.kind is SourceKind.synthetic and source.format is FileFormat.pdf)
    )


class QpdPdfParser:
    """Parser for quarterly portfolio disclosure PDFs."""

    formats: frozenset[FileFormat] = frozenset({FileFormat.pdf})

    def __init__(
        self,
        rules: QpdRules | None = None,
        source_ids: frozenset[str] | None = None,
    ) -> None:
        self._rules = rules
        self._source_ids = source_ids

    def can_parse(self, raw: RawFile) -> bool:
        """Claim a PDF only when its source publishes quarterly disclosures.

        ``source_ids`` is an explicit whitelist for direct use and tests; the
        registered source kind decides otherwise. A fund-metrics factsheet or
        any other PDF in the raw store is never read as a holdings table.
        """
        if raw.ext.lower() != FileFormat.pdf.value:
            return False
        if self._source_ids is not None:
            return raw.source_id in self._source_ids
        return raw.source_id in disclosure_source_ids()

    def rules_for(self, raw: RawFile) -> QpdRules:
        if self._rules is not None:
            return self._rules
        return QPD_RULES.get(raw.source_id, DEFAULT_RULES)

    def parse(self, raw: RawFile) -> ParsedFile:
        rules = self.rules_for(raw)
        if raw.path.suffix.lower() != ".pdf":
            raise QpdPdfError(f"{raw.path}: not a PDF")
        rows, text, partial = _pdfplumber_rows(raw.path, rules)
        if not rows:
            rows, partial = _camelot_rows(raw.path)
        if not rows:
            raise QpdPdfError(f"{raw.path}: no holdings table found")
        as_of_date = _date_from_text(text, rules.as_of_patterns)
        if as_of_date is None:
            raise QpdPdfError(f"{raw.path}: no portfolio date found")
        stated_total = _stated_total(text, rules)
        omit_stated_total = partial and not rules.stated_total_applies_to_partial
        if stated_total is None and not omit_stated_total:
            raise QpdPdfError(f"{raw.path}: no stated total found")
        if rules.balance_line_patterns and not partial:
            listed = {_clean(row.name).rstrip("* ").casefold() for row in rows}
            rows = [
                *rows,
                *(
                    line
                    for line in _balance_rows(text, rules)
                    if line.name.casefold() not in listed
                ),
            ]

        names: list[str] = []
        raw_weights: list[float] = []
        sectors: list[str] = []
        classes: list[str] = []
        for row in rows:
            names.append(row.name)
            raw_weights.append(row.weight)
            sectors.append(row.sector)
            classes.append(_asset_class(row.name))
        weights = normalize_weights(raw_weights, WeightUnit.percent)
        count = len(names)
        frame = pl.DataFrame(
            {
                "fund_ticker": [raw.fund_ticker] * count,
                "as_of_date": [as_of_date] * count,
                "security_name": names,
                "security_ticker": [None] * count,
                "exchange": [None] * count,
                "isin": [None] * count,
                "cusip": [None] * count,
                "asset_class": classes,
                "sector": sectors,
                "country": ["Unknown"] * count,
                "currency": [None] * count,
                "weight": weights.to_list(),
                "shares": [None] * count,
                "market_value": [None] * count,
                "source_id": [raw.source_id] * count,
                "raw_file_sha256": [raw.sha256] * count,
            },
            schema={
                "fund_ticker": pl.String,
                "as_of_date": pl.Date,
                "security_name": pl.String,
                "security_ticker": pl.String,
                "exchange": pl.String,
                "isin": pl.String,
                "cusip": pl.String,
                "asset_class": pl.String,
                "sector": pl.String,
                "country": pl.String,
                "currency": pl.String,
                "weight": pl.Float64,
                "shares": pl.Float64,
                "market_value": pl.Float64,
                "source_id": pl.String,
                "raw_file_sha256": pl.String,
            },
        )
        notes = ["declared_unit=percent"]
        decimals = max(
            (row.decimals for row in rows if row.decimals is not None),
            default=2,
        )
        notes.append(f"weight_decimals={decimals}")
        notes.append("partial_list=true")
        bullion = [name for name, kind in zip(names, classes, strict=True) if kind == "commodity"]
        if bullion:
            notes.append(f"commodity_quantity={'; '.join(bullion)}")
        crypto = crypto_note(names, classes)
        if crypto is not None:
            notes.append(crypto)
        if stated_total is not None and not omit_stated_total:
            stated_total_fraction = stated_total / 100.0
            notes.append(f"stated_total_fraction={stated_total_fraction:.10g}")
        unit_check = check_unit(raw_weights, WeightUnit.percent)
        if not unit_check.consistent and unit_check.suggested is not None:
            notes.append(f"unit_check={unit_check.detail()}")
        return ParsedFile(
            raw=raw,
            as_of_date=as_of_date,
            published_at=_published_at(text, rules.published_patterns),
            frame=frame,
            notes=notes,
        )


PARSERS: list[QpdPdfParser] = [QpdPdfParser()]
