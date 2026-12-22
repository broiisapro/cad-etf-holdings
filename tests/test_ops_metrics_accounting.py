"""Build/QA regression test for issue #212: broken metrics files stay excluded.

A ``fund_metrics`` raw file already stored by an earlier run (for example the
blank factsheet template) must be accounted for as an excluded file version,
so QA lists it as an excluded metrics input instead of exiting 1 forever.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

import duckdb
import pytest

from etfh.qa import exit_code, render, summarize
from tests._build_helpers import (
    FakeMetricsParser,
    build_metrics_db,
    make_metrics_config,
    write_metrics_raw,
)


def test_stored_metrics_parse_failure_is_excluded_and_qa_exits_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An already-stored broken metrics file must not keep QA inconsistent."""
    config_dir = make_metrics_config(tmp_path)
    raw_root = tmp_path / "raw"
    raw = write_metrics_raw(
        raw_root,
        b"not a metrics history",
        fetched_at=datetime(2026, 12, 8, 8, 26, tzinfo=UTC),
    )
    out_dir = tmp_path / "out"
    result = build_metrics_db(
        out_dir,
        raw_root=raw_root,
        config_dir=config_dir,
        metrics_parsers=[FakeMetricsParser(raises="no NAV table")],
        monkeypatch=monkeypatch,
    )

    con = duckdb.connect(str(out_dir / "etfh.duckdb"), read_only=True)
    try:
        versions = con.execute(
            "SELECT source_id, fund_ticker, as_of_date, status, raw_file_sha256 FROM file_versions"
        ).fetchall()
        events = con.execute(
            'SELECT source_id, fund_ticker, "check", severity, excluded FROM qa_events'
        ).fetchall()
        summary = summarize(con)
    finally:
        con.close()

    assert versions == [("syn_metrics", "SYNM", date(2026, 12, 8), "excluded", raw.sha256)]
    assert events == [("syn_metrics", "SYNM", "metrics_parse_error", "error", True)]
    assert result.n_file_versions == 1
    assert result.n_excluded_files == 1
    assert result.n_fund_metrics == 0
    assert summary.metrics.files_excluded == 1
    assert summary.metrics.inconsistent_files == ()
    assert exit_code(summary) == 0
    assert len(summary.metrics.excluded_files) == 1
    excluded = summary.metrics.excluded_files[0]
    assert excluded.source_id == "syn_metrics"
    assert excluded.fund_tickers == ("SYNM",)
    assert excluded.as_of_date == date(2026, 12, 8)
    assert excluded.versions == 1
    assert excluded.findings[0][0:2] == ("metrics_parse_error", "error")
    assert "metrics_parse_error" in render(summary)
