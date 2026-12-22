"""The per-fund weekly ``trend`` points of the digest (schema v2)."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import pytest

from etfh.digest import build_digest, validate_digest
from tests._digest_helpers import DAY, cash, fund, holding, make_con, published, sources_registry

REGISTRY = sources_registry()
SECURITY = "ISIN:AA0000000001"


def _friday(weeks_ago: int) -> date:
    return DAY - timedelta(days=7 * weeks_ago)


def _snapshot(weeks_ago: int, weight: float, **kwargs: Any) -> list[dict[str, Any]]:
    """One weekly portfolio: a single security, the rest in cash."""
    day = _friday(weeks_ago)
    return [
        holding("TESTA", SECURITY, weight, as_of=day, **kwargs),
        cash("TESTA", round(1.0 - weight, 6), as_of=day, **kwargs),
    ]


def _build(rows: list[dict[str, Any]], week_end: date = DAY) -> dict[str, Any]:
    doc = build_digest(
        make_con(rows), week_end, public=True, sources=REGISTRY, funds=[fund("TESTA")]
    )
    validate_digest(doc)
    return doc


def _trend(rows: list[dict[str, Any]], week_end: date = DAY) -> list[dict[str, Any]]:
    return _build(rows, week_end)["funds"][0]["trend"]


def _ten_weeks() -> list[dict[str, Any]]:
    """Weight climbs one point a week for ten weeks, ending at 0.59."""
    return [row for ago in range(10) for row in _snapshot(ago, round(0.59 - ago / 100, 2))]


def test_the_series_is_the_last_eight_weeks_oldest_first() -> None:
    points = _trend(_ten_weeks())
    assert [point["week_end"] for point in points] == [
        _friday(ago).isoformat() for ago in range(7, -1, -1)
    ]
    assert [point["top10_weight"] for point in points] == pytest.approx(
        [0.52, 0.53, 0.54, 0.55, 0.56, 0.57, 0.58, 0.59]
    )
    assert [point["turnover"] for point in points] == pytest.approx([0.005] * 8)


def test_every_point_matches_the_digest_of_its_own_week() -> None:
    rows = _ten_weeks()
    for point in _trend(rows):
        entry = _build(rows, date.fromisoformat(point["week_end"]))["funds"][0]
        assert point["top10_weight"] == entry["top10_weight_end"]
        assert point["turnover"] == entry["turnover"]


def test_weeks_before_the_first_portfolio_are_left_out() -> None:
    rows = [*_snapshot(2, 0.5), *_snapshot(0, 0.6)]
    points = _trend(rows)
    assert [point["week_end"] for point in points] == [
        _friday(2).isoformat(),
        _friday(1).isoformat(),
        _friday(0).isoformat(),
    ]
    # Nothing new was published in the middle week.
    assert [point["top10_weight"] for point in points] == pytest.approx([0.5, 0.5, 0.6])
    assert [point["turnover"] for point in points] == pytest.approx([0.0, 0.0, 0.05])


def test_a_file_published_later_never_changes_earlier_points() -> None:
    base = [*_snapshot(2, 0.5), *_snapshot(1, 0.5), *_snapshot(0, 0.5)]
    # A correction of the oldest portfolio that only became known last week.
    late = _snapshot(2, 0.9, file_version=2, known_at=published(_friday(1)))
    before = _trend(base, _friday(2))
    after = _trend([*base, *late], _friday(2))
    assert before == after
    assert _trend([*base, *late])[0] == before[0]
