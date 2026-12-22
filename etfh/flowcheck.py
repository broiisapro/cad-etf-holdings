"""Sanity checks for fund metrics and flow estimates.

Flow estimates (``Δshares × NAV``, D67) and fund values are only as good as the
metrics they come from. :func:`flow_checks` inspects the fund-metrics history
that is visible as of a date and reports suspicious rows and pairs as warnings.
It never changes a metric, never excludes a file and never changes the flow
formula (D67).

As-of rule (D7, D30, D53): only versions whose ``known_at`` is strictly before
``cutoff_utc(asof)`` compete, one latest version per ``(fund, as_of_date)`` is
used (the same selection as :func:`etfh.analytics.metrics_asof`), and pairs are
formed only from dates inside that visible history. A republished version
therefore cannot change an earlier as-of result.

Checks, one warning per fund and date (and check):

- ``aum_identity`` — ``AUM`` must equal ``shares_outstanding × nav_per_unit``
  within tolerance. Relative tolerance :data:`AUM_IDENTITY_TOLERANCE` (0.5 %)
  of the larger of the two figures, with an absolute floor of
  :data:`ABSOLUTE_TOLERANCE` (1.0 currency unit) for rounding in small funds.
- ``shares_unit_scale`` — a diagnosed unit error: the ratio
  ``AUM / (shares × NAV)`` is within :data:`AUM_IDENTITY_TOLERANCE` of
  :data:`SHARE_UNIT_SCALE` (1000, shares reported in thousands while the AUM
  is in units) or of its reciprocal (shares reported in units where thousands
  were expected). This replaces ``aum_identity`` for that row, because the
  mismatch is already explained by the unit error.
- ``nav_jump`` — the NAV per unit moved more than :data:`NAV_JUMP_THRESHOLD`
  (20 %) between two consecutive reported dates for the fund. A normal daily
  move never trips it; a unit or decimal error almost always does.
- ``flow_residual`` — for consecutive dates with shares, NAV and AUM, compare
  the change in AUM with ``flow_estimate + prev_AUM × NAV return``. The
  residual must be within :data:`FLOW_RESIDUAL_TOLERANCE` (0.5 %) of the larger
  of the two AUM figures, with the same absolute floor. This is an identity on
  consistent metrics, so a failure points at an inconsistent AUM date (which
  usually also reports ``aum_identity``); it catches mixed dates and figures
  that drift from the published flow equation.
- ``stale_factsheet`` — the metrics row's stated ``as_of_date`` is more than
  :data:`STALE_AFTER_DAYS` (45 days) before the local date the version was
  fetched (``known_at`` in America/Toronto). Monthly factsheets normally lag
  by under a few weeks; a lag over 45 days means the issuer document is stale.

All findings are warnings; callers such as ``etfh qa`` count them without
changing the exit code or excluding any input.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

import duckdb
import polars as pl

from etfh.analytics import flows, metrics_asof
from etfh.asof import TORONTO

__all__ = [
    "ABSOLUTE_TOLERANCE",
    "AUM_IDENTITY_TOLERANCE",
    "FLOW_CHECK_COLUMNS",
    "FLOW_RESIDUAL_TOLERANCE",
    "NAV_JUMP_THRESHOLD",
    "SHARE_UNIT_SCALE",
    "STALE_AFTER_DAYS",
    "flow_checks",
]

#: Relative tolerance for AUM == shares x NAV (0.5 %).
AUM_IDENTITY_TOLERANCE = 0.005
#: Relative tolerance for the flow residual against max(AUM, prev AUM) (0.5 %).
FLOW_RESIDUAL_TOLERANCE = 0.005
#: Absolute floor in currency units for both tolerances (rounding in small funds).
ABSOLUTE_TOLERANCE = 1.0
#: A NAV move larger than this (absolute) between consecutive dates is a jump.
NAV_JUMP_THRESHOLD = 0.20
#: Ratio diagnosed as a shares-unit error (thousands vs units) when near this or 1/this.
SHARE_UNIT_SCALE = 1000.0
#: Days between a retained factsheet's as-of date and its fetch date before it is stale.
STALE_AFTER_DAYS = 45

_SEVERITY = "warning"

_SCHEMA: dict[str, Any] = {
    "fund_ticker": pl.String,
    "as_of_date": pl.Date,
    "prev_as_of_date": pl.Date,
    "source_id": pl.String,
    "check": pl.String,
    "severity": pl.String,
    "observed": pl.Float64,
    "expected": pl.Float64,
    "tolerance": pl.Float64,
    "detail": pl.String,
}

FLOW_CHECK_COLUMNS: tuple[str, ...] = tuple(_SCHEMA)


def flow_checks(
    con: duckdb.DuckDBPyConnection,
    asof: date,
    *,
    fund: str | None = None,
    start: date | None = None,
    end: date | None = None,
) -> pl.DataFrame:
    """Sanity findings for fund metrics visible on ``asof``.

    By default checks every fund in ``fund_metrics``; pass ``fund`` for one
    fund (raises :class:`etfh.analytics.FundNotFoundError` when it has no
    metrics rows at all, matching :func:`etfh.analytics.metrics_asof`).
    ``start``/``end`` restrict returned findings by the finding's
    ``as_of_date``; pair checks still use the previous visible date, which may
    fall before ``start``. Returns a frame with :data:`FLOW_CHECK_COLUMNS`,
    sorted by fund, as-of date, check, source and previous date, or a typed
    empty frame when nothing is flagged.
    """
    if start is not None and end is not None and start > end:
        raise ValueError("start must not be after end")
    if fund is not None:
        funds = [fund]
    else:
        try:
            rows = con.execute(
                "SELECT DISTINCT fund_ticker FROM fund_metrics ORDER BY fund_ticker"
            ).fetchall()
        except duckdb.Error:
            return _empty_frame()
        funds = [str(row[0]) for row in rows if row[0] is not None]
    findings: list[dict[str, Any]] = []
    for ticker in funds:
        history = metrics_asof(con, ticker, asof)
        if history.is_empty():
            continue
        findings.extend(_check_fund(con, ticker, history, asof))
    if not findings:
        return _empty_frame()
    frame = pl.DataFrame(findings, schema=_SCHEMA)
    if start is not None:
        frame = frame.filter(pl.col("as_of_date") >= start)
    if end is not None:
        frame = frame.filter(pl.col("as_of_date") <= end)
    if frame.is_empty():
        return _empty_frame()
    return frame.select(list(FLOW_CHECK_COLUMNS)).sort(
        ["fund_ticker", "as_of_date", "check", "source_id", "prev_as_of_date"]
    )


def _empty_frame() -> pl.DataFrame:
    return pl.DataFrame(schema=_SCHEMA)


def _check_fund(
    con: duckdb.DuckDBPyConnection,
    fund: str,
    history: pl.DataFrame,
    asof: date,
) -> list[dict[str, Any]]:
    records = list(history.iter_rows(named=True))
    findings: list[dict[str, Any]] = []
    for record in records:
        findings.extend(_check_row(fund, record))
    findings.extend(_check_nav_jumps(fund, records))
    findings.extend(_check_flow_residuals(con, fund, records, asof))
    return findings


def _check_row(fund: str, row: dict[str, Any]) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    as_of = row["as_of_date"]
    source_id = str(row["source_id"])
    nav = _as_float(row.get("nav_per_unit"))
    shares = _as_float(row.get("shares_outstanding"))
    aum = _as_float(row.get("aum"))
    if nav is not None and shares is not None and aum is not None and nav > 0 and shares >= 0:
        expected = shares * nav
        allowed = max(ABSOLUTE_TOLERANCE, AUM_IDENTITY_TOLERANCE * max(abs(aum), abs(expected)))
        if expected > 0:
            ratio = aum / expected
            if abs(ratio / SHARE_UNIT_SCALE - 1.0) <= AUM_IDENTITY_TOLERANCE:
                findings.append(
                    _finding(
                        fund,
                        as_of,
                        source_id,
                        "shares_unit_scale",
                        observed=ratio,
                        expected=1.0,
                        tolerance=AUM_IDENTITY_TOLERANCE,
                        detail=(
                            f"shares x NAV = {expected:.2f} but AUM = {aum:.2f} "
                            f"(ratio {ratio:.6g}); shares look like thousands of units"
                        ),
                    )
                )
            elif abs(ratio * SHARE_UNIT_SCALE - 1.0) <= AUM_IDENTITY_TOLERANCE:
                findings.append(
                    _finding(
                        fund,
                        as_of,
                        source_id,
                        "shares_unit_scale",
                        observed=ratio,
                        expected=1.0,
                        tolerance=AUM_IDENTITY_TOLERANCE,
                        detail=(
                            f"shares x NAV = {expected:.2f} but AUM = {aum:.2f} "
                            f"(ratio {ratio:.6g}); shares look 1000x too large "
                            "(units reported where thousands were expected)"
                        ),
                    )
                )
            elif abs(aum - expected) > allowed:
                findings.append(
                    _finding(
                        fund,
                        as_of,
                        source_id,
                        "aum_identity",
                        observed=aum,
                        expected=expected,
                        tolerance=allowed,
                        detail=(
                            f"AUM {aum:.2f} != shares x NAV {expected:.2f} "
                            f"(difference {aum - expected:+.2f} exceeds tolerance {allowed:.2f})"
                        ),
                    )
                )
        elif abs(aum - expected) > allowed:
            findings.append(
                _finding(
                    fund,
                    as_of,
                    source_id,
                    "aum_identity",
                    observed=aum,
                    expected=expected,
                    tolerance=allowed,
                    detail=(
                        f"AUM {aum:.2f} != shares x NAV {expected:.2f} "
                        f"(difference {aum - expected:+.2f} exceeds tolerance {allowed:.2f})"
                    ),
                )
            )
    known_day = _known_local_date(row.get("known_at"))
    if known_day is not None:
        stale = (known_day - as_of).days
        if stale > STALE_AFTER_DAYS:
            findings.append(
                _finding(
                    fund,
                    as_of,
                    source_id,
                    "stale_factsheet",
                    observed=float(stale),
                    expected=0.0,
                    tolerance=float(STALE_AFTER_DAYS),
                    detail=(
                        f"metrics as of {as_of.isoformat()} fetched {stale} days later "
                        f"on {known_day.isoformat()}; threshold {STALE_AFTER_DAYS} days"
                    ),
                )
            )
    return findings


def _check_nav_jumps(fund: str, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    for previous, current in zip(records, records[1:], strict=False):
        prev_nav = _as_float(previous.get("nav_per_unit"))
        nav = _as_float(current.get("nav_per_unit"))
        if prev_nav is None or nav is None or prev_nav <= 0:
            continue
        change = nav / prev_nav - 1.0
        if abs(change) > NAV_JUMP_THRESHOLD:
            prev_date = previous["as_of_date"]
            cur_date = current["as_of_date"]
            findings.append(
                _finding(
                    fund,
                    cur_date,
                    str(current["source_id"]),
                    "nav_jump",
                    observed=change,
                    expected=0.0,
                    tolerance=NAV_JUMP_THRESHOLD,
                    detail=(
                        f"NAV moved {prev_nav:.4f} -> {nav:.4f} ({change:+.2%}) "
                        f"between {prev_date.isoformat()} and {cur_date.isoformat()}; "
                        f"threshold +/-{NAV_JUMP_THRESHOLD:.0%}"
                    ),
                    prev_as_of=prev_date,
                )
            )
    return findings


def _check_flow_residuals(
    con: duckdb.DuckDBPyConnection,
    fund: str,
    records: list[dict[str, Any]],
    asof: date,
) -> list[dict[str, Any]]:
    if not records:
        return []
    by_date = {record["as_of_date"]: record for record in records}
    first = records[0]["as_of_date"]
    last = records[-1]["as_of_date"]
    flow_frame = flows(con, fund, first, last, asof=asof)
    findings: list[dict[str, Any]] = []
    for row in flow_frame.iter_rows(named=True):
        prev_date = row["prev_as_of_date"]
        if prev_date is None:
            continue
        cur_date = row["as_of_date"]
        current = by_date.get(cur_date)
        previous = by_date.get(prev_date)
        if current is None or previous is None:
            continue
        aum_t = _as_float(current.get("aum"))
        prev_aum = _as_float(previous.get("aum"))
        nav_t = _as_float(row.get("nav_per_unit"))
        prev_nav = _as_float(previous.get("nav_per_unit"))
        flow_estimate = _as_float(row.get("flow_estimate"))
        if (
            aum_t is None
            or prev_aum is None
            or nav_t is None
            or prev_nav is None
            or flow_estimate is None
            or prev_nav <= 0
        ):
            continue
        nav_return = nav_t / prev_nav - 1.0
        actual_change = aum_t - prev_aum
        expected_change = flow_estimate + prev_aum * nav_return
        residual = actual_change - expected_change
        tolerance = max(
            ABSOLUTE_TOLERANCE, FLOW_RESIDUAL_TOLERANCE * max(abs(aum_t), abs(prev_aum))
        )
        if abs(residual) > tolerance:
            findings.append(
                _finding(
                    fund,
                    cur_date,
                    str(current["source_id"]),
                    "flow_residual",
                    observed=residual,
                    expected=0.0,
                    tolerance=tolerance,
                    detail=(
                        f"AUM change {actual_change:+.2f} vs flow {flow_estimate:+.2f} + "
                        f"prev AUM x NAV return {prev_aum * nav_return:+.2f} = "
                        f"{expected_change:+.2f}; residual {residual:+.2f} exceeds "
                        f"tolerance {tolerance:.2f}"
                    ),
                    prev_as_of=prev_date,
                )
            )
    return findings


def _finding(
    fund: str,
    as_of_date: date,
    source_id: str,
    check: str,
    *,
    observed: float,
    expected: float,
    tolerance: float,
    detail: str,
    prev_as_of: date | None = None,
) -> dict[str, Any]:
    return {
        "fund_ticker": fund,
        "as_of_date": as_of_date,
        "prev_as_of_date": prev_as_of,
        "source_id": source_id,
        "check": check,
        "severity": _SEVERITY,
        "observed": observed,
        "expected": expected,
        "tolerance": tolerance,
        "detail": detail,
    }


def _as_float(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int | float):
        return float(value)
    return None


def _known_local_date(value: object) -> date | None:
    if isinstance(value, datetime):
        moment = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return moment.astimezone(TORONTO).date()
    if isinstance(value, date):
        return value
    return None
