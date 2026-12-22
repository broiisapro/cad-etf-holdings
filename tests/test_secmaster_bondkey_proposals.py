"""Reviewable bond-key proposals (issue #231, D8, D41, D54).

All names, issuers and identifiers here are fictional look-alikes of the
formats the live store prints. Nothing is ever merged by proposing: a human
approves proposals through the existing review flow.
"""

from __future__ import annotations

from datetime import date

import polars as pl
import pytest

from etfh.secmaster import (
    Override,
    SecurityMaster,
    bond_key_proposals,
    reference_names,
)
from etfh.secmaster.review import approve
from tests._secmaster_helpers import holdings_frame

PROPOSAL_COLUMNS = [
    "normalized_name",
    "example_name",
    "country",
    "n_funds",
    "total_weight",
    "candidate_security_id",
    "candidate_name",
    "score",
    "confidence",
]
_REVIEWED_ON = date(2026, 10, 21)


def _reference(rows: list[dict[str, object]]) -> pl.DataFrame:
    return reference_names([SecurityMaster().assign(holdings_frame(rows))])


def _candidate_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "fund_ticker": "BMOD",
        "security_name": "Harbourline Utilities Inc. 4.50 % 06/15/2035",
        "asset_class": "fixed_income",
        "country": "CA",
        "currency": "CAD",
        "isin": "CA600000AA15",
    }
    row.update(overrides)
    return row


def _unmatched_frame(rows: list[tuple[str, str, float]] | None = None) -> pl.DataFrame:
    entries = rows or [
        ("PURP", "HARBOURLINE UTILITIES, 4.500%, 2035/06/15", 0.04),
    ]
    frame = holdings_frame(
        [
            {
                "fund_ticker": fund,
                "security_name": name,
                "asset_class": "fixed_income",
                "country": None,
                "currency": "CAD",
            }
            for fund, name, _ in entries
        ]
    )
    weights = [weight for _, _, weight in entries]
    return frame.with_columns(pl.Series("weight", weights, dtype=pl.Float64))


def test_bond_key_proposal_is_exact_for_one_identifier_backed_candidate() -> None:
    reference = _reference([_candidate_row()])
    unmatched = _unmatched_frame()
    proposals = bond_key_proposals(unmatched, reference)
    assert proposals.columns == PROPOSAL_COLUMNS
    assert proposals.height == 1
    row = proposals.row(0, named=True)
    assert row["normalized_name"] == "HARBOURLINE UTILITIES 4.5 2035 06 15"
    assert row["example_name"] == "HARBOURLINE UTILITIES, 4.500%, 2035/06/15"
    assert row["country"] is None
    assert row["n_funds"] == 1
    assert row["total_weight"] == pytest.approx(0.04)
    assert row["candidate_security_id"] == "ISIN:CA600000AA15"
    assert row["candidate_name"] == "Harbourline Utilities Inc. 4.50 % 06/15/2035"
    assert row["score"] == 100.0
    assert row["confidence"] == "exact"


def test_bond_key_proposal_aggregates_funds_and_weights() -> None:
    reference = _reference([_candidate_row()])
    unmatched = _unmatched_frame(
        [
            ("PURP", "HARBOURLINE UTILITIES, 4.500%, 2035/06/15", 0.02),
            ("PURA", "HARBOURLINE UTILITIES, 4.500%, 2035/06/15", 0.03),
            ("PURB", "HARBOURLINE UTILITIES, 4.500%, 2035/06/15", 0.01),
        ]
    )
    proposals = bond_key_proposals(unmatched, reference)
    assert proposals.height == 1
    row = proposals.row(0, named=True)
    assert row["n_funds"] == 3
    assert row["total_weight"] == pytest.approx(0.06)


def test_bond_key_proposal_requires_identifier_backed_reference_rows() -> None:
    override = Override(
        match_type="name",
        match_value="*|HARBOURLINE UTILITIES 4.5 06 15 2035",
        security_id="ISIN:CA600000AA15",
        reviewer="review test",
        reviewed_on=_REVIEWED_ON,
    )
    name_only = holdings_frame(
        [
            {
                "fund_ticker": "NAME",
                "security_name": "Harbourline Utilities 4.5% 06/15/2035",
                "asset_class": "fixed_income",
                "country": "CA",
                "currency": "CAD",
            }
        ]
    )
    assigned = SecurityMaster([override]).assign(name_only)
    assert assigned["security_id"].to_list() == ["ISIN:CA600000AA15"]
    reference = reference_names([assigned])
    assert reference.height == 0
    assert bond_key_proposals(_unmatched_frame(), reference).height == 0


def test_bond_key_proposal_requires_all_three_fields_to_match() -> None:
    reference = _reference([_candidate_row()])
    for name in (
        "Harbourline Utilities, 4.750%, 2035/06/15",
        "Harbourline Utilities, 4.500%, 2035/06/16",
        "Northvale Utilities, 4.500%, 2035/06/15",
        "United States Treasury Note/Bond (Usd)",
    ):
        unmatched = _unmatched_frame([("PURP", name, 0.05)])
        assert bond_key_proposals(unmatched, reference).height == 0, name


def test_bond_key_proposal_lists_several_candidate_ids_as_ambiguous_fuzzy() -> None:
    reference = _reference(
        [
            _candidate_row(
                fund_ticker="BMOD",
                isin="CA600000AA15",
                security_name="Harbourline Utilities Inc. 4.50 % 06/15/2035",
            ),
            _candidate_row(
                fund_ticker="BMOU",
                isin="CA600000AB14",
                country="US",
                security_name="Harbourline Utilities 4.500% 06/15/2035",
            ),
        ]
    )
    proposals = bond_key_proposals(_unmatched_frame(), reference)
    assert proposals["candidate_security_id"].to_list() == [
        "ISIN:CA600000AA15",
        "ISIN:CA600000AB14",
    ]
    assert proposals["confidence"].to_list() == ["fuzzy", "fuzzy"]
    assert proposals["score"].to_list() == [100.0, 100.0]
    assert (
        approve(proposals, confidence="exact", reviewer="bond reviewer", reviewed_on=_REVIEWED_ON)
        == []
    )
    with pytest.raises(ValueError, match="ambiguous"):
        approve(proposals, confidence="fuzzy", reviewer="bond reviewer", reviewed_on=_REVIEWED_ON)


def test_bond_key_proposals_validate_columns() -> None:
    reference = _reference([_candidate_row()])
    with pytest.raises(ValueError, match="security_name"):
        bond_key_proposals(pl.DataFrame({"fund_ticker": ["PURP"]}), reference)
    with pytest.raises(ValueError, match="reference frame"):
        bond_key_proposals(_unmatched_frame(), pl.DataFrame({"security_id": ["ISIN:X"]}))
