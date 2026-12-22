"""Bond keys parsed from printed bond names (issue #231, D8, D41, D54).

All names and issuers here are fictional look-alikes of the formats the live
store prints.
"""

from __future__ import annotations

from datetime import date

import pytest

from etfh.secmaster import BondKey, bond_key, parse_bond_name


@pytest.mark.parametrize(
    ("name", "issuer", "coupon", "maturity"),
    [
        (
            "Harbourline Utilities Inc. 4.500% 06/15/2035",
            "HARBOURLINE UTILITIES",
            "4.5",
            date(2035, 6, 15),
        ),
        (
            "HARBOURLINE UTILITIES 4.50 % 06/15/2035",
            "HARBOURLINE UTILITIES",
            "4.5",
            date(2035, 6, 15),
        ),
        (
            "Harbourline Utilities, 4.500%, 2035/06/15",
            "HARBOURLINE UTILITIES",
            "4.5",
            date(2035, 6, 15),
        ),
        (
            "Harbourline Utilities, Callable, 4.500%, 2035/06/15",
            "HARBOURLINE UTILITIES",
            "4.5",
            date(2035, 6, 15),
        ),
        (
            "Harbourline Utilities, Variable Rate, Callable, 4.320%, 2029/09/22",
            "HARBOURLINE UTILITIES",
            "4.32",
            date(2029, 9, 22),
        ),
        (
            "Harbourline Utilities (USD) 6.100% 07/09/2056",
            "HARBOURLINE UTILITIES",
            "6.1",
            date(2056, 7, 9),
        ),
        (
            "Harbourline Utilities (Eur) 5.500% 04/23/2036",
            "HARBOURLINE UTILITIES",
            "5.5",
            date(2036, 4, 23),
        ),
        (
            "Harbourline Utilities, 3.642%, due July 09, 2026",
            "HARBOURLINE UTILITIES",
            "3.642",
            date(2026, 7, 9),
        ),
        (
            "Harbourline Utilities 0.50% Dec 01/2030",
            "HARBOURLINE UTILITIES",
            "0.5",
            date(2030, 12, 1),
        ),
        (
            "Harbourline Utilities, 2.191%, Due June 03, 2026",
            "HARBOURLINE UTILITIES",
            "2.191",
            date(2026, 6, 3),
        ),
    ],
)
def test_parses_live_bond_name_formats(name: str, issuer: str, coupon: str, maturity: date) -> None:
    assert parse_bond_name(name) == BondKey(issuer=issuer, coupon=coupon, maturity=maturity)


def test_normalized_key_is_identical_across_bond_name_formats() -> None:
    bmo_style = "Harbourline Utilities Inc. 4.50 % 06/15/2035"
    purpose_style = "HARBOURLINE UTILITIES, 4.500%, 2035/06/15"
    assert (
        bond_key(bmo_style) == bond_key(purpose_style) == ("HARBOURLINE UTILITIES|4.5|2035-06-15")
    )


def test_currency_markers_qualifiers_and_legal_forms_do_not_change_the_key() -> None:
    assert bond_key("Northvale Rail Ltd. (USD) 5.125% 11/10/2032") == bond_key(
        "NORTHVALE RAIL 5.125% 11/10/2032"
    )
    assert bond_key("Northvale Rail Ltd., Callable, 5.125%, 2032/11/10") == bond_key(
        "NORTHVALE RAIL 5.125 % 11/10/2032"
    )
    broken_paren = "Northvale Republic Government International Bond ( 3.625% 07/09/2035"
    assert bond_key(broken_paren) == "NORTHVALE REPUBLIC GOVERNMENT INTERNATIONAL|3.625|2035-07-09"


def test_sovereign_aliases_share_the_exact_key() -> None:
    assert bond_key("Government of Canada 0.50% Dec 01/2030") == bond_key(
        "Canadian Government Bond . 0.50 % 12/01/2030"
    )
    assert bond_key("Gov. of Canada 3.00% 09/01/2031") == bond_key(
        "GOVERNMENT OF CANADA 3.00% 09/01/2031"
    )


@pytest.mark.parametrize(
    "name",
    [
        None,
        "",
        "   ",
        "United States Treasury Note/Bond (Usd)",
        "Northwind Materials Inc.",
        "Gold Bars",
        "Harbourline Utilities 4.5%",
        "Harbourline Utilities 06/15/2035",
        "Harbourline Utilities 4.5% 02/30/2035",
        "Harbourline Utilities 4.5% 2035/13/01",
        "Harbourline Utilities % 06/15/2035",
    ],
)
def test_unparseable_names_return_none(name: str | None) -> None:
    assert parse_bond_name(name) is None
    assert bond_key(name) is None
