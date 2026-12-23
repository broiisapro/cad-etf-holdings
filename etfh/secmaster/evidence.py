"""Decide whether a name-only row may take a reviewed common-stock name (D8, D54).

A global name override is approved for one security, usually a company's common
stock, but its key is only the normalized issuer name. Fixed-income and
preferred-share disclosures print the same bare name for something else: a
quarterly "Top 25" list often gives one line per *issuer* that adds up all of
its bonds or preferred shares. Counting that line as the common stock is a
false match, so the row itself has to support the reading first.

:func:`name_evidence` reads what is known about one row, strongest first:

1. A printed coupon or year identifies one instrument. The normalized name
   keeps those tokens, so an equal key means the reviewer approved that very
   instrument. ``supported`` in every fund.
2. A bond word the normalized name drops ("Notes", "Debentures") leaves only
   the issuer. ``contradicted``.
3. An asset class or section heading that says bonds, debt or preferred shares
   is ``contradicted``; one that says common stock is ``supported``.
4. The fund's configured asset class: ``equity`` is ``supported``,
   ``fixed_income`` (which includes preferred-share funds) ``contradicted``.
5. Any other fund can hold both. A daily file lists instruments one by one and
   prints the terms of its bonds, so a bare name there is ``supported``. A
   quarterly disclosure is ``unclear`` unless its heading says equities: the
   parser types every name it does not recognize as equity, so that column
   proves nothing.

Only ``supported`` rows take a global name. ``unclear`` rows stay unmatched and
are proposed for review one fund at a time (:func:`fund_name_proposals`);
``contradicted`` rows stay unmatched and are not proposed, because the only
candidate would be the stock they are known not to be. All inputs are the row
and static configuration, never another holdings file (D41).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal

import polars as pl

from etfh.secmaster.names import (
    drops_bond_words,
    infer_kind,
    name_proposals,
    normalize_name,
    states_bond_terms,
)

__all__ = [
    "FundFacts",
    "NameEvidence",
    "fund_name_proposals",
    "name_evidence",
    "name_evidence_column",
]

NameEvidence = Literal["supported", "unclear", "contradicted"]

_DEBT_OR_PREFERRED = re.compile(
    r"\b(?:bonds?|debentures?|debt|fixed[\s_-]*income|notes?|preferred|preference|t-?bills?)\b",
    re.IGNORECASE,
)
_COMMON_STOCK = re.compile(r"\bcommon\s+(?:stocks?|shares?|equit(?:y|ies))\b", re.IGNORECASE)
_EQUITIES = re.compile(r"\b(?:equity|equities|stocks?)\b", re.IGNORECASE)


@dataclass(frozen=True)
class FundFacts:
    """Static configuration the security master may use as evidence.

    ``asset_classes`` maps fund tickers to the class in ``config/funds.csv``;
    ``quarterly_sources`` holds the ids of quarterly-disclosure sources.
    """

    asset_classes: Mapping[str, str] = field(default_factory=dict)
    quarterly_sources: frozenset[str] = frozenset()


def name_evidence(
    *,
    security_name: str,
    asset_class: str | None,
    sector: str | None = None,
    fund_ticker: str,
    source_id: str | None = None,
    facts: FundFacts | None = None,
) -> NameEvidence:
    """Whether one name-only row may take a global name override.

    The rules are in the module docstring. Without ``facts`` only the row's own
    evidence is judged; with ``facts``, a fund or source missing from them is
    treated as unknown, never as an equity fund.
    """
    if states_bond_terms(security_name):
        return "supported"
    if drops_bond_words(security_name):
        return "contradicted"
    heading = sector or ""
    if _DEBT_OR_PREFERRED.search(heading) or _DEBT_OR_PREFERRED.search(asset_class or ""):
        return "contradicted"
    if facts is None or _COMMON_STOCK.search(heading):
        return "supported"
    fund_class = facts.asset_classes.get(fund_ticker)
    if fund_class == "equity":
        return "supported"
    if fund_class == "fixed_income":
        return "contradicted"
    if _EQUITIES.search(heading):
        return "supported"
    if fund_class is None or source_id is None or source_id in facts.quarterly_sources:
        return "unclear"
    return "supported"


def name_evidence_column(frame: pl.DataFrame, facts: FundFacts | None) -> pl.Series:
    """:func:`name_evidence` for every row of a holdings frame, in order."""
    values = [
        name_evidence(
            security_name=row["security_name"],
            asset_class=row["asset_class"],
            sector=row.get("sector"),
            fund_ticker=row["fund_ticker"],
            source_id=row.get("source_id"),
            facts=facts,
        )
        for row in frame.iter_rows(named=True)
    ]
    return pl.Series("name_evidence", values, dtype=pl.String)


def fund_name_proposals(unclear: pl.DataFrame, reference: pl.DataFrame) -> pl.DataFrame:
    """Propose candidates for unclear rows, each limited to its own fund.

    The candidates are those of :func:`~etfh.secmaster.names.name_proposals`,
    but ``normalized_name`` holds ``<fund_ticker>|<printed name>``. Approving
    such a row writes an override for that fund's name only, so a decision
    about one balanced fund never reaches another fund. ``confidence`` is
    always ``fuzzy``: the name may be equal, but the instrument is in doubt, so
    approving the ``exact`` class must not include it.

    ``unclear`` needs ``fund_ticker, security_name, country, weight``.
    """
    candidates = name_proposals(unclear, reference)
    if candidates.height == 0:
        return candidates
    names = (
        unclear.group_by("fund_ticker", "security_name", maintain_order=True)
        .agg(pl.col("weight").sum().alias("fund_weight"))
        .with_columns(
            pl.col("security_name")
            .map_elements(
                lambda name: normalize_name(name, kind=infer_kind(name)), return_dtype=pl.String
            )
            .alias("normalized_name")
        )
    )
    return (
        names.join(candidates, on="normalized_name", how="inner")
        .with_columns(
            pl.concat_str("fund_ticker", "security_name", separator="|").alias("normalized_name"),
            pl.col("security_name").alias("example_name"),
            pl.lit(1, dtype=pl.Int64).alias("n_funds"),
            pl.col("fund_weight").alias("total_weight"),
            pl.lit("fuzzy").alias("confidence"),
        )
        .select(candidates.columns)
        .sort(
            ["total_weight", "normalized_name", "score", "candidate_security_id"],
            descending=[True, False, True, False],
            nulls_last=True,
        )
    )
