"""Tests for the Evolve daily holdings parser."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import polars as pl
import pytest

from etfh.parse.evolve import PARSERS, EvolveParser
from etfh.parse.registry import find_parser
from etfh.registry import load_sources
from etfh.schema import ParsedHoldings
from etfh.secmaster.overrides import Override
from etfh.secmaster.resolve import SecurityMaster
from etfh.types import RawFile
from tests._parse_helpers import make_raw

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "issuers" / "evolve" / "lookalike.csv"
CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"


def _raw(path: Path = FIXTURE, as_of: date | None = date(2026, 10, 7)) -> RawFile:
    return make_raw(
        path,
        source_id="evolve_daily",
        fund_ticker="EVLK",
        as_of_hint=as_of,
    )


def test_parses_lookalike_csv() -> None:
    parsed = EvolveParser().parse(_raw())
    assert parsed.as_of_date == date(2026, 10, 7)
    assert parsed.published_at is None
    assert parsed.notes[0] == "declared_unit=fraction"
    assert "weight_decimals=6" in parsed.notes
    assert not any(note.startswith("unit_check=") for note in parsed.notes)
    assert "exchange_codes=CN,LN,US" in parsed.notes
    frame = parsed.frame
    ParsedHoldings.validate(frame)
    assert frame.height == 7
    assert frame["weight"].to_list() == pytest.approx(
        [0.40, 0.35, 0.20, 0.052434, -0.001234, -0.000500, -0.000700], abs=1e-12
    )
    assert float(frame["weight"].sum()) == pytest.approx(1.0, abs=1e-9)
    names = frame["security_name"].to_list()
    assert names[0] == "Northolt Instruments PLC"


def test_single_exchange_codes_become_mics_and_composite_codes_stay_on_the_ticker() -> None:
    parsed = EvolveParser().parse(_raw())
    frame = parsed.frame
    by_name = {row["security_name"]: row for row in frame.to_dicts()}
    assert by_name["Northolt Instruments PLC"]["exchange"] == "XLON"
    assert by_name["Northolt Instruments PLC"]["security_ticker"] == "NORL"
    # US and CN aggregate several venues: no MIC, code kept on the ticker (D57).
    assert by_name["Xenon Quarry Ventures Inc"]["exchange"] is None
    assert by_name["Xenon Quarry Ventures Inc"]["security_ticker"] == "XQVI US"
    assert by_name["Brookstone Railway Systems Ltd"]["exchange"] is None
    assert by_name["Brookstone Railway Systems Ltd"]["security_ticker"] == "BRKS CN"
    # The raw codes are still reported so the mapping table can grow.
    assert "exchange_codes=CN,LN,US" in parsed.notes


def test_unknown_market_code_keeps_the_bare_ticker(tmp_path: Path) -> None:
    path = tmp_path / "unknown_code.csv"
    path.write_text(
        "TICKER,PORTFOLIO_MWEIGHT,POSITION,SECURITY_NAME,GICS_SECTOR_NAME,COUNTRY\n"
        '"ZQTE XY EQUITY",1.0,1,"Zeta Quarry Testing Inc",Industrials,"Canada"\n',
        encoding="utf-8",
    )
    frame = EvolveParser().parse(_raw(path)).frame
    assert frame["exchange"][0] is None
    assert frame["security_ticker"][0] == "ZQTE"
    assert "exchange_codes=XY" in EvolveParser().parse(_raw(path)).notes


def test_cash_and_derivative_rows() -> None:
    frame = EvolveParser().parse(_raw()).frame
    cash = frame.filter(pl.col("asset_class") == "cash")
    assert cash.height == 1
    assert cash["currency"][0] == "CAD"
    assert cash["sector"][0] == "Unknown"
    assert cash["country"][0] == "Unknown"
    assert cash["security_ticker"][0] == "CASH"
    derivative = frame.filter(pl.col("asset_class") == "derivative")
    assert derivative.height == 3
    assert all(weight < 0 for weight in derivative["weight"].to_list())
    assert derivative["shares"].to_list() == [-1.0, -2.0, -3.0]
    assert derivative["market_value"].to_list() == [-1234.0, -500.0, -700.0]


def test_derivative_tickers_keep_the_option_descriptor() -> None:
    frame = EvolveParser().parse(_raw()).frame
    derivative = frame.filter(pl.col("asset_class") == "derivative")
    tickers = set(derivative["security_ticker"].to_list())
    assert tickers == {
        "NORL LN 10/16/26 C125",
        "XQVI US 10/16/26 C30",
        "XQVA US 10/16/26 C30",
    }
    by_ticker = {row["security_ticker"]: row["exchange"] for row in derivative.to_dicts()}
    # Derivatives keep the venue MIC when the code names one venue, and the
    # composite code stays inside the descriptor.
    assert by_ticker["NORL LN 10/16/26 C125"] == "XLON"
    assert by_ticker["XQVI US 10/16/26 C30"] is None
    # Two option lines share the security name; the descriptors keep them apart.
    same_name = derivative.filter(
        pl.col("security_name") == "Xenon Quarry Ventures Inc - CALL Option"
    )
    assert same_name.height == 2
    assert same_name["security_ticker"].n_unique() == 2


def test_weight_decimals_counts_scientific_notation_as_decimal_places(tmp_path: Path) -> None:
    path = tmp_path / "scientific.csv"
    path.write_text(
        "TICKER,PORTFOLIO_MWEIGHT,POSITION,SECURITY_NAME,GICS_SECTOR_NAME,COUNTRY\n"
        '"AAAA US EQUITY",6.00000E-01,1,"Alpha Lake Corp",Industrials,"Canada"\n'
        '"BBBB US EQUITY",4.00000E-01,1,"Beta Ridge Corp",Industrials,"Canada"\n',
        encoding="utf-8",
    )
    parsed = EvolveParser().parse(_raw(path))
    # 6.00000E-01 is 0.600000: five mantissa decimals plus one exponent place.
    assert "weight_decimals=6" in parsed.notes
    assert float(parsed.frame["weight"].sum()) == pytest.approx(1.0, abs=1e-12)


def test_company_names_are_not_misread_as_derivatives(tmp_path: Path) -> None:
    path = tmp_path / "names.csv"
    path.write_text(
        "TICKER,PORTFOLIO_MWEIGHT,POSITION,SECURITY_NAME,GICS_SECTOR_NAME,COUNTRY\n"
        '"BRGT US EQUITY",0.5,1,"Brightstone Rail Systems Inc",Industrials,"United States"\n'
        '"WRTC US EQUITY",0.5,1,"Warranty Corp",Industrials,"United States"\n',
        encoding="utf-8",
    )
    frame = EvolveParser().parse(_raw(path)).frame
    assert set(frame["asset_class"].to_list()) == {"equity"}


def _rows(path: Path, *lines: tuple[str, float, str]) -> tuple[list[dict[str, object]], list[str]]:
    path.write_text(
        "TICKER,PORTFOLIO_MWEIGHT,POSITION,SECURITY_NAME,GICS_SECTOR_NAME,COUNTRY\n"
        + "".join(f'"{ticker}",{weight},1,"{name}",,\n' for ticker, weight, name in lines),
        encoding="utf-8",
    )
    parsed = EvolveParser().parse(_raw(path))
    ParsedHoldings.validate(parsed.frame)
    return parsed.frame.to_dicts(), parsed.notes


@pytest.mark.parametrize(
    ("ticker", "terms"),
    [
        ("NRTH 3.411 06/12/29", "3.411% 06/12/2029"),
        ("NRTH 6 7/8 04/15/31", "6.875% 04/15/2031"),
        ("NRTH 0 3/4 01/18/27", "0.75% 01/18/2027"),
        ("NRTH 10 12/20/2083", "10% 12/20/2083"),
        ("NRTH 0 06/02/43", "0% 06/02/2043"),
        ("NRTH Float 10/31/33", "Float 10/31/2033"),
        ("NRTH 02/04/27", "02/04/2027"),
        ("NRTH 4 1/2 PERP", "4.5% PERP"),
    ],
)
def test_bond_terms_are_read_from_the_ticker(tmp_path: Path, ticker: str, terms: str) -> None:
    rows, notes = _rows(tmp_path / "bond.csv", (ticker, 1.0, "Northgate Bank"))
    assert rows[0]["security_name"] == f"Northgate Bank {terms}"
    assert rows[0]["asset_class"] == "fixed_income"
    assert rows[0]["security_ticker"] == ticker.upper()
    assert rows[0]["exchange"] is None
    # A coupon or a maturity is not a market code.
    assert not any(note.startswith("exchange_codes=") for note in notes)


def test_bonds_and_preferreds_never_resolve_to_the_issuers_common_stock(tmp_path: Path) -> None:
    """A reviewed name override for the bank must not capture its bonds."""
    rows, notes = _rows(
        tmp_path / "issuer.csv",
        ("NRTH CN EQUITY", 0.2, "Northgate Bank"),
        ("NRTH 3.411 06/12/29", 0.2, "Northgate Bank"),
        ("NRTH 4 1/2 06/12/33", 0.2, "Northgate Bank"),
        ("11271Z545 PFD", 0.2, "Northgate Bank"),
        ("NRTH/PA CN PFD", 0.2, "Northgate Bank"),
    )
    assert [row["security_name"] for row in rows] == [
        "Northgate Bank",
        "Northgate Bank 3.411% 06/12/2029",
        "Northgate Bank 4.5% 06/12/2033",
        "Northgate Bank 11271Z545 PFD",
        "Northgate Bank",
    ]
    assert rows[4]["security_ticker"] == "NRTH/PA CN"
    assert "exchange_codes=CN" in notes
    override = Override(
        match_type="name",
        match_value="*|NORTHGATE BANK",
        security_id="TKR:XTSE:NRTH",
        reviewer="Fictional Reviewer",
        reviewed_on=date(2026, 10, 1),
    )
    frame = EvolveParser().parse(_raw(tmp_path / "issuer.csv")).frame
    resolved = SecurityMaster([override]).assign(frame)
    assert resolved["security_id"].to_list() == [None] * 5


def test_securitisation_tranches_keep_their_series_and_class(tmp_path: Path) -> None:
    rows, notes = _rows(
        tmp_path / "tranche.csv",
        ("NQCLO 2024-35X A1R", 0.5, "NQ CLO 2024-35 Ltd"),
        ("NQCLO 2024-35X B", 0.5, "NQ CLO 2024-35 Ltd"),
    )
    assert [row["security_name"] for row in rows] == [
        "NQ CLO 2024-35 Ltd NQCLO 2024-35X A1R",
        "NQ CLO 2024-35 Ltd NQCLO 2024-35X B",
    ]
    assert {row["asset_class"] for row in rows} == {"fixed_income"}
    assert not any(note.startswith("exchange_codes=") for note in notes)


def test_bank_deposits_are_cash_and_a_listed_cash_fund_is_not(tmp_path: Path) -> None:
    rows, _ = _rows(
        tmp_path / "deposits.csv",
        ("NORTHGATE CASH", 0.4, "NORTHGATE DEPOSIT ACCOUNT CAD"),
        ("KESTREL CASH USD", 0.4, "KESTREL DEPOSIT ACCOUNT USD"),
        ("QCMF CN EQUITY", 0.2, "Quarry Cash Management Fund"),
    )
    assert [(row["asset_class"], row["currency"]) for row in rows] == [
        ("cash", "CAD"),
        ("cash", "USD"),
        ("equity", None),
    ]
    assert rows[2]["security_ticker"] == "QCMF CN"


def test_futures_are_derivatives_without_a_market_code(tmp_path: Path) -> None:
    rows, notes = _rows(
        tmp_path / "futures.csv",
        ("QXH7 COMDTY", 0.0, "QUARRY-BUND FUTURE  Mar27"),
        ("VQH7 INDEX", 0.0, "QUARRY STOCK 50     Mar27"),
        ("XQVI US EQUITY", 1.0, "Xenon Quarry Ventures Inc"),
    )
    assert [row["asset_class"] for row in rows] == ["derivative", "derivative", "equity"]
    assert "exchange_codes=US" in notes


def test_scientific_notation_and_sector_country() -> None:
    frame = EvolveParser().parse(_raw()).frame
    xqvi = frame.filter(pl.col("security_name") == "Xenon Quarry Ventures Inc")
    assert float(xqvi["weight"][0]) == pytest.approx(0.35, abs=1e-12)
    assert xqvi["sector"][0] == "Technology"
    assert xqvi["country"][0] == "United States"


def test_latin1_fallback(tmp_path: Path) -> None:
    path = tmp_path / "latin1.csv"
    path.write_bytes(FIXTURE.read_bytes().decode("utf-8").encode("latin-1"))
    assert b"\xc9tats-Unis" in path.read_bytes()
    parsed = EvolveParser().parse(_raw(path))
    assert parsed.frame.height == 7
    assert parsed.frame["security_name"][0] == "Northolt Instruments PLC"


def test_missing_as_of_hint_raises() -> None:
    with pytest.raises(ValueError, match="no as-of date"):
        EvolveParser().parse(_raw(as_of=None))


def test_unit_contradiction_note_only_when_the_other_unit_fits(tmp_path: Path) -> None:
    header = "TICKER,PORTFOLIO_MWEIGHT,POSITION,SECURITY_NAME,GICS_SECTOR_NAME,COUNTRY\n"
    percent_rows = (
        '"NORL LN EQUITY",60.0,1,"Northolt Instruments PLC",Technology,"Britain"\n'
        '"XQVI US EQUITY",40.0,1,"Xenon Quarry Ventures Inc",Technology,"United States"\n'
    )
    path = tmp_path / "percent.csv"
    path.write_text(header + percent_rows, encoding="utf-8")
    parsed = EvolveParser().parse(_raw(path))
    notes = [note for note in parsed.notes if note.startswith("unit_check=")]
    assert len(notes) == 1
    assert "total matches unit percent" in notes[0]

    short = tmp_path / "short.csv"
    short.write_text(
        header + '"NORL LN EQUITY",0.5,1,"Northolt Instruments PLC",Technology,"Britain"\n',
        encoding="utf-8",
    )
    parsed_short = EvolveParser().parse(_raw(short))
    assert not any(note.startswith("unit_check=") for note in parsed_short.notes)


def test_discovered_by_the_parser_registry() -> None:
    source = load_sources(CONFIG_DIR / "sources.yaml")["evolve_daily"]
    parser = find_parser(_raw(), source)
    assert isinstance(parser, EvolveParser)


def test_can_parse_only_evolve_csv() -> None:
    parser = EvolveParser()
    assert parser.can_parse(_raw())
    other = make_raw(FIXTURE, source_id="bmo_daily", fund_ticker="EVLK")
    assert not parser.can_parse(other)
    assert len(PARSERS) == 1
    assert isinstance(PARSERS[0], EvolveParser)
