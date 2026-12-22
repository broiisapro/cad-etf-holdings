"""Tests that every workflow action matches the single pin manifest.

The expected versions live in ``ops/action_pins.json``; workflow edits and the
tests asserting them read the same file. A pin is a release tag whose action
metadata declares the Node 24 runtime (or, for the composite Pages upload
action, wraps a Node 24 artifact upload).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
ACTION_PINS = json.loads((REPO_ROOT / "ops" / "action_pins.json").read_text(encoding="utf-8"))


def _uses(document: dict[str, Any]) -> list[str]:
    return [
        step["uses"]
        for job in document["jobs"].values()
        for step in job["steps"]
        if isinstance(step.get("uses"), str)
    ]


def test_manifest_pins_are_version_tags() -> None:
    assert ACTION_PINS
    for action, version in ACTION_PINS.items():
        assert re.fullmatch(r"[^@]+", action), action
        assert re.fullmatch(r"v\d+(?:\.\d+\.\d+)?", version), (action, version)


def test_every_workflow_action_matches_the_manifest() -> None:
    seen: set[str] = set()
    paths = sorted(WORKFLOWS.glob("*.yml"))
    assert {path.name for path in paths} == {
        "ci.yml",
        "collect.yml",
        "dataset.yml",
        "pages.yml",
    }
    for path in paths:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        for uses in _uses(document):
            action, separator, version = uses.partition("@")
            assert separator, (path.name, uses)
            assert action in ACTION_PINS, (path.name, uses)
            assert version == ACTION_PINS[action], (path.name, uses)
            seen.add(action)
    assert seen == set(ACTION_PINS)
