#!/usr/bin/env python3
"""Propose ETFs published by approved sources but absent from funds.csv.

For each approved daily source in ``config/sources.yaml`` the script reads the
issuer's own public fund list through :class:`etfh.http.PoliteClient` (terms
gate, robots rules and per-host rate limits apply), keeps ETFs that
``config/funds.csv`` does not track yet, and checks whether each candidate's
daily file URL resolves. With ``--qpd`` it instead reads each approved
quarterly-disclosure source's issuer listing (product pages, document listing
or fund index) and proposes every ETF it names. It writes a proposal CSV with
columns::

    ticker,issuer,name,asset_class,source_ids,exchange,params,reason

For daily discovery ``reason`` is ``file URL resolved: yes`` or
``file URL resolved: no``; for QPD discovery it is ``listed in issuer
disclosure listing: yes``. Mutual-fund series and delisted/inactive funds are
left out and listed in the run summary. The script never writes
``config/funds.csv``; adding funds is a separate reviewed change.
"""

from __future__ import annotations

import argparse
import sys
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from etfh.collect.universe import (
    DiscoveryResult,
    discover_qpd_universe,
    discover_universe,
    write_proposal_csv,
)
from etfh.http import PoliteClient
from etfh.registry import load_funds, load_sources

_TORONTO = ZoneInfo("America/Toronto")


def _parse_date(value: str) -> date:
    if value == "today":
        return datetime.now(_TORONTO).date()
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected YYYY-MM-DD or 'today', got {value!r}") from exc


def _print_report(result: DiscoveryResult, out: Path) -> None:
    for report in result.source_reports:
        if report.status == "ok":
            print(
                f"source={report.source_id} issuer={report.issuer} status=ok "
                f"candidates={report.proposed} resolved={report.resolved} "
                f"unresolved={report.unresolved} excluded={report.excluded}"
            )
        else:
            print(
                f"source={report.source_id} issuer={report.issuer} "
                f"status={report.status}: {report.message}"
            )
    for item in result.excluded:
        print(
            f"excluded issuer={item.issuer} ticker={item.ticker} name={item.name!r}: {item.reason}"
        )
    for row in result.rows:
        if not row.resolved:
            print(
                f"unresolved issuer={row.fund.issuer} ticker={row.fund.ticker} "
                f"url={row.file_url}: {row.detail}"
            )
    resolved = sum(1 for row in result.rows if row.resolved)
    print(
        f"wrote {len(result.rows)} proposals to {out} "
        f"(resolved={resolved}, unresolved={len(result.rows) - resolved}; "
        f"skipped {result.existing_skipped} already in funds.csv)"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Read each approved source's public fund list through PoliteClient "
            "and write a proposal CSV of ETFs not yet in funds.csv."
        )
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("config"),
        help="config directory holding sources.yaml and funds.csv (default: config)",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("universe_proposals.csv"),
        help="proposal CSV output path (default: universe_proposals.csv)",
    )
    parser.add_argument(
        "--date",
        type=_parse_date,
        default=datetime.now(_TORONTO).date(),
        help=(
            "date for BMO date-stamped file checks, YYYY-MM-DD or 'today' "
            "(default: today in America/Toronto)"
        ),
    )
    parser.add_argument(
        "--source",
        action="append",
        dest="sources",
        default=None,
        help="limit discovery to this approved source id (repeatable)",
    )
    parser.add_argument(
        "--qpd",
        action="store_true",
        help="discover quarterly-disclosure listings instead of daily holdings sources",
    )
    args = parser.parse_args(argv)
    sources = load_sources(args.config / "sources.yaml")
    funds = load_funds(args.config / "funds.csv", sources)
    only_sources = set(args.sources) if args.sources else None
    if only_sources is not None:
        unknown = sorted(only_sources - set(sources))
        if unknown:
            parser.error(f"unknown source id(s): {', '.join(unknown)}")
    with PoliteClient() as client:
        if args.qpd:
            result = discover_qpd_universe(
                client,
                sources,
                funds,
                only_sources=only_sources,
            )
        else:
            result = discover_universe(
                client,
                sources,
                funds,
                today=args.date,
                only_sources=only_sources,
            )
    write_proposal_csv(args.out, result.rows)
    _print_report(result, args.out)
    if not any(report.status == "ok" for report in result.source_reports):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
