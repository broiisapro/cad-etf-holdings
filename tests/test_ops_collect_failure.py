"""Collector regression test for issue #212: a blank factsheet is not stored.

BMO briefly served a blank template PDF (no stated date, no usable figures)
for a fund. Storing it left an unparseable raw file in the data repository and
made every later build fail QA, so the collector must reject it first.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from pathlib import Path

import httpx
import pytest

from etfh.collect.bmo_metrics import BmoMetricsCollector
from etfh.collect.registry import CollectError
from etfh.http import PoliteClient
from etfh.registry import Fund, Source, load_sources
from etfh.storage import RawStore
from tests._metrics_helpers import bmo_factsheet_pdf
from tests.conftest import FakeClock

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"
USER_AGENT = "cad-etf-holdings-tests (https://example.com)"


def _bmo_source() -> Source:
    return load_sources(CONFIG_DIR / "sources.yaml")["bmo_metrics"]


def _fund() -> Fund:
    return Fund.model_validate(
        {
            "ticker": "BMLK",
            "issuer": "bmo",
            "name": "BMO Lookalike Index ETF",
            "asset_class": "equity",
            "source_ids": ("bmo_metrics",),
        }
    )


def _client(
    handler: Callable[[httpx.Request], httpx.Response],
    fake_clock: FakeClock,
) -> PoliteClient:
    return PoliteClient(
        user_agent=USER_AGENT,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        clock=fake_clock.time,
        sleep=fake_clock.sleep,
    )


def test_blank_bmo_factsheet_template_is_rejected_without_storing(
    tmp_path: Path, fake_clock: FakeClock
) -> None:
    """The placeholder BMO served has no date or figures; it must not be stored."""
    blank = bmo_factsheet_pdf(
        tmp_path / "template",
        lines=[
            "DATA AS OF",
            "Why invest in ?",
            "Fund Details",
            "Net Assets (MM) —",
            "Shares Outstanding —",
        ],
    )
    pdf_bytes = blank.read_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(
            200,
            content=pdf_bytes,
            headers={"content-type": "application/pdf", "etag": '"blank"'},
        )

    store = RawStore(tmp_path / "raw")
    collector = BmoMetricsCollector()
    collector.source = _bmo_source()
    with (
        _client(handler, fake_clock) as client,
        pytest.raises(CollectError, match="unusable factsheet"),
    ):
        collector.fetch(_fund(), date(2026, 12, 8), client, store)
    assert list(store.iter_raw()) == []
