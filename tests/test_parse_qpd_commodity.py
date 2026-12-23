"""Physical bullion rows in quarterly disclosures (D82)."""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

from etfh import qa
from etfh.build import build, connect
from etfh.parse.qpd_pdf import QpdPdfParser
from etfh.schema import ParsedHoldings
from etfh.storage import RawStore
from etfh.types import ParsedFile
from tests._build_helpers import CONFIG_DIR
from tests._qpd_helpers import (
    raw_file_for_pdf,
    seed_qpd_raw,
    write_purpose_overweight_lookalike,
    write_qpd_pdf,
)


def _parse_table(tmp_path: Path, rows: list[tuple[str, str]], *, total: str) -> ParsedFile:
    pdf = write_qpd_pdf(
        tmp_path / "bullion.pdf",
        rows=rows,
        fund_name="Synthetic Fjord Bullion Fund",
        total=f"Total of the holdings listed above: {total}% of net asset value",
    )
    parsed = QpdPdfParser().parse(raw_file_for_pdf(pdf))
    ParsedHoldings.validate(parsed.frame)
    return parsed


def _commodity_notes(parsed: ParsedFile) -> list[str]:
    return [note for note in parsed.notes if note.startswith("commodity_quantity=")]


def _classes(parsed: ParsedFile) -> dict[str, str]:
    names = parsed.frame["security_name"].to_list()
    return dict(zip(names, parsed.frame["asset_class"].to_list(), strict=True))


def test_gold_bars_disclosure_records_the_commodity_note(tmp_path: Path) -> None:
    pdf = write_purpose_overweight_lookalike(tmp_path / "bars.pdf")
    parsed = QpdPdfParser().parse(
        raw_file_for_pdf(pdf, source_id="purpose_qpd", fund_ticker="KILO", issuer="purpose")
    )
    ParsedHoldings.validate(parsed.frame)
    assert _classes(parsed) == {"Gold Bars": "commodity", "Cash and Cash Equivalents": "cash"}
    assert _commodity_notes(parsed) == ["commodity_quantity=Gold Bars"]


def test_bullion_table_notes_every_metal_line_as_evidence(tmp_path: Path) -> None:
    parsed = _parse_table(
        tmp_path,
        [
            ("Silver Bullion (1,250,000 oz)", "40.00"),
            ("100 oz Silver Bars", "20.00"),
            ("Platinum 5,000 grams", "15.00"),
            ("Palladium, 40 troy ounces*", "10.00"),
            ("Northgate Bank", "9.00"),
            ("Cash", "6.00"),
        ],
        total="100.00",
    )
    classes = _classes(parsed)
    assert [name for name, kind in classes.items() if kind == "commodity"] == [
        "Silver Bullion (1,250,000 oz)",
        "100 oz Silver Bars",
        "Platinum 5,000 grams",
        "Palladium, 40 troy ounces*",
    ]
    assert classes["Northgate Bank"] == "equity"
    assert classes["Cash"] == "cash"
    assert _commodity_notes(parsed) == [
        "commodity_quantity=Silver Bullion (1,250,000 oz); 100 oz Silver Bars; "
        "Platinum 5,000 grams; Palladium, 40 troy ounces*"
    ]


@pytest.mark.parametrize(
    "name",
    [
        "Gold Bullion",
        "Physical Gold",
        "Allocated Silver (ounces)",
        "Gold Bullion (1)",
        "Gold - 12,345.678 oz.",
        "1 kg Gold Ingots",
    ],
)
def test_bullion_spellings_are_commodities(tmp_path: Path, name: str) -> None:
    parsed = _parse_table(tmp_path, [(name, "99.00")], total="99.00")
    assert parsed.frame["asset_class"].to_list() == ["commodity"]


@pytest.mark.parametrize(
    "name",
    [
        "Northgate Silver Trust",
        "Northgate Gold Bullion Fund",
        "Silver Bullion Trust",
        "Meridian Precious Metals Corp.",
        "Gold Bar Resources Inc.",
        "Cedarline Gold MiniShares Trust",
        "Gold",
    ],
)
def test_securities_named_after_metals_stay_securities(tmp_path: Path, name: str) -> None:
    parsed = _parse_table(tmp_path, [(name, "99.00")], total="99.00")
    assert parsed.frame["asset_class"].to_list() == ["equity"]
    assert _commodity_notes(parsed) == []


def test_qa_counts_quarterly_bullion_as_physical_commodity_lines(tmp_path: Path) -> None:
    raw_root = tmp_path / "raw"
    seed_qpd_raw(
        RawStore(raw_root),
        write_purpose_overweight_lookalike(tmp_path / "bars.pdf"),
        source_id="purpose_qpd",
        issuer="purpose",
        ticker="KILO",
    )
    result = build(raw_root, tmp_path / "out", config_dir=CONFIG_DIR)
    connection: duckdb.DuckDBPyConnection = connect(result.db_path, read_only=True)
    try:
        events = connection.execute(
            "SELECT severity, detail FROM qa_events WHERE \"check\" = 'commodity_quantity'"
        ).fetchall()
        summary = qa.summarize(connection)
    finally:
        connection.close()
    assert result.n_included_files == 1
    assert events == [("info", "Gold Bars")]
    assert summary.physical_commodity_lines.rows == 1
    assert summary.physical_commodity_lines.weight_sum == pytest.approx(1.01)
    assert summary.unmatched_rows == 0
    assert "physical commodity lines: 1 rows, Σ weight 1.0100" in qa.render(summary)
