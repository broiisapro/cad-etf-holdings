"""YAML assertions for the weekly dataset release workflow (Epic 08, D79)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
DATASET_WORKFLOW = WORKFLOWS / "dataset.yml"
CI_WORKFLOW = WORKFLOWS / "ci.yml"
ACTION_PINS = json.loads((REPO_ROOT / "ops" / "action_pins.json").read_text(encoding="utf-8"))
SHARED_ACTIONS = ("actions/checkout", "astral-sh/setup-uv")


def _load(path: Path) -> dict[str, Any]:
    document: dict[Any, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
    # PyYAML follows YAML 1.1, where an unquoted ``on`` key parses as True.
    if True in document:
        document["on"] = document.pop(True)
    return document


def _triggers(document: dict[str, Any]) -> dict[str, Any]:
    triggers = document["on"]
    assert isinstance(triggers, dict)
    return triggers


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    steps = job["steps"]
    assert isinstance(steps, list)
    return steps


def _uses(document: dict[str, Any]) -> list[str]:
    return [
        step["uses"]
        for job in document["jobs"].values()
        for step in _steps(job)
        if isinstance(step.get("uses"), str)
    ]


def _action_pins(document: dict[str, Any]) -> dict[str, str]:
    pins: dict[str, str] = {}
    for uses in _uses(document):
        name, _, version = uses.partition("@")
        pins[name] = version
    return pins


def _step(job: dict[str, Any], name: str) -> dict[str, Any]:
    return next(step for step in _steps(job) if step.get("name") == name)


def test_triggers_are_weekly_and_manual_dispatch_only() -> None:
    triggers = _triggers(_load(DATASET_WORKFLOW))

    assert triggers["schedule"] == [{"cron": "37 14 * * 6"}]
    assert "workflow_dispatch" in triggers
    assert "pull_request" not in triggers
    assert "push" not in triggers
    inputs = triggers["workflow_dispatch"]["inputs"]
    assert inputs["asof"]["required"] is False
    assert inputs["asof"]["default"] == ""


def test_workflow_is_read_only_by_default_and_serialises_runs() -> None:
    document = _load(DATASET_WORKFLOW)

    assert document["name"] == "Dataset release"
    assert document["permissions"] == {"contents": "read"}
    assert document["concurrency"] == {"group": "dataset", "cancel-in-progress": False}


def test_demo_job_builds_the_synthetic_store_and_uploads_the_artifact() -> None:
    demo = _load(DATASET_WORKFLOW)["jobs"]["demo"]

    assert "if" not in demo
    assert demo["runs-on"] == "ubuntu-latest"
    assert demo["permissions"] == {"contents": "read"}
    runs = "\n".join(step.get("run", "") for step in _steps(demo))
    assert "uv run etfh build --raw tests/fixtures/raw_synthetic" in runs
    assert "uv run etfh dataset build" in runs
    assert "--asof 2026-11-03" in runs
    upload = next(
        step
        for step in _steps(demo)
        if step.get("uses") == f"actions/upload-artifact@{ACTION_PINS['actions/upload-artifact']}"
    )
    assert upload["with"]["name"] == "dataset-demo"
    assert upload["with"]["path"] == "${{ runner.temp }}/dataset"
    assert upload["with"]["if-no-files-found"] == "error"


def test_real_release_job_ships_disabled_behind_the_repository_variable() -> None:
    jobs = _load(DATASET_WORKFLOW)["jobs"]
    release = jobs["release"]

    assert release["if"] == "vars.ETFH_DATASET_RELEASE == 'true'"
    assert release["runs-on"] == "ubuntu-latest"
    assert release["permissions"] == {"contents": "write"}
    for name, job in jobs.items():
        if name == "release":
            assert job["permissions"] == {"contents": "write"}
        else:
            assert job["permissions"] == {"contents": "read"}


def test_release_job_requires_the_data_deploy_key_and_checks_out_the_data_repo() -> None:
    release = _load(DATASET_WORKFLOW)["jobs"]["release"]
    config = _step(release, "Check the required configuration")

    assert config["env"]["ETFH_DATA_DEPLOY_KEY"] == "${{ secrets.ETFH_DATA_DEPLOY_KEY }}"
    assert "ETFH_DATA_DEPLOY_KEY" in config["run"]
    assert "exit 1" in config["run"]
    checkouts = [
        step
        for step in _steps(release)
        if isinstance(step.get("uses"), str)
        and step["uses"].startswith("actions/checkout@")
        and step.get("with", {}).get("path") == "data"
    ]
    assert len(checkouts) == 1
    checkout = checkouts[0]
    assert checkout["uses"] == f"actions/checkout@{ACTION_PINS['actions/checkout']}"
    assert checkout["with"]["repository"] == (
        "${{ vars.ETFH_DATA_REPO || 'broiisapro/cad-etf-holdings-data' }}"
    )
    assert checkout["with"]["ssh-key"] == "${{ secrets.ETFH_DATA_DEPLOY_KEY }}"


def test_release_job_builds_from_data_repo_and_creates_the_dated_release() -> None:
    release = _load(DATASET_WORKFLOW)["jobs"]["release"]
    steps = _steps(release)
    build_step = _step(release, "Build from the private data repository")
    dataset_step = _step(release, "Build the dataset release")
    publish_step = _step(release, "Publish the dataset release")

    assert "etfh build --raw data/raw" in build_step["run"]
    assert "etfh dataset build" in dataset_step["run"]
    assert '--asof "${{ steps.asof.outputs.asof }}"' in dataset_step["run"]
    assert publish_step["env"]["TAG"] == "data-${{ steps.asof.outputs.asof }}"
    assert publish_step["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert 'gh release create "$TAG"' in publish_step["run"]
    assert 'gh release upload "$TAG"' in publish_step["run"]
    assert "--latest=false" in publish_step["run"]
    assert 'out="$RUNNER_TEMP/dataset"' in publish_step["run"]
    assert "data/raw" not in publish_step["run"]
    assert steps.index(build_step) < steps.index(dataset_step) < steps.index(publish_step)
    assert "run" in _step(release, "Determine the release date")


def test_demo_and_release_share_the_ci_action_pins() -> None:
    dataset_pins = _action_pins(_load(DATASET_WORKFLOW))
    ci_pins = _action_pins(_load(CI_WORKFLOW))

    for action in SHARED_ACTIONS:
        assert action in dataset_pins, action
        assert dataset_pins[action] == ci_pins[action], action
    for action, version in dataset_pins.items():
        assert action in ACTION_PINS, action
        assert version == ACTION_PINS[action], action
    assert "actions/upload-artifact" in dataset_pins
    assert dataset_pins["actions/upload-artifact"] == ACTION_PINS["actions/upload-artifact"]
    for job in _load(DATASET_WORKFLOW)["jobs"].values():
        for step in _steps(job):
            uses = step.get("uses")
            if isinstance(uses, str):
                assert re.fullmatch(r"[^@]+@v\d+(?:\.\d+\.\d+)?", uses), uses
                action, _, version = uses.partition("@")
                assert version == ACTION_PINS[action], uses
