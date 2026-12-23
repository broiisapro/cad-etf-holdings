"""Top securities by the number of tracked funds holding them (schema v2).

``ownership_section`` counts, for each identified security, how many of the
digest's funds held it in the portfolio their week starts from and in the one it
ends on. The two portfolios are exactly the snapshots the fund's own adds, drops
and turnover are computed from, so the change in ownership is a change in
holdings and never a change in coverage: a fund tracked for the first time this
week does not count as a new owner of everything it holds.

The caller passes current funds only: one whose portfolio is stale at the week
end is left out of both counts, so it is neither a present owner nor a sudden
seller of everything it held.

Securities are ranked by the number of funds holding them at the week end, then
at the week start, then by identifier. Funds are matched on ``security_id``
only; unmatched rows never count, because they are never merged across funds
(D8, D54). Non-security rows (cash, fx, derivatives) and short positions never
count, and duplicate lines for one security inside one fund count once.

D79: a security's identifier and name are published only when every fund holding
it at either end discloses securities (synthetic funds, a source with
``redistribution_allowed: true``, or an internal document). If any holder does
not, the row carries counts only, and its place among rows with equal counts
does not depend on the hidden identifier.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import polars as pl

from etfh.digest.compare import security_positions

__all__ = ["FundOwnership", "ownership_section"]


@dataclass(frozen=True)
class FundOwnership:
    """One tracked fund's inputs to the ownership count.

    ``start_rows`` and ``end_rows`` are the rows of the two snapshots the fund's
    weekly comparison uses; for a fund that was stale at the week start both are
    the week-end rows, because weeks of missed changes are not this week's.
    ``disclosed`` is the fund's D79 decision.
    """

    ticker: str
    disclosed: bool
    start_rows: pl.DataFrame
    end_rows: pl.DataFrame


def ownership_section(funds: Sequence[FundOwnership], *, top_n: int = 10) -> dict[str, Any]:
    """Return the digest's ``ownership`` object for ``funds``.

    Rows are ordered by ``n_funds_end`` descending, ``n_funds_start``
    descending, then disclosed rows by identifier ahead of counts-only rows, and
    capped at ``top_n``.
    """
    if top_n < 1:
        raise ValueError(f"top_n must be a positive integer, got {top_n}")
    start_holders: dict[str, set[str]] = {}
    end_holders: dict[str, set[str]] = {}
    names_start: dict[str, set[str]] = {}
    names_end: dict[str, set[str]] = {}
    for fund in funds:
        _collect(fund.ticker, fund.start_rows, start_holders, names_start)
        _collect(fund.ticker, fund.end_rows, end_holders, names_end)
    hidden = {fund.ticker for fund in funds if not fund.disclosed}

    ranked: list[tuple[tuple[int, int, bool, str], dict[str, Any]]] = []
    for identifier in set(start_holders) | set(end_holders):
        start = start_holders.get(identifier, set())
        end = end_holders.get(identifier, set())
        disclosed = hidden.isdisjoint(start | end)
        row = {
            "securities_disclosed": disclosed,
            "security_id": identifier if disclosed else None,
            "security_name": _name(identifier, names_end, names_start) if disclosed else None,
            "n_funds_start": len(start),
            "n_funds_end": len(end),
            "delta": len(end) - len(start),
        }
        # Counts-only rows with equal counts are identical, so leaving the
        # identifier out of their key keeps the output deterministic.
        key = (-len(end), -len(start), not disclosed, identifier if disclosed else "")
        ranked.append((key, row))
    ranked.sort(key=lambda item: item[0])
    return {"securities": [row for _, row in ranked[:top_n]]}


def _collect(
    ticker: str,
    rows: pl.DataFrame,
    holders: dict[str, set[str]],
    names: dict[str, set[str]],
) -> None:
    for position in security_positions(rows).iter_rows(named=True):
        identifier = str(position["security_id"])
        holders.setdefault(identifier, set()).add(ticker)
        name = position["security_name"]
        if name:
            names.setdefault(identifier, set()).add(str(name))


def _name(
    identifier: str,
    names_end: dict[str, set[str]],
    names_start: dict[str, set[str]],
) -> str:
    """The end snapshots' name when the security is still held, else the start's."""
    candidates = names_end.get(identifier) or names_start.get(identifier)
    return min(candidates) if candidates else identifier
