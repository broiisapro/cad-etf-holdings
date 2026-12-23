"""A bare issuer name is common stock only when the row supports it (issue #262).

Every fund, issuer and identifier here is fictional. The shapes follow real
disclosures: quarterly "Top 25" lists print one line per issuer, and in a bond
or preferred-share fund that line adds up the issuer's bonds or preferreds.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path

import polars as pl
import pytest
from typer.testing import CliRunner

from etfh.build import BuildResult, build
from etfh.cli import app
from etfh.secmaster import FundFacts, Override, SecurityMaster, fund_name_proposals
from etfh.secmaster.evidence import name_evidence
from etfh.secmaster.names import drops_bond_words, reference_names, states_bond_terms
from etfh.storage import RawStore
from tests._build_helpers import CONFIG_DIR
from tests._secmaster_helpers import holdings_frame

STOCK = "FIGI:BBG000000001"
BOND = "ISIN:CA600000AA15"
ISSUER = "Northwind Materials Inc."

FACTS = FundFacts(
    asset_classes={
        "EQTY": "equity",
        "BOND": "fixed_income",
        "PREF": "fixed_income",
        "BLND": "balanced",
        "MISC": "other",
    },
    quarterly_sources=frozenset({"fict_qpd"}),
)


def _override(match_value: str, security_id: str) -> Override:
    return Override(
        match_type="name",
        match_value=match_value,
        security_id=security_id,
        reviewer="Fictional Reviewer",
        reviewed_on=date(2026, 10, 1),
    )


def _resolve(*overrides: Override, source_id: str = "fict_qpd", **values: object) -> str | None:
    row = {
        "fund_ticker": "EQTY",
        "security_name": ISSUER,
        "asset_class": "equity",
        "country": "Unknown",
        **values,
    }
    sector = str(row.pop("sector", "Unknown"))
    frame = holdings_frame([row], source_id=source_id).with_columns(pl.lit(sector).alias("sector"))
    master = SecurityMaster(overrides or [_override("*|NORTHWIND MATERIALS", STOCK)], facts=FACTS)
    return master.assign(frame)["security_id"][0]


def test_equity_fund_keeps_the_name_match() -> None:
    assert _resolve(fund_ticker="EQTY") == STOCK


@pytest.mark.parametrize("fund_ticker", ["BOND", "PREF"])
@pytest.mark.parametrize("source_id", ["fict_qpd", "fict_daily"])
def test_bond_and_preferred_funds_do_not_hold_the_stock(fund_ticker: str, source_id: str) -> None:
    """The parser's default ``equity`` class on the row proves nothing here."""
    assert _resolve(fund_ticker=fund_ticker, source_id=source_id) is None


@pytest.mark.parametrize("fund_ticker", ["BLND", "MISC"])
def test_mixed_fund_is_unclear_quarterly_and_supported_daily(fund_ticker: str) -> None:
    assert _resolve(fund_ticker=fund_ticker, source_id="fict_qpd") is None
    assert _resolve(fund_ticker=fund_ticker, source_id="fict_daily") == STOCK


def test_unknown_fund_is_not_treated_as_an_equity_fund() -> None:
    assert _resolve(fund_ticker="NEWF") is None


@pytest.mark.parametrize(
    ("fund_ticker", "sector", "expected"),
    [
        ("BLND", "Canadian Equities", "supported"),
        ("BLND", "Common Shares", "supported"),
        ("BLND", "Financials", "unclear"),
        ("BLND", "Corporate Bonds", "contradicted"),
        ("BLND", "Preferred Equities", "contradicted"),
        ("PREF", "Common Shares", "supported"),
        ("PREF", "Canadian Equities", "contradicted"),
        ("PREF", "Preferred Shares", "contradicted"),
        ("EQTY", "Fixed Income", "contradicted"),
        ("EQTY", "Mortgage REITs", "supported"),
    ],
)
def test_section_heading(fund_ticker: str, sector: str, expected: str) -> None:
    assert (
        name_evidence(
            security_name=ISSUER,
            asset_class="equity",
            sector=sector,
            fund_ticker=fund_ticker,
            source_id="fict_qpd",
            facts=FACTS,
        )
        == expected
    )


@pytest.mark.parametrize("asset_class", ["fixed_income", "Preferred", "bond"])
def test_row_class_that_says_debt_wins_over_an_equity_fund(asset_class: str) -> None:
    assert _resolve(asset_class=asset_class) is None


@pytest.mark.parametrize("name", ["Northwind Materials Notes", "Northwind Materials Inc. Bond"])
def test_bond_word_without_terms_never_takes_the_stock(name: str) -> None:
    assert _resolve(security_name=name) is None


def test_approved_bond_name_still_applies_in_a_bond_fund() -> None:
    """Printed terms identify the instrument, so the approval is about this bond."""
    approved = _override("*|NORTHWIND MATERIALS 4.5 06 15 2035", BOND)
    stock = _override("*|NORTHWIND MATERIALS", STOCK)
    name = "Northwind Materials Inc. 4.50% 06/15/2035"
    assert _resolve(approved, stock, fund_ticker="BOND", security_name=name) == BOND
    assert _resolve(stock, fund_ticker="BOND", security_name=name) is None


def test_fund_specific_override_and_identifiers_are_unaffected() -> None:
    scoped = _override(f"PREF|{ISSUER}", "TKR:XTSE:NWM.PR.A")
    assert _resolve(scoped, fund_ticker="PREF") == "TKR:XTSE:NWM.PR.A"
    assert _resolve(fund_ticker="BOND", isin="CA600000AA15") == BOND


def test_without_facts_only_the_row_is_judged() -> None:
    master = SecurityMaster([_override("*|NORTHWIND MATERIALS", STOCK)])
    frame = holdings_frame(
        [
            {"fund_ticker": "BOND", "security_name": ISSUER, "asset_class": "equity"},
            {"fund_ticker": "BOND", "security_name": ISSUER, "asset_class": "fixed_income"},
        ]
    )
    assert master.assign(frame)["security_id"].to_list() == [STOCK, None]


def test_name_helpers() -> None:
    assert states_bond_terms("Northwind 4.5%") and states_bond_terms("Northwind 2035")
    assert not states_bond_terms("Northwind Notes")
    assert drops_bond_words("Northwind Notes") and not drops_bond_words("Northwind Inc.")
    # Nothing but bond words and legal forms: the name keeps all of them.
    assert not drops_bond_words("Bill Holdings Inc.")


def test_fund_proposals_name_one_fund_and_are_never_exact() -> None:
    reference = reference_names(
        [
            holdings_frame(
                [{"fund_ticker": "EQTY", "security_name": ISSUER, "isin": "CA600000AA15"}]
            ).with_columns(pl.lit(BOND).alias("security_id"))
        ]
    )
    unclear = pl.DataFrame(
        {
            "fund_ticker": ["BLND", "MISC", "BLND"],
            "security_name": [ISSUER, "Northwind Materials Corp", ISSUER],
            "country": ["Unknown"] * 3,
            "weight": [0.02, 0.01, 0.03],
        }
    )
    proposals = fund_name_proposals(unclear, reference)
    assert proposals["normalized_name"].to_list() == [
        f"BLND|{ISSUER}",
        "MISC|Northwind Materials Corp",
    ]
    assert proposals["total_weight"].to_list() == pytest.approx([0.05, 0.01])
    assert proposals["confidence"].to_list() == ["fuzzy", "fuzzy"]
    assert proposals["n_funds"].to_list() == [1, 1]


# --- end to end ---------------------------------------------------------------

_FUNDS = {"SYNA": "equity", "SYNB": "fixed_income", "SYNC": "balanced", "SYND": "equity"}


@pytest.fixture
def quarterly_build(tmp_path: Path) -> Callable[[str], BuildResult]:
    """Build four fictional funds whose files count as quarterly disclosures."""
    config = tmp_path / "config"
    shutil.copytree(CONFIG_DIR, config)
    (config / "funds.csv").write_text(
        "ticker,issuer,name,asset_class,source_ids,exchange,params\n"
        + "".join(
            f"{ticker},synthetic,Synthetic {ticker},{asset_class},syn_csv,XTSE,\n"
            for ticker, asset_class in _FUNDS.items()
        ),
        encoding="utf-8",
    )
    sources = (config / "sources.yaml").read_text(encoding="utf-8")
    synthetic = "  - id: syn_csv\n    issuer: synthetic\n    kind: "
    assert synthetic + "synthetic\n" in sources
    (config / "sources.yaml").write_text(
        sources.replace(synthetic + "synthetic\n", synthetic + "quarterly_disclosure\n"),
        encoding="utf-8",
    )
    (config / "security_overrides.csv").write_text(
        "match_type,match_value,security_id,reviewer,reviewed_on,note\n"
        f"name,*|NORTHWIND MATERIALS,{BOND},Fictional Reviewer,2026-10-01,\n",
        encoding="utf-8",
    )
    store = RawStore(tmp_path / "raw")
    for ticker in _FUNDS:
        # SYND prints the identifier and so provides the reference name.
        isin = "CA600000AA15" if ticker == "SYND" else ""
        store.write(
            (
                f"Synthetic {ticker}\n"
                'Fund Holdings as of,"October 29, 2026"\n'
                "Number of Holdings,1\n\n"
                "Ticker,Name,ISIN,Asset Class,Sector,Country,Currency,Exchange,Weight (%),"
                "Shares,Market Value\n"
                f",{ISSUER},{isin},Equity,Unknown,,,,100.00,100,9900.00\n"
            ).encode(),
            source_id="syn_csv",
            issuer="synthetic",
            fund_ticker=ticker,
            url=f"synthetic://fixtures/{ticker}.csv",
            fetched_at=datetime(2026, 10, 29, 22, tzinfo=UTC),
            ext="csv",
            content_type="text/csv",
            as_of_hint=date(2026, 10, 29),
        )

    def run(name: str) -> BuildResult:
        return build(
            tmp_path / "raw", tmp_path / name, config_dir=config, validator=lambda *_, **__: []
        )

    return run


def _ids(result: BuildResult) -> dict[str, str | None]:
    holdings = pl.read_parquet(result.out_dir / "parquet" / "holdings.parquet")
    return dict(holdings.select("fund_ticker", "security_id").iter_rows())


def test_build_review_build_for_an_unclear_row(
    tmp_path: Path, quarterly_build: Callable[[str], BuildResult]
) -> None:
    first = quarterly_build("first")
    assert _ids(first) == {"SYNA": BOND, "SYNB": None, "SYNC": None, "SYND": BOND}

    # Only the balanced fund's row is proposed, and only for that fund.
    proposals = pl.read_csv(first.out_dir / "reports" / "name_proposals.csv")
    assert proposals["normalized_name"].to_list() == [f"SYNC|{ISSUER}"]
    unmatched = pl.read_csv(first.out_dir / "reports" / "unmatched.csv")
    assert unmatched["fund_ticker"].to_list() == ["SYNB", "SYNC"]

    overrides = tmp_path / "config" / "security_overrides.csv"
    reviewed = overrides.read_text(encoding="utf-8")

    def approve(*selection: str) -> None:
        result = CliRunner().invoke(
            app,
            ["review", "approve", "--db", str(first.db_path), "--overrides", str(overrides)]
            + ["--reviewer", "Fictional Reviewer", *selection],
        )
        assert result.exit_code == 0, result.output

    approve("--confidence", "exact")
    assert overrides.read_text(encoding="utf-8") == reviewed

    approve("--name", f"SYNC|{ISSUER}")
    text = overrides.read_text(encoding="utf-8")
    assert text.startswith(reviewed)
    assert f"name,SYNC|{ISSUER},{BOND}," in text
    assert _ids(quarterly_build("second")) == {
        "SYNA": BOND,
        "SYNB": None,
        "SYNC": BOND,
        "SYND": BOND,
    }
