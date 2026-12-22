"""Physical bullion rows in quarterly disclosures (D82)."""

from __future__ import annotations

from pathlib import Path

from etfh.parse.qpd_pdf import QpdPdfParser
from etfh.schema import ParsedHoldings
from etfh.types import ParsedFile
from tests._qpd_helpers import (
    raw_file_for_pdf,
    write_purpose_overweight_lookalike,
)


def _classes(parsed: ParsedFile) -> dict[str, str]:
    names = parsed.frame["security_name"].to_list()
    return dict(zip(names, parsed.frame["asset_class"].to_list(), strict=True))


def test_gold_bars_disclosure_classes_bars_as_commodity(tmp_path: Path) -> None:
    pdf = write_purpose_overweight_lookalike(tmp_path / "bars.pdf")
    parsed = QpdPdfParser().parse(
        raw_file_for_pdf(pdf, source_id="purpose_qpd", fund_ticker="KILO", issuer="purpose")
    )
    ParsedHoldings.validate(parsed.frame)
    assert _classes(parsed) == {"Gold Bars": "commodity", "Cash and Cash Equivalents": "cash"}
