"""Funds that store one identical file keep their own rows and findings (issue #271).

Some issuers publish one disclosure for several unit classes, so two funds can
store the same bytes. Everything here is synthetic: SYNA and SYNC both read
``syn_csv`` files, so one CSV can stand in for the shared disclosure.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import duckdb

from etfh import qa
from etfh.build import BuildResult, build
from etfh.spotcheck import spotcheck
from etfh.storage import RawStore
from etfh.types import RawFile
from tests._build_helpers import (
    CONFIG_DIR,
    RAW_ROOT,
    FakeSecurityMaster,
)

_CSV = RAW_ROOT / "synthetic" / "SYNA" / "2026-10-29" / "20261029T220000Z.csv"
_AS_OF = date(2026, 10, 29)
_FUNDS = ("SYNA", "SYNC")
_ROWS = 25


def _store(raw_root: Path, fund: str, content: bytes) -> RawFile:
    return RawStore(raw_root).write(
        content,
        source_id="syn_csv",
        issuer="synthetic",
        fund_ticker=fund,
        url=f"synthetic://fixtures/{fund}.csv",
        fetched_at=datetime(2026, 10, 29, 22, tzinfo=UTC),
        ext="csv",
        content_type="text/csv",
        as_of_hint=_AS_OF,
    )


def _build(raw_root: Path, out_dir: Path) -> BuildResult:
    """A build with the real validator, so weight sums are checked."""
    return build(raw_root, out_dir, config_dir=CONFIG_DIR, security_master=FakeSecurityMaster())


def _query(out_dir: Path, sql: str) -> list[tuple[Any, ...]]:
    connection = duckdb.connect(str(out_dir / "etfh.duckdb"), read_only=True)
    try:
        return connection.execute(sql).fetchall()
    finally:
        connection.close()


def _summary(out_dir: Path) -> qa.QaSummary:
    connection = duckdb.connect(str(out_dir / "etfh.duckdb"), read_only=True)
    try:
        return qa.summarize(connection)
    finally:
        connection.close()


def test_spotcheck_reads_the_target_funds_own_copy(tmp_path: Path) -> None:
    for fund in _FUNDS:
        _store(tmp_path / "raw", fund, _CSV.read_bytes())
    _build(tmp_path / "raw", tmp_path / "out")
    # Leave SYNC as the only target; SYNA's copy comes first in the store.
    connection = duckdb.connect(str(tmp_path / "out" / "etfh.duckdb"))
    connection.execute("DELETE FROM file_versions WHERE fund_ticker = 'SYNA'")
    connection.close()
    # A moved store: no recorded path matches, only fund and content do.
    (tmp_path / "raw").rename(tmp_path / "moved")

    report = spotcheck(
        tmp_path / "moved", tmp_path / "out" / "etfh.duckdb", n=1, config_dir=CONFIG_DIR
    )
    header = report.splitlines()[1]
    assert "fund=SYNC" in header
    assert "/SYNC/" in header.rsplit("file=", 1)[1]
