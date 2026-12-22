"""Parser tests for the Purpose and Evolve quarterly disclosure rules."""

from __future__ import annotations

import os
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

from etfh.collect.purpose_evolve_qpd import EvolveQpdCollector, PurposeQpdCollector
from etfh.collect.registry import CollectError
from etfh.http import PoliteClient
from etfh.parse.qpd_pdf import QPD_RULES, QpdPdfParser
from etfh.registry import load_sources
from etfh.schema import ParsedHoldings
from etfh.storage import RawStore
from tests._qpd_helpers import (
    qpd_fund,
    raw_file_for_pdf,
    write_evolve_lookalike,
    write_evolve_wrapped_lookalike,
    write_purpose_lookalike,
    write_purpose_options_lookalike,
    write_purpose_overweight_lookalike,
    write_purpose_wrapped_neighbours,
)


def _stated_total(notes: list[str]) -> float:
    return float(
        next(note.split("=", 1)[1] for note in notes if note.startswith("stated_total_fraction="))
    )


def test_rules_are_registered() -> None:
    assert QPD_RULES["purpose_qpd"].name == "purpose"
    assert QPD_RULES["evolve_qpd"].name == "evolve"


def test_purpose_lookalike_parses(tmp_path: Path) -> None:
    parsed = QpdPdfParser().parse(
        raw_file_for_pdf(
            write_purpose_lookalike(tmp_path / "purpose.pdf"),
            source_id="purpose_qpd",
            fund_ticker="PDIV",
            issuer="purpose",
        )
    )
    ParsedHoldings.validate(parsed.frame)
    assert parsed.as_of_date == date(2026, 6, 30)
    assert parsed.notes == ["declared_unit=percent", "weight_decimals=2", "partial_list=true"]
    names = parsed.frame["security_name"].to_list()
    weights = dict(zip(names, parsed.frame["weight"].to_list(), strict=True))
    # The right-column Top 25 list parses; the left-column SECTOR MIX and
    # ASSET MIX tables and the footer do not leak in.
    assert parsed.frame.height == 5
    assert "Financials" not in names
    assert "Canadian Equities" not in names
    assert all(sector == "Unknown" for sector in parsed.frame["sector"].to_list())
    # The wrapped bond name's weight was printed on its own line but is kept.
    wrapped = [name for name in names if name.startswith("Fjord Shipping")]
    assert len(wrapped) == 1
    assert weights[wrapped[0]] == pytest.approx(0.032)
    assert round(float(parsed.frame["weight"].sum()), 4) == 0.221


def test_purpose_older_top_n_heading_is_a_partial_list(tmp_path: Path) -> None:
    """Older Purpose documents head the table "TOP 10 HOLDINGS", not "TOP 25".

    The listed holdings still have no stated total, so the heading must start
    the partial section and the file must not demand a total it never prints.
    """
    parsed = QpdPdfParser().parse(
        raw_file_for_pdf(
            write_purpose_lookalike(
                tmp_path / "purpose_top10.pdf",
                as_of="December 31, 2024",
                heading="TOP 10 HOLDINGS",
            ),
            source_id="purpose_qpd",
            fund_ticker="PDF",
            issuer="purpose",
        )
    )
    ParsedHoldings.validate(parsed.frame)
    assert parsed.as_of_date == date(2024, 12, 31)
    assert parsed.frame.height == 5
    assert "partial_list=true" in parsed.notes
    assert not any(note.startswith("stated_total_fraction=") for note in parsed.notes)
    assert round(float(parsed.frame["weight"].sum()), 4) == 0.221


def test_purpose_wrapped_option_names_are_names_not_weights(tmp_path: Path) -> None:
    """The real BNC failure: a strike price on a wrapped option line read as a weight.

    Purpose prints each written-call option over three lines, with the weight
    between the name and the strike price. Before the wrapped-name pass the
    strikes below 100 became holdings ("CAD 92.00") and the file summed to
    3.07 instead of ~1.
    """
    parsed = QpdPdfParser().parse(
        raw_file_for_pdf(
            write_purpose_options_lookalike(tmp_path / "purpose_options.pdf"),
            source_id="purpose_qpd",
            fund_ticker="BNC",
            issuer="purpose",
        )
    )
    ParsedHoldings.validate(parsed.frame)
    names = parsed.frame["security_name"].to_list()
    weights = parsed.frame["weight"].to_list()
    assert parsed.as_of_date == date(2026, 3, 31)
    # 10 common shares + cash + 6 written calls; no "CAD" or "205.00" rows.
    assert parsed.frame.height == 17
    assert "CAD" not in names
    assert all(not name[0].isdigit() for name in names)
    options = [name for name in names if "Written Call Options" in name]
    assert len(options) == 6
    assert options[0] == "Northgate Bank, Written Call Options on April 2026 at CAD 205.00"
    assert options[2] == (
        "Cedarline Financial Corp., Written Call Options on April 2026 at CAD 195.00"
    )
    assert options[-1] == (
        "Pineview Asset Management, Written Call Options on April 2026 at CAD 66.00"
    )
    assert round(float(parsed.frame["weight"].sum()), 4) == 1.0
    assert max(weights) < 0.2
    assert "weight_decimals=2" in parsed.notes


def test_purpose_wrapped_neighbours_are_not_glued_together(tmp_path: Path) -> None:
    parsed = QpdPdfParser().parse(
        raw_file_for_pdf(
            write_purpose_wrapped_neighbours(tmp_path / "purpose_neighbours.pdf"),
            source_id="purpose_qpd",
            fund_ticker="BOND",
            issuer="purpose",
        )
    )
    ParsedHoldings.validate(parsed.frame)
    names = parsed.frame["security_name"].to_list()
    assert parsed.frame.height == 4
    assert names == [
        "Fjord Shipping Holdings Ltd., Callable, 2041/01/31",
        "Kestrel Aerospace Inc., Callable, 4.100%, 2038/05/01",
        "Northgate Bank",
        "Pineview Software Corp.",
    ]
    assert parsed.frame["weight"].to_list() == pytest.approx([0.032, 0.025, 0.05, 0.043])


def test_purpose_position_above_100_percent_is_kept_and_reported(tmp_path: Path) -> None:
    """KILO prints a 101.00% gold position offset by negative other net assets.

    The frozen schema caps weight at 1.0, so the parser clamps the row to 100%
    and records the printed value in a note; dropping the position would leave
    only the 0.03% cash line.
    """
    parsed = QpdPdfParser().parse(
        raw_file_for_pdf(
            write_purpose_overweight_lookalike(tmp_path / "purpose_overweight.pdf"),
            source_id="purpose_qpd",
            fund_ticker="KILO",
            issuer="purpose",
        )
    )
    ParsedHoldings.validate(parsed.frame)
    assert parsed.frame["security_name"].to_list() == [
        "Gold Bars",
        "Cash and Cash Equivalents",
    ]
    assert parsed.frame["weight"].to_list() == pytest.approx([1.0, 0.0003])
    assert "weight_capped_percent=101" in parsed.notes
    assert round(float(parsed.frame["weight"].sum()), 4) == 1.0003


def test_evolve_lookalike_parses(tmp_path: Path) -> None:
    parsed = QpdPdfParser().parse(
        raw_file_for_pdf(
            write_evolve_lookalike(tmp_path / "evolve.pdf"),
            source_id="evolve_qpd",
            fund_ticker="CYBX",
            issuer="evolve",
        )
    )
    ParsedHoldings.validate(parsed.frame)
    assert parsed.as_of_date == date(2026, 6, 30)
    names = parsed.frame["security_name"].to_list()
    # Top 25 Positions (left column) only: the sector mix and its 100.00%
    # total on the right are excluded, and the left column's own total wins.
    assert parsed.frame.height == 5
    assert "Information Technology" not in names
    assert _stated_total(parsed.notes) == pytest.approx(0.468)
    assert round(float(parsed.frame["weight"].sum()), 4) == 0.468


@pytest.mark.parametrize("heading", ["Top 25 Positions", "All Positions"])
def test_evolve_wrapped_names_keep_their_tail(tmp_path: Path, heading: str) -> None:
    """A name's last word on its own line is not a sector heading."""
    parsed = QpdPdfParser().parse(
        raw_file_for_pdf(
            write_evolve_wrapped_lookalike(tmp_path / "evolve_wrapped.pdf", heading=heading),
            source_id="evolve_qpd",
            fund_ticker="EVW",
            issuer="evolve",
        )
    )
    ParsedHoldings.validate(parsed.frame)
    assert parsed.frame["security_name"].to_list() == [
        "Northwind Materials Inc",
        "Foxglove NASDAQ Technology Enhanced Yield Index ETF",
        "Actions Privilegiees Quarrystone Energie Inc",
        "Birchwood Timber Corp",
    ]
    assert parsed.frame["sector"].unique().to_list() == ["Unknown"]
    assert float(parsed.frame["weight"].sum()) == pytest.approx(_stated_total(parsed.notes))


def test_evolve_numeric_name_suffix_is_not_read_as_a_weight(tmp_path: Path) -> None:
    """An issuer name ending in a number keeps that number in the name."""
    path = tmp_path / "evolve_numeric.pdf"
    pdf = canvas.Canvas(str(path), pagesize=letter, invariant=1)
    pdf.setTitle("Quarterly Portfolio Disclosure")
    pdf.setAuthor("etfh test fixtures")
    pdf.setFont("Helvetica-Bold", 12)
    pdf.drawString(44.0, 720.0, "Evolve Fictional Bond Fund")
    pdf.setFont("Helvetica", 10)
    pdf.drawString(44.0, 704.0, "As at September 30, 2026")
    pdf.setFont("Helvetica-Bold", 9)
    pdf.drawString(44.0, 688.0, "Top 25 Positions % of Net Asset")
    pdf.drawString(44.0, 676.0, "Value")
    pdf.drawString(360.0, 688.0, "Sector Mix % of Net Asset")
    pdf.drawString(360.0, 676.0, "Value")
    pdf.setFont("Helvetica", 9)
    holdings = [
        ("Fictional Trust No 1", "25.10%"),
        ("Series 2 Bond", "12.30%"),
        ("Fictional 3 ETF", "5.40%"),
    ]
    y = 660.0
    for name, weight in holdings:
        pdf.drawString(44.0, y, name)
        pdf.drawRightString(336.0, y, weight)
        y -= 14
    pdf.drawString(44.0, y, "Total 42.80%")
    pdf.drawString(360.0, 660.0, "Fixed Income 100.00%")
    pdf.save()

    parsed = QpdPdfParser().parse(
        raw_file_for_pdf(path, source_id="evolve_qpd", fund_ticker="FIXF", issuer="evolve")
    )
    ParsedHoldings.validate(parsed.frame)
    names = parsed.frame["security_name"].to_list()
    assert names == ["Fictional Trust No 1", "Series 2 Bond", "Fictional 3 ETF"]
    assert parsed.frame["weight"].to_list() == pytest.approx([0.251, 0.123, 0.054])
    assert _stated_total(parsed.notes) == pytest.approx(0.428)
    assert round(float(parsed.frame["weight"].sum()), 4) == 0.428


@pytest.mark.network
def test_purpose_qpd_live_smoke(tmp_path: Path) -> None:
    if not os.environ.get("ETFH_USER_AGENT"):
        pytest.skip("ETFH_USER_AGENT is required for live collection")
    source = load_sources("config/sources.yaml")["purpose_qpd"]
    collector = PurposeQpdCollector(source=source)
    fund = qpd_fund("PDF", issuer="purpose", source_id="purpose_qpd").model_copy(
        update={"params": {"purpose_slug": "purpose-core-dividend-fund"}}
    )
    with PoliteClient() as client:
        try:
            raw_files = collector.fetch(
                fund, datetime.now(UTC).date(), client, RawStore(tmp_path / "raw")
            )
        except CollectError as exc:
            assert "robots" in exc.reason
            return
    parsed = QpdPdfParser().parse(raw_files[0])
    # Purpose's Top 25 list has no stated total; the file is partial and the
    # parsed rows just have to be 25 non-empty positions.
    assert "partial_list=true" in parsed.notes
    assert not any(note.startswith("stated_total_fraction=") for note in parsed.notes)
    assert parsed.frame.height == 25
    assert float(parsed.frame["weight"].sum()) > 0.0


@pytest.mark.network
def test_evolve_qpd_live_smoke(tmp_path: Path) -> None:
    if not os.environ.get("ETFH_USER_AGENT"):
        pytest.skip("ETFH_USER_AGENT is required for live collection")
    source = load_sources("config/sources.yaml")["evolve_qpd"]
    collector = EvolveQpdCollector(source=source)
    with PoliteClient() as client:
        try:
            raw_files = collector.fetch(
                qpd_fund("CYBR", issuer="evolve", source_id="evolve_qpd"),
                datetime.now(UTC).date(),
                client,
                RawStore(tmp_path / "raw"),
            )
        except CollectError as exc:
            assert "robots" in exc.reason
            return
    parsed = QpdPdfParser().parse(raw_files[0])
    assert abs(float(parsed.frame["weight"].sum()) - _stated_total(parsed.notes)) <= 0.005
