"""End-to-end proof of reviewable bond-key proposals (issue #231, D8, D41, D54).

All names, issuers and identifiers here are fictional look-alikes of the
formats the live store prints. A build proposes a bond-key match, the human
review flow approves it, and only the next build applies the approved name
override.
"""

from __future__ import annotations

import shutil
from datetime import UTC, date, datetime
from pathlib import Path

import duckdb
import polars as pl
from typer.testing import CliRunner

from etfh.build import build
from etfh.cli import app
from etfh.storage import RawStore
from tests._build_helpers import CONFIG_DIR

runner = CliRunner()
PROPOSAL_COLUMNS = [
    "normalized_name",
    "example_name",
    "country",
    "n_funds",
    "total_weight",
    "candidate_security_id",
    "candidate_name",
    "score",
    "confidence",
]
_OVERRIDE_HEADER = "match_type,match_value,security_id,reviewer,reviewed_on,note"


def _write_synthetic_bond_csv(
    store: RawStore,
    *,
    fund_ticker: str,
    bond_name: str,
    include_identifier: bool,
) -> None:
    isin = "CA600000AA15" if include_identifier else ""
    content = (
        f"Synthetic {fund_ticker} Bond Fund\n"
        'Fund Holdings as of,"October 29, 2026"\n'
        "Number of Holdings,2\n"
        "\n"
        "Ticker,Name,ISIN,Asset Class,Sector,Country,Currency,Exchange,Weight (%),"
        "Shares,Market Value\n"
        f'{"XYZ" if include_identifier else ""},"{bond_name}",{isin},Fixed Income,'
        "Industrials,CA,CAD,XTSE,99.00,100,9900.00\n"
        "CASH,Cash and Cash Equivalents,,Cash,,,CAD,,1.00,0,100.00\n"
    ).encode()
    store.write(
        content,
        source_id="syn_csv",
        issuer="synthetic",
        fund_ticker=fund_ticker,
        url=f"synthetic://fixtures/{fund_ticker}.csv",
        fetched_at=datetime(2026, 10, 29, 22, tzinfo=UTC),
        ext="csv",
        content_type="text/csv",
        as_of_hint=date(2026, 10, 29),
    )


def test_build_bond_key_proposal_flows_through_review_and_only_then_applies(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / "config"
    shutil.copytree(CONFIG_DIR, config_dir)
    overrides = config_dir / "security_overrides.csv"
    overrides.write_text(_OVERRIDE_HEADER + "\n", encoding="utf-8")

    raw_root = tmp_path / "raw"
    store = RawStore(raw_root)
    _write_synthetic_bond_csv(
        store,
        fund_ticker="SYNA",
        bond_name="Harbourline Utilities Inc. 4.50 % 06/15/2035",
        include_identifier=True,
    )
    _write_synthetic_bond_csv(
        store,
        fund_ticker="SYNC",
        bond_name="HARBOURLINE UTILITIES, 4.500%, 2035/06/15",
        include_identifier=False,
    )

    before = build(raw_root, tmp_path / "before", config_dir=config_dir)
    assert before.n_name_proposals > 0
    proposals = pl.read_csv(tmp_path / "before" / "reports" / "name_proposals.csv")
    assert proposals.columns == PROPOSAL_COLUMNS
    row = proposals.filter(pl.col("normalized_name") == "HARBOURLINE UTILITIES 4.5 2035 06 15")
    assert row.height == 1
    assert row["candidate_security_id"][0] == "ISIN:CA600000AA15"
    assert row["confidence"][0] == "exact"
    assert row["score"][0] == 100.0

    con = duckdb.connect(str(tmp_path / "before" / "etfh.duckdb"), read_only=True)
    try:
        unmatched_ids = con.execute(
            "SELECT security_id FROM holdings WHERE fund_ticker = 'SYNC' "
            "AND security_name = 'HARBOURLINE UTILITIES, 4.500%, 2035/06/15'"
        ).fetchall()
    finally:
        con.close()
    assert unmatched_ids == [(None,)]

    listed = runner.invoke(
        app,
        [
            "review",
            "list",
            "--db",
            str(tmp_path / "before" / "etfh.duckdb"),
            "--confidence",
            "exact",
        ],
    )
    assert listed.exit_code == 0, listed.output
    assert "HARBOURLINE UTILITIES 4.5 2035 06 15 -> ISIN:CA600000AA15" in listed.output

    approved = runner.invoke(
        app,
        [
            "review",
            "approve",
            "--db",
            str(tmp_path / "before" / "etfh.duckdb"),
            "--name",
            "HARBOURLINE UTILITIES 4.5 2035 06 15",
            "--reviewer",
            "bond reviewer",
            "--overrides",
            str(overrides),
        ],
    )
    assert approved.exit_code == 0, approved.output
    reviewed = pl.read_csv(overrides)
    assert reviewed.height == 1
    assert reviewed["match_type"][0] == "name"
    assert reviewed["match_value"][0] == "*|HARBOURLINE UTILITIES 4.5 2035 06 15"
    assert reviewed["security_id"][0] == "ISIN:CA600000AA15"
    assert reviewed["reviewer"][0] == "bond reviewer"

    after = build(raw_root, tmp_path / "after", config_dir=config_dir)
    assert after.n_unmatched < before.n_unmatched
    con = duckdb.connect(str(tmp_path / "after" / "etfh.duckdb"), read_only=True)
    try:
        resolved = con.execute(
            "SELECT security_id FROM holdings WHERE fund_ticker = 'SYNC' "
            "AND security_name = 'HARBOURLINE UTILITIES, 4.500%, 2035/06/15'"
        ).fetchall()
    finally:
        con.close()
    assert resolved == [("ISIN:CA600000AA15",)]
