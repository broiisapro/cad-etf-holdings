"""Tests for the derived-aggregates dataset release (Epic 08, D79)."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from datetime import UTC, date, datetime
from pathlib import Path

import duckdb
import polars as pl
import pytest
from typer.testing import CliRunner

from etfh import analytics
from etfh.build import build
from etfh.cli import app
from etfh.dataset import (
    DATA_DICTIONARY_NAME,
    DATASET_SCHEMA_VERSION,
    MANIFEST_NAME,
    SECURITY_LEVEL_COLUMNS,
    SHA256SUMS_NAME,
    TABLE_SPECS,
    build_dataset,
    render_data_dictionary,
)
from etfh.trends import fund_trends
from tests._digest_helpers import holding, make_con, metric, two_snapshot_store

REPO_ROOT = Path(__file__).resolve().parent.parent
RAW_ROOT = REPO_ROOT / "tests" / "fixtures" / "raw_synthetic"
ASOF = date(2026, 11, 3)
TABLES = tuple(spec.name for spec in TABLE_SPECS)
RELEASE_FILES = {
    *(f"{table}.{suffix}" for table in TABLES for suffix in ("csv", "parquet")),
    DATA_DICTIONARY_NAME,
    MANIFEST_NAME,
    SHA256SUMS_NAME,
}
runner = CliRunner()


@pytest.fixture(scope="module")
def synthetic_build(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    out_dir = tmp_path_factory.mktemp("dataset-source")
    build(RAW_ROOT, out_dir)
    return out_dir, out_dir / "etfh.duckdb"


@pytest.fixture(scope="module")
def release(
    synthetic_build: tuple[Path, Path], tmp_path_factory: pytest.TempPathFactory
) -> tuple[Path, Path, dict[str, int]]:
    _, db_path = synthetic_build
    out_dir = tmp_path_factory.mktemp("dataset-release")
    connection = duckdb.connect(str(db_path), read_only=True)
    try:
        result = build_dataset(connection, out_dir, asof=ASOF)
    finally:
        connection.close()
    return db_path, out_dir, result.rows


def _read_csv(path: Path) -> pl.DataFrame:
    return pl.read_csv(path, try_parse_dates=True)


def _round_floats(frame: pl.DataFrame) -> pl.DataFrame:
    columns = [name for name, dtype in frame.schema.items() if dtype == pl.Float64]
    if not columns:
        return frame
    return frame.with_columns([pl.col(name).round(6) for name in columns])


def _dictionary_columns(text: str) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {}
    pattern = re.compile(
        r"^### `([^`]+)`\s*\n(.*?)(?=^### `|^## |\Z)", flags=re.MULTILINE | re.DOTALL
    )
    for match in pattern.finditer(text):
        name, body = match.group(1), match.group(2)
        sections[name] = re.findall(r"^\| `([^`]+)` \|", body, flags=re.MULTILINE)
    return sections


def _security_tokens(db_path: Path) -> list[str]:
    connection = duckdb.connect(str(db_path), read_only=True)
    try:
        frame = connection.execute(
            "SELECT security_name, security_id, security_ticker, isin, cusip FROM holdings"
        ).pl()
    finally:
        connection.close()
    tokens: set[str] = set()
    for column in frame.columns:
        for value in frame[column].drop_nulls().to_list():
            text = str(value).strip()
            if len(text) >= 3:
                tokens.add(text)
    return sorted(tokens)


def _assert_no_leak(out_dir: Path, db_path: Path) -> None:
    tokens = _security_tokens(db_path)
    for path in sorted(out_dir.iterdir()):
        if path.suffix in {".csv", ".md", ".json"}:
            text = path.read_text(encoding="utf-8")
            for token in tokens:
                assert token not in text, f"{token!r} leaked into {path.name}"
        if path.suffix == ".parquet":
            frame = pl.read_parquet(path)
            assert SECURITY_LEVEL_COLUMNS.isdisjoint(frame.columns), path.name
            for column in frame.columns:
                if frame.schema[column] == pl.String:
                    for value in frame[column].drop_nulls().to_list():
                        for token in tokens:
                            assert token not in str(value), f"{token!r} leaked into {path.name}"


# ---------------------------------------------------------------------------
# Release layout, determinism and integrity
# ---------------------------------------------------------------------------


def test_release_writes_csv_parquet_dictionary_manifest_and_checksums(
    release: tuple[Path, Path, dict[str, int]],
) -> None:
    _, out_dir, rows = release

    assert {path.name for path in out_dir.iterdir()} == RELEASE_FILES
    assert set(rows) == set(TABLES)
    for table in TABLES:
        assert _read_csv(out_dir / f"{table}.csv").columns == list(
            next(spec for spec in TABLE_SPECS if spec.name == table).column_names
        )
        assert pl.read_parquet(out_dir / f"{table}.parquet").columns == list(
            next(spec for spec in TABLE_SPECS if spec.name == table).column_names
        )


def test_two_builds_are_byte_identical(
    release: tuple[Path, Path, dict[str, int]], tmp_path: Path
) -> None:
    db_path, first, _ = release
    second = tmp_path / "second"
    connection = duckdb.connect(str(db_path), read_only=True)
    try:
        build_dataset(connection, second, asof=ASOF)
    finally:
        connection.close()

    assert {path.name for path in second.iterdir()} == RELEASE_FILES
    for name in sorted(RELEASE_FILES):
        assert (first / name).read_bytes() == (second / name).read_bytes(), name


def test_manifest_carries_asof_versions_and_counts(
    release: tuple[Path, Path, dict[str, int]],
) -> None:
    db_path, out_dir, rows = release
    manifest = json.loads((out_dir / MANIFEST_NAME).read_text(encoding="utf-8"))

    assert manifest["asof"] == ASOF.isoformat()
    assert manifest["versions"]["dataset_schema"] == DATASET_SCHEMA_VERSION
    assert manifest["versions"]["package"]
    assert manifest["counts"]["rows"] == rows
    assert manifest["counts"]["tables"] == len(TABLES)
    assert manifest["counts"]["files"] == len(RELEASE_FILES)
    assert set(manifest["files"]) == RELEASE_FILES
    for table in TABLES:
        assert manifest["counts"]["rows"][table] == _read_csv(out_dir / f"{table}.csv").height
    connection = duckdb.connect(str(db_path), read_only=True)
    try:
        funds = analytics.funds_available(connection)
    finally:
        connection.close()
    assert manifest["counts"]["funds"] == len(funds)


def test_sha256sums_cover_every_other_file_in_sorted_order(
    release: tuple[Path, Path, dict[str, int]],
) -> None:
    _, out_dir, _ = release
    lines = (out_dir / SHA256SUMS_NAME).read_text(encoding="utf-8").splitlines()
    entries = []
    for line in lines:
        digest, separator, name = line.partition("  ")
        assert separator == "  ", line
        assert re.fullmatch(r"[0-9a-f]{64}", digest), line
        entries.append((name, digest))

    names = [name for name, _ in entries]
    assert names == sorted(RELEASE_FILES - {SHA256SUMS_NAME})
    for name, digest in entries:
        assert hashlib.sha256((out_dir / name).read_bytes()).hexdigest() == digest


def test_dictionary_is_generated_from_code_and_covers_every_column(
    release: tuple[Path, Path, dict[str, int]],
) -> None:
    _, out_dir, _ = release
    text = (out_dir / DATA_DICTIONARY_NAME).read_text(encoding="utf-8")
    documented = _dictionary_columns(text)

    assert set(documented) == set(TABLES)
    for table in TABLES:
        header = (out_dir / f"{table}.csv").read_text(encoding="utf-8").splitlines()[0]
        assert documented[table] == header.split(",")
    assert text == render_data_dictionary(ASOF, row_counts=release[2])
    assert "As-of rule" in text
    assert analytics.FLOW_METHOD in text
    assert "D79" in text
    assert "fraction of fund weight" in text
    assert "(0-1)" not in text
    assert "; 0-1)" not in text


# ---------------------------------------------------------------------------
# D79 no-leak guarantees
# ---------------------------------------------------------------------------


def test_release_is_aggregates_only_for_synthetic_funds(
    release: tuple[Path, Path, dict[str, int]],
) -> None:
    db_path, out_dir, _ = release

    _assert_no_leak(out_dir, db_path)


def test_release_is_aggregates_only_for_a_real_issuer_fund(
    synthetic_build: tuple[Path, Path], tmp_path: Path
) -> None:
    _, db_path = synthetic_build
    real_db = tmp_path / "real.duckdb"
    shutil.copy2(db_path, real_db)
    connection = duckdb.connect(str(real_db))
    try:
        connection.execute("UPDATE holdings SET source_id = 'bmo_daily' WHERE fund_ticker = 'SYNA'")
        connection.execute(
            "UPDATE file_versions SET source_id = 'bmo_daily' WHERE fund_ticker = 'SYNA'"
        )
    finally:
        connection.close()

    out_dir = tmp_path / "real-release"
    connection = duckdb.connect(str(real_db), read_only=True)
    try:
        build_dataset(connection, out_dir, asof=ASOF)
    finally:
        connection.close()

    _assert_no_leak(out_dir, real_db)
    for table in TABLES:
        assert SECURITY_LEVEL_COLUMNS.isdisjoint(_read_csv(out_dir / f"{table}.csv").columns)


# ---------------------------------------------------------------------------
# Values and as-of semantics
# ---------------------------------------------------------------------------


def test_values_match_the_analytics_layer(
    release: tuple[Path, Path, dict[str, int]],
) -> None:
    db_path, out_dir, _ = release
    connection = duckdb.connect(str(db_path), read_only=True)
    try:
        funds = analytics.funds_available(connection)
        concentration = _read_csv(out_dir / "concentration.csv")
        matrix = _read_csv(out_dir / "overlap_matrix.csv")
        sector = _read_csv(out_dir / "sector_breakdown.csv")
        country = _read_csv(out_dir / "country_breakdown.csv")
        trends = _read_csv(out_dir / "trends.csv")
        expected_trends = fund_trends(connection, "SYNA", date(2026, 9, 30), ASOF)
        expected_overlap = analytics.overlap(connection, "SYNA", "SYNB", ASOF)
        sy_na = analytics.concentration(connection, "SYNA", ASOF)
        expected_breakdowns = {
            "sector_breakdown": {
                fund: analytics.breakdown(connection, fund, ASOF, "sector") for fund in funds
            },
            "country_breakdown": {
                fund: analytics.breakdown(connection, fund, ASOF, "country") for fund in funds
            },
        }
    finally:
        connection.close()

    assert concentration["fund"].to_list() == funds
    row = concentration.filter(concentration["fund"] == "SYNA").row(0, named=True)
    assert row["as_of_date"] == sy_na.as_of_date
    assert row["n_holdings"] == sy_na.n_holdings
    assert row["top10_weight"] == pytest.approx(sy_na.top10_weight)
    assert row["hhi"] == pytest.approx(sy_na.hhi)
    assert row["partial"] is sy_na.partial

    value = matrix.filter((matrix["fund_a"] == "SYNA") & (matrix["fund_b"] == "SYNB"))["overlap"][0]
    assert value == pytest.approx(expected_overlap.overlap, abs=1e-6)
    assert matrix.filter(matrix["fund_a"] == "SYNF")["partial"].all()

    for table, key_column, frame in (
        ("sector_breakdown", "sector", sector),
        ("country_breakdown", "country", country),
    ):
        for fund in funds:
            actual = frame.filter(frame["fund"] == fund)
            expected = expected_breakdowns[table][fund]
            assert actual[key_column].to_list() == expected["key"].to_list()
            assert actual["weight"].to_list() == pytest.approx(
                expected["weight"].to_list(), abs=1e-6
            )

    actual_trends = trends.filter(trends["fund"] == "SYNA").drop("fund")
    expected_rounded = _round_floats(expected_trends)
    assert actual_trends.equals(expected_rounded)
    assert trends["asof"].max() == ASOF


def test_leveraged_funds_keep_aggregates_above_one(tmp_path: Path) -> None:
    """D107: the release carries the real figure, never one capped at 1."""
    con = make_con(
        [
            holding("LEVA", "ISIN:AA0000000001", 1.25),
            holding("LEVB", "ISIN:AA0000000001", 1.10),
        ]
    )
    try:
        build_dataset(con, tmp_path / "release", asof=ASOF)
    finally:
        con.close()
    concentration = _read_csv(tmp_path / "release" / "concentration.csv")
    assert concentration["top10_weight"].to_list() == pytest.approx([1.25, 1.10])
    assert concentration["hhi"].to_list() == pytest.approx([1.5625, 1.21])
    overlaps = _read_csv(tmp_path / "release" / "overlap_matrix.csv")["overlap"].to_list()
    assert overlaps == pytest.approx([1.25, 1.10, 1.10, 1.10])


def test_asof_cutoff_hides_later_versions(
    synthetic_build: tuple[Path, Path], tmp_path: Path
) -> None:
    _, db_path = synthetic_build
    out_dir = tmp_path / "earlier"
    connection = duckdb.connect(str(db_path), read_only=True)
    try:
        build_dataset(connection, out_dir, asof=date(2026, 10, 30))
    finally:
        connection.close()

    concentration = _read_csv(out_dir / "concentration.csv")
    row = concentration.filter(concentration["fund"] == "SYNA").row(0, named=True)
    assert row["as_of_date"] <= date(2026, 10, 30)
    trends = _read_csv(out_dir / "trends.csv")
    assert trends["asof"].max() == date(2026, 10, 30)


# ---------------------------------------------------------------------------
# Flow aggregates
# ---------------------------------------------------------------------------


def test_flows_are_computed_from_known_metrics_with_method_label(tmp_path: Path) -> None:
    metrics = [
        metric("TESTA", date(2026, 10, 26), nav=10.0, shares=1000.0),
        metric("TESTA", date(2026, 10, 27), nav=10.0, shares=1100.0),
        metric("TESTA", date(2026, 10, 30), nav=12.0, shares=1200.0),
        metric(
            "TESTA",
            date(2026, 10, 30),
            nav=99.0,
            shares=9999.0,
            known_at=datetime(2026, 11, 2, 14, tzinfo=UTC),
        ),
    ]
    connection = make_con(two_snapshot_store(), metrics=metrics)
    out_dir = tmp_path / "flows"
    try:
        build_dataset(connection, out_dir, asof=date(2026, 10, 30))
        expected = analytics.flows(
            connection, "TESTA", date(2026, 10, 26), date(2026, 10, 30), asof=date(2026, 10, 30)
        )
    finally:
        connection.close()

    flows = _read_csv(out_dir / "flows.csv")
    assert flows.columns == [
        "fund",
        "as_of_date",
        "shares_outstanding",
        "nav_per_unit",
        "prev_as_of_date",
        "prev_shares",
        "gap_days",
        "flow_estimate",
        "method",
    ]
    assert flows["fund"].to_list() == ["TESTA"] * expected.height
    assert flows["as_of_date"].to_list() == expected["as_of_date"].to_list()
    assert flows["flow_estimate"].to_list() == pytest.approx(expected["flow_estimate"].to_list())
    assert flows["gap_days"].to_list() == expected["gap_days"].to_list()
    assert flows["method"].to_list() == [analytics.FLOW_METHOD] * expected.height
    assert flows.filter(flows["as_of_date"] == date(2026, 10, 30))["nav_per_unit"][0] == 12.0


def test_flows_table_is_empty_but_documented_without_metrics(
    release: tuple[Path, Path, dict[str, int]],
) -> None:
    _, out_dir, _ = release
    flows = _read_csv(out_dir / "flows.csv")
    assert flows.height == 0
    assert "method" in flows.columns


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_cli_dataset_build_writes_the_release(
    synthetic_build: tuple[Path, Path], tmp_path: Path
) -> None:
    _, db_path = synthetic_build
    out_dir = tmp_path / "cli-release"
    result = runner.invoke(
        app,
        [
            "dataset",
            "build",
            "--db",
            str(db_path),
            "--out",
            str(out_dir),
            "--asof",
            ASOF.isoformat(),
        ],
    )
    assert result.exit_code == 0, result.output
    assert "dataset asof 2026-11-03" in result.output
    assert "wrote" in result.output
    assert {path.name for path in out_dir.iterdir()} == RELEASE_FILES


def test_cli_dataset_build_missing_db_exits_2(tmp_path: Path) -> None:
    result = runner.invoke(
        app,
        [
            "dataset",
            "build",
            "--db",
            str(tmp_path / "missing.duckdb"),
            "--out",
            str(tmp_path / "out"),
            "--asof",
            ASOF.isoformat(),
        ],
    )
    assert result.exit_code == 2
    assert "database not found" in result.output
