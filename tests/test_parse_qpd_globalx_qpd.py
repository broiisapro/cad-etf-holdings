"""Parser tests for the Global X Canada quarterly disclosure rules."""

from __future__ import annotations

import os
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from etfh.collect.globalx_qpd import GlobalXQpdCollector
from etfh.http import PoliteClient
from etfh.parse.qpd_pdf import QPD_RULES, QpdPdfParser
from etfh.registry import load_sources
from etfh.schema import ParsedHoldings
from etfh.storage import RawStore
from etfh.types import ParsedFile
from tests._qpd_helpers import (
    qpd_fund,
    raw_file_for_pdf,
    write_globalx_complete_lookalike,
    write_globalx_direct_lookalike,
    write_globalx_lookalike,
    write_globalx_mix_lookalike,
    write_globalx_over_one_lookalike,
)


def _stated_total(notes: list[str]) -> float:
    return float(
        next(note.split("=", 1)[1] for note in notes if note.startswith("stated_total_fraction="))
    )


def _parse(path: Path) -> ParsedFile:
    parsed = QpdPdfParser().parse(
        raw_file_for_pdf(path, source_id="globalx_ca_qpd", fund_ticker="GXL", issuer="globalx_ca")
    )
    ParsedHoldings.validate(parsed.frame)
    return parsed


def _weights(parsed: ParsedFile) -> dict[str, float]:
    frame = parsed.frame
    return dict(zip(frame["security_name"].to_list(), frame["weight"].to_list(), strict=True))


def test_globalx_rules_are_registered() -> None:
    assert QPD_RULES["globalx_ca_qpd"].name == "globalx_ca"


def test_globalx_lookalike_uses_top_holdings_section(tmp_path: Path) -> None:
    parsed = QpdPdfParser().parse(
        raw_file_for_pdf(
            write_globalx_lookalike(tmp_path / "globalx.pdf"),
            source_id="globalx_ca_qpd",
            fund_ticker="GXF",
            issuer="globalx_ca",
        )
    )
    ParsedHoldings.validate(parsed.frame)
    frame = parsed.frame
    assert parsed.as_of_date == date(2026, 3, 31)
    assert parsed.published_at is None
    assert frame["security_name"].to_list() == [
        "Fair Value of Index Swaps",
        "Cash held for Collateral",
        "Cash - Other",
        "Other Assets less Liabilities",
    ]
    assert "Northgate Bank" not in frame["security_name"].to_list()
    classes = dict(
        zip(frame["security_name"].to_list(), frame["asset_class"].to_list(), strict=True)
    )
    assert classes["Fair Value of Index Swaps"] == "derivative"
    assert classes["Cash held for Collateral"] == "cash"
    assert classes["Other Assets less Liabilities"] == "other"
    assert float(frame["weight"][-1]) == pytest.approx(0.0005)
    stated = _stated_total(parsed.notes)
    assert stated == pytest.approx(1.0)
    assert abs(float(frame["weight"].sum()) - stated) <= 0.005


def test_globalx_direct_top25_omits_unstated_total(tmp_path: Path) -> None:
    parsed = QpdPdfParser().parse(
        raw_file_for_pdf(
            write_globalx_direct_lookalike(tmp_path / "globalx_direct.pdf"),
            source_id="globalx_ca_qpd",
            fund_ticker="GXD",
            issuer="globalx_ca",
        )
    )
    ParsedHoldings.validate(parsed.frame)
    frame = parsed.frame
    assert frame.height == 5
    assert "Juniper Health Corp." in frame["security_name"].to_list()
    assert "U.S. Equities" not in frame["security_name"].to_list()
    assert "partial_list=true" in parsed.notes
    assert not any(note.startswith("stated_total_fraction=") for note in parsed.notes)


def test_globalx_complete_list_carries_the_balancing_line(tmp_path: Path) -> None:
    """An older "Top Holdings" list ties to the stated total through the mix line."""
    parsed = QpdPdfParser().parse(
        raw_file_for_pdf(
            write_globalx_complete_lookalike(tmp_path / "globalx_older.pdf"),
            source_id="globalx_ca_qpd",
            fund_ticker="GXO",
            issuer="globalx_ca",
        )
    )
    ParsedHoldings.validate(parsed.frame)
    frame = parsed.frame
    assert parsed.as_of_date == date(2025, 9, 30)
    assert frame["security_name"].to_list()[-1] == "Other Assets less Liabilities"
    assert frame["asset_class"].to_list()[-1] == "other"
    assert float(frame["weight"][-1]) == pytest.approx(-0.0094)
    stated = _stated_total(parsed.notes)
    assert stated == pytest.approx(1.0)
    assert float(frame["weight"].sum()) == pytest.approx(stated)


def test_globalx_top25_selection_never_gets_the_balancing_line(tmp_path: Path) -> None:
    parsed = QpdPdfParser().parse(
        raw_file_for_pdf(
            write_globalx_complete_lookalike(
                tmp_path / "globalx_top25.pdf", heading="Top 25 Holdings"
            ),
            source_id="globalx_ca_qpd",
            fund_ticker="GXS",
            issuer="globalx_ca",
        )
    )
    frame = parsed.frame
    assert "Other Assets less Liabilities" not in frame["security_name"].to_list()
    assert "partial_list=true" in parsed.notes
    assert not any(note.startswith("stated_total_fraction=") for note in parsed.notes)


def test_globalx_printed_weights_are_never_rescaled(tmp_path: Path) -> None:
    """The CASH 2025 Q3 shape: a printed typo is data, not something to repair."""
    parsed = QpdPdfParser().parse(
        raw_file_for_pdf(
            write_globalx_over_one_lookalike(tmp_path / "globalx_over_one.pdf"),
            source_id="globalx_ca_qpd",
            fund_ticker="GXC",
            issuer="globalx_ca",
        )
    )
    frame = parsed.frame
    weights = dict(zip(frame["security_name"].to_list(), frame["weight"].to_list(), strict=True))
    assert weights["Cash"] == pytest.approx(0.15)
    assert float(frame["weight"].sum()) == pytest.approx(1.12)
    assert _stated_total(parsed.notes) == pytest.approx(1.0)


@pytest.mark.parametrize(
    "index_heading", ["Top 25 Securities", "Top Securities", "Top Security", "Top 1 Security"]
)
def test_globalx_swap_fund_reads_its_holdings_not_the_index(
    tmp_path: Path, index_heading: str
) -> None:
    """The current swap-fund layout.

    Dollar amounts have a gap after their first digits, the swap row sits on
    three baselines, and the index constituents below are not holdings.
    """
    path = write_globalx_mix_lookalike(
        tmp_path / "swap.pdf",
        mix=[
            ("Canadian Equity Exposure through Index Swaps", "$ 5 ,475,296", "99.74%"),
            ("Cash - Other", "2 ,460", "0.04%"),
            ("Other Assets less Liabilities", "1 1,730", "0.22%"),
        ],
        total_dollars="$ 5 ,489,486",
        holdings=[
            [
                ("(1)", 300.0, 1.8),
                ("Fair Value of Index Swaps (notional value US$2,421,352)", 72.0, 0.0),
                ("55.82%", None, -0.5),
            ],
            ("Cash held for Collateral", "43.92%"),
            ("Cash - Other", "0.04%"),
        ],
        index_heading=index_heading,
        index_rows=[("Northgate Bank", "60.00%"), ("Maplecrest Properties", "40.00%")],
    )
    parsed = _parse(path)
    assert _weights(parsed) == pytest.approx(
        {
            "Fair Value of Index Swaps": 0.5582,
            "Cash held for Collateral": 0.4392,
            "Cash - Other": 0.0004,
            "Other Assets less Liabilities": 0.0022,
        }
    )
    assert _stated_total(parsed.notes) == pytest.approx(1.0)


def test_globalx_currency_hedge_line_ties_the_list_to_the_total(tmp_path: Path) -> None:
    path = write_globalx_mix_lookalike(
        tmp_path / "hedged.pdf",
        mix=[
            ("Canadian Equities", "$ 29,457,789", "101.06%"),
            ("Currency Forward Hedge*", "(308,977)", "-1.06%"),
            ("Other Assets less Liabilities", "0", "0.00%"),
        ],
        holdings=[("Northgate Copper Corp.", "61.06%"), ("Quarrystone Mining Inc.", "40.00%")],
    )
    parsed = _parse(path)
    assert _weights(parsed)["Currency Forward Hedge"] == pytest.approx(-0.0106)
    classes = dict(
        zip(
            parsed.frame["security_name"].to_list(),
            parsed.frame["asset_class"].to_list(),
            strict=True,
        )
    )
    assert classes["Currency Forward Hedge"] == "derivative"
    assert float(parsed.frame["weight"].sum()) == pytest.approx(_stated_total(parsed.notes))


def test_globalx_hedge_line_already_listed_is_not_added_twice(tmp_path: Path) -> None:
    path = write_globalx_mix_lookalike(
        tmp_path / "listed_hedge.pdf",
        mix=[
            ("Canadian Equities", "$ 29,457,789", "101.06%"),
            ("Currency Forward Hedge*", "(308,977)", "-1.06%"),
        ],
        holdings=[("Northgate Copper Corp.", "101.06%"), ("Currency Forward Hedge*", "-1.06%")],
    )
    names = _parse(path).frame["security_name"].to_list()
    assert [name for name in names if name.startswith("Currency")] == ["Currency Forward Hedge*"]


def test_globalx_position_above_one_hundred_percent_is_kept(tmp_path: Path) -> None:
    """A leveraged fund's single position must not vanish from the table.

    It keeps its printed weight (D107), so the list still ties to the stated
    total once the balancing line is carried.
    """
    path = write_globalx_mix_lookalike(
        tmp_path / "leveraged.pdf",
        mix=[
            ("Canadian Equities", "$ 32,830,872", "123.62%"),
            ("Cash and Cash Equivalents", "281,895", "1.06%"),
            ("Other Assets less Liabilities", "(6,555,164)", "-24.68%"),
        ],
        holdings=[
            "Global X Fictional Banks Covered",
            ("Call ETF", "123.62%"),
            ("Cash and Cash Equivalents", "1.06%"),
        ],
    )
    parsed = _parse(path)
    assert _weights(parsed) == pytest.approx(
        {
            "Global X Fictional Banks Covered Call ETF": 1.2362,
            "Cash and Cash Equivalents": 0.0106,
            "Other Assets less Liabilities": -0.2468,
        }
    )
    ParsedHoldings.validate(parsed.frame)
    assert not any(note.startswith("weight_capped_percent") for note in parsed.notes)
    assert _stated_total(parsed.notes) == pytest.approx(1.0)
    assert float(parsed.frame["weight"].sum()) == pytest.approx(1.0)


def test_globalx_wrapped_names_and_position_captions(tmp_path: Path) -> None:
    """A wrapped first line belongs to the name; captions are not sectors."""
    path = write_globalx_mix_lookalike(
        tmp_path / "wrapped.pdf",
        mix=[("Canadian Equities", "$ 29,148,812", "100.00%")],
        holdings=[
            "Long Positions",
            ("Northgate Bank", "60.00%"),
            "Global X Fictional Oil and Gas Covered Call",
            ("ETF", "40.10%"),
            "Short Positions",
            ("Northgate Bank, Options", "-0.04%"),
            "Global X Fictional Oil and Gas Covered Call",
            ("ETF, Options", "-0.06%"),
        ],
        footer="The summaryof investment portfolio maychange due to ongoing transactions.",
    )
    parsed = _parse(path)
    assert parsed.frame["security_name"].to_list() == [
        "Northgate Bank",
        "Global X Fictional Oil and Gas Covered Call ETF",
        "Northgate Bank, Options",
        "Global X Fictional Oil and Gas Covered Call ETF, Options",
    ]
    assert parsed.frame["sector"].unique().to_list() == ["Unknown"]
    assert float(parsed.frame["weight"].sum()) == pytest.approx(1.0)


def test_globalx_weight_slightly_off_the_name_baseline_is_kept(tmp_path: Path) -> None:
    path = write_globalx_mix_lookalike(
        tmp_path / "baseline.pdf",
        mix=[("Canadian Fixed Income Securities", "$ 29,148,812", "100.00%")],
        heading="Top 25 Holdings",
        holdings=[
            ("Ville de Fairhaven", "1.72%"),
            [("Ville de Cedarline", 72.0, 0.0), ("1.50%", None, 0.8)],
            ("Ville de Kestrel", "1.41%"),
        ],
    )
    assert _weights(_parse(path)) == pytest.approx(
        {"Ville de Fairhaven": 0.0172, "Ville de Cedarline": 0.015, "Ville de Kestrel": 0.0141}
    )


def test_globalx_can_parse_claims_only_disclosure_sources(tmp_path: Path) -> None:
    parser = QpdPdfParser()
    assert parser.can_parse(
        raw_file_for_pdf(tmp_path / "x.pdf", source_id="globalx_ca_qpd", issuer="globalx_ca")
    )
    assert parser.can_parse(raw_file_for_pdf(tmp_path / "x.pdf", source_id="syn_pdf"))
    assert not parser.can_parse(
        raw_file_for_pdf(tmp_path / "x.pdf", source_id="bmo_metrics", issuer="bmo")
    )
    assert not parser.can_parse(
        raw_file_for_pdf(tmp_path / "x.pdf", source_id="bmo_daily", issuer="bmo")
    )
    assert not parser.can_parse(raw_file_for_pdf(tmp_path / "x.pdf", source_id="mystery_pdf"))


@pytest.mark.network
def test_globalx_qpd_live_smoke(tmp_path: Path) -> None:
    if not os.environ.get("ETFH_USER_AGENT"):
        pytest.skip("ETFH_USER_AGENT is required for live collection")
    source = load_sources("config/sources.yaml")["globalx_ca_qpd"]
    collector = GlobalXQpdCollector(source=source)
    with PoliteClient() as client:
        raw_files = collector.fetch(
            qpd_fund("HXT", issuer="globalx_ca", source_id="globalx_ca_qpd"),
            datetime.now(UTC).date(),
            client,
            RawStore(tmp_path / "raw"),
        )
    parsed = QpdPdfParser().parse(raw_files[0])
    assert abs(float(parsed.frame["weight"].sum()) - _stated_total(parsed.notes)) <= 0.005
