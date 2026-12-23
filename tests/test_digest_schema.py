"""Schema validation of the digest document (interfaces-08 §3)."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from datetime import date

import pytest

from etfh.digest import build_digest, validate_digest
from etfh.digest.schema import SCHEMA_VERSION
from tests._digest_helpers import DAY, fund, make_con, overlapping_store, sources_registry

REGISTRY = sources_registry()
FUNDS = [fund("TESTA"), fund("TESTB"), fund("TESTC"), fund("TESTZ")]

Mutator = Callable[[dict], None]


def _build(public: bool = False) -> dict:
    return build_digest(
        make_con(overlapping_store(), excluded=[("TESTZ", DAY)]),
        DAY,
        public=public,
        sources=REGISTRY,
        funds=FUNDS,
    )


@pytest.fixture()
def document() -> dict:
    doc = _build()
    validate_digest(doc)
    return doc


def _assert_invalid(doc: dict, expected_path: str) -> None:
    mutated = copy.deepcopy(doc)
    with pytest.raises(ValueError) as error:
        validate_digest(mutated)
    assert expected_path in str(error.value), str(error.value)


def test_a_built_document_is_valid_and_json_stable(document: dict) -> None:
    assert document["schema_version"] == SCHEMA_VERSION
    assert [entry["ticker"] for entry in document["funds"]] == ["TESTA", "TESTB", "TESTC"]
    assert len(document["overlap_shifts"]) == 3
    round_tripped = json.loads(json.dumps(document, sort_keys=True))
    validate_digest(round_tripped)


def test_a_public_document_is_valid() -> None:
    doc = _build(public=True)
    validate_digest(doc)


@pytest.mark.parametrize(
    "key",
    [
        "schema_version",
        "week_start",
        "week_end",
        "known_by",
        "public",
        "demo",
        "funds",
        "overlap_shifts",
        "quality",
    ],
)
def test_every_top_level_key_is_required(document: dict, key: str) -> None:
    mutated = copy.deepcopy(document)
    mutated.pop(key)
    with pytest.raises(ValueError, match=f"document: missing key '{key}'"):
        validate_digest(mutated)


def test_an_unknown_top_level_key_fails(document: dict) -> None:
    mutated = copy.deepcopy(document)
    mutated["extra"] = 1
    with pytest.raises(ValueError, match="unexpected key 'extra'"):
        validate_digest(mutated)


def test_an_unknown_nested_key_fails(document: dict) -> None:
    mutated = copy.deepcopy(document)
    mutated["funds"][0]["counts"]["other"] = 0
    with pytest.raises(ValueError, match="funds\\[0\\].counts: unexpected key 'other'"):
        validate_digest(mutated)


MUTATIONS: list[tuple[str, Mutator, str]] = [
    ("schema version", lambda doc: doc.update({"schema_version": 4}), "schema_version"),
    ("schema version type", lambda doc: doc.update({"schema_version": 1.0}), "schema_version"),
    (
        "week_start not a week earlier",
        lambda doc: doc.update({"week_start": "2026-10-22"}),
        "week_start",
    ),
    ("week_end format", lambda doc: doc.update({"week_end": "20261030"}), "week_end"),
    ("week_end impossible", lambda doc: doc.update({"week_end": "2026-02-30"}), "week_end"),
    (
        "known_by time",
        lambda doc: doc.update({"known_by": "2026-10-31T03:00:00+00:00"}),
        "known_by",
    ),
    (
        "known_by not UTC",
        lambda doc: doc.update({"known_by": "2026-10-31T00:00:00-04:00"}),
        "known_by",
    ),
    ("known_by text", lambda doc: doc.update({"known_by": "tomorrow"}), "known_by"),
    ("public type", lambda doc: doc.update({"public": "true"}), "public"),
    ("demo type", lambda doc: doc.update({"demo": 0}), "demo"),
    ("funds type", lambda doc: doc.update({"funds": {}}), "funds"),
    ("funds order", lambda doc: doc["funds"].reverse(), "funds[0]"),
    ("duplicate ticker", lambda doc: doc["funds"][1].update({"ticker": "TESTA"}), "funds[1]"),
    ("empty ticker", lambda doc: doc["funds"][0].update({"ticker": ""}), "funds[0].ticker"),
    ("missing name", lambda doc: doc["funds"][0].pop("name"), "missing key 'name'"),
    ("status enum", lambda doc: doc["funds"][0].update({"status": "changed"}), "funds[0].status"),
    (
        "portfolio date format",
        lambda doc: doc["funds"][0].update({"portfolio_date_start": "23-10-2026"}),
        "funds[0].portfolio_date_start",
    ),
    (
        "portfolio date impossible",
        lambda doc: doc["funds"][0].update({"portfolio_date_end": "2026-13-01"}),
        "funds[0].portfolio_date_end",
    ),
    (
        "negative count",
        lambda doc: doc["funds"][0]["counts"].update({"adds": -1}),
        "funds[0].counts.adds",
    ),
    (
        "float count",
        lambda doc: doc["funds"][0]["counts"].update({"drops": 1.0}),
        "funds[0].counts.drops",
    ),
    (
        "negative turnover",
        lambda doc: doc["funds"][0].update({"turnover": -0.1}),
        "funds[0].turnover",
    ),
    (
        "unrounded turnover",
        lambda doc: doc["funds"][0].update({"turnover": 0.1234567}),
        "not rounded to 6 decimal places",
    ),
    (
        "unrounded concentration",
        lambda doc: doc["funds"][0].update({"top10_weight_end": 0.9999999}),
        "funds[0].top10_weight_end",
    ),
    (
        "flow sum type",
        lambda doc: doc["funds"][0].update({"flow_estimate_sum": "1250000.0"}),
        "funds[0].flow_estimate_sum",
    ),
    (
        "flow days without a sum",
        lambda doc: doc["funds"][0].update({"flow_estimate_sum": None, "flow_days": 2}),
        "funds[0].flow_days",
    ),
    (
        "flow method label",
        lambda doc: doc["funds"][0].update({"flow_method": "shares x NAV"}),
        "funds[0].flow_method",
    ),
    ("changes type", lambda doc: doc["funds"][0].update({"changes": {}}), "funds[0].changes"),
    (
        "change type enum",
        lambda doc: doc["funds"][0]["changes"][0].update({"change_type": "move"}),
        "funds[0].changes[0].change_type",
    ),
    (
        "delta inconsistent",
        lambda doc: doc["funds"][0]["changes"][0].update({"delta": 0.25}),
        "funds[0].changes[0].delta",
    ),
    (
        "add with a starting weight",
        lambda doc: doc["funds"][0]["changes"][2].update({"weight_before": 0.1, "delta": 0.0}),
        "funds[0].changes[2].weight_before",
    ),
    (
        "drop with an ending weight",
        lambda doc: doc["funds"][0]["changes"][0].update({"weight_after": 0.1, "delta": -0.4}),
        "funds[0].changes[0].weight_after",
    ),
    (
        "weight change with no move",
        lambda doc: doc["funds"][0]["changes"][1].update({"weight_after": 0.3, "delta": 0.0}),
        "funds[0].changes[1].delta",
    ),
    (
        "duplicate change identifier",
        lambda doc: doc["funds"][0]["changes"][1].update(
            {"security_id": doc["funds"][0]["changes"][0]["security_id"]}
        ),
        "duplicate security_id",
    ),
    (
        "changes out of order",
        lambda doc: doc["funds"][0]["changes"].reverse(),
        "funds[0].changes[0]",
    ),
    (
        "more change lines than counts",
        lambda doc: doc["funds"][0]["counts"].update({"adds": 0}),
        "lists 1 add line(s) but counts.adds is 0",
    ),
    (
        "overlap delta inconsistent",
        lambda doc: doc["overlap_shifts"][0].update({"delta": 0.5}),
        "overlap_shifts[0].delta",
    ),
    (
        "overlap pair reversed",
        lambda doc: doc["overlap_shifts"][0].update({"fund_a": "TESTB", "fund_b": "TESTA"}),
        "fund_a must sort before fund_b",
    ),
    (
        "overlap fund unknown",
        lambda doc: doc["overlap_shifts"][0].update({"fund_b": "ZZZZ"}),
        "fund 'ZZZZ' is not in funds",
    ),
    (
        "overlap order",
        lambda doc: doc["overlap_shifts"].reverse(),
        "overlap_shifts[0]",
    ),
    (
        "overlap values unrounded",
        lambda doc: doc["overlap_shifts"][0].update(
            {"overlap_start": 0.6500001, "delta": 0.0999999}
        ),
        "not rounded",
    ),
    (
        "negative file count",
        lambda doc: doc["quality"].update({"files_excluded": -1}),
        "quality.files_excluded",
    ),
    (
        "quality extra key",
        lambda doc: doc["quality"].update({"note": ""}),
        "quality: unexpected key 'note'",
    ),
    (
        "funds without data unsorted",
        lambda doc: doc["quality"].update({"funds_without_data": ["ZZZ", "AAA"]}),
        "quality.funds_without_data[0]",
    ),
    (
        "funds without data duplicated",
        lambda doc: doc["quality"].update({"funds_without_data": ["TESTZ", "TESTZ"]}),
        "quality.funds_without_data[1]",
    ),
    (
        "fund both present and missing",
        lambda doc: doc["quality"].update({"funds_without_data": ["TESTA"]}),
        "fund 'TESTA' also appears in funds",
    ),
    (
        "no change data with counts",
        lambda doc: doc["funds"][0].update({"status": "no_change_data"}),
        "funds[0].status",
    ),
]


@pytest.mark.parametrize(
    ("description", "mutate", "expected"),
    MUTATIONS,
    ids=[mutation[0] for mutation in MUTATIONS],
)
def test_a_mutated_document_fails_with_a_precise_message(
    document: dict, description: str, mutate: Mutator, expected: str
) -> None:
    mutated = copy.deepcopy(document)
    mutate(mutated)
    with pytest.raises(ValueError) as error:
        validate_digest(mutated)
    assert expected in str(error.value), f"{description}: {error.value}"


@pytest.mark.parametrize(("weight", "valid"), [(1.25, True), (3.0, True), (3.01, False)])
def test_change_weights_follow_the_holdings_bound(
    document: dict, weight: float, valid: bool
) -> None:
    changes = document["funds"][0]["changes"]
    index = next(i for i, change in enumerate(changes) if change["change_type"] == "add")
    # Largest move first is a document rule, so only this line is kept.
    document["funds"][0]["changes"] = [{**changes[index], "weight_after": weight, "delta": weight}]
    if valid:
        validate_digest(document)
    else:
        _assert_invalid(document, "funds[0].changes[0].weight_after")


def test_an_internal_document_must_disclose_every_fund() -> None:
    doc = _build()
    doc["funds"][0]["securities_disclosed"] = False
    doc["funds"][0]["changes"] = []
    with pytest.raises(ValueError, match="funds\\[0\\].securities_disclosed: must be true"):
        validate_digest(doc)


def test_a_public_document_may_not_list_changes_for_a_hidden_fund() -> None:
    doc = _build(public=True)
    doc["funds"][0]["securities_disclosed"] = False
    doc["funds"][0]["changes"] = []
    validate_digest(doc)
    # The same document with a change line is a D79 violation, whatever the
    # rest of the entry says.
    doc["funds"][0]["changes"] = [
        {
            "change_type": "add",
            "security_id": "ISIN:AA0000000004",
            "security_name": "Delta Corp",
            "weight_before": 0.0,
            "weight_after": 0.1,
            "delta": 0.1,
        }
    ]
    with pytest.raises(ValueError, match="must be empty when securities_disclosed is false"):
        validate_digest(doc)


def test_the_week_must_be_seven_days() -> None:
    doc = _build()
    doc["week_start"] = (date(2026, 10, 16)).isoformat()
    with pytest.raises(
        ValueError,
        match=r"week_start: expected 2026-10-23 \(week_end minus 7 days\), got 2026-10-16",
    ):
        validate_digest(doc)


def _as_v2(doc: dict) -> dict:
    """The same week as a version 2 producer would have written it."""
    old = copy.deepcopy(doc)
    old["schema_version"] = 2
    del old["quality"]["stale_funds"]
    for entry in old["funds"]:
        del entry["stale"]
    return old


def _as_v1(doc: dict) -> dict:
    """The same week as a version 1 producer would have written it."""
    old = _as_v2(doc)
    old["schema_version"] = 1
    del old["ownership"]
    for entry in old["funds"]:
        del entry["trend"]
    return old


def test_a_version_1_document_is_still_valid(document: dict) -> None:
    validate_digest(_as_v1(document))


def test_a_version_1_document_may_not_carry_version_2_keys(document: dict) -> None:
    old = _as_v1(document)
    old["ownership"] = document["ownership"]
    _assert_invalid(old, "unexpected key 'ownership'")
    old = _as_v1(document)
    old["funds"][0]["trend"] = document["funds"][0]["trend"]
    _assert_invalid(old, "funds[0]: unexpected key 'trend'")


def test_a_version_2_document_is_still_valid(document: dict) -> None:
    validate_digest(_as_v2(document))


def test_a_version_2_document_may_not_carry_version_3_content(document: dict) -> None:
    old = _as_v2(document)
    old["funds"][0]["stale"] = False
    _assert_invalid(old, "funds[0]: unexpected key 'stale'")
    old = _as_v2(document)
    old["quality"]["stale_funds"] = []
    _assert_invalid(old, "quality: unexpected key 'stale_funds'")
    old = _as_v2(document)
    old["funds"][0]["trend"][0].update({"top10_weight": None, "turnover": None})
    _assert_invalid(old, "funds[0].trend[0].top10_weight")


def _row(doc: dict) -> dict:
    return doc["ownership"]["securities"][0]


def _point(doc: dict) -> dict:
    return doc["funds"][0]["trend"][-1]


V2_MUTATIONS: list[tuple[str, Mutator, str]] = [
    ("no ownership", lambda doc: doc.pop("ownership"), "missing key 'ownership'"),
    ("no trend", lambda doc: doc["funds"][0].pop("trend"), "missing key 'trend'"),
    (
        "extra ownership key",
        lambda doc: _row(doc).update({"weight": 0.1}),
        "ownership.securities[0]: unexpected key 'weight'",
    ),
    (
        "wrong delta",
        lambda doc: _row(doc).update({"delta": 9}),
        "ownership.securities[0].delta",
    ),
    (
        "more holders than funds",
        lambda doc: _row(doc).update({"n_funds_end": 4, "delta": 4 - _row(doc)["n_funds_start"]}),
        "ownership.securities[0].n_funds_end",
    ),
    (
        "rows out of order",
        lambda doc: doc["ownership"]["securities"].reverse(),
        "ownership.securities",
    ),
    (
        "duplicate security",
        lambda doc: doc["ownership"]["securities"].insert(1, dict(_row(doc))),
        "ownership.securities[1]: duplicate security_id",
    ),
    (
        "empty trend",
        lambda doc: doc["funds"][0]["trend"].clear(),
        "funds[0].trend: expected 1 to 8 weekly points",
    ),
    (
        "trend ends on another week",
        lambda doc: _point(doc).update({"week_end": "2026-10-23"}),
        "funds[0].trend",
    ),
    (
        "trend disagrees on concentration",
        lambda doc: _point(doc).update({"top10_weight": 0.123456}),
        "funds[0].trend[-1].top10_weight",
    ),
    (
        "trend disagrees on turnover",
        lambda doc: _point(doc).update({"turnover": 0.999999}),
        "funds[0].trend[-1].turnover",
    ),
]


@pytest.mark.parametrize(
    ("description", "mutate", "expected"),
    V2_MUTATIONS,
    ids=[mutation[0] for mutation in V2_MUTATIONS],
)
def test_a_mutated_version_2_section_fails_with_a_precise_message(
    document: dict, description: str, mutate: Mutator, expected: str
) -> None:
    mutated = copy.deepcopy(document)
    mutate(mutated)
    with pytest.raises(ValueError) as error:
        validate_digest(mutated)
    assert expected in str(error.value), f"{description}: {error.value}"


@pytest.mark.parametrize("field", ["security_id", "security_name"])
def test_a_counts_only_ownership_row_may_not_name_the_security(field: str) -> None:
    doc = _build(public=True)
    row = _row(doc)
    row.update({"securities_disclosed": False, "security_id": None, "security_name": None})
    row[field] = "Leaked"
    _assert_invalid(doc, f"ownership.securities[0].{field}: must be null")


def test_an_internal_document_may_not_hide_an_ownership_row(document: dict) -> None:
    _row(document).update(
        {"securities_disclosed": False, "security_id": None, "security_name": None}
    )
    _assert_invalid(document, "ownership.securities[0].securities_disclosed: must be true")
