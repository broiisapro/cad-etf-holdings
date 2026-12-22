"""Point-in-time security ownership across the tracked ETFs (issue #210).

``owners(con, security_id, asof)`` answers "which tracked funds hold this
security, and how much, as knowable on ``asof``"; ``ownership_history`` walks a
range of as-of dates and reports the number of funds and the summed weight and
value on each date.

Point-in-time rules (D7, D30, D52, D53):

- every row uses only versions whose ``known_at`` is strictly before
  ``cutoff_utc(asof)``; a republished file or metrics figure becomes visible
  only on its own ``known_at``;
- per fund the selected version follows :mod:`etfh.analytics`: the source kind
  in the build's ``sources`` table ranks daily files above quarterly
  disclosures (and synthetic PDFs), then the latest ``as_of_date``, the highest
  ``file_version``, the lowest ``source_id`` and the lowest SHA-256 decide;
- duplicate lines for the same ``security_id`` inside one selected version are
  summed (D51);
- quarterly top-holdings lists, and daily files the build flagged with a
  ``partial_list`` info event, are partial (D52). They are excluded by default.
  ``include_partial=True`` returns them flagged with ``partial=True`` and
  ``source_kind``; ``ownership_history`` keeps them in their own
  ``n_partial_funds`` / ``partial_weight`` / ``partial_value`` columns and
  never adds them to the complete daily totals.

Value is ``weight * AUM`` when the fund's ``fund_metrics`` table carries a
published ``aum`` for the very same ``as_of_date`` and that metrics version is
known by ``asof``. AUM is never borrowed from another date, derived from NAV
and shares, or forward-filled; when it is unknown the owner's ``value`` and
``aum`` stay null (D67). Currency is the metrics row's currency (null when no
AUM row exists). For aggregates: no owning fund gives ``total_value = 0.0``,
funds exist but none has a known AUM gives ``total_value = None``, and a mix
sums the known values while ``n_funds_with_value`` reports how many contributed.

Outputs carry security and fund names because this is an internal research
analysis, not a published artifact; publication stays aggregates-only (D79).
"""

from __future__ import annotations

from typing import Any

import duckdb
import polars as pl

from etfh.secmaster.names import infer_kind, normalize_name

__all__ = [
    "SECURITY_CANDIDATE_COLUMNS",
    "AmbiguousSecurityError",
    "SecurityNotFoundError",
    "lookup_security",
    "resolve_security",
]

_OWNERS_SCHEMA: dict[str, Any] = {
    "fund": pl.String,
    "asof": pl.Date,
    "as_of_date": pl.Date,
    "security_id": pl.String,
    "weight": pl.Float64,
    "aum": pl.Float64,
    "value": pl.Float64,
    "currency": pl.String,
    "source_id": pl.String,
    "source_kind": pl.String,
    "partial": pl.Boolean,
}

OWNERS_COLUMNS: tuple[str, ...] = tuple(_OWNERS_SCHEMA)

_HISTORY_SCHEMA: dict[str, Any] = {
    "asof": pl.Date,
    "n_funds": pl.Int64,
    "total_weight": pl.Float64,
    "total_value": pl.Float64,
    "n_funds_with_value": pl.Int64,
    "n_partial_funds": pl.Int64,
    "partial_weight": pl.Float64,
    "partial_value": pl.Float64,
    "n_partial_funds_with_value": pl.Int64,
}

OWNERSHIP_HISTORY_COLUMNS: tuple[str, ...] = tuple(_HISTORY_SCHEMA)

_CANDIDATE_SCHEMA: dict[str, Any] = {
    "security_id": pl.String,
    "security_name": pl.String,
    "security_ticker": pl.String,
    "exchange": pl.String,
    "isin": pl.String,
    "cusip": pl.String,
    "match": pl.String,
}

SECURITY_CANDIDATE_COLUMNS: tuple[str, ...] = tuple(_CANDIDATE_SCHEMA)

_VERSION_SCHEMA: dict[str, Any] = {
    "fund_ticker": pl.String,
    "as_of_date": pl.Date,
    "file_version": pl.Int32,
    "source_id": pl.String,
    "raw_file_sha256": pl.String,
    "known_us": pl.Int64,
    "kind": pl.String,
    "format": pl.String,
    "source_kind": pl.String,
    "priority": pl.Int32,
    "partial": pl.Boolean,
}

_METRICS_SCHEMA: dict[str, Any] = {
    "fund_ticker": pl.String,
    "as_of_date": pl.Date,
    "known_us": pl.Int64,
    "file_version": pl.Int32,
    "aum": pl.Float64,
    "currency": pl.String,
    "source_id": pl.String,
    "raw_file_sha256": pl.String,
}

_TARGET_SCHEMA: dict[str, Any] = {
    "fund_ticker": pl.String,
    "as_of_date": pl.Date,
    "file_version": pl.Int32,
    "source_id": pl.String,
    "weight": pl.Float64,
    "security_name": pl.String,
}

_AUM_SCHEMA: dict[str, Any] = {
    "fund_ticker": pl.String,
    "as_of_date": pl.Date,
    "aum": pl.Float64,
    "currency": pl.String,
}

_HOLDING_SCHEMA: dict[str, Any] = {
    "fund": pl.String,
    "as_of_date": pl.Date,
    "weight": pl.Float64,
    "aum": pl.Float64,
    "value": pl.Float64,
    "currency": pl.String,
    "source_id": pl.String,
    "source_kind": pl.String,
    "partial": pl.Boolean,
}

_NON_SECURITY_PREDICATE = (
    "security_id IS NOT NULL "
    "AND security_id NOT LIKE 'CASH:%' "
    "AND security_id NOT LIKE 'DERIV:%' "
    "AND lower(asset_class) NOT IN ('cash', 'fx', 'derivative')"
)

_CANDIDATE_COLUMNS = (
    "security_id",
    "security_name",
    "security_ticker",
    "exchange",
    "isin",
    "cusip",
)


class SecurityNotFoundError(KeyError):
    """Raised when no security in the database matches a query or id."""

    def __init__(self, query: str) -> None:
        self.query = query
        super().__init__(query)


class AmbiguousSecurityError(ValueError):
    """Raised when a ticker or normalized name matches several security ids."""

    def __init__(self, query: str, candidates: pl.DataFrame) -> None:
        self.query = query
        self.candidates = candidates
        ids = [str(value) for value in candidates["security_id"].to_list()]
        super().__init__(f"{query!r} matches {len(ids)} securities: {', '.join(ids)}")


def lookup_security(con: duckdb.DuckDBPyConnection, query: str) -> pl.DataFrame:
    """Find securities matching ``query`` without guessing between candidates.

    The lookup stages are tried in order and the first stage that matches wins:

    1. exact ``security_id`` (for example ``ISIN:CA600000AA15``);
    2. MIC-qualified exact ticker ``MIC:TICKER`` or ``TKR:MIC:TICKER``;
    3. bare exact ticker (case-insensitive), which may match several listings;
    4. exact normalized security name (via :func:`etfh.secmaster.names.normalize_name`).

    Cash, fx and derivative lines are not securities and never match. Returns
    one candidate row per distinct ``security_id`` sorted by ``security_id``,
    with a ``match`` column naming the stage; an empty frame when nothing
    matches.
    """
    text = query.strip()
    if not text:
        return _empty_candidates()

    exact = con.execute(
        f"""
        SELECT DISTINCT {", ".join(_CANDIDATE_COLUMNS)}
        FROM holdings
        WHERE security_id = ? AND {_NON_SECURITY_PREDICATE}
        """,
        [text],
    ).pl()
    if not exact.is_empty():
        return _finish_candidates(exact, "id")

    securities = con.execute(
        f"""
        SELECT DISTINCT {", ".join(_CANDIDATE_COLUMNS)}
        FROM holdings
        WHERE {_NON_SECURITY_PREDICATE}
        """
    ).pl()
    if securities.is_empty():
        return _empty_candidates()

    mic_ticker = _parse_mic_ticker(text)
    if mic_ticker is not None:
        mic, ticker = mic_ticker
        matched = securities.filter(
            (pl.col("exchange").str.to_uppercase() == mic)
            & (pl.col("security_ticker").str.to_uppercase() == ticker)
        )
        if not matched.is_empty():
            return _finish_candidates(matched, "mic_ticker")

    ticker_query = text.upper()
    by_ticker = securities.filter(
        pl.col("security_ticker").is_not_null()
        & (pl.col("security_ticker").str.to_uppercase() == ticker_query)
    )
    if not by_ticker.is_empty():
        return _finish_candidates(by_ticker, "ticker")

    query_kind = infer_kind(text)
    query_normalized = normalize_name(text, kind=query_kind)
    by_name: list[dict[str, object]] = []
    for row in securities.iter_rows(named=True):
        name = str(row["security_name"])
        if normalize_name(name, kind=infer_kind(name)) == query_normalized:
            by_name.append({**row, "match": "normalized_name"})
    if by_name:
        frame = pl.DataFrame(by_name, schema=_CANDIDATE_SCHEMA)
        return _finish_candidates(frame, "normalized_name")
    return _empty_candidates()


def resolve_security(con: duckdb.DuckDBPyConnection, query: str) -> str:
    """Return the unique ``security_id`` matching ``query``.

    Raises :class:`SecurityNotFoundError` when nothing matches and
    :class:`AmbiguousSecurityError` (carrying the candidate rows) when a bare
    ticker or normalized name matches more than one security.
    """
    candidates = lookup_security(con, query)
    if candidates.is_empty():
        raise SecurityNotFoundError(query)
    if candidates.height > 1:
        raise AmbiguousSecurityError(query, candidates)
    return str(candidates["security_id"][0])


def _parse_mic_ticker(query: str) -> tuple[str, str] | None:
    parts = [part.strip() for part in query.split(":")]
    if len(parts) == 3 and parts[0].upper() == "TKR":
        mic, ticker = parts[1].upper(), parts[2].upper()
    elif len(parts) == 2:
        mic, ticker = parts[0].upper(), parts[1].upper()
    else:
        return None
    if len(mic) != 4 or not mic.isalnum() or mic in {"ISIN", "CUSIP", "FIGI", "CASH", "DERIV"}:
        return None
    if not ticker:
        return None
    return mic, ticker


def _finish_candidates(frame: pl.DataFrame, match: str) -> pl.DataFrame:
    staged = frame.with_columns(pl.lit(match).alias("match")).select(list(_CANDIDATE_SCHEMA))
    return staged.sort(["security_id", "security_name", "match"]).unique(
        subset=["security_id"], keep="first", maintain_order=True
    )


def _empty_candidates() -> pl.DataFrame:
    return pl.DataFrame(schema=_CANDIDATE_SCHEMA)
