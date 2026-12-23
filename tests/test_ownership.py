"""Tests for point-in-time security ownership (issue #210)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from etfh import ownership
from etfh.asof import cutoff_utc
from etfh.ownership import (
    OWNERS_COLUMNS,
    OWNERSHIP_HISTORY_COLUMNS,
    SecurityNotFoundError,
)
from tests._analytics_helpers import AS_OF, holding, make_con, metric

_KNOWN = datetime(2026, 10, 30, 22, tzinfo=UTC)
_KNOWN_LATER = datetime(2026, 11, 3, 12, tzinfo=UTC)


def test_owners_returns_sorted_weights_and_values_from_same_date_aum() -> None:
    con = make_con(
        rows=[
            holding("AFUND", "ISIN:A", 0.20),
            holding("AFUND", "ISIN:B", 0.80),
            holding("BFUND", "ISIN:A", 0.50),
            holding("CFUND", "ISIN:A", 0.10),
        ],
        metrics=[
            metric("AFUND", AS_OF, nav=10.0, shares=100_000.0, aum=1_000_000.0),
            metric("BFUND", AS_OF, nav=20.0, shares=100_000.0, aum=2_000_000.0),
        ],
    )
    frame = ownership.owners(con, "ISIN:A", AS_OF)
    assert frame.columns == list(OWNERS_COLUMNS)
    assert frame["fund"].to_list() == ["BFUND", "AFUND", "CFUND"]
    assert frame["weight"].to_list() == pytest.approx([0.50, 0.20, 0.10])
    assert frame["aum"].to_list() == pytest.approx([2_000_000.0, 1_000_000.0, None])
    assert frame["value"].to_list() == pytest.approx([1_000_000.0, 200_000.0, None])
    assert frame["currency"].to_list() == ["CAD", "CAD", None]
    assert frame["source_kind"].to_list() == ["daily", "daily", "daily"]
    assert frame["partial"].to_list() == [False, False, False]
    assert frame["asof"].to_list() == [AS_OF, AS_OF, AS_OF]
    assert frame["as_of_date"].to_list() == [AS_OF, AS_OF, AS_OF]
    assert frame["security_id"].to_list() == ["ISIN:A"] * 3


def test_owners_sums_duplicate_lines_for_one_security() -> None:
    con = make_con(
        rows=[
            holding("AFUND", "ISIN:A", 0.20, name="Alpha Class A"),
            holding("AFUND", "ISIN:A", 0.10, name="Alpha Class B"),
        ]
    )
    frame = ownership.owners(con, "ISIN:A", AS_OF)
    assert frame.height == 1
    assert frame["weight"].item() == pytest.approx(0.30)


def test_republished_holdings_known_later_do_not_change_an_earlier_asof() -> None:
    con = make_con(
        rows=[
            holding(
                "AFUND",
                "ISIN:A",
                0.20,
                as_of=AS_OF,
                known_at=_KNOWN,
                file_version=1,
            ),
            holding(
                "AFUND",
                "ISIN:A",
                0.70,
                as_of=AS_OF,
                known_at=_KNOWN_LATER,
                file_version=2,
            ),
            holding(
                "BFUND",
                "ISIN:A",
                0.40,
                as_of=date(2026, 11, 2),
                known_at=_KNOWN_LATER,
            ),
        ]
    )
    earlier = ownership.owners(con, "ISIN:A", AS_OF)
    assert earlier["fund"].to_list() == ["AFUND"]
    assert earlier["weight"].to_list() == pytest.approx([0.20])
    later = ownership.owners(con, "ISIN:A", date(2026, 11, 3))
    assert later["fund"].to_list() == ["AFUND", "BFUND"]
    assert later["weight"].to_list() == pytest.approx([0.70, 0.40])


def test_republished_metrics_known_later_do_not_change_an_earlier_asof() -> None:
    con = make_con(
        rows=[holding("AFUND", "ISIN:A", 0.50, known_at=_KNOWN)],
        metrics=[
            metric(
                "AFUND",
                AS_OF,
                nav=10.0,
                shares=10.0,
                aum=100.0,
                known_at=_KNOWN,
                file_version=1,
            ),
            metric(
                "AFUND",
                AS_OF,
                nav=10.0,
                shares=20.0,
                aum=200.0,
                known_at=_KNOWN_LATER,
                file_version=2,
            ),
        ],
    )
    earlier = ownership.owners(con, "ISIN:A", AS_OF)
    assert earlier["aum"].to_list() == pytest.approx([100.0])
    assert earlier["value"].to_list() == pytest.approx([50.0])
    later = ownership.owners(con, "ISIN:A", date(2026, 11, 3))
    assert later["aum"].to_list() == pytest.approx([200.0])
    assert later["value"].to_list() == pytest.approx([100.0])


def test_aum_from_another_date_or_known_later_stays_unknown() -> None:
    con = make_con(
        rows=[holding("AFUND", "ISIN:A", 0.25, known_at=_KNOWN)],
        metrics=[
            metric("AFUND", date(2026, 10, 29), nav=10.0, shares=10.0, aum=100.0),
            metric(
                "AFUND",
                AS_OF,
                nav=10.0,
                shares=10.0,
                aum=400.0,
                known_at=_KNOWN_LATER,
            ),
        ],
    )
    frame = ownership.owners(con, "ISIN:A", AS_OF)
    assert frame["value"].to_list() == [None]
    assert frame["aum"].to_list() == [None]


def test_version_known_exactly_at_the_cutoff_is_excluded() -> None:
    cutoff = cutoff_utc(AS_OF)
    con = make_con(
        rows=[
            holding(
                "AFUND",
                "ISIN:A",
                0.5,
                as_of=date(2026, 10, 29),
                known_at=cutoff - timedelta(seconds=1),
                file_version=1,
            ),
            holding(
                "AFUND",
                "ISIN:A",
                0.9,
                as_of=AS_OF,
                known_at=cutoff,
                file_version=1,
            ),
        ]
    )
    frame = ownership.owners(con, "ISIN:A", AS_OF)
    assert frame["as_of_date"].to_list() == [date(2026, 10, 29)]
    assert frame["weight"].to_list() == pytest.approx([0.5])


def test_a_leveraged_position_is_worth_more_than_the_fund() -> None:
    con = make_con(
        rows=[holding("LEVA", "ISIN:A", 1.25)],
        metrics=[metric("LEVA", AS_OF, nav=10.0, shares=100_000.0, aum=1_000_000.0)],
    )
    frame = ownership.owners(con, "ISIN:A", AS_OF)
    assert frame["weight"].to_list() == pytest.approx([1.25])
    assert frame["value"].to_list() == pytest.approx([1_250_000.0])


def test_partial_lists_are_excluded_by_default_and_flagged_when_included() -> None:
    partial_sha = "b" * 64
    partial_daily = holding("DFUND", "ISIN:A", 0.30)
    partial_daily["raw_file_sha256"] = partial_sha
    con = make_con(
        rows=[
            holding("AFUND", "ISIN:A", 0.20),
            partial_daily,
            holding("ZFUND", "ISIN:A", 0.40, source_id="quarterly"),
        ],
        partial_list_shas=[partial_sha],
    )
    default = ownership.owners(con, "ISIN:A", AS_OF)
    assert default["fund"].to_list() == ["AFUND"]
    assert default["partial"].to_list() == [False]

    included = ownership.owners(con, "ISIN:A", AS_OF, include_partial=True)
    assert included["fund"].to_list() == ["ZFUND", "DFUND", "AFUND"]
    by_fund = {row["fund"]: row for row in included.iter_rows(named=True)}
    assert by_fund["AFUND"]["partial"] is False
    assert by_fund["AFUND"]["source_kind"] == "daily"
    assert by_fund["DFUND"]["partial"] is True
    assert by_fund["DFUND"]["source_kind"] == "daily"
    assert by_fund["ZFUND"]["partial"] is True
    assert by_fund["ZFUND"]["source_kind"] == "quarterly"


def test_daily_holdings_win_over_a_quarterly_disclosure_for_the_same_fund() -> None:
    con = make_con(
        rows=[
            holding(
                "QFUND",
                "ISIN:A",
                0.25,
                as_of=date(2026, 10, 29),
                known_at=datetime(2026, 10, 29, 22, tzinfo=UTC),
                source_id="daily",
            ),
            holding(
                "QFUND",
                "ISIN:A",
                0.60,
                as_of=AS_OF,
                known_at=_KNOWN,
                source_id="quarterly",
            ),
        ]
    )
    frame = ownership.owners(con, "ISIN:A", AS_OF)
    assert frame["fund"].to_list() == ["QFUND"]
    assert frame["weight"].to_list() == pytest.approx([0.25])
    assert frame["partial"].to_list() == [False]
    assert frame["source_kind"].to_list() == ["daily"]
    assert frame["as_of_date"].to_list() == [date(2026, 10, 29)]


def test_unknown_security_raises_and_a_later_one_is_an_empty_snapshot() -> None:
    con = make_con(
        rows=[
            holding(
                "AFUND",
                "ISIN:LATE",
                0.10,
                as_of=date(2026, 11, 2),
                known_at=_KNOWN_LATER,
            )
        ]
    )
    with pytest.raises(SecurityNotFoundError):
        ownership.owners(con, "ISIN:NOPE", AS_OF)
    empty = ownership.owners(con, "ISIN:LATE", AS_OF)
    assert empty.is_empty()
    assert empty.columns == list(OWNERS_COLUMNS)


def test_ownership_history_daily_series_weekends_and_republish() -> None:
    metrics = [
        metric(
            "AFUND",
            date(2026, 10, 29),
            nav=10.0,
            shares=10.0,
            aum=50.0,
            known_at=datetime(2026, 10, 29, 22, tzinfo=UTC),
        ),
        metric("AFUND", date(2026, 10, 30), nav=10.0, shares=10.0, aum=100.0),
        metric("BFUND", date(2026, 10, 30), nav=10.0, shares=20.0, aum=200.0),
    ]
    con = make_con(
        rows=[
            holding(
                "AFUND",
                "ISIN:A",
                0.20,
                as_of=date(2026, 10, 29),
                known_at=datetime(2026, 10, 29, 22, tzinfo=UTC),
            ),
            holding(
                "AFUND",
                "ISIN:A",
                0.30,
                as_of=date(2026, 10, 30),
                known_at=_KNOWN,
            ),
            holding(
                "AFUND",
                "ISIN:A",
                0.50,
                as_of=date(2026, 11, 2),
                known_at=datetime(2026, 11, 2, 22, tzinfo=UTC),
                file_version=1,
            ),
            holding(
                "AFUND",
                "ISIN:A",
                0.60,
                as_of=date(2026, 11, 2),
                known_at=_KNOWN_LATER,
                file_version=2,
            ),
            holding(
                "BFUND",
                "ISIN:A",
                0.10,
                as_of=date(2026, 10, 29),
                known_at=datetime(2026, 10, 29, 22, tzinfo=UTC),
            ),
            holding(
                "BFUND",
                "ISIN:A",
                0.40,
                as_of=date(2026, 11, 2),
                known_at=datetime(2026, 11, 2, 22, tzinfo=UTC),
            ),
        ],
        metrics=metrics,
    )
    frame = ownership.ownership_history(con, "ISIN:A", date(2026, 10, 29), date(2026, 11, 3))
    assert frame.columns == list(OWNERSHIP_HISTORY_COLUMNS)
    assert frame["asof"].to_list() == [
        date(2026, 10, 29),
        date(2026, 10, 30),
        date(2026, 10, 31),
        date(2026, 11, 1),
        date(2026, 11, 2),
        date(2026, 11, 3),
    ]
    assert frame["n_funds"].to_list() == [2, 2, 2, 2, 2, 2]
    assert frame["total_weight"].to_list() == pytest.approx([0.30, 0.40, 0.40, 0.40, 0.90, 1.00])
    assert frame["total_value"].to_list()[:4] == pytest.approx([10.0, 30.0, 30.0, 30.0])
    assert frame["total_value"].to_list()[4:] == [None, None]
    assert frame["n_funds_with_value"].to_list() == [1, 1, 1, 1, 0, 0]


def test_ownership_history_never_mixes_partial_lists_into_daily_totals() -> None:
    con = make_con(
        rows=[
            holding("AFUND", "ISIN:A", 0.20),
            holding("ZFUND", "ISIN:A", 0.40, source_id="quarterly"),
        ]
    )
    daily = ownership.ownership_history(con, "ISIN:A", AS_OF, AS_OF)
    assert daily["n_funds"].to_list() == [1]
    assert daily["total_weight"].to_list() == pytest.approx([0.20])
    assert daily["n_partial_funds"].to_list() == [0]
    assert daily["partial_weight"].to_list() == pytest.approx([0.0])

    with_partial = ownership.ownership_history(con, "ISIN:A", AS_OF, AS_OF, include_partial=True)
    assert with_partial["n_funds"].to_list() == [1]
    assert with_partial["total_weight"].to_list() == pytest.approx([0.20])
    assert with_partial["total_value"].to_list() == [None]
    assert with_partial["n_partial_funds"].to_list() == [1]
    assert with_partial["partial_weight"].to_list() == pytest.approx([0.40])
    assert with_partial["partial_value"].to_list() == [None]
    assert with_partial["n_partial_funds_with_value"].to_list() == [0]


def test_ownership_history_empty_before_first_known_version_and_bad_range() -> None:
    con = make_con(rows=[holding("AFUND", "ISIN:A", 0.20, known_at=_KNOWN)])
    frame = ownership.ownership_history(con, "ISIN:A", date(2026, 10, 28), date(2026, 10, 29))
    assert frame["n_funds"].to_list() == [0, 0]
    assert frame["total_weight"].to_list() == [0.0, 0.0]
    assert frame["total_value"].to_list() == [0.0, 0.0]
    assert frame["n_funds_with_value"].to_list() == [0, 0]
    with pytest.raises(ValueError):
        ownership.ownership_history(con, "ISIN:A", date(2026, 11, 2), date(2026, 11, 1))
    with pytest.raises(SecurityNotFoundError):
        ownership.ownership_history(con, "ISIN:NOPE", AS_OF, AS_OF)
