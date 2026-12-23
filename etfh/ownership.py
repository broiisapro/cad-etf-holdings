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
  never adds them to the complete daily totals;
- a fund whose selected portfolio is stale on ``asof``
  (:func:`etfh.analytics.is_stale`) is not a current owner. ``owners`` leaves it
  out unless ``include_stale=True``, which returns it flagged ``stale=True``;
  ``ownership_history`` leaves it out of every total and names it in
  ``stale_funds``. Staleness is judged on each row's own as-of date, so a fund
  that was current then still counts (D7).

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

from datetime import date, timedelta
from typing import Any

import duckdb
import polars as pl

from etfh.analytics import oldest_current_date
from etfh.asof import cutoff_utc
from etfh.secmaster.names import infer_kind, normalize_name
from etfh.types import FileFormat, SourceKind

__all__ = [
    "OWNERS_COLUMNS",
    "OWNERSHIP_HISTORY_COLUMNS",
    "SECURITY_CANDIDATE_COLUMNS",
    "AmbiguousSecurityError",
    "SecurityNotFoundError",
    "lookup_security",
    "owners",
    "ownership_history",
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
    "stale": pl.Boolean,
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
    "stale_funds": pl.List(pl.String),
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
    "stale": pl.Boolean,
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


def owners(
    con: duckdb.DuckDBPyConnection,
    security_id: str,
    asof: date,
    *,
    include_partial: bool = False,
    include_stale: bool = False,
) -> pl.DataFrame:
    """Funds holding ``security_id`` as known on ``asof``.

    Returns one row per owning fund with columns ``fund``, ``asof`` (the query
    date), ``as_of_date`` (the selected portfolio date), ``security_id``,
    ``weight`` (fraction, duplicate lines summed), ``aum``, ``value``,
    ``currency``, ``source_id``, ``source_kind`` (``daily`` or ``quarterly``),
    ``partial`` and ``stale``. Rows are sorted by weight descending, then fund.

    By default only complete/daily selections are returned. With
    ``include_partial=True`` quarterly disclosures and ``partial_list`` daily
    files are also returned, flagged ``partial=True`` in the same frame.

    A fund whose last known portfolio is stale on ``asof`` is left out by
    default, so counting or summing the rows never treats an old portfolio as
    current. With ``include_stale=True`` it is returned flagged ``stale=True``,
    for callers that name it next to the totals.

    Raises :class:`SecurityNotFoundError` when ``security_id`` never appears in
    the holdings table; returns an empty owners frame when it exists in the
    database but no visible fund holds it on ``asof``.
    """
    _require_security(con, security_id)
    versions = _load_versions(con)
    selected = _select_versions(versions, asof)
    if not include_partial:
        selected = selected.filter(~pl.col("partial"))
    if not include_stale:
        selected = selected.filter(~pl.col("stale"))
    target = _load_target(con, security_id)
    aum = _aum_asof(_load_metrics(con), asof)
    held = _holdings_for_selection(selected, target, aum)
    if held.is_empty():
        return pl.DataFrame(schema=_OWNERS_SCHEMA)
    result = (
        held.with_columns(
            pl.lit(asof, dtype=pl.Date).alias("asof"),
            pl.lit(security_id).alias("security_id"),
        )
        .select(list(OWNERS_COLUMNS))
        .sort(["weight", "fund"], descending=[True, False])
    )
    return result


def ownership_history(
    con: duckdb.DuckDBPyConnection,
    security_id: str,
    start: date,
    end: date,
    *,
    include_partial: bool = False,
    include_stale: bool = False,
) -> pl.DataFrame:
    """Daily ownership summary for ``security_id`` over ``[start, end]``.

    One row per calendar as-of date in the range. Each row is computed with
    the as-of rule for that date (a weekend as-of date repeats the latest
    version known by then, never a future one) and has columns ``asof``,
    ``n_funds``, ``total_weight``, ``total_value``, ``n_funds_with_value``,
    ``n_partial_funds``, ``partial_weight``, ``partial_value``,
    ``n_partial_funds_with_value`` and ``stale_funds``.

    ``n_funds``/``total_weight``/``total_value`` never include partial lists.
    With ``include_partial=True`` partial funds are summarised separately in
    the ``partial_*`` columns and are still not mixed into the daily totals.

    ``stale_funds`` names, sorted, the funds whose last known portfolio holds the
    security but is stale on that date (partial lists only with
    ``include_partial=True``). They are left out of every count and sum unless
    ``include_stale=True``.

    Raises :class:`SecurityNotFoundError` when ``security_id`` never appears in
    the holdings table and ``ValueError`` when ``start > end``.
    """
    if start > end:
        raise ValueError("start must not be after end")
    _require_security(con, security_id)
    versions = _load_versions(con)
    target = _load_target(con, security_id)
    metrics = _load_metrics(con)
    rows: list[dict[str, object]] = []
    day = start
    while day <= end:
        selected = _select_versions(versions, day)
        if not include_partial:
            selected = selected.filter(~pl.col("partial"))
        held = _holdings_for_selection(selected, target, _aum_asof(metrics, day))
        counted = held if include_stale else held.filter(~pl.col("stale"))
        row: dict[str, object] = {"asof": day}
        row.update(_daily_totals(counted.filter(~pl.col("partial"))))
        row.update(_partial_totals(counted.filter(pl.col("partial"))))
        row["stale_funds"] = held.filter(pl.col("stale"))["fund"].sort().to_list()
        rows.append(row)
        day += timedelta(days=1)
    return pl.DataFrame(rows, schema=_HISTORY_SCHEMA)


def _require_security(con: duckdb.DuckDBPyConnection, security_id: str) -> None:
    row = con.execute(
        "SELECT 1 FROM holdings WHERE security_id = ? LIMIT 1", [security_id]
    ).fetchone()
    if row is None:
        raise SecurityNotFoundError(security_id)


def _load_versions(con: duckdb.DuckDBPyConnection) -> pl.DataFrame:
    partial_shas = _partial_list_shas(con)
    frame = con.execute(
        """
        SELECT DISTINCT h.fund_ticker, h.as_of_date, h.file_version, h.source_id,
               h.raw_file_sha256, epoch_us(h.known_at) AS known_us,
               COALESCE(s.kind, '') AS kind, COALESCE(s.format, '') AS format
        FROM holdings h
        LEFT JOIN sources s ON s.source_id = h.source_id
        """
    ).pl()
    if frame.is_empty():
        return pl.DataFrame(schema=_VERSION_SCHEMA)
    quarterly = (pl.col("kind") == SourceKind.quarterly_disclosure.value) | (
        (pl.col("kind") == SourceKind.synthetic.value) & (pl.col("format") == FileFormat.pdf.value)
    )
    partial_sha = pl.col("raw_file_sha256").is_in(partial_shas) if partial_shas else pl.lit(False)
    return frame.with_columns(
        pl.when(quarterly)
        .then(pl.lit("quarterly"))
        .otherwise(pl.lit("daily"))
        .alias("source_kind"),
        pl.when(quarterly)
        .then(pl.lit(1, dtype=pl.Int32))
        .otherwise(pl.lit(0, dtype=pl.Int32))
        .alias("priority"),
    ).with_columns(
        ((pl.col("priority") == 1) | partial_sha).alias("partial"),
    )


def _partial_list_shas(con: duckdb.DuckDBPyConnection) -> list[str]:
    try:
        frame = con.execute(
            'SELECT DISTINCT raw_file_sha256 FROM qa_events WHERE "check" = ?',
            ["partial_list"],
        ).pl()
    except duckdb.CatalogException:
        return []
    return sorted(str(sha) for sha in frame["raw_file_sha256"].to_list())


def _cutoff_us(asof: date) -> int:
    return int(cutoff_utc(asof).timestamp()) * 1_000_000


def _select_versions(versions: pl.DataFrame, asof: date) -> pl.DataFrame:
    """The version each fund had known by ``asof``, flagged ``stale`` when too old."""
    oldest = (
        pl.when(pl.col("source_kind") == "quarterly")
        .then(pl.lit(oldest_current_date(asof, quarterly=True)))
        .otherwise(pl.lit(oldest_current_date(asof)))
    )
    visible = versions.filter(pl.col("known_us") < _cutoff_us(asof)).with_columns(
        (pl.col("as_of_date") < oldest).alias("stale")
    )
    return visible.sort(
        ["fund_ticker", "priority", "as_of_date", "file_version", "source_id", "raw_file_sha256"],
        descending=[False, False, True, True, False, False],
    ).unique(subset=["fund_ticker"], keep="first", maintain_order=True)


def _load_target(con: duckdb.DuckDBPyConnection, security_id: str) -> pl.DataFrame:
    rows = con.execute(
        """
        SELECT fund_ticker, as_of_date, file_version, source_id, weight, security_name
        FROM holdings
        WHERE security_id = ?
        """,
        [security_id],
    ).pl()
    if rows.is_empty():
        return pl.DataFrame(schema=_TARGET_SCHEMA)
    return rows.group_by(["fund_ticker", "as_of_date", "file_version", "source_id"]).agg(
        pl.col("weight").sum().alias("weight"),
        pl.col("security_name").sort().first().alias("security_name"),
    )


def _load_metrics(con: duckdb.DuckDBPyConnection) -> pl.DataFrame:
    try:
        return con.execute(
            """
            SELECT fund_ticker, as_of_date, epoch_us(known_at) AS known_us,
                   file_version, aum, currency, source_id, raw_file_sha256
            FROM fund_metrics
            """
        ).pl()
    except duckdb.CatalogException:
        return pl.DataFrame(schema=_METRICS_SCHEMA)


def _aum_asof(metrics: pl.DataFrame, asof: date) -> pl.DataFrame:
    if metrics.is_empty():
        return pl.DataFrame(schema=_AUM_SCHEMA)
    visible = metrics.filter(pl.col("known_us") < _cutoff_us(asof))
    if visible.is_empty():
        return pl.DataFrame(schema=_AUM_SCHEMA)
    latest = (
        visible.sort(
            [
                "fund_ticker",
                "as_of_date",
                "known_us",
                "file_version",
                "source_id",
                "raw_file_sha256",
            ],
            descending=[False, False, True, True, False, False],
        )
        .unique(subset=["fund_ticker", "as_of_date"], keep="first", maintain_order=True)
        .select("fund_ticker", "as_of_date", "aum", "currency")
    )
    return latest


def _holdings_for_selection(
    selected: pl.DataFrame,
    target: pl.DataFrame,
    aum: pl.DataFrame,
) -> pl.DataFrame:
    if selected.is_empty() or target.is_empty():
        return pl.DataFrame(schema=_HOLDING_SCHEMA)
    joined = selected.select(
        "fund_ticker",
        "as_of_date",
        "file_version",
        "source_id",
        "source_kind",
        "partial",
        "stale",
    ).join(
        target.select("fund_ticker", "as_of_date", "file_version", "source_id", "weight"),
        on=["fund_ticker", "as_of_date", "file_version", "source_id"],
        how="inner",
    )
    if joined.is_empty():
        return pl.DataFrame(schema=_HOLDING_SCHEMA)
    joined = joined.join(aum, on=["fund_ticker", "as_of_date"], how="left")
    return joined.select(
        pl.col("fund_ticker").alias("fund"),
        "as_of_date",
        "weight",
        pl.col("aum").cast(pl.Float64),
        pl.when(pl.col("aum").is_not_null())
        .then(pl.col("weight") * pl.col("aum"))
        .otherwise(pl.lit(None, dtype=pl.Float64))
        .alias("value"),
        pl.col("currency").cast(pl.String),
        "source_id",
        "source_kind",
        "partial",
        "stale",
    )


def _totals(frame: pl.DataFrame) -> tuple[int, float, float | None, int]:
    n_funds = frame.height
    if n_funds == 0:
        return 0, 0.0, 0.0, 0
    weights = [float(value) for value in frame["weight"].to_list()]
    values = [value for value in frame["value"].to_list() if value is not None]
    total_value = sum(float(value) for value in values) if values else None
    return n_funds, sum(weights), total_value, len(values)


def _daily_totals(frame: pl.DataFrame) -> dict[str, object]:
    n_funds, total_weight, total_value, n_with_value = _totals(frame)
    return {
        "n_funds": n_funds,
        "total_weight": total_weight,
        "total_value": total_value,
        "n_funds_with_value": n_with_value,
    }


def _partial_totals(frame: pl.DataFrame) -> dict[str, object]:
    n_funds, partial_weight, partial_value, n_with_value = _totals(frame)
    return {
        "n_partial_funds": n_funds,
        "partial_weight": partial_weight,
        "partial_value": partial_value,
        "n_partial_funds_with_value": n_with_value,
    }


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
