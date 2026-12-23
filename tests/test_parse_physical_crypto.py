"""Crypto assets a fund holds directly are non-security rows (D107)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from etfh import qa
from etfh.build import build, connect
from etfh.parse.evolve import EvolveParser
from etfh.parse.qpd_pdf import QpdPdfParser
from etfh.schema import ParsedHoldings
from etfh.storage import RawStore
from etfh.types import ParsedFile
from tests._build_helpers import CONFIG_DIR
from tests._parse_helpers import make_raw
from tests._qpd_helpers import raw_file_for_pdf, seed_qpd_raw, write_qpd_pdf

_HEADER = "TICKER,PORTFOLIO_MWEIGHT,POSITION,SECURITY_NAME,GICS_SECTOR_NAME,COUNTRY\n"
_DAILY = (
    _HEADER + '"BITCOIN EQUITY",0.60,12.5,"Physical Bitcoin","Physical Bitcoin","Cold Storage"\n'
    '"ETHER EQUITY",2.0E-01,90,"Physical Ethereum","Physical Ethereum","Cold Storage"\n'
    '"NBIT CN EQUITY",0.12,500,"Northgate Bitcoin ETF",Funds,Global\n'
    '"QCOI US EQUITY",0.08,40,"Quarry Bitcoin Mining Inc",Financial,"United States"\n'
)


def _crypto_notes(parsed: ParsedFile) -> list[str]:
    return [note for note in parsed.notes if note.startswith("physical_crypto=")]


def _classes(parsed: ParsedFile) -> dict[str, str]:
    names = parsed.frame["security_name"].to_list()
    return dict(zip(names, parsed.frame["asset_class"].to_list(), strict=True))


def _quarterly(tmp_path: Path, rows: list[tuple[str, str]], *, total: str) -> Path:
    return write_qpd_pdf(
        tmp_path / "crypto.pdf",
        rows=rows,
        fund_name="Synthetic Fjord Crypto Fund",
        total=f"Total of the holdings listed above: {total}% of net asset value",
    )


def test_daily_file_separates_held_assets_from_crypto_securities(tmp_path: Path) -> None:
    path = tmp_path / "crypto.csv"
    path.write_text(_DAILY, encoding="utf-8")
    parsed = EvolveParser().parse(
        make_raw(path, source_id="evolve_daily", fund_ticker="CRYX", as_of_hint=date(2026, 10, 7))
    )
    ParsedHoldings.validate(parsed.frame)
    assert _classes(parsed) == {
        "Physical Bitcoin": "crypto",
        "Physical Ethereum": "crypto",
        "Northgate Bitcoin ETF": "equity",
        "Quarry Bitcoin Mining Inc": "equity",
    }
    assert _crypto_notes(parsed) == ["physical_crypto=Physical Bitcoin; Physical Ethereum"]


@pytest.mark.parametrize(
    "name", ["Physical Bitcoin", "PHYSICAL ETHER", "Physical Ethereum*", "Physical XRP (1)"]
)
def test_quarterly_physical_crypto_is_classed_and_noted(tmp_path: Path, name: str) -> None:
    pdf = _quarterly(tmp_path, [(name, "99.00")], total="99.00")
    parsed = QpdPdfParser().parse(raw_file_for_pdf(pdf))
    assert parsed.frame["asset_class"].to_list() == ["crypto"]
    assert _crypto_notes(parsed) == [f"physical_crypto={name}"]


@pytest.mark.parametrize(
    "name",
    [
        "Bitcoin",
        "Northgate Bitcoin ETF",
        "Northgate Physical Bitcoin Trust",
        "Physical Bitcoin ETF",
        "Quarry Ether Mining Inc.",
    ],
)
def test_crypto_securities_stay_securities(tmp_path: Path, name: str) -> None:
    pdf = _quarterly(tmp_path, [(name, "99.00")], total="99.00")
    parsed = QpdPdfParser().parse(raw_file_for_pdf(pdf))
    assert parsed.frame["asset_class"].to_list() == ["equity"]
    assert _crypto_notes(parsed) == []


def test_build_and_qa_count_crypto_lines_apart_from_unmatched(tmp_path: Path) -> None:
    raw_root = tmp_path / "raw"
    store = RawStore(raw_root)
    store.write(
        _DAILY.encode(),
        source_id="evolve_daily",
        issuer="evolve",
        fund_ticker="EBIT",
        url="https://example.invalid/EBIT.csv",
        fetched_at=datetime(2026, 10, 7, 23, tzinfo=UTC),
        ext="csv",
        as_of_hint=date(2026, 10, 7),
    )
    seed_qpd_raw(
        store,
        _quarterly(tmp_path, [("Physical Bitcoin", "99.50"), ("Cash", "0.50")], total="100.00"),
        source_id="evolve_qpd",
        issuer="evolve",
        ticker="EBIT",
    )
    result = build(raw_root, tmp_path / "out", config_dir=CONFIG_DIR)
    connection = connect(result.db_path, read_only=True)
    try:
        events = connection.execute(
            "SELECT source_id, severity, detail FROM qa_events "
            "WHERE \"check\" = 'physical_crypto' ORDER BY source_id"
        ).fetchall()
        summary = qa.summarize(connection)
    finally:
        connection.close()
    assert result.n_included_files == 2
    assert events == [
        ("evolve_daily", "info", "Physical Bitcoin; Physical Ethereum"),
        ("evolve_qpd", "info", "Physical Bitcoin"),
    ]
    assert summary.physical_crypto_lines.rows == 3
    assert summary.physical_crypto_lines.weight_sum == pytest.approx(0.60 + 0.20 + 0.995)
    assert summary.physical_commodity_lines.rows == 0
    assert summary.unmatched_rows == 2
