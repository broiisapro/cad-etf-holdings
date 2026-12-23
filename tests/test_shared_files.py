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
import polars as pl
import pytest

import etfh.build as build_module
from etfh import qa
from etfh.build import BuildResult, build
from etfh.spotcheck import spotcheck
from etfh.storage import RawStore
from etfh.types import ParsedFile, RawFile
from etfh.validate import QaFinding
from tests._build_helpers import (
    CONFIG_DIR,
    METRICS_FUND,
    METRICS_SOURCE_ID,
    RAW_ROOT,
    FakeMetricsParser,
    FakeSecurityMaster,
    build_metrics_db,
    make_metrics_config,
    metrics_payload,
    write_metrics_raw,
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


def test_two_funds_storing_one_file_both_have_complete_holdings(tmp_path: Path) -> None:
    raws = [_store(tmp_path / "raw", fund, _CSV.read_bytes()) for fund in _FUNDS]
    assert raws[0].sha256 == raws[1].sha256
    result = _build(tmp_path / "raw", tmp_path / "out")

    assert (result.n_included_files, result.n_excluded_files) == (2, 0)
    rows = _query(
        tmp_path / "out",
        "SELECT fund_ticker, count(*), sum(weight) FROM holdings GROUP BY 1 ORDER BY 1",
    )
    assert [(fund, count) for fund, count, _weight in rows] == [("SYNA", _ROWS), ("SYNC", _ROWS)]
    assert [weight for _fund, _count, weight in rows] == pytest.approx([1.0, 1.0], abs=0.005)

    summary = _summary(tmp_path / "out")
    assert (summary.files_included, summary.files_excluded) == (2, 0)
    assert qa.exit_code(summary) == 0


def test_one_unparseable_file_is_reported_for_both_funds(tmp_path: Path) -> None:
    for fund in _FUNDS:
        _store(tmp_path / "raw", fund, b"not a holdings file at all\n")
    result = _build(tmp_path / "raw", tmp_path / "out")

    assert (result.n_included_files, result.n_excluded_files) == (0, 2)
    events = _query(
        tmp_path / "out",
        'SELECT fund_ticker, "check", severity, excluded, detail FROM qa_events ORDER BY 1',
    )
    assert [event[:4] for event in events] == [
        ("SYNA", "parse_error", "error", True),
        ("SYNC", "parse_error", "error", True),
    ]
    # The message names the stored file, so each fund has to report its own.
    for fund, *_rest, detail in events:
        assert f"/{fund}/" in detail

    summary = _summary(tmp_path / "out")
    assert summary.files_excluded == 2
    assert [(entry.fund_ticker, len(entry.findings)) for entry in summary.excluded_files] == [
        ("SYNA", 1),
        ("SYNC", 1),
    ]
    assert qa.exit_code(summary) == 0


def test_a_shared_metrics_file_gives_each_fund_its_own_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = metrics_payload([(_AS_OF, 25.0, 1_000_000.0, 25_000_000.0)])
    for fund in (METRICS_FUND, "SYNA"):
        write_metrics_raw(
            tmp_path / "raw",
            content,
            fetched_at=datetime(2026, 10, 29, 22, tzinfo=UTC),
            fund_ticker=fund,
            as_of_hint=_AS_OF,
        )

    def warn(parsed: ParsedFile, **_kwargs: Any) -> list[QaFinding]:
        return [QaFinding("aum_consistency", "warning", parsed.frame["fund_ticker"][0])]

    build_metrics_db(
        tmp_path / "out",
        raw_root=tmp_path / "raw",
        config_dir=make_metrics_config(tmp_path),
        metrics_parsers=[FakeMetricsParser()],
        metrics_validator=warn,
        monkeypatch=monkeypatch,
    )
    expected = [("SYNA",), (METRICS_FUND,)]
    out_dir = tmp_path / "out"
    assert _query(out_dir, "SELECT fund_ticker FROM fund_metrics ORDER BY 1") == expected
    assert (
        _query(
            out_dir,
            f"SELECT fund_ticker FROM file_versions WHERE source_id = '{METRICS_SOURCE_ID}' "
            "ORDER BY 1",
        )
        == expected
    )
    assert _query(out_dir, "SELECT fund_ticker, detail FROM qa_events ORDER BY 1") == [
        ("SYNA", "SYNA"),
        (METRICS_FUND, METRICS_FUND),
    ]


class _RewritingParser:
    """Delegates to the real parser, then changes the frame it returned."""

    def __init__(self, parser: Any, change: Any) -> None:
        self._parser = parser
        self._change = change

    def parse(self, raw: RawFile) -> ParsedFile:
        parsed = self._parser.parse(raw)
        return ParsedFile(
            raw=parsed.raw,
            as_of_date=parsed.as_of_date,
            published_at=parsed.published_at,
            frame=self._change(parsed.frame),
            notes=list(parsed.notes),
        )


@pytest.mark.parametrize(
    ("change", "detail"),
    [
        (
            lambda frame: frame.with_columns(pl.lit("SYNA").alias("fund_ticker")),
            "25 of 25 row(s) belong to another fund: SYNA",
        ),
        (lambda frame: frame.clear(), "no holdings rows"),
    ],
    ids=["another-fund", "no-rows"],
)
def test_build_excludes_a_file_without_rows_of_its_own_fund(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: Any, detail: str
) -> None:
    real_find_parser = build_module.find_parser
    monkeypatch.setattr(
        build_module,
        "find_parser",
        lambda raw, source: _RewritingParser(real_find_parser(raw, source), change),
    )
    _store(tmp_path / "raw", "SYNC", _CSV.read_bytes())
    result = build(
        tmp_path / "raw",
        tmp_path / "out",
        config_dir=CONFIG_DIR,
        security_master=FakeSecurityMaster(),
        validator=lambda *_args, **_kwargs: [],
    )
    assert (result.n_included_files, result.n_holdings) == (0, 0)
    assert _query(
        tmp_path / "out",
        'SELECT fund_ticker, "check", severity, detail, excluded FROM qa_events',
    ) == [("SYNC", "fund_rows", "error", detail, True)]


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
