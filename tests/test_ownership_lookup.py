"""Tests for security lookup by id, ticker and normalized name (issue #210)."""

from __future__ import annotations

import pytest

from etfh import ownership
from etfh.ownership import (
    SECURITY_CANDIDATE_COLUMNS,
    AmbiguousSecurityError,
    SecurityNotFoundError,
)
from tests._analytics_helpers import holding, make_con


def _with_ticker(
    row: dict[str, object],
    ticker: str,
    exchange: str,
    *,
    name: str | None = None,
) -> dict[str, object]:
    row["security_ticker"] = ticker
    row["exchange"] = exchange
    if name is not None:
        row["security_name"] = name
    return row


def _lookup_rows() -> list[dict[str, object]]:
    return [
        _with_ticker(
            holding("AFUND", "ISIN:CA600000AA15", 0.50),
            "NWM",
            "XTSE",
            name="Northwind Materials Inc.",
        ),
        _with_ticker(
            holding("AFUND", "TKR:XTSE:MAPL", 0.20),
            "MAPL",
            "XTSE",
            name="Maple Ridge Resources Inc.",
        ),
        _with_ticker(
            holding("BFUND", "TKR:XNYS:MAPL", 0.10),
            "MAPL",
            "XNYS",
            name="Maple Ridge Systems Corp.",
        ),
        _with_ticker(
            holding("BFUND", "ISIN:CA600024AA17", 0.30),
            "ALD",
            "XTSE",
            name="Aldergrove Metals Ltd.",
        ),
        _with_ticker(
            holding("CFUND", "TKR:XTSE:ALD", 0.15),
            "ALD",
            "XTSE",
            name="Aldergrove Metals Ltd.",
        ),
        holding("CFUND", "CASH:CAD", 0.05, name="Cash", asset_class="cash"),
    ]


def test_lookup_security_resolves_id_ticker_and_normalized_name() -> None:
    con = make_con(rows=_lookup_rows())
    assert ownership.resolve_security(con, "ISIN:CA600000AA15") == "ISIN:CA600000AA15"
    assert ownership.resolve_security(con, "NWM") == "ISIN:CA600000AA15"
    assert ownership.resolve_security(con, "XTSE:NWM") == "ISIN:CA600000AA15"
    assert ownership.resolve_security(con, "TKR:XTSE:NWM") == "ISIN:CA600000AA15"
    assert ownership.resolve_security(con, "XTSE:MAPL") == "TKR:XTSE:MAPL"
    assert ownership.resolve_security(con, "XNYS:MAPL") == "TKR:XNYS:MAPL"
    assert ownership.resolve_security(con, "  northwind   materials, inc. ") == "ISIN:CA600000AA15"
    frame = ownership.lookup_security(con, "ISIN:CA600000AA15")
    assert frame.columns == list(SECURITY_CANDIDATE_COLUMNS)
    assert frame["match"].to_list() == ["id"]


def test_bare_ticker_and_normalized_name_disambiguate_through_candidates() -> None:
    con = make_con(rows=_lookup_rows())
    candidates = ownership.lookup_security(con, "MAPL")
    assert candidates["security_id"].to_list() == ["TKR:XNYS:MAPL", "TKR:XTSE:MAPL"]
    assert candidates["match"].to_list() == ["ticker", "ticker"]
    with pytest.raises(AmbiguousSecurityError) as error:
        ownership.resolve_security(con, "MAPL")
    assert error.value.candidates["security_id"].to_list() == [
        "TKR:XNYS:MAPL",
        "TKR:XTSE:MAPL",
    ]
    with pytest.raises(AmbiguousSecurityError):
        ownership.resolve_security(con, "XTSE:ALD")
    with pytest.raises(AmbiguousSecurityError):
        ownership.resolve_security(con, "Aldergrove Metals Ltd.")


def test_lookup_misses_and_non_security_lines_are_not_resolved() -> None:
    con = make_con(rows=_lookup_rows())
    assert ownership.lookup_security(con, "NOPE").is_empty()
    assert ownership.lookup_security(con, "").is_empty()
    assert ownership.lookup_security(con, "CASH").is_empty()
    assert ownership.lookup_security(con, "CASH:CAD").is_empty()
    assert ownership.lookup_security(con, "Cash and Cash Equivalents").is_empty()
    with pytest.raises(SecurityNotFoundError):
        ownership.resolve_security(con, "NOPE")
