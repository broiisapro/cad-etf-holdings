"""The ``ownership`` section of the digest (schema v2, D79)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from etfh.digest import build_digest, validate_digest
from tests._digest_helpers import (
    DAY,
    WEEK_START,
    cash,
    fund,
    holding,
    make_con,
    source,
    sources_registry,
)

SYNTHETIC = "syn_daily"
BROKER = "broker_daily"

REGISTRY = sources_registry(
    source(SYNTHETIC, issuer="synthetic"),
    source(BROKER, issuer="bmo", redistribution=False),
)

X = "ISIN:XX0000000001"
Y = "ISIN:YY0000000001"
Z = "ISIN:ZZ0000000001"


def _pair(
    ticker: str,
    security_id: str | None,
    before: float | None,
    after: float | None,
    **kwargs: Any,
) -> list[dict[str, Any]]:
    """One security's rows at week start and week end; ``None`` means not held."""
    rows = []
    for as_of, weight in ((WEEK_START, before), (DAY, after)):
        if weight is not None:
            rows.append(holding(ticker, security_id, weight, as_of=as_of, **kwargs))
    return rows


def _three_funds() -> list[dict[str, Any]]:
    """X goes from one holder to three, Y from two to one, Z stays at one."""
    return [
        *_pair("TESTA", X, 0.5, 0.5, name="Xylem Corp"),
        *_pair("TESTA", Y, 0.5, 0.5, name="Yarrow Corp"),
        *_pair("TESTB", X, None, 0.5, name="Xylem Corp"),
        *_pair("TESTB", Y, 1.0, None, name="Yarrow Corp"),
        *_pair("TESTB", "ISIN:BB0000000001", None, 0.5, name="Bramble Corp"),
        *_pair("TESTC", X, None, 0.5, name="Xylem Corp"),
        *_pair("TESTC", Z, 1.0, 0.5, name="Zinnia Corp"),
    ]


FUNDS = [fund("TESTA"), fund("TESTB"), fund("TESTC")]


def _build(
    rows: list[dict[str, Any]],
    funds: list[Any] = FUNDS,
    *,
    public: bool = False,
    **kwargs: Any,
) -> dict[str, Any]:
    doc = build_digest(make_con(rows), DAY, public=public, sources=REGISTRY, funds=funds, **kwargs)
    validate_digest(doc)
    return doc


def _securities(doc: dict[str, Any]) -> list[dict[str, Any]]:
    return doc["ownership"]["securities"]


def _by_id(doc: dict[str, Any]) -> dict[str, tuple[int, int, int]]:
    return {
        row["security_id"]: (row["n_funds_start"], row["n_funds_end"], row["delta"])
        for row in _securities(doc)
    }


def test_counts_holders_at_both_ends_and_ranks_by_breadth() -> None:
    doc = _build(_three_funds())
    assert _by_id(doc) == {
        X: (1, 3, 2),
        Y: (2, 1, -1),
        Z: (1, 1, 0),
        "ISIN:BB0000000001": (0, 1, 1),
    }
    assert [row["security_id"] for row in _securities(doc)] == [X, Y, Z, "ISIN:BB0000000001"]
    assert _securities(doc)[0]["security_name"] == "Xylem Corp"


def test_the_change_in_ownership_equals_adds_minus_drops_across_funds() -> None:
    doc = _build(_three_funds())
    adds = sum(entry["counts"]["adds"] for entry in doc["funds"])
    drops = sum(entry["counts"]["drops"] for entry in doc["funds"])
    assert sum(row["delta"] for row in _securities(doc)) == adds - drops == 2


def test_the_list_is_capped_and_the_cap_must_be_positive() -> None:
    doc = _build(_three_funds(), ownership_top_n=2)
    assert [row["security_id"] for row in _securities(doc)] == [X, Y]
    with pytest.raises(ValueError, match="ownership_top_n"):
        _build(_three_funds(), ownership_top_n=0)


def test_a_fund_tracked_for_the_first_time_is_not_a_new_holder() -> None:
    rows = [*_three_funds(), holding("TESTN", X, 1.0, as_of=DAY, name="Xylem Corp")]
    doc = _build(rows, [*FUNDS, fund("TESTN")])
    entries = {entry["ticker"]: entry for entry in doc["funds"]}
    assert entries["TESTN"]["counts"]["adds"] == 0
    assert _by_id(doc)[X] == (2, 4, 2)


def test_only_long_identified_securities_count_and_duplicates_count_once() -> None:
    rows = [
        *_pair("TESTA", X, 0.4, 0.4),
        # A second line of the same security in the same fund.
        holding("TESTA", X, 0.1, as_of=DAY, name="Xylem Corp Class A"),
        *_pair("TESTA", Y, -0.2, -0.2),
        *_pair("TESTA", None, 0.3, 0.3, name="Unmatched Name"),
        *_pair("TESTA", "DERIV:option-1", 0.1, 0.1, asset_class="derivative"),
        cash("TESTA", 0.2, as_of=WEEK_START),
        cash("TESTA", 0.2, as_of=DAY),
    ]
    doc = _build(rows, [fund("TESTA")])
    assert _by_id(doc) == {X: (1, 1, 0)}


def test_the_name_comes_from_the_end_snapshot_and_from_the_start_for_a_drop() -> None:
    rows = [
        holding("TESTA", X, 0.5, as_of=WEEK_START, name="Old Name"),
        holding("TESTA", X, 0.5, as_of=DAY, name="New Name"),
        holding("TESTA", Y, 0.5, as_of=WEEK_START, name="Departed Corp"),
    ]
    doc = _build(rows, [fund("TESTA")])
    names = {row["security_id"]: row["security_name"] for row in _securities(doc)}
    assert names == {X: "New Name", Y: "Departed Corp"}


def _mixed_funds() -> list[Any]:
    return [
        fund("REAL", issuer="bmo", source_ids=(BROKER,)),
        fund("SYNTH", issuer="synthetic", source_ids=(SYNTHETIC,)),
    ]


def _mixed_rows(shared: str, private: str) -> list[dict[str, Any]]:
    return [
        *_pair("REAL", shared, 0.5, 0.5, source_id=BROKER, name="Shared Secret Corp"),
        *_pair("REAL", private, 0.5, 0.5, source_id=BROKER, name="Private Secret Corp"),
        *_pair("SYNTH", shared, 0.5, 0.5, source_id=SYNTHETIC, name="Shared Secret Corp"),
        *_pair("SYNTH", Y, 0.5, 0.5, source_id=SYNTHETIC, name="Synthetic Only Corp"),
    ]


def test_a_security_any_closed_fund_holds_is_published_as_counts_only() -> None:
    doc = _build(_mixed_rows(X, Z), _mixed_funds(), public=True)
    serialized = json.dumps(doc, sort_keys=True)
    for secret in (X, Z, "Shared Secret Corp", "Private Secret Corp"):
        assert secret not in serialized

    rows = _securities(doc)
    assert [row["securities_disclosed"] for row in rows] == [False, True, False]
    assert (rows[0]["n_funds_start"], rows[0]["n_funds_end"]) == (2, 2)
    assert rows[1]["security_name"] == "Synthetic Only Corp"
    assert rows[2]["security_id"] is None and rows[2]["security_name"] is None


def test_the_internal_document_names_every_security() -> None:
    doc = _build(_mixed_rows(X, Z), _mixed_funds())
    assert all(row["securities_disclosed"] for row in _securities(doc))
    assert set(_by_id(doc)) == {X, Y, Z}


def test_where_a_hidden_identifier_sorts_cannot_be_read_from_the_public_list() -> None:
    low = _build(_mixed_rows(X, "ISIN:AA0000000009"), _mixed_funds(), public=True)
    high = _build(_mixed_rows(X, Z), _mixed_funds(), public=True)
    assert low["ownership"] == high["ownership"]
