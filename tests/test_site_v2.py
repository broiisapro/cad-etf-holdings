"""The static site for ``schema_version`` 2 digests, alongside version 1 ones.

``tests/fixtures/digest_v2/`` is one hand-written demo week with a full, a short
and a single-point trend, a non-disclosing fund and a counts-only ownership row;
``index.html`` next to it is the golden rendering of that week.
"""

from __future__ import annotations

import copy
import json
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import pytest

from etfh.digest import build_digest, validate_digest
from etfh.site import render_site
from etfh.site.style import STYLESHEET
from tests._digest_helpers import (
    DAY,
    WEEK_START,
    fund,
    holding,
    make_con,
    source,
    sources_registry,
)
from tests.test_site import load_digests, parse_table, table_slice

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "digest_v2"
V2_WEEK = "2026-11-06"


def _document() -> dict[str, Any]:
    return json.loads((FIXTURE_DIR / f"{V2_WEEK}.json").read_text(encoding="utf-8"))


def _render(digests: list[dict[str, Any]], out: Path, name: str = "index.html") -> str:
    render_site(digests, out)
    return (out / name).read_text(encoding="utf-8")


def _sparklines(page: str) -> list[ET.Element]:
    pieces = page.split("<svg ")[1:]
    return [ET.fromstring("<svg " + piece.split("</svg>")[0] + "</svg>") for piece in pieces]


def test_the_fixture_is_a_valid_version_2_document() -> None:
    validate_digest(_document())


def test_index_snapshot_for_the_version_2_fixture(tmp_path: Path) -> None:
    golden = (FIXTURE_DIR / "index.html").read_text(encoding="utf-8")
    assert _render([_document()], tmp_path) == golden


def test_each_fund_has_two_labelled_sparklines(tmp_path: Path) -> None:
    page = _render([_document()], tmp_path)
    charts = _sparklines(page)
    assert len(charts) == 6
    for chart in charts:
        assert chart.get("role") == "img"
        title = chart.find("title")
        assert title is not None and title.text == chart.get("aria-label")
    assert [chart.get("aria-label") for chart in charts] == [
        "Top-10 weight for RLEQ over 3 weeks: 31.00% to 30.50%",
        "Turnover for RLEQ over 3 weeks: 0.00% to 1.50%",
        "Top-10 weight for SYNA over 8 weeks: 40.00% to 44.50%",
        "Turnover for SYNA over 8 weeks: 1.00% to 2.70%",
        "Top-10 weight for SYNB: 52.00% (1 week)",
        "Turnover for SYNB: 0.00% (1 week)",
    ]
    assert "<script" not in page


def test_sparklines_stay_inside_the_box_and_end_on_the_week(tmp_path: Path) -> None:
    charts = _sparklines(_render([_document()], tmp_path))
    for chart in charts:
        width, height = (float(value) for value in chart.get("viewBox", "").split()[2:])
        dot = chart.find("circle")
        assert dot is not None
        assert float(dot.get("cx", "0")) == width - 2
        line = chart.find("polyline")
        if line is None:
            continue
        for pair in line.get("points", "").split():
            x, y = (float(value) for value in pair.split(","))
            assert 0 <= x <= width and 0 <= y <= height


def test_sparkline_colours_follow_the_light_and_dark_tokens() -> None:
    assert "stroke: var(--accent);" in STYLESHEET
    assert "fill: none;" in STYLESHEET
    assert STYLESHEET.count("--accent:") == 2
    assert "prefers-color-scheme: dark" in STYLESHEET


def test_ownership_table_lists_names_only_where_disclosed(tmp_path: Path) -> None:
    page = _render([_document()], tmp_path)
    table = parse_table(page, "ownership-securities")
    assert table.rows[1:] == [
        ["Undisclosed security", "\u2014", "2", "2", "0"],
        ["Arctic Aluminum Corp.", "TKR:XTSE:AA", "1", "2", "+1"],
        ["Cascade Copper Ltd.", "TKR:XTSE:CC", "2", "1", "-1"],
    ]
    assert table.caption == f"Most widely held securities, week ending {V2_WEEK}"
    assert 'scope="row"' in table_slice(page, "ownership-securities")


def test_a_name_on_a_counts_only_row_is_never_published(tmp_path: Path) -> None:
    document = _document()
    row = document["ownership"]["securities"][0]
    row["security_id"] = "ISIN:CA0000000001"
    row["security_name"] = "Confidential Cobalt Corp."
    render_site([document], tmp_path)
    for path in tmp_path.rglob("*"):
        if path.is_file():
            text = path.read_text(encoding="utf-8")
            assert "Confidential Cobalt Corp." not in text, path
            assert "ISIN:CA0000000001" not in text, path
    stored = json.loads((tmp_path / "data" / f"{V2_WEEK}.json").read_text(encoding="utf-8"))
    assert stored == _document()


def test_version_1_and_2_weeks_render_side_by_side(tmp_path: Path) -> None:
    render_site([*load_digests(), _document()], tmp_path)
    old = (tmp_path / "weeks" / "2026-10-30.html").read_text(encoding="utf-8")
    new = (tmp_path / "weeks" / f"{V2_WEEK}.html").read_text(encoding="utf-8")
    assert "<svg" not in old and 'id="ownership"' not in old
    assert "<svg" in new and 'id="ownership"' in new
    stored = json.loads((tmp_path / "data" / "2026-10-30.json").read_text(encoding="utf-8"))
    assert stored["schema_version"] == 1 and "ownership" not in stored


def test_an_empty_ownership_list_says_so(tmp_path: Path) -> None:
    document = _document()
    document["ownership"]["securities"] = []
    page = _render([document], tmp_path)
    assert "No identified securities are held this week." in page
    assert 'id="ownership-securities"' not in page


@pytest.mark.parametrize(
    ("path", "value", "fragment"),
    [
        (("ownership",), [], "ownership"),
        (("ownership", "securities", 0, "n_funds_end"), "2", "n_funds_end"),
        (("ownership", "securities", 1, "security_name"), None, "security_name"),
        (("funds", 0, "trend"), None, "trend"),
        (("funds", 0, "trend", 0, "turnover"), None, "turnover"),
    ],
)
def test_rejects_malformed_version_2_fields(
    path: tuple[str | int, ...], value: object, fragment: str, tmp_path: Path
) -> None:
    document = copy.deepcopy(_document())
    target: Any = document
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    with pytest.raises(ValueError, match=fragment):
        render_site([document], tmp_path)


def test_no_closed_security_reaches_any_file_of_a_public_site(tmp_path: Path) -> None:
    """End to end: build from the tables, render, then read every byte written."""
    registry = sources_registry(source("broker_daily", issuer="bmo"))
    secrets = {"ISIN:RE0000000001": "Confidential Holdings Incorporated"}
    secrets["ISIN:RE0000000002"] = "Private Placement Partners"
    rows = [
        holding("REAL", security_id, weight, as_of=day, source_id="broker_daily", name=name)
        for day, weight in ((WEEK_START, 0.3), (DAY, 0.4))
        for security_id, name in secrets.items()
    ]
    funds = [fund("REAL", issuer="bmo", source_ids=("broker_daily",))]
    document = build_digest(make_con(rows), DAY, public=True, sources=registry, funds=funds)
    validate_digest(document)

    render_site([document], tmp_path)

    written = [path for path in tmp_path.rglob("*") if path.is_file()]
    assert len(written) > 4
    for path in written:
        text = path.read_text(encoding="utf-8")
        for security_id, name in secrets.items():
            assert security_id not in text, path
            assert name not in text, path
    index = (tmp_path / "index.html").read_text(encoding="utf-8")
    assert index.count("Undisclosed security") == 2
