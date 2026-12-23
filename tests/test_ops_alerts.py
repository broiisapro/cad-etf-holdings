"""Tests for failure alerts, collection staleness and the workflow wiring.

Every run of ``ops/alert_issue.sh`` and ``ops/check_staleness.sh`` goes through
``/usr/bin/env -i`` with a temporary shim directory holding a fake ``gh`` whose
state is a JSON file in ``tmp_path``. Nothing here touches GitHub or the
network, and the private data repository is never involved.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
OPS_DIR = REPO_ROOT / "ops"
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
ALERT_SCRIPT = OPS_DIR / "alert_issue.sh"
STALENESS_SCRIPT = OPS_DIR / "check_staleness.sh"
COLLECT_WORKFLOW = WORKFLOWS / "collect.yml"
PAGES_WORKFLOW = WORKFLOWS / "pages.yml"
ENV_BIN = Path("/usr/bin/env")
BASH = Path("/bin/bash")
ACTION_PINS = json.loads((OPS_DIR / "action_pins.json").read_text(encoding="utf-8"))

_RUN_URL_ONE = "https://github.com/fixture/repo/actions/runs/101"
_RUN_URL_TWO = "https://github.com/fixture/repo/actions/runs/202"
_RUN_URL_THREE = "https://github.com/fixture/repo/actions/runs/303"
_RUN_URL_FOUR = "https://github.com/fixture/repo/actions/runs/404"

# Hermetic gh double: implements only the issue and label subcommands the alert
# script uses, persisting its state as JSON under $ETFH_FAKE_GH_STATE. "labels"
# holds the labels the repository has (absent: ops-alert exists) and
# "label_create_fails" makes creating one fail.
_FAKE_GH = r"""
import json
import os
import re
import sys

STATE_PATH = os.environ["ETFH_FAKE_GH_STATE"]
BASE = "https://github.com/fixture/repo"


def die(message):
    sys.stderr.write(f"fake gh: {message}\n")
    raise SystemExit(1)


def load():
    if not os.path.exists(STATE_PATH):
        return {"next_number": 1, "issues": []}
    with open(STATE_PATH, encoding="utf-8") as handle:
        return json.load(handle)


def save(state):
    with open(STATE_PATH, "w", encoding="utf-8") as handle:
        json.dump(state, handle, indent=2)


def log(args):
    path = os.environ.get("ETFH_FAKE_GH_LOG")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(args) + "\n")


def parse(args, value_flags, bool_flags=()):
    opts = {}
    positional = []
    index = 0
    while index < len(args):
        token = args[index]
        if token in bool_flags:
            opts[token] = True
            index += 1
        elif token in value_flags:
            opts.setdefault(token, []).append(args[index + 1])
            index += 2
        elif token.startswith("--"):
            die(f"unsupported flag {token}")
        else:
            positional.append(token)
            index += 1
    return opts, positional


def issue_by_number(state, number):
    for issue in state["issues"]:
        if issue["number"] == number:
            return issue
    die(f"issue #{number} not found")
    return None


def handle_issue_list(args):
    opts, positional = parse(
        args, ("--state", "--label", "--limit", "--json", "--jq")
    )
    if positional:
        die("unexpected arguments to issue list")
    state = load()
    issues = list(state["issues"])
    if "--state" in opts:
        issues = [issue for issue in issues if issue["state"] == opts["--state"][-1]]
    for label in opts.get("--label", []):
        issues = [issue for issue in issues if label in issue["labels"]]
    limit = int(opts.get("--limit", ["30"])[-1])
    issues = issues[:limit]
    if "--jq" in opts:
        expression = opts["--jq"][-1]
        # The script's own filter: labelled, or opened by the workflow's account.
        label = re.search(r'\.name == "([^"]*)"', expression)
        author = re.search(r'\.author\.login == "([^"]*)"', expression)
        if label and author:
            issues = [
                issue
                for issue in issues
                if label.group(1) in issue["labels"] or issue["author"] == author.group(1)
            ]
        match = re.search(r'contains\("([^"]*)"\)', expression)
        if match and "select(.body" in expression:
            marker = match.group(1)
            for issue in issues:
                if marker in issue["body"]:
                    print(issue["number"])
                    return
            return
        if expression == ".[].number":
            for issue in issues:
                print(issue["number"])
            return
        die(f"unsupported --jq expression: {expression}")
    fields = opts.get("--json", ["number,title,body"])[-1].split(",")
    payload = [{field: issue.get(field) for field in fields} for issue in issues]
    print(json.dumps(payload))


def handle_issue_create(args):
    opts, positional = parse(args, ("--title", "--body", "--label"))
    if positional:
        die("unexpected arguments to issue create")
    state = load()
    for label in opts.get("--label", []):
        if label not in state.get("labels", ["ops-alert"]):
            die(f"could not add label: '{label}' not found")
    number = state["next_number"]
    state["next_number"] = number + 1
    state["issues"].append(
        {
            "number": number,
            "title": opts.get("--title", [""])[-1],
            "body": opts.get("--body", [""])[-1],
            "labels": list(opts.get("--label", [])),
            "author": "app/github-actions",
            "state": "open",
            "comments": [],
        }
    )
    save(state)
    print(f"{BASE}/issues/{number}")


def handle_label_create(args):
    opts, positional = parse(args, ("--color", "--description"))
    if len(positional) != 1:
        die("label create needs a name")
    state = load()
    if state.get("label_create_fails"):
        die("HTTP 403: Resource not accessible by integration")
    state.setdefault("labels", []).append(positional[0])
    save(state)


def handle_issue_comment(args):
    opts, positional = parse(args, ("--body",))
    if len(positional) != 1:
        die("issue comment needs an issue number")
    state = load()
    issue = issue_by_number(state, int(positional[0]))
    issue["comments"].append(opts.get("--body", [""])[-1])
    save(state)
    print(f"{BASE}/issues/{issue['number']}#issuecomment-{len(issue['comments'])}")


def handle_issue_close(args):
    opts, positional = parse(args, ("--reason",))
    if len(positional) != 1:
        die("issue close needs an issue number")
    state = load()
    issue = issue_by_number(state, int(positional[0]))
    issue["state"] = "closed"
    save(state)
    print(f"{BASE}/issues/{issue['number']}")


def handle_issue_view(args):
    opts, positional = parse(args, ("--json",), bool_flags=("--comments",))
    if len(positional) != 1:
        die("issue view needs an issue number")
    state = load()
    issue = issue_by_number(state, int(positional[0]))
    if "--comments" in opts:
        print(issue["body"])
        for comment in issue["comments"]:
            print(comment)
        return
    if opts.get("--json", ["body"])[-1] == "comments":
        print(json.dumps({"comments": [{"body": c} for c in issue["comments"]]}))
        return
    print(json.dumps(issue))


def main():
    args = sys.argv[1:]
    log(args)
    if args[:2] == ["label", "create"]:
        handle_label_create(args[2:])
        return
    if len(args) < 2 or args[0] != "issue":
        die(f"unsupported command: {' '.join(args)}")
    subcommand = args[1]
    rest = args[2:]
    handlers = {
        "list": handle_issue_list,
        "create": handle_issue_create,
        "comment": handle_issue_comment,
        "close": handle_issue_close,
        "view": handle_issue_view,
    }
    handler = handlers.get(subcommand)
    if handler is None:
        die(f"unsupported issue subcommand: {subcommand}")
    handler(rest)


main()
"""


@dataclass(frozen=True)
class Sandbox:
    """A fake gh on PATH plus the JSON state it reads and writes."""

    home: Path
    bin_dir: Path
    state: Path
    log: Path


def _write_executable(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


def _sandbox(tmp_path: Path) -> Sandbox:
    home = tmp_path / "home"
    bin_dir = tmp_path / "bin"
    home.mkdir()
    bin_dir.mkdir()
    _write_executable(bin_dir / "gh", f"#!{sys.executable}\n{_FAKE_GH}")
    state = tmp_path / "issues.json"
    state.write_text(json.dumps({"next_number": 1, "issues": []}), encoding="utf-8")
    return Sandbox(home=home, bin_dir=bin_dir, state=state, log=tmp_path / "gh.log")


def _alert(
    sandbox: Sandbox,
    *args: str,
    alert_date: str = "2026-12-21",
    token: str | None = "fixture-token",
) -> subprocess.CompletedProcess[str]:
    values = {
        "HOME": str(sandbox.home),
        "PATH": f"{sandbox.bin_dir}:/usr/bin:/bin",
        "LC_ALL": "C",
        "ETFH_FAKE_GH_STATE": str(sandbox.state),
        "ETFH_FAKE_GH_LOG": str(sandbox.log),
        "ALERT_DATE": alert_date,
    }
    if token is not None:
        values["GITHUB_TOKEN"] = token
    env_args = [f"{name}={value}" for name, value in values.items()]
    return subprocess.run(
        [str(ENV_BIN), "-i", *env_args, str(BASH), str(ALERT_SCRIPT), *args],
        capture_output=True,
        text=True,
        check=False,
        cwd=sandbox.home,
    )


def _state(sandbox: Sandbox) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(sandbox.state.read_text(encoding="utf-8"))
    return data


def _issues(sandbox: Sandbox) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = _state(sandbox)["issues"]
    return issues


# ---------------------------------------------------------------------------
# ops/alert_issue.sh
# ---------------------------------------------------------------------------


def test_alert_script_is_executable_and_parses() -> None:
    assert os.access(ALERT_SCRIPT, os.X_OK)
    result = subprocess.run([str(BASH), "-n", str(ALERT_SCRIPT)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    text = ALERT_SCRIPT.read_text(encoding="utf-8")
    assert "set -euo pipefail" in text
    assert "GITHUB_TOKEN" in text
    assert "ops-alert" in text
    assert "recovered in" in text


def test_open_twice_creates_one_issue_and_one_comment(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    title = "Scheduled collection is failing"
    first = _alert(sandbox, "open", "collect", title, _RUN_URL_ONE, alert_date="2026-12-21")
    assert first.returncode == 0, first.stderr
    assert "recorded failure" in first.stdout
    assert _state(sandbox)["next_number"] == 2

    second = _alert(sandbox, "open", "collect", title, _RUN_URL_ONE, alert_date="2026-12-21")
    assert second.returncode == 0, second.stderr
    assert "already records failure" in second.stdout

    issues = _issues(sandbox)
    assert len(issues) == 1
    issue = issues[0]
    assert issue["number"] == 1
    assert issue["title"] == title
    assert issue["labels"] == ["ops-alert"]
    assert issue["state"] == "open"
    assert "<!-- ops-alert key: collect -->" in issue["body"]
    assert len(issue["comments"]) == 1
    comment = issue["comments"][0]
    assert _RUN_URL_ONE in comment
    assert "2026-12-21" in comment
    # One issue create and one comment call, no duplicate write on the retry.
    calls = sandbox.log.read_text(encoding="utf-8").splitlines()
    assert sum('"create"' in line for line in calls) == 1
    assert sum('"comment"' in line for line in calls) == 1


def test_new_failures_comment_on_the_existing_issue(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    title = "Scheduled collection is failing"
    assert _alert(sandbox, "open", "collect", title, _RUN_URL_ONE).returncode == 0
    second = _alert(
        sandbox,
        "open",
        "collect",
        title,
        _RUN_URL_TWO,
        alert_date="2026-12-22",
    )
    assert second.returncode == 0, second.stderr
    assert "issue #1" in second.stdout

    third = _alert(
        sandbox,
        "open",
        "collect",
        title,
        _RUN_URL_TWO,
        alert_date="2026-12-22",
    )
    assert third.returncode == 0, third.stderr

    issues = _issues(sandbox)
    assert len(issues) == 1
    comments = issues[0]["comments"]
    assert len(comments) == 2
    assert _RUN_URL_ONE in comments[0]
    assert "2026-12-21" in comments[0]
    assert _RUN_URL_TWO in comments[1]
    assert "2026-12-22" in comments[1]


def test_each_key_gets_its_own_issue(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    assert (
        _alert(
            sandbox, "open", "collect", "Scheduled collection is failing", _RUN_URL_ONE
        ).returncode
        == 0
    )
    assert (
        _alert(sandbox, "open", "pages", "Pages digest build is failing", _RUN_URL_TWO).returncode
        == 0
    )
    assert (
        _alert(
            sandbox, "open", "collect", "Scheduled collection is failing", _RUN_URL_THREE
        ).returncode
        == 0
    )

    issues = _issues(sandbox)
    assert len(issues) == 2
    collect, pages = issues
    assert "<!-- ops-alert key: collect -->" in collect["body"]
    assert "<!-- ops-alert key: pages -->" in pages["body"]
    assert collect["title"] == "Scheduled collection is failing"
    assert pages["title"] == "Pages digest build is failing"
    assert collect["labels"] == ["ops-alert"]
    assert pages["labels"] == ["ops-alert"]
    assert len(collect["comments"]) == 2
    assert len(pages["comments"]) == 1


def test_close_comments_recovered_and_is_idempotent(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    title = "Scheduled collection is failing"
    assert _alert(sandbox, "open", "collect", title, _RUN_URL_ONE).returncode == 0

    closed = _alert(sandbox, "close", "collect", title, _RUN_URL_TWO, alert_date="2026-12-22")
    assert closed.returncode == 0, closed.stderr
    assert "closed alert issue #1" in closed.stdout

    issues = _issues(sandbox)
    assert len(issues) == 1
    assert issues[0]["state"] == "closed"
    comments = issues[0]["comments"]
    assert len(comments) == 2
    assert comments[1].startswith("recovered in ")
    assert _RUN_URL_TWO in comments[1]

    again = _alert(sandbox, "close", "collect", title, _RUN_URL_TWO, alert_date="2026-12-22")
    assert again.returncode == 0, again.stderr
    assert "no open alert" in again.stdout
    assert len(_issues(sandbox)[0]["comments"]) == 2
    assert _issues(sandbox)[0]["state"] == "closed"

    missing = _alert(sandbox, "close", "pages", "Pages digest build is failing", _RUN_URL_THREE)
    assert missing.returncode == 0, missing.stderr
    assert "no open alert" in missing.stdout
    assert len(_issues(sandbox)) == 1

    reopened = _alert(sandbox, "open", "collect", title, _RUN_URL_FOUR, alert_date="2026-12-23")
    assert reopened.returncode == 0, reopened.stderr
    issues = _issues(sandbox)
    assert len(issues) == 2
    assert issues[0]["state"] == "closed"
    assert issues[1]["number"] == 2
    assert issues[1]["state"] == "open"
    assert issues[1]["labels"] == ["ops-alert"]
    assert "<!-- ops-alert key: collect -->" in issues[1]["body"]
    assert len(issues[1]["comments"]) == 1
    assert _RUN_URL_FOUR in issues[1]["comments"][0]


def _edit_state(sandbox: Sandbox, **changes: Any) -> None:
    sandbox.state.write_text(json.dumps({**_state(sandbox), **changes}), encoding="utf-8")


def test_a_missing_label_is_created(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    _edit_state(sandbox, labels=[])

    result = _alert(sandbox, "open", "collect", "Scheduled collection is failing", _RUN_URL_ONE)

    assert result.returncode == 0, result.stderr
    assert _state(sandbox)["labels"] == ["ops-alert"]
    [issue] = _issues(sandbox)
    assert issue["labels"] == ["ops-alert"]
    assert len(issue["comments"]) == 1


def test_an_alert_without_a_label_is_opened_found_again_and_closed(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    _edit_state(sandbox, labels=[], label_create_fails=True)
    title = "Scheduled collection is failing"

    first = _alert(sandbox, "open", "collect", title, _RUN_URL_ONE)
    assert first.returncode == 0, first.stderr
    assert "without label ops-alert" in first.stderr
    second = _alert(sandbox, "open", "collect", title, _RUN_URL_TWO)
    assert second.returncode == 0, second.stderr

    [issue] = _issues(sandbox)
    assert issue["labels"] == []
    assert len(issue["comments"]) == 2

    closed = _alert(sandbox, "close", "collect", title, _RUN_URL_THREE)
    assert closed.returncode == 0, closed.stderr
    assert _issues(sandbox)[0]["state"] == "closed"


def test_a_marker_pasted_by_somebody_else_is_not_an_alert(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    foreign = {
        "number": 1,
        "title": "Unrelated",
        "body": "<!-- ops-alert key: collect -->",
        "labels": [],
        "author": "somebody",
        "state": "open",
        "comments": [],
    }
    _edit_state(sandbox, next_number=2, issues=[foreign])
    title = "Scheduled collection is failing"

    assert _alert(sandbox, "open", "collect", title, _RUN_URL_ONE).returncode == 0
    assert _alert(sandbox, "close", "collect", title, _RUN_URL_TWO).returncode == 0

    issues = _issues(sandbox)
    assert issues[0] == foreign
    assert [issue["state"] for issue in issues] == ["open", "closed"]


def test_alert_script_rejects_bad_invocations_before_calling_gh(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)

    no_args = _alert(sandbox)
    assert no_args.returncode == 2
    assert "usage: ops/alert_issue.sh" in no_args.stderr

    unknown = _alert(sandbox, "reopen", "collect", "Title", _RUN_URL_ONE)
    assert unknown.returncode == 2
    assert "usage: ops/alert_issue.sh" in unknown.stderr

    bad_key = _alert(sandbox, "open", "bad key", "Title", _RUN_URL_ONE)
    assert bad_key.returncode == 2
    assert "KEY must contain only" in bad_key.stderr

    empty_title = _alert(sandbox, "open", "collect", "", _RUN_URL_ONE)
    assert empty_title.returncode == 2
    assert "TITLE must not be empty" in empty_title.stderr

    bad_url = _alert(sandbox, "open", "collect", "Title", "http://example.com/run")
    assert bad_url.returncode == 2
    assert "RUN_URL must start with https://" in bad_url.stderr

    no_token = _alert(sandbox, "open", "collect", "Title", _RUN_URL_ONE, token=None)
    assert no_token.returncode == 2
    assert "GITHUB_TOKEN is not set" in no_token.stderr

    assert _issues(sandbox) == []
    assert not sandbox.log.exists()


# ---------------------------------------------------------------------------
# ops/check_staleness.sh
# ---------------------------------------------------------------------------


def _seed_day(
    data: Path,
    day: str,
    *,
    issuer: str = "synthetic",
    ticker: str = "SYNA",
    stated: bool = True,
) -> None:
    """One stored file; without a stated date, ``day`` is only its fetch date."""
    directory = data / "raw" / issuer / ticker / day
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "20260101T000000Z.csv").write_text("fake holdings\n", encoding="utf-8")
    # The same layout as RawStore.write.
    meta = json.dumps({"as_of_hint": day if stated else None, "bytes": 14}, indent=2)
    (directory / "20260101T000000Z.meta.json").write_text(f"{meta}\n", encoding="utf-8")


def _staleness(data: Path, today: str | None) -> subprocess.CompletedProcess[str]:
    env_args = [
        "HOME=/tmp",
        "PATH=/usr/bin:/bin",
        "LC_ALL=C",
    ]
    argv = [str(ENV_BIN), "-i", *env_args, str(BASH), str(STALENESS_SCRIPT), str(data)]
    if today is not None:
        argv.append(today)
    return subprocess.run(argv, capture_output=True, text=True, check=False)


def test_staleness_script_is_executable_and_parses() -> None:
    assert os.access(STALENESS_SCRIPT, os.X_OK)
    result = subprocess.run(
        [str(BASH), "-n", str(STALENESS_SCRIPT)], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    text = STALENESS_SCRIPT.read_text(encoding="utf-8")
    assert "set -euo pipefail" in text
    assert "America/Toronto" in text
    assert "date -d " not in text


def test_staleness_limit_is_four_business_days(tmp_path: Path) -> None:
    data = tmp_path / "data"
    _seed_day(data, "2026-11-06")  # Friday

    sunday = _staleness(data, "2026-11-08")
    assert sunday.returncode == 0, sunday.stderr
    assert "newest data date 2026-11-06 is 0 business day(s)" in sunday.stdout

    thursday = _staleness(data, "2026-11-12")
    assert thursday.returncode == 0, thursday.stderr
    assert "is 4 business day(s)" in thursday.stdout

    for late in ("2026-11-13", "2026-11-14"):  # Friday, and the weekend after it
        stale = _staleness(data, late)
        assert stale.returncode == 1
        assert "stale collection" in stale.stderr
        assert "2026-11-06, 5 business days before" in stale.stderr
        assert "limit is 4" in stale.stderr
        assert "::error::staleness check failed" in stale.stdout


# TSX closures on weekdays: Boxing Day 2026 falls on a Saturday and is observed
# on Monday the 28th.
_CHRISTMAS = frozenset({date(2026, 12, 25), date(2026, 12, 28), date(2027, 1, 1)})
_EASTER = frozenset({date(2027, 3, 26)})  # Good Friday; the TSX trades on Easter Monday


def _weekdays(first: date, last: date) -> list[date]:
    days = [first + timedelta(days=offset) for offset in range((last - first).days + 1)]
    return [day for day in days if day.weekday() < 5]


def _trading_day_before(day: date, closed: frozenset[date], lag: int) -> date:
    while lag:
        day -= timedelta(days=1)
        if day.weekday() < 5 and day not in closed:
            lag -= 1
    return day


@pytest.mark.parametrize(
    ("first", "last", "closed", "weekdays"),
    [
        (date(2026, 12, 21), date(2027, 1, 8), _CHRISTMAS, 15),
        (date(2027, 3, 22), date(2027, 4, 2), _EASTER, 10),
    ],
    ids=["christmas-and-new-year", "easter"],
)
@pytest.mark.parametrize("lag", [1, 2], ids=["one-day-lag", "a-day-late"])
def test_market_closures_raise_no_false_alarm(
    tmp_path: Path, first: date, last: date, closed: frozenset[date], weekdays: int, lag: int
) -> None:
    runs = _weekdays(first, last)
    assert len(runs) == weekdays
    for today in runs:
        # Each run sees the store as the collection of that day leaves it.
        _seed_day(tmp_path / "data", _trading_day_before(today, closed, lag).isoformat())
        result = _staleness(tmp_path / "data", today.isoformat())
        assert result.returncode == 0, f"{today}: {result.stderr}"


def test_a_collection_that_stops_before_christmas_is_still_noticed(tmp_path: Path) -> None:
    data = tmp_path / "data"
    _seed_day(data, "2026-12-22")
    assert _staleness(data, "2026-12-28").returncode == 0
    assert _staleness(data, "2026-12-29").returncode == 1


def test_staleness_uses_the_newest_data_date(tmp_path: Path) -> None:
    data = tmp_path / "data"
    _seed_day(data, "2026-12-10", issuer="synthetic", ticker="SYNA")
    _seed_day(data, "2026-12-18", issuer="bmo", ticker="ZBML")
    _seed_day(data, "2026-12-15", issuer="purpose", ticker="PRPA")

    fresh = _staleness(data, "2026-12-22")
    assert fresh.returncode == 0, fresh.stderr
    assert "newest data date 2026-12-18" in fresh.stdout


def test_fetch_dates_and_future_dates_do_not_hide_a_stall(tmp_path: Path) -> None:
    data = tmp_path / "data"
    _seed_day(data, "2026-12-10")
    # A quarterly PDF states no date to the store, so it sits under its fetch date.
    _seed_day(data, "2026-12-22", ticker="SYNQ", stated=False)
    _seed_day(data, "2027-12-10", ticker="SYNB")

    result = _staleness(data, "2026-12-22")
    assert result.returncode == 1
    assert "newest data date in the data repository is 2026-12-10" in result.stderr


def test_a_store_without_any_data_date_fails_clearly(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    undated = tmp_path / "undated"
    _seed_day(undated, "2026-12-21", stated=False)

    for data in (empty, undated):
        result = _staleness(data, "2026-12-21")
        assert result.returncode == 1
        assert "no file with a stated data date" in result.stderr
        assert "::error::staleness check failed" in result.stdout


def test_staleness_rejects_bad_arguments(tmp_path: Path) -> None:
    missing = _staleness(tmp_path / "absent", "2026-12-21")
    assert missing.returncode == 2
    assert "data checkout not found" in missing.stderr

    data = tmp_path / "data"
    _seed_day(data, "2026-12-18")
    bad_date = _staleness(data, "21/12/2026")
    assert bad_date.returncode == 2
    assert "TODAY must be YYYY-MM-DD" in bad_date.stderr

    no_args = subprocess.run(
        [str(BASH), str(STALENESS_SCRIPT)], capture_output=True, text=True, check=False
    )
    assert no_args.returncode == 2
    assert "usage: ops/check_staleness.sh" in no_args.stderr


# ---------------------------------------------------------------------------
# Workflow wiring (.github/workflows/collect.yml and pages.yml)
# ---------------------------------------------------------------------------


def _load_workflow(path: Path) -> dict[str, Any]:
    document: dict[Any, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
    # PyYAML resolves the unquoted ``on:`` key to the boolean True (YAML 1.1).
    if True in document:
        document["on"] = document.pop(True)
    return document


def _steps(document: dict[str, Any], job: str) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = document["jobs"][job]["steps"]
    return steps


def _alert_steps(steps: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any]]:
    opens = [step for step in steps if "ops/alert_issue.sh open " in step.get("run", "")]
    closes = [step for step in steps if "ops/alert_issue.sh close " in step.get("run", "")]
    assert len(opens) == 1
    assert len(closes) == 1
    return opens[0], closes[0]


def test_collect_workflow_grants_issues_write_only_to_the_collect_job() -> None:
    document = _load_workflow(COLLECT_WORKFLOW)
    assert document["permissions"] == {"contents": "read"}
    jobs = document["jobs"]
    assert jobs["collect"]["permissions"] == {"contents": "read", "issues": "write"}
    for job in jobs.values():
        assert "issues" not in job["permissions"] or job is jobs["collect"]


def test_collect_workflow_alert_steps_open_on_failure_or_timeout_and_close_on_success() -> None:
    steps = _steps(_load_workflow(COLLECT_WORKFLOW), "collect")
    opener, closer = _alert_steps(steps)

    # A timeout cancels the job, so failure() alone would stay silent.
    assert opener["if"] == "failure() || cancelled()"
    assert "ops/alert_issue.sh open collect " in opener["run"]
    assert "Scheduled collection is failing" in opener["run"]
    assert '"$RUN_URL"' in opener["run"]
    assert opener["env"]["GITHUB_TOKEN"] == "${{ github.token }}"
    assert opener["env"]["RUN_URL"] == (
        "${{ github.server_url }}/${{ github.repository }}/actions/runs/${{ github.run_id }}"
    )

    assert closer["if"] == "success()"
    assert "ops/alert_issue.sh close collect " in closer["run"]
    assert "Scheduled collection is failing" in closer["run"]
    assert '"$RUN_URL"' in closer["run"]
    assert closer["env"]["GITHUB_TOKEN"] == "${{ github.token }}"
    assert closer["env"]["RUN_URL"] == opener["env"]["RUN_URL"]

    assert steps[-2] is opener
    assert steps[-1] is closer
    assert steps.index(opener) > steps.index(
        next(step for step in steps if "ops/actions_collect.sh" in step.get("run", ""))
    )


def test_collect_workflow_judges_freshness_only_after_collecting() -> None:
    steps = _steps(_load_workflow(COLLECT_WORKFLOW), "collect")
    [staleness] = [step for step in steps if "check_staleness" in step.get("run", "")]
    [collect] = [step for step in steps if "ops/actions_collect.sh" in step.get("run", "")]
    opener, _ = _alert_steps(steps)

    assert staleness["run"] == "ops/check_staleness.sh data"
    assert steps.index(collect) < steps.index(staleness) < steps.index(opener)
    # Nothing about freshness can hold the collection back, and a failed
    # collection does not hide a stale store.
    assert "if" not in collect
    assert collect["id"] == "collect"
    assert staleness["if"] == "${{ !cancelled() && steps.collect.outcome != 'skipped' }}"
    assert "continue-on-error" not in staleness


def test_pages_workflow_grants_issues_write_only_to_the_build_job() -> None:
    document = _load_workflow(PAGES_WORKFLOW)
    assert document["permissions"] == {"contents": "read"}
    assert document["jobs"]["build"]["permissions"] == {"contents": "read", "issues": "write"}
    assert document["jobs"]["deploy"]["permissions"] == {
        "pages": "write",
        "id-token": "write",
    }
    for name, job in document["jobs"].items():
        assert "issues" not in job["permissions"] or name == "build"


def test_pages_workflow_alert_steps_open_on_failure_or_timeout_and_close_on_success() -> None:
    document = _load_workflow(PAGES_WORKFLOW)
    steps = _steps(document, "build")
    opener, closer = _alert_steps(steps)

    # A timeout cancels the job, so failure() alone would stay silent.
    assert opener["if"] == "failure() || cancelled()"
    assert "ops/alert_issue.sh open pages " in opener["run"]
    assert "Pages digest build is failing" in opener["run"]
    assert '"$RUN_URL"' in opener["run"]
    assert opener["env"]["GITHUB_TOKEN"] == "${{ github.token }}"
    assert opener["env"]["RUN_URL"] == (
        "${{ github.server_url }}/${{ github.repository }}/actions/runs/${{ github.run_id }}"
    )

    assert closer["if"] == "success()"
    assert "ops/alert_issue.sh close pages " in closer["run"]
    assert "Pages digest build is failing" in closer["run"]
    assert '"$RUN_URL"' in closer["run"]
    assert closer["env"]["GITHUB_TOKEN"] == "${{ github.token }}"
    assert closer["env"]["RUN_URL"] == opener["env"]["RUN_URL"]

    assert steps[-2] is opener
    assert steps[-1] is closer
    assert steps.index(opener) > steps.index(
        next(step for step in steps if "upload-pages-artifact" in str(step.get("uses", "")))
    )

    deploy_steps = _steps(document, "deploy")
    assert not any("ops/alert_issue.sh" in step.get("run", "") for step in deploy_steps)
