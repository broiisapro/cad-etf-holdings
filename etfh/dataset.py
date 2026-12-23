"""Versioned derived-aggregates dataset release (Epic 08, D79).

Packages the derived aggregates computed by :mod:`etfh.analytics`,
:mod:`etfh.trends` and the flow estimates of :mod:`etfh.analytics.flows` as a
documented, checksummed release directory:

- ``overlap_matrix``, ``concentration``, ``sector_breakdown``,
  ``country_breakdown``, ``trends`` and ``flows`` as CSV and Parquet;
- ``DATA_DICTIONARY.md`` generated from the table metadata below;
- ``manifest.json`` with the as-of date, versions and row counts;
- ``SHA256SUMS`` covering every other file in the release.

Every table is an aggregate (D79): there are no holdings rows, no security
names, no identifiers and no individual security weights. Real funds appear
only through fund-level labels and aggregate values. Output is deterministic:
the same database and as-of date produce byte-identical files, with explicit
sort keys and a manifest that carries no wall-clock timestamps.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import duckdb
import polars as pl

from etfh import __version__, analytics
from etfh.asof import cutoff_utc
from etfh.quarterly import PUBLICATION_LAG_DAYS, RECHECK_DAYS
from etfh.source_health import STALE_AFTER_BUSINESS_DAYS
from etfh.trends import fund_trends

__all__ = [
    "AS_OF_RULE",
    "DATASET_NAME",
    "DATASET_SCHEMA_VERSION",
    "DATA_DICTIONARY_NAME",
    "MANIFEST_NAME",
    "METHOD_LABELS",
    "PUBLICATION_POLICY",
    "SECURITY_LEVEL_COLUMNS",
    "SHA256SUMS_NAME",
    "STALENESS_RULE",
    "TABLE_SPECS",
    "ColumnSpec",
    "DatasetBuildResult",
    "TableSpec",
    "build_dataset",
    "render_data_dictionary",
]

DATASET_NAME = "cad-etf-holdings-derived-aggregates"
#: Version 2 adds ``stale`` to every portfolio table and the two portfolio dates
#: to ``overlap_matrix``, all after the version 1 columns, and leaves the figures
#: of stale ``trends`` rows null.
DATASET_SCHEMA_VERSION = 2
DATA_DICTIONARY_NAME = "DATA_DICTIONARY.md"
MANIFEST_NAME = "manifest.json"
SHA256SUMS_NAME = "SHA256SUMS"

#: Columns that must never appear in a published dataset table (D79).
SECURITY_LEVEL_COLUMNS: frozenset[str] = frozenset(
    {
        "security_id",
        "security_name",
        "security_ticker",
        "exchange",
        "isin",
        "cusip",
        "asset_class",
        "currency",
        "shares",
        "market_value",
        "raw_file_sha256",
    }
)

AS_OF_RULE = (
    "Every value uses only file versions whose `known_at` is strictly before "
    "`cutoff_utc(asof)`: the start of the next calendar day after the as-of date in "
    "America/Toronto, converted to UTC (D7, D30, D53). No file known after that "
    "cutoff can affect the release. Quarterly top-holdings disclosures and partial "
    "daily files are flagged `partial` and never mixed into turnover. Floating-point "
    "columns are rounded to 6 decimal places so the same database and as-of date "
    "produce byte-identical files."
)

STALENESS_RULE = (
    "The as-of rule selects the newest portfolio known by the cutoff, however old. "
    f"`stale` is true when that portfolio is more than {STALE_AFTER_BUSINESS_DAYS} business "
    "days old (Monday to Friday) at the row's as-of date. Quarterly disclosures cover "
    "the first and third fiscal quarters, so one is stale once the list two quarter-ends "
    f"later should be available: {PUBLICATION_LAG_DAYS} days for publication plus "
    f"{RECHECK_DAYS} for collection. A stale row describes "
    "the portfolio of its own date, not the fund today: leave it out of totals, averages "
    "and rankings across funds."
)

#: Decimal places every float column is rounded to for stable file bytes.
_ROUND_DECIMALS = 6

PUBLICATION_POLICY = (
    "Aggregates only (D79): a table holds fund-level labels and aggregate values, "
    "never holdings rows, security names, security identifiers or individual "
    "security weights. Real funds appear only through aggregates."
)

METHOD_LABELS: tuple[tuple[str, str], ...] = (
    (
        analytics.FLOW_METHOD,
        "Applied to every `flows` row in the `method` column (D67); a flow estimate "
        "is not an official creation/redemption figure.",
    ),
    (
        "overlap",
        "Pairwise `sum(min(w_a, w_b))` over common security ids; unmatched rows and "
        "non-security lines (cash, fx, derivatives) are excluded.",
    ),
    (
        "turnover",
        "`0.5 * sum(|w_t - w_prev|)` over securities only, comparing the selected "
        "portfolio with the previous calendar day; null on the first known day and "
        "whenever either side is partial or stale.",
    ),
    (
        "hhi",
        "Herfindahl index `sum(w**2)` over security rows (unmatched rows count, "
        "cash/fx/derivative rows do not).",
    ),
    (
        "top10_weight",
        "Sum of the ten largest security weights in the selected version.",
    ),
)


@dataclass(frozen=True)
class ColumnSpec:
    """One documented column of a released table."""

    name: str
    dtype: str
    unit: str
    description: str


_STALE_COLUMN = ColumnSpec(
    "stale",
    "boolean",
    "flag",
    "True when the selected portfolio is too old to be current; see the staleness rule.",
)


@dataclass(frozen=True)
class TableSpec:
    """A released table and its column documentation."""

    name: str
    description: str
    columns: tuple[ColumnSpec, ...]

    @property
    def column_names(self) -> tuple[str, ...]:
        return tuple(column.name for column in self.columns)


TABLE_SPECS: tuple[TableSpec, ...] = (
    TableSpec(
        name="overlap_matrix",
        description=(
            "Pairwise fund overlap as of the release's as-of date, one row per ordered "
            "pair including the diagonal. `partial` is true when either fund's selected "
            "version is a quarterly disclosure or a flagged partial daily file."
        ),
        columns=(
            ColumnSpec("fund_a", "string", "fund ticker", "First fund of the pair."),
            ColumnSpec("fund_b", "string", "fund ticker", "Second fund of the pair."),
            ColumnSpec(
                "overlap",
                "float",
                "fraction of fund weight (above 1 for a leveraged fund)",
                "Pairwise overlap `sum(min(w_a, w_b))` over common security ids.",
            ),
            ColumnSpec(
                "partial",
                "boolean",
                "flag",
                "True when either fund's selected version is partial or a quarterly list.",
            ),
            ColumnSpec(
                "as_of_date_a",
                "date",
                "date (YYYY-MM-DD)",
                "Portfolio date of `fund_a`, or null when no portfolio is known.",
            ),
            ColumnSpec(
                "as_of_date_b",
                "date",
                "date (YYYY-MM-DD)",
                "Portfolio date of `fund_b`, or null when no portfolio is known.",
            ),
            ColumnSpec(
                "stale",
                "boolean",
                "flag",
                "True when either portfolio is too old to be current; see the staleness rule.",
            ),
        ),
    ),
    TableSpec(
        name="concentration",
        description=(
            "Concentration metrics for every fund as of the release's as-of date. A fund "
            "with no portfolio known by the cutoff has `as_of_date` null and zero counts."
        ),
        columns=(
            ColumnSpec("fund", "string", "fund ticker", "Fund ticker."),
            ColumnSpec(
                "as_of_date",
                "date",
                "date (YYYY-MM-DD)",
                "Portfolio date of the version selected by the as-of rule.",
            ),
            ColumnSpec(
                "n_holdings",
                "integer",
                "count",
                "Security rows in the selected version (unmatched rows count; cash, fx "
                "and derivatives do not).",
            ),
            ColumnSpec(
                "top10_weight",
                "float",
                "fraction of fund weight (above 1 for a leveraged fund)",
                "Sum of the ten largest security weights.",
            ),
            ColumnSpec(
                "hhi",
                "float",
                "index (sum of squared weight fractions; above 1 for a leveraged fund)",
                "Herfindahl index over security rows.",
            ),
            ColumnSpec(
                "partial",
                "boolean",
                "flag",
                "True for a quarterly top-holdings list or a flagged partial daily file.",
            ),
            _STALE_COLUMN,
        ),
    ),
    TableSpec(
        name="sector_breakdown",
        description=(
            "Summed weight per sector label for every fund at its selected portfolio date. "
            "Every row of the selected version counts, including non-security lines."
        ),
        columns=(
            ColumnSpec("fund", "string", "fund ticker", "Fund ticker."),
            ColumnSpec(
                "as_of_date",
                "date",
                "date (YYYY-MM-DD)",
                "Portfolio date of the version selected by the as-of rule.",
            ),
            ColumnSpec("sector", "string", "label", "Sector label as normalized by the parser."),
            ColumnSpec(
                "weight",
                "float",
                "fraction of fund weight (above 1 for a leveraged fund)",
                "Summed weight of the sector.",
            ),
            _STALE_COLUMN,
        ),
    ),
    TableSpec(
        name="country_breakdown",
        description=(
            "Summed weight per country label for every fund at its selected portfolio date. "
            "Every row of the selected version counts, including non-security lines."
        ),
        columns=(
            ColumnSpec("fund", "string", "fund ticker", "Fund ticker."),
            ColumnSpec(
                "as_of_date",
                "date",
                "date (YYYY-MM-DD)",
                "Portfolio date of the version selected by the as-of rule.",
            ),
            ColumnSpec("country", "string", "label", "Country label as normalized by the parser."),
            ColumnSpec(
                "weight",
                "float",
                "fraction of fund weight (above 1 for a leveraged fund)",
                "Summed weight of the country.",
            ),
            _STALE_COLUMN,
        ),
    ),
    TableSpec(
        name="trends",
        description=(
            "Daily concentration and turnover series per fund over every calendar as-of "
            "date from the earliest portfolio known by the cutoff through the release's "
            "as-of date; weekends and holidays repeat the latest portfolio known by then. The "
            "figures of a row whose portfolio is stale on its query date are null."
        ),
        columns=(
            ColumnSpec("fund", "string", "fund ticker", "Fund ticker."),
            ColumnSpec(
                "asof",
                "date",
                "date (YYYY-MM-DD)",
                "Query date of the row (the as-of date used to select its version).",
            ),
            ColumnSpec(
                "as_of_date",
                "date",
                "date (YYYY-MM-DD)",
                "Portfolio date of the selected version for that query date.",
            ),
            ColumnSpec("n_holdings", "integer", "count", "Security rows in the selected version."),
            ColumnSpec(
                "top10_weight",
                "float",
                "fraction of fund weight (above 1 for a leveraged fund)",
                "Sum of the ten largest security weights.",
            ),
            ColumnSpec(
                "hhi",
                "float",
                "index (sum of squared weight fractions; above 1 for a leveraged fund)",
                "Herfindahl index over security rows.",
            ),
            ColumnSpec(
                "turnover",
                "float",
                "fraction of fund weight (above 1 for a leveraged fund)",
                "Half the summed absolute weight change against the previous calendar day; "
                "null on the first known day and whenever either selection is partial or stale.",
            ),
            ColumnSpec(
                "partial",
                "boolean",
                "flag",
                "True for a quarterly top-holdings list or a flagged partial daily file.",
            ),
            _STALE_COLUMN,
        ),
    ),
    TableSpec(
        name="flows",
        description=(
            "Estimated daily creation/redemption flows per fund over every metrics date "
            "known by the release's as-of date. Figures come from the same fund and date; "
            "a missing NAV or share count stays null and is never borrowed from another "
            "date."
        ),
        columns=(
            ColumnSpec("fund", "string", "fund ticker", "Fund ticker."),
            ColumnSpec("as_of_date", "date", "date (YYYY-MM-DD)", "Metrics date of the row."),
            ColumnSpec(
                "shares_outstanding", "float", "shares (units)", "Shares outstanding at the date."
            ),
            ColumnSpec(
                "nav_per_unit",
                "float",
                "currency per unit as published",
                "NAV per unit at the same date.",
            ),
            ColumnSpec(
                "prev_as_of_date",
                "date",
                "date (YYYY-MM-DD)",
                "Previous as-of date with a shares figure, or null.",
            ),
            ColumnSpec(
                "prev_shares", "float", "shares (units)", "Shares outstanding at the previous date."
            ),
            ColumnSpec(
                "gap_days",
                "integer",
                "business days (Mon-Fri)",
                "Weekdays between the previous date and the row date; null without a previous "
                "share figure.",
            ),
            ColumnSpec(
                "flow_estimate",
                "float",
                "currency (shares x NAV per unit)",
                "`(shares_outstanding - prev_shares) * nav_per_unit`; null when any input is "
                "missing.",
            ),
            ColumnSpec(
                "method",
                "string",
                "text label",
                "Mandatory method label on every row (D67); see the method labels section.",
            ),
        ),
    ),
)

_OVERLAP_SCHEMA: dict[str, Any] = {
    "fund_a": pl.String,
    "fund_b": pl.String,
    "overlap": pl.Float64,
    "partial": pl.Boolean,
    "as_of_date_a": pl.Date,
    "as_of_date_b": pl.Date,
    "stale": pl.Boolean,
}

_CONCENTRATION_SCHEMA: dict[str, Any] = {
    "fund": pl.String,
    "as_of_date": pl.Date,
    "n_holdings": pl.Int64,
    "top10_weight": pl.Float64,
    "hhi": pl.Float64,
    "partial": pl.Boolean,
    "stale": pl.Boolean,
}

_SECTOR_SCHEMA: dict[str, Any] = {
    "fund": pl.String,
    "as_of_date": pl.Date,
    "sector": pl.String,
    "weight": pl.Float64,
    "stale": pl.Boolean,
}

_COUNTRY_SCHEMA: dict[str, Any] = {
    "fund": pl.String,
    "as_of_date": pl.Date,
    "country": pl.String,
    "weight": pl.Float64,
    "stale": pl.Boolean,
}

_TRENDS_SCHEMA: dict[str, Any] = {
    "fund": pl.String,
    "asof": pl.Date,
    "as_of_date": pl.Date,
    "n_holdings": pl.Int64,
    "top10_weight": pl.Float64,
    "hhi": pl.Float64,
    "turnover": pl.Float64,
    "partial": pl.Boolean,
    "stale": pl.Boolean,
}

_FLOWS_SCHEMA: dict[str, Any] = {
    "fund": pl.String,
    "as_of_date": pl.Date,
    "shares_outstanding": pl.Float64,
    "nav_per_unit": pl.Float64,
    "prev_as_of_date": pl.Date,
    "prev_shares": pl.Float64,
    "gap_days": pl.Int32,
    "flow_estimate": pl.Float64,
    "method": pl.String,
}


@dataclass(frozen=True)
class DatasetBuildResult:
    """Paths and counts of one written dataset release."""

    out_dir: Path
    asof: date
    files: tuple[Path, ...]
    rows: dict[str, int]
    funds: int


@dataclass(frozen=True)
class _FundSnapshot:
    metrics: analytics.Concentration
    sector: pl.DataFrame
    country: pl.DataFrame


def build_dataset(
    con: duckdb.DuckDBPyConnection,
    out_dir: Path,
    *,
    asof: date,
    funds: Sequence[str] | None = None,
    trend_start: date | None = None,
) -> DatasetBuildResult:
    """Write the versioned derived-aggregates dataset release to ``out_dir``.

    ``funds`` defaults to every fund in the database and is canonicalized to
    sorted ticker order so the output never depends on caller order. ``asof``
    is part of the manifest, the data dictionary and every as-of query.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    fund_list = sorted(funds) if funds is not None else analytics.funds_available(con)
    frames = _table_frames(con, fund_list, asof, trend_start)
    for spec in TABLE_SPECS:
        frames[spec.name] = _rounded(frames[spec.name])
        _check_table_frame(spec, frames[spec.name])

    written: list[Path] = []
    row_counts: dict[str, int] = {}
    for spec in TABLE_SPECS:
        frame = frames[spec.name]
        csv_path = out_dir / f"{spec.name}.csv"
        parquet_path = out_dir / f"{spec.name}.parquet"
        frame.write_csv(csv_path)
        frame.write_parquet(parquet_path)
        written.extend((csv_path, parquet_path))
        row_counts[spec.name] = frame.height

    dictionary_path = out_dir / DATA_DICTIONARY_NAME
    dictionary_path.write_text(
        render_data_dictionary(asof, row_counts=row_counts), encoding="utf-8"
    )
    written.append(dictionary_path)

    all_names = sorted([path.name for path in written] + [MANIFEST_NAME, SHA256SUMS_NAME])
    manifest = _manifest(asof, funds=len(fund_list), row_counts=row_counts, files=all_names)
    manifest_path = out_dir / MANIFEST_NAME
    manifest_path.write_text(
        json.dumps(manifest, sort_keys=True, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    written.append(manifest_path)

    sums_path = out_dir / SHA256SUMS_NAME
    _write_sha256sums(out_dir, [name for name in all_names if name != SHA256SUMS_NAME], sums_path)
    written.append(sums_path)
    return DatasetBuildResult(
        out_dir=out_dir,
        asof=asof,
        files=tuple(written),
        rows=row_counts,
        funds=len(fund_list),
    )


def render_data_dictionary(
    asof: date | None = None,
    *,
    row_counts: Mapping[str, int] | None = None,
) -> str:
    """Render ``DATA_DICTIONARY.md`` from the table metadata in this module."""
    lines = [
        "# Derived-aggregates dataset - data dictionary",
        "",
        "Generated from the table metadata in `etfh.dataset`; every column of every",
        "released table is documented here.",
        "",
        f"- **Dataset:** `{DATASET_NAME}`",
        f"- **Schema version:** {DATASET_SCHEMA_VERSION}",
    ]
    if asof is not None:
        lines.append(f"- **As-of date:** {asof.isoformat()}")
    if row_counts is not None:
        total = sum(row_counts.get(spec.name, 0) for spec in TABLE_SPECS)
        lines.append(f"- **Rows:** {total} across {len(TABLE_SPECS)} tables")
    lines += [
        "",
        "## As-of rule",
        "",
        AS_OF_RULE,
        "",
        "## Staleness rule",
        "",
        STALENESS_RULE,
        "",
        "## Publication policy (D79)",
        "",
        PUBLICATION_POLICY,
        "",
        "## Tables",
    ]
    for spec in TABLE_SPECS:
        lines += ["", f"### `{spec.name}`", "", spec.description, ""]
        if row_counts is not None:
            lines += [f"Rows in this release: {row_counts.get(spec.name, 0)}", ""]
        lines += ["| Column | Type | Unit | Description |", "|---|---|---|---|"]
        for column in spec.columns:
            lines.append(
                f"| `{column.name}` | {column.dtype} | {column.unit} | {column.description} |"
            )
    lines += ["", "## Method labels", ""]
    for label, meaning in METHOD_LABELS:
        lines.append(f"- `{label}`: {meaning}")
    lines.append("")
    return "\n".join(lines)


def _table_frames(
    con: duckdb.DuckDBPyConnection,
    funds: list[str],
    asof: date,
    trend_start: date | None,
) -> dict[str, pl.DataFrame]:
    snapshots = {
        fund: _FundSnapshot(
            metrics=analytics.concentration(con, fund, asof),
            sector=analytics.breakdown(con, fund, asof, "sector"),
            country=analytics.breakdown(con, fund, asof, "country"),
        )
        for fund in funds
    }
    partials = {fund: snapshot.metrics.partial for fund, snapshot in snapshots.items()}
    return {
        "overlap_matrix": _overlap_frame(con, funds, asof, partials),
        "concentration": _concentration_frame(snapshots),
        "sector_breakdown": _breakdown_frame(funds, snapshots, key_column="sector"),
        "country_breakdown": _breakdown_frame(funds, snapshots, key_column="country"),
        "trends": _trends_frame(con, funds, asof, trend_start),
        "flows": _flows_frame(con, asof),
    }


def _overlap_frame(
    con: duckdb.DuckDBPyConnection,
    funds: list[str],
    asof: date,
    partials: Mapping[str, bool],
) -> pl.DataFrame:
    matrix = analytics.overlap_matrix(con, funds, asof)
    if matrix.is_empty():
        return pl.DataFrame(schema=_OVERLAP_SCHEMA)
    pairs = zip(
        matrix["fund_a"].to_list(),
        matrix["fund_b"].to_list(),
        strict=True,
    )
    flags = [bool(partials[str(a)] or partials[str(b)]) for a, b in pairs]
    frame = matrix.with_columns(pl.Series("partial", flags, dtype=pl.Boolean))
    return frame.select(list(_OVERLAP_SCHEMA)).sort(["fund_a", "fund_b"])


def _concentration_frame(snapshots: Mapping[str, _FundSnapshot]) -> pl.DataFrame:
    rows: list[dict[str, object]] = []
    for fund in sorted(snapshots):
        metrics = snapshots[fund].metrics
        rows.append(
            {
                "fund": metrics.fund,
                "as_of_date": metrics.as_of_date,
                "n_holdings": metrics.n_holdings,
                "top10_weight": metrics.top10_weight,
                "hhi": metrics.hhi,
                "partial": metrics.partial,
                "stale": metrics.stale,
            }
        )
    frame = pl.DataFrame(rows, schema=_CONCENTRATION_SCHEMA)
    return frame.sort("fund")


def _breakdown_frame(
    funds: list[str],
    snapshots: Mapping[str, _FundSnapshot],
    *,
    key_column: str,
) -> pl.DataFrame:
    schema = _SECTOR_SCHEMA if key_column == "sector" else _COUNTRY_SCHEMA
    rows: list[dict[str, object]] = []
    for fund in funds:
        snapshot = snapshots[fund]
        breakdown = snapshot.sector if key_column == "sector" else snapshot.country
        for row in breakdown.iter_rows(named=True):
            rows.append(
                {
                    "fund": fund,
                    "as_of_date": snapshot.metrics.as_of_date,
                    key_column: row["key"],
                    "weight": row["weight"],
                    "stale": row["stale"],
                }
            )
    frame = pl.DataFrame(rows, schema=schema)
    if frame.is_empty():
        return frame
    return frame.sort(["fund", "weight", key_column], descending=[False, True, False])


def _trends_frame(
    con: duckdb.DuckDBPyConnection,
    funds: list[str],
    asof: date,
    trend_start: date | None,
) -> pl.DataFrame:
    start = trend_start if trend_start is not None else _trend_start(con, asof)
    if start is None or start > asof or not funds:
        return pl.DataFrame(schema=_TRENDS_SCHEMA)
    rows: list[dict[str, object]] = []
    for fund in funds:
        series = fund_trends(con, fund, start, asof)
        for row in series.iter_rows(named=True):
            rows.append(
                {
                    "fund": fund,
                    "asof": row["asof"],
                    "as_of_date": row["as_of_date"],
                    "n_holdings": row["n_holdings"],
                    "top10_weight": row["top10_weight"],
                    "hhi": row["hhi"],
                    "turnover": row["turnover"],
                    "partial": row["partial"],
                    "stale": row["stale"],
                }
            )
    frame = pl.DataFrame(rows, schema=_TRENDS_SCHEMA)
    return frame.sort(["fund", "asof"]) if not frame.is_empty() else frame


def _flows_frame(con: duckdb.DuckDBPyConnection, asof: date) -> pl.DataFrame:
    metric_funds = _metrics_funds(con, asof)
    start = _metrics_start(con, asof)
    if not metric_funds or start is None or start > asof:
        return pl.DataFrame(schema=_FLOWS_SCHEMA)
    rows: list[dict[str, object]] = []
    for fund in metric_funds:
        frame = analytics.flows(con, fund, start, asof, asof=asof)
        for row in frame.iter_rows(named=True):
            rows.append(
                {
                    "fund": fund,
                    "as_of_date": row["as_of_date"],
                    "shares_outstanding": row["shares_outstanding"],
                    "nav_per_unit": row["nav_per_unit"],
                    "prev_as_of_date": row["prev_as_of_date"],
                    "prev_shares": row["prev_shares"],
                    "gap_days": row["gap_days"],
                    "flow_estimate": row["flow_estimate"],
                    "method": row["method"],
                }
            )
    frame = pl.DataFrame(rows, schema=_FLOWS_SCHEMA)
    return frame.sort(["fund", "as_of_date"]) if not frame.is_empty() else frame


def _metrics_funds(con: duckdb.DuckDBPyConnection, asof: date) -> list[str]:
    try:
        frame = con.execute(
            "SELECT DISTINCT fund_ticker FROM fund_metrics WHERE known_at < ? ORDER BY fund_ticker",
            [cutoff_utc(asof)],
        ).pl()
    except duckdb.CatalogException:
        return []
    return [str(value) for value in frame["fund_ticker"].to_list()]


def _metrics_start(con: duckdb.DuckDBPyConnection, asof: date) -> date | None:
    try:
        row = con.execute(
            "SELECT min(as_of_date) FROM fund_metrics WHERE known_at < ?",
            [cutoff_utc(asof)],
        ).fetchone()
    except duckdb.CatalogException:
        return None
    if row is None or row[0] is None:
        return None
    value = row[0]
    return value if isinstance(value, date) else None


def _trend_start(con: duckdb.DuckDBPyConnection, asof: date) -> date | None:
    row = con.execute(
        "SELECT min(as_of_date) FROM holdings WHERE known_at < ?",
        [cutoff_utc(asof)],
    ).fetchone()
    if row is None or row[0] is None:
        return None
    value = row[0]
    return value if isinstance(value, date) else None


def _rounded(frame: pl.DataFrame) -> pl.DataFrame:
    float_columns = [
        name for name, dtype in frame.schema.items() if dtype in (pl.Float64, pl.Float32)
    ]
    if not float_columns:
        return frame
    return frame.with_columns([pl.col(name).round(_ROUND_DECIMALS) for name in float_columns])


def _check_table_frame(spec: TableSpec, frame: pl.DataFrame) -> None:
    actual = tuple(frame.columns)
    if actual != spec.column_names:
        raise ValueError(
            f"dataset table {spec.name!r} columns {actual!r} do not match "
            f"the data dictionary {spec.column_names!r}"
        )
    leaked = sorted(set(actual) & SECURITY_LEVEL_COLUMNS)
    if leaked:
        raise ValueError(f"dataset table {spec.name!r} contains security-level columns: {leaked}")


def _manifest(
    asof: date,
    *,
    funds: int,
    row_counts: Mapping[str, int],
    files: list[str],
) -> dict[str, object]:
    return {
        "dataset": DATASET_NAME,
        "asof": asof.isoformat(),
        "as_of_rule": AS_OF_RULE,
        "staleness_rule": STALENESS_RULE,
        "versions": {
            "dataset_schema": DATASET_SCHEMA_VERSION,
            "package": __version__,
        },
        "counts": {
            "funds": funds,
            "tables": len(TABLE_SPECS),
            "rows": dict(row_counts),
            "files": len(files),
        },
        "files": files,
    }


def _write_sha256sums(out_dir: Path, file_names: list[str], target: Path) -> None:
    lines: list[str] = []
    for name in sorted(file_names):
        digest = hashlib.sha256((out_dir / name).read_bytes()).hexdigest()
        lines.append(f"{digest}  {name}")
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
