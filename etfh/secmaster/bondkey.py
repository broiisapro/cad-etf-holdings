"""Deterministic bond keys and reviewable bond-key proposals (D8, D41, D54).

Name-only bond rows carry no identifier, so the security master leaves them
unmatched and asks a human before merging anything. A bond name still prints
enough identity for a deterministic key: issuer, coupon and maturity. When the
same issuer, coupon and maturity appear on an identifier-bearing row elsewhere
in the store (for example a BMO bond line with an ISIN), the build can propose
that security id for human review. The proposal carries
``confidence="exact"`` only when the normalized key matches exactly one
identifier-backed security id; a key that resolves to several ids is listed as
``fuzzy`` at score 100, exactly like an ambiguous exact name in
:mod:`etfh.secmaster.names`.

Parsing is deliberately strict. Names without both a printed coupon and a
printed maturity (for example "United States Treasury Note/Bond (Usd)") return
``None`` rather than guessing. Nothing here merges a row: proposals become real
only after a human approves them through :mod:`etfh.secmaster.review`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation

import polars as pl

from etfh.secmaster.names import (
    _aggregate_unmatched,
    infer_kind,
    normalize_name,
)

__all__ = [
    "BondKey",
    "bond_key",
    "bond_key_proposals",
    "parse_bond_name",
]

_PROPOSAL_SCHEMA = {
    "normalized_name": pl.String,
    "example_name": pl.String,
    "country": pl.String,
    "n_funds": pl.Int64,
    "total_weight": pl.Float64,
    "candidate_security_id": pl.String,
    "candidate_name": pl.String,
    "score": pl.Float64,
    "confidence": pl.String,
}

# A printed coupon such as "4.5%", "4.50 %" or "6.100%". The lookbehind keeps
# digits that are part of a longer number from being read as a coupon.
_COUPON = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s*%")

# Maturity formats seen in live bond names: US "MM/DD/YYYY", ISO-like
# "YYYY/MM/DD", "Dec 01/2030" and "June 03, 2026"/"July 09, 2026".
_MATURITY_MDY = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b")
_MATURITY_YMD = re.compile(r"\b(\d{4})/(\d{1,2})/(\d{1,2})\b")
_MONTH_NAMES = {
    "JAN": 1,
    "FEB": 2,
    "MAR": 3,
    "APR": 4,
    "MAY": 5,
    "JUN": 6,
    "JUL": 7,
    "AUG": 8,
    "SEP": 9,
    "OCT": 10,
    "NOV": 11,
    "DEC": 12,
}
_MATURITY_MONTH_DAY_YEAR = re.compile(
    r"\b(January|February|March|April|May|June|July|August|September|October|November|December"
    r"|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\.?\s+(\d{1,2})"
    r"(?:/|,\s*|\s+)\s*(\d{4})\b",
    re.IGNORECASE,
)

# Parenthesized currency labels printed between issuer and coupon in global
# bond names ("(USD)", "(Eur)", "(Usd)").
_TRAILING_CURRENCY = re.compile(
    r"\(\s*(?:USD|EUR|GBP|CAD|JPY|CHF|AUD|NZD|CNY|HKD|SEK|NOK|DKK|MXN|BRL|ZAR|INR|KRW|SGD)\s*\)"
    r"\s*$",
    re.IGNORECASE,
)

# Bond qualifiers printed after the issuer, sometimes comma-separated and
# sometimes absent in another issuer's spelling of the same bond.
_TRAILING_QUALIFIER = re.compile(
    r"(?:,\s*|\s+)(?:CALLABLE|VARIABLE RATE|FIXED TO FLOATING|FIXED TO FLOAT"
    r"|FLOATING RATE|PERPETUAL|DUE|STEP-UP|ZERO COUPON)\s*$",
    re.IGNORECASE,
)

# Issuer spellings that name the same sovereign in live holdings files.
# Only pairs observed across sources are listed; issuer matching stays exact
# otherwise (D8, D41).
_ISSUER_ALIASES: dict[str, str] = {
    "CANADIAN GOVERNMENT": "GOVERNMENT OF CANADA",
    "GOV OF CANADA": "GOVERNMENT OF CANADA",
    "GOVERNMENT OF CANADA": "GOVERNMENT OF CANADA",
}


@dataclass(frozen=True)
class BondKey:
    """Normalized identity of one bond parsed from its printed name.

    ``issuer`` is the normalized issuer name, ``coupon`` the canonical decimal
    coupon (``"4.5"``, not ``"4.50"``) and ``maturity`` the calendar date.
    ``key`` joins all three deterministically.
    """

    issuer: str
    coupon: str
    maturity: date

    @property
    def key(self) -> str:
        """Stable string form of the key."""
        return f"{self.issuer}|{self.coupon}|{self.maturity.isoformat()}"

    def __str__(self) -> str:
        return self.key


def parse_bond_name(name: str | None) -> BondKey | None:
    """Parse issuer, coupon and maturity from a printed bond name.

    Supports the formats the live store shows::

        ISSUER 4.5% 06/15/2035
        ISSUER 4.50 % 06/15/2035
        ISSUER, 4.500%, 2035/06/15
        ISSUER, Callable, 4.500%, 2035/06/15
        ISSUER, Variable Rate, Callable, 4.320%, 2029/09/22
        ISSUER (USD) 6.100% 07/09/2056
        ISSUER, 3.642%, due July 09, 2026
        ISSUER 0.50% Dec 01/2030

    Returns ``None`` when no coupon and valid maturity are both present or the
    issuer normalizes to nothing.
    """
    if name is None:
        return None
    text = str(name).strip()
    if not text:
        return None
    coupon_match = _COUPON.search(text)
    if coupon_match is None:
        return None
    coupon = _normalize_coupon(coupon_match.group(1))
    if coupon is None:
        return None
    maturity = _parse_maturity(text[coupon_match.end() :])
    if maturity is None:
        return None
    issuer = _normalize_issuer(text[: coupon_match.start()])
    if issuer is None:
        return None
    return BondKey(issuer=issuer, coupon=coupon, maturity=maturity)


def bond_key(name: str | None) -> str | None:
    """Normalized string key for a bond name, or ``None`` when unparseable."""
    parsed = parse_bond_name(name)
    return parsed.key if parsed is not None else None


def bond_key_proposals(
    unmatched: pl.DataFrame,
    reference: pl.DataFrame,
) -> pl.DataFrame:
    """Propose identifier-backed securities for unmatched bond names (D8, D54).

    ``unmatched`` needs ``security_name`` (with optional ``fund_ticker``,
    ``weight`` and ``country`` used for the aggregate columns) and
    ``reference`` is the output of
    :func:`etfh.secmaster.names.reference_names`, so candidates are only rows
    whose own identifier (ISIN, CUSIP or MIC+ticker) backs their security id.
    Matching is exact on the normalized issuer, coupon and maturity key.

    One row per (unmatched normalized name, candidate security id):

    * ``exact`` at score 100 when exactly one identifier-backed security id
      answers to the bond key;
    * ``fuzzy`` at score 100 for every id when the key answers to several
      security ids — the rows show the ambiguity and cannot be approved by
      confidence class.

    Names whose bond key cannot be parsed, or whose key matches nothing, have no
    proposal. The output uses the same columns and sort order as
    :func:`etfh.secmaster.names.name_proposals`; nothing is applied here.
    """
    if "security_name" not in unmatched.columns:
        raise ValueError("unmatched frame has no security_name column")
    missing = [
        column for column in ("security_id", "example_name") if column not in reference.columns
    ]
    if missing:
        raise ValueError(f"reference frame is missing columns: {', '.join(missing)}")

    summaries = _aggregate_unmatched(unmatched)
    keys_by_name = _unmatched_bond_keys(unmatched)
    known = _reference_bond_index(reference)
    if not summaries or not keys_by_name or not known:
        return pl.DataFrame(schema=_PROPOSAL_SCHEMA)

    rows: list[dict[str, object]] = []
    for normalized_name, summary in summaries.items():
        key = keys_by_name.get(normalized_name)
        if key is None:
            continue
        candidates = known.get(key)
        if not candidates:
            continue
        unique_ids = sorted(candidates)
        confidence = "exact" if len(unique_ids) == 1 else "fuzzy"
        for security_id in unique_ids:
            rows.append(
                {
                    "normalized_name": summary.normalized_name,
                    "example_name": summary.example_name,
                    "country": summary.country,
                    "n_funds": summary.n_funds,
                    "total_weight": summary.total_weight,
                    "candidate_security_id": security_id,
                    "candidate_name": candidates[security_id],
                    "score": 100.0,
                    "confidence": confidence,
                }
            )
    if not rows:
        return pl.DataFrame(schema=_PROPOSAL_SCHEMA)
    return pl.DataFrame(rows, schema=_PROPOSAL_SCHEMA).sort(
        ["total_weight", "normalized_name", "score", "candidate_security_id"],
        descending=[True, False, True, False],
        nulls_last=True,
    )


def _normalize_coupon(raw: str) -> str | None:
    try:
        value = Decimal(raw)
    except InvalidOperation:
        return None
    if not value.is_finite():
        return None
    return format(value.normalize(), "f")


def _parse_maturity(tail: str) -> date | None:
    match = _MATURITY_MDY.search(tail)
    if match is not None:
        month, day, year = (int(part) for part in match.groups())
        return _safe_date(year, month, day)
    match = _MATURITY_YMD.search(tail)
    if match is not None:
        year, month, day = (int(part) for part in match.groups())
        return _safe_date(year, month, day)
    match = _MATURITY_MONTH_DAY_YEAR.search(tail)
    if match is not None:
        month_token = match.group(1).upper()
        month_number = _MONTH_NAMES.get(month_token[:3])
        if month_number is None:
            return None
        return _safe_date(int(match.group(3)), month_number, int(match.group(2)))
    return None


def _safe_date(year: int, month: int, day: int) -> date | None:
    if not 1900 <= year <= 2200:
        return None
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _normalize_issuer(raw: str) -> str | None:
    text = raw.strip()
    while True:
        previous = text
        text = text.strip(" ,;:-")
        text = _TRAILING_CURRENCY.sub("", text).strip()
        text = re.sub(r"\(\s*$", "", text).strip()
        text = _TRAILING_QUALIFIER.sub("", text).strip()
        if text == previous:
            break
    normalized = normalize_name(text, kind="bond")
    if not normalized:
        return None
    return _ISSUER_ALIASES.get(normalized, normalized)


def _unmatched_bond_keys(unmatched: pl.DataFrame) -> dict[str, BondKey]:
    """Map each unmatched normalized name to its unique parsed bond key."""
    keys: dict[str, set[BondKey]] = {}
    for raw_name in unmatched["security_name"].to_list():
        if not raw_name or not str(raw_name).strip():
            continue
        name = str(raw_name).strip()
        parsed = parse_bond_name(name)
        if parsed is None:
            continue
        normalized = normalize_name(name, kind=infer_kind(name))
        if not normalized:
            continue
        keys.setdefault(normalized, set()).add(parsed)
    return {name: next(iter(found)) for name, found in keys.items() if len(found) == 1}


def _reference_bond_index(reference: pl.DataFrame) -> dict[BondKey, dict[str, str]]:
    """Index identifier-backed reference names by their parsed bond key."""
    index: dict[BondKey, dict[str, str]] = {}
    frame = reference.select("security_id", "example_name").unique()
    for security_id, example_name in frame.iter_rows():
        if security_id is None or example_name is None:
            continue
        security_id = str(security_id)
        if security_id.startswith(("CASH:", "DERIV:")):
            continue
        parsed = parse_bond_name(str(example_name))
        if parsed is None:
            continue
        by_id = index.setdefault(parsed, {})
        previous = by_id.get(security_id)
        name = str(example_name)
        by_id[security_id] = name if previous is None else min(previous, name)
    return index
