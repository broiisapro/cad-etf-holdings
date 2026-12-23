"""Tests for the frozen Pandera schemas and DuckDB DDL."""

from __future__ import annotations

from datetime import UTC, date, datetime

import duckdb
import pandera.polars as pa
import polars as pl
import pytest

from etfh.schema import (
    DDL_FILE_VERSIONS,
    DDL_FUND_METRICS,
    DDL_HOLDINGS,
    DDL_HOLDINGS_CHANGES,
    DDL_QA_EVENTS,
    WEIGHT_BOUND,
    FileVersion,
    FundMetrics,
    Holdings,
    HoldingsChange,
    ParsedFundMetrics,
    ParsedHoldings,
    QaEvent,
)

SHA = "0" * 32 + "1" * 32


def _parsed_frame(**overrides: pl.Series | list[object]) -> pl.DataFrame:
    data: dict[str, object] = {
        "fund_ticker": ["SYNA"],
        "as_of_date": pl.Series([date(2026, 10, 29)], dtype=pl.Date),
        "security_name": ["Maple Industries Inc."],
        "security_ticker": pl.Series(["MAPL"], dtype=pl.String),
        "exchange": pl.Series(["XTSE"], dtype=pl.String),
        "isin": pl.Series(["CA0000000001"], dtype=pl.String),
        "cusip": pl.Series([None], dtype=pl.String),
        "asset_class": ["equity"],
        "sector": ["Industrials"],
        "country": ["CA"],
        "currency": pl.Series(["CAD"], dtype=pl.String),
        "weight": [0.05],
        "shares": [1000.0],
        "market_value": pl.Series([50000.0], dtype=pl.Float64),
        "source_id": ["syn_csv"],
        "raw_file_sha256": [SHA],
    }
    data.update(overrides)
    return pl.DataFrame(data)


def _holdings_frame(**overrides: pl.Series | list[object]) -> pl.DataFrame:
    frame = _parsed_frame(**overrides)
    frame = frame.with_columns(
        pl.Series(
            "known_at", [datetime(2026, 10, 29, 22, tzinfo=UTC)], dtype=pl.Datetime("us", "UTC")
        ),
        pl.Series("file_version", [1], dtype=pl.Int32),
        pl.Series("security_id", ["ISIN:CA0000000001"], dtype=pl.String),
    )
    ordered = frame.select(
        "fund_ticker",
        "as_of_date",
        "known_at",
        "file_version",
        "security_id",
        "security_name",
        "security_ticker",
        "exchange",
        "isin",
        "cusip",
        "asset_class",
        "sector",
        "country",
        "currency",
        "weight",
        "shares",
        "market_value",
        "source_id",
        "raw_file_sha256",
    )
    return ordered


class TestParsedHoldings:
    def test_valid_frame_passes(self) -> None:
        validated = ParsedHoldings.validate(_parsed_frame())
        assert validated.height == 1

    def test_wrong_dtype_fails(self) -> None:
        frame = _parsed_frame(weight=pl.Series(["5.2"], dtype=pl.String))
        with pytest.raises(pa.errors.SchemaError):
            ParsedHoldings.validate(frame)

    def test_bad_isin_length_fails(self) -> None:
        frame = _parsed_frame(isin=pl.Series(["US037833100"], dtype=pl.String))
        with pytest.raises(pa.errors.SchemaError):
            ParsedHoldings.validate(frame)

    @pytest.mark.parametrize("bad_weight", [float("nan"), float("inf"), -3.01, 3.01])
    def test_non_finite_or_out_of_range_weight_fails(self, bad_weight: float) -> None:
        frame = _parsed_frame(weight=[bad_weight])
        with pytest.raises(pa.errors.SchemaError):
            ParsedHoldings.validate(frame)

    @pytest.mark.parametrize("weight", [-WEIGHT_BOUND, -1.25, 1.2671, WEIGHT_BOUND])
    def test_leveraged_weight_passes(self, weight: float) -> None:
        """A leveraged fund's single position is above 100 % of NAV (D107)."""
        assert ParsedHoldings.validate(_parsed_frame(weight=[weight])).height == 1

    def test_null_weight_fails(self) -> None:
        frame = _parsed_frame(weight=pl.Series([None], dtype=pl.Float64))
        with pytest.raises(pa.errors.SchemaError):
            ParsedHoldings.validate(frame)

    def test_negative_weight_and_negative_values_pass(self) -> None:
        frame = _parsed_frame(
            weight=[-0.45],
            shares=[-1200.0],
            market_value=pl.Series([-45000.0], dtype=pl.Float64),
        )
        assert ParsedHoldings.validate(frame).height == 1

    def test_null_shares_pass(self) -> None:
        frame = _parsed_frame(shares=pl.Series([None], dtype=pl.Float64))
        assert ParsedHoldings.validate(frame).height == 1

    def test_all_null_nullable_column_with_dtype_passes(self) -> None:
        frame = _parsed_frame(
            cusip=pl.Series([None], dtype=pl.String),
            security_ticker=pl.Series([None], dtype=pl.String),
        )
        assert ParsedHoldings.validate(frame).height == 1

    def test_bad_sha256_fails(self) -> None:
        frame = _parsed_frame(raw_file_sha256=["ABC"])
        with pytest.raises(pa.errors.SchemaError):
            ParsedHoldings.validate(frame)

    def test_uppercase_sha256_fails(self) -> None:
        frame = _parsed_frame(raw_file_sha256=["A" * 64])
        with pytest.raises(pa.errors.SchemaError):
            ParsedHoldings.validate(frame)


class TestHoldings:
    def test_valid_frame_passes(self) -> None:
        assert Holdings.validate(_holdings_frame()).height == 1

    def test_naive_known_at_fails(self) -> None:
        frame = _holdings_frame().with_columns(
            pl.Series("known_at", [datetime(2026, 10, 29, 22)], dtype=pl.Datetime("us"))  # noqa: DTZ001
        )
        with pytest.raises(pa.errors.SchemaError):
            Holdings.validate(frame)

    @pytest.mark.parametrize("bad_version", [0, -1])
    def test_file_version_below_one_fails(self, bad_version: int) -> None:
        frame = _holdings_frame().with_columns(
            pl.Series("file_version", [bad_version], dtype=pl.Int32)
        )
        with pytest.raises(pa.errors.SchemaError):
            Holdings.validate(frame)

    def test_null_security_id_allowed(self) -> None:
        frame = _holdings_frame().with_columns(pl.Series("security_id", [None], dtype=pl.String))
        assert Holdings.validate(frame).height == 1

    def test_short_line_with_null_shares_and_negative_weight_passes(self) -> None:
        frame = _holdings_frame().with_columns(
            pl.Series("weight", [-0.3], dtype=pl.Float64),
            pl.Series("shares", [None], dtype=pl.Float64),
            pl.Series("market_value", [-25000.0], dtype=pl.Float64),
        )
        assert Holdings.validate(frame).height == 1


def _parsed_metrics_frame(**overrides: pl.Series | list[object]) -> pl.DataFrame:
    data: dict[str, object] = {
        "fund_ticker": ["SYNM"],
        "as_of_date": pl.Series([date(2026, 10, 30)], dtype=pl.Date),
        "nav_per_unit": pl.Series([25.5], dtype=pl.Float64),
        "shares_outstanding": pl.Series([1_000_000.0], dtype=pl.Float64),
        "aum": pl.Series([25_500_000.0], dtype=pl.Float64),
        "currency": pl.Series(["CAD"], dtype=pl.String),
        "source_id": ["syn_metrics"],
        "raw_file_sha256": [SHA],
    }
    data.update(overrides)
    return pl.DataFrame(data)


def _metrics_frame(**overrides: pl.Series | list[object]) -> pl.DataFrame:
    data: dict[str, object] = {
        "fund_ticker": ["SYNM"],
        "as_of_date": pl.Series([date(2026, 10, 30)], dtype=pl.Date),
        "known_at": pl.Series(
            [datetime(2026, 10, 30, 22, tzinfo=UTC)], dtype=pl.Datetime("us", "UTC")
        ),
        "file_version": pl.Series([1], dtype=pl.Int32),
        "nav_per_unit": pl.Series([25.5], dtype=pl.Float64),
        "shares_outstanding": pl.Series([1_000_000.0], dtype=pl.Float64),
        "aum": pl.Series([25_500_000.0], dtype=pl.Float64),
        "currency": pl.Series(["CAD"], dtype=pl.String),
        "source_id": ["syn_metrics"],
        "raw_file_sha256": [SHA],
    }
    data.update(overrides)
    return pl.DataFrame(data).select(
        "fund_ticker",
        "as_of_date",
        "known_at",
        "file_version",
        "nav_per_unit",
        "shares_outstanding",
        "aum",
        "currency",
        "source_id",
        "raw_file_sha256",
    )


class TestFundMetrics:
    def test_valid_frame_passes(self) -> None:
        assert ParsedFundMetrics.validate(_parsed_metrics_frame()).height == 1
        assert FundMetrics.validate(_metrics_frame()).height == 1

    def test_all_metrics_nullable(self) -> None:
        frame = _parsed_metrics_frame(
            nav_per_unit=pl.Series([None], dtype=pl.Float64),
            shares_outstanding=pl.Series([None], dtype=pl.Float64),
            aum=pl.Series([None], dtype=pl.Float64),
            currency=pl.Series([None], dtype=pl.String),
        )
        assert ParsedFundMetrics.validate(frame).height == 1

    @pytest.mark.parametrize("bad_nav", [0.0, -0.01])
    def test_nav_must_be_positive(self, bad_nav: float) -> None:
        frame = _parsed_metrics_frame(nav_per_unit=pl.Series([bad_nav], dtype=pl.Float64))
        with pytest.raises(pa.errors.SchemaError):
            ParsedFundMetrics.validate(frame)

    @pytest.mark.parametrize("column", ["shares_outstanding", "aum"])
    def test_shares_and_aum_cannot_be_negative(self, column: str) -> None:
        frame = _parsed_metrics_frame(**{column: pl.Series([-1.0], dtype=pl.Float64)})
        with pytest.raises(pa.errors.SchemaError):
            ParsedFundMetrics.validate(frame)

    def test_zero_shares_and_zero_aum_are_allowed(self) -> None:
        frame = _parsed_metrics_frame(
            shares_outstanding=pl.Series([0.0], dtype=pl.Float64),
            aum=pl.Series([0.0], dtype=pl.Float64),
        )
        assert ParsedFundMetrics.validate(frame).height == 1

    def test_bad_sha256_fails(self) -> None:
        frame = _parsed_metrics_frame(raw_file_sha256=["A" * 64])
        with pytest.raises(pa.errors.SchemaError):
            ParsedFundMetrics.validate(frame)

    def test_file_version_below_one_fails(self) -> None:
        frame = _metrics_frame(file_version=[0])
        with pytest.raises(pa.errors.SchemaError):
            FundMetrics.validate(frame)

    def test_naive_known_at_fails(self) -> None:
        frame = _metrics_frame().with_columns(
            pl.Series("known_at", [datetime(2026, 10, 30, 22)], dtype=pl.Datetime("us"))  # noqa: DTZ001
        )
        with pytest.raises(pa.errors.SchemaError):
            FundMetrics.validate(frame)


class TestOtherModels:
    def test_file_version_status_restricted(self) -> None:
        frame = pl.DataFrame(
            {
                "source_id": ["syn_csv"],
                "fund_ticker": ["SYNA"],
                "as_of_date": pl.Series([date(2026, 10, 29)], dtype=pl.Date),
                "file_version": pl.Series([1], dtype=pl.Int32),
                "known_at": pl.Series(
                    [datetime(2026, 10, 29, 22, tzinfo=UTC)], dtype=pl.Datetime("us", "UTC")
                ),
                "raw_file_sha256": [SHA],
                "path": ["raw/synthetic/SYNA/2026-10-29/20261029T220000Z.csv"],
                "status": ["included"],
            }
        )
        assert FileVersion.validate(frame).height == 1
        with pytest.raises(pa.errors.SchemaError):
            FileVersion.validate(frame.with_columns(pl.lit("dropped").alias("status")))

    def test_qa_event_null_as_of_date_allowed(self) -> None:
        frame = pl.DataFrame(
            {
                "raw_file_sha256": [SHA],
                "source_id": ["syn_csv"],
                "fund_ticker": ["SYNA"],
                "as_of_date": pl.Series([None], dtype=pl.Date),
                "check": ["weight_sum"],
                "severity": ["error"],
                "detail": ["weights total 0.85"],
                "excluded": [True],
            }
        )
        assert QaEvent.validate(frame).height == 1
        with pytest.raises(pa.errors.SchemaError):
            QaEvent.validate(frame.with_columns(pl.lit("fatal").alias("severity")))

    def test_holdings_change_delta_nullable(self) -> None:
        frame = pl.DataFrame(
            {
                "fund_ticker": ["SYNA"],
                "from_as_of": pl.Series([date(2026, 10, 29)], dtype=pl.Date),
                "to_as_of": pl.Series([date(2026, 10, 30)], dtype=pl.Date),
                "security_id": pl.Series([None], dtype=pl.String),
                "change_type": ["add"],
                "weight_before": pl.Series([None], dtype=pl.Float64),
                "weight_after": [0.05],
                "delta": pl.Series([None], dtype=pl.Float64),
            }
        )
        assert HoldingsChange.validate(frame).height == 1

    def test_holdings_change_takes_the_same_weights_as_holdings(self) -> None:
        frame = pl.DataFrame(
            {
                "fund_ticker": ["SYNA"],
                "from_as_of": pl.Series([date(2026, 10, 29)], dtype=pl.Date),
                "to_as_of": pl.Series([date(2026, 10, 30)], dtype=pl.Date),
                "security_id": ["ISIN:CA600000AA15"],
                "change_type": ["weight_change"],
                "weight_before": [-0.25],
                "weight_after": [1.25],
                "delta": [1.5],
            }
        )
        assert HoldingsChange.validate(frame).height == 1
        with pytest.raises(pa.errors.SchemaError):
            HoldingsChange.validate(frame.with_columns(pl.lit(3.01).alias("weight_after")))


def _ddl_columns(ddl: str) -> list[str]:
    body = ddl[ddl.index("(") + 1 : ddl.rindex(")")]
    return [
        line.strip().split()[0].strip('"') for line in body.strip().splitlines() if line.strip()
    ]


@pytest.mark.parametrize(
    ("ddl", "model"),
    [
        (DDL_FILE_VERSIONS, FileVersion),
        (DDL_FUND_METRICS, FundMetrics),
        (DDL_HOLDINGS, Holdings),
        (DDL_QA_EVENTS, QaEvent),
        (DDL_HOLDINGS_CHANGES, HoldingsChange),
    ],
)
def test_ddl_columns_match_models(ddl: str, model: type[pa.DataFrameModel]) -> None:
    assert _ddl_columns(ddl) == list(model.to_schema().columns)


@pytest.mark.parametrize(
    "ddl",
    [DDL_FILE_VERSIONS, DDL_FUND_METRICS, DDL_HOLDINGS, DDL_QA_EVENTS, DDL_HOLDINGS_CHANGES],
)
def test_ddl_executes_in_duckdb(ddl: str) -> None:
    connection = duckdb.connect(":memory:")
    try:
        connection.execute(ddl)
        table = _ddl_columns(ddl)
        description = connection.execute(f"SELECT * FROM {_table_name(ddl)} LIMIT 0").description
        assert [column[0] for column in description] == table
    finally:
        connection.close()


def _table_name(ddl: str) -> str:
    return ddl.split("CREATE TABLE IF NOT EXISTS", 1)[1].split("(", 1)[0].strip()
