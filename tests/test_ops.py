"""Tests for the launchd schedule, the daily guard and the ops scripts.

Every run of ``ops/run_collect.sh``, ``ops/collect_guard.sh`` or
``ops/install_launchd.sh`` goes through ``/usr/bin/env -i`` with a temporary
shim directory holding ``uv`` and ``etfh`` doubles, so nothing comes from the
host: no inherited ``PATH`` (a real ``uv`` installed on the machine is never
found), no repository ``.env`` outside the sandbox, and no environment
variable the test did not set. ``ETFH_UV_DIRS`` is set explicitly wherever the
script's own uv search must not probe the host. The guard's clock is fake
through ``ETFH_GUARD_NOW``, so these tests never read the real time.
"""

from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
OPS_DIR = REPO_ROOT / "ops"
PLIST_PATH = OPS_DIR / "launchd" / "com.etfh.collect.plist"
ENV_BIN = Path("/usr/bin/env")
BASH = Path("/bin/bash")

_UV_SHIM = """#!/bin/bash
set -u
printf '%s\\n' "$*" >> "$ETFH_TEST_UV_LOG"
printf 'leak=%s path=%s\\n' "${ETFH_TEST_LEAK-<unset>}" "$PATH" >> "$ETFH_TEST_ENV_LOG"
if [ "${1:-}" = "run" ]; then
    shift
    if [ "${1:-}" = "etfh" ]; then
        shift
    fi
    exec "$ETFH_TEST_BIN/etfh" "$@"
fi
exit 0
"""

_ETFH_SHIM = """#!/bin/bash
set -u
printf '%s\\n' "$*" >> "$ETFH_TEST_ETFH_LOG"
case "${1:-}" in
    collect)
        printf '%s' "${ETFH_TEST_COLLECT_OUTPUT-}"
        exit "${ETFH_TEST_COLLECT_EXIT:-0}"
        ;;
    collect-aum)
        printf '%s' "${ETFH_TEST_METRICS_OUTPUT-}"
        exit "${ETFH_TEST_METRICS_EXIT:-0}"
        ;;
    build) exit "${ETFH_TEST_BUILD_EXIT:-0}" ;;
    qa) exit "${ETFH_TEST_QA_EXIT:-0}" ;;
    verify-raw) exit "${ETFH_TEST_VERIFY_EXIT:-0}" ;;
    sync-raw)
        printf '%s' "${ETFH_TEST_SYNC_OUTPUT-}"
        exit "${ETFH_TEST_SYNC_EXIT:-0}"
        ;;
esac
exit 0
"""


@dataclass(frozen=True)
class Sandbox:
    """A throwaway checkout plus the logs written by the shims."""

    home: Path
    repo: Path
    bin_dir: Path
    uv_log: Path
    etfh_log: Path
    env_log: Path

    @property
    def stamp(self) -> Path:
        return self.repo / ".cache" / "etfh" / "last-collect-date"

    @property
    def guard_log(self) -> Path:
        return self.home / "Library" / "Logs" / "etfh" / "guard.log"


def _write_executable(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


def _sandbox(tmp_path: Path) -> Sandbox:
    """A fake checkout with the real ops scripts and fake ``uv``/``etfh``."""
    home = tmp_path / "home"
    repo = home / "repo"
    bin_dir = tmp_path / "bin"
    (repo / "ops" / "launchd").mkdir(parents=True)
    bin_dir.mkdir()
    for name in (
        "run_collect.sh",
        "collect_budget.sh",
        "collect_guard.sh",
        "install_launchd.sh",
        "sync_from_data_repo.sh",
    ):
        shutil.copy(OPS_DIR / name, repo / "ops" / name)
    for name in ("com.etfh.collect.plist", "com.etfh.collect-sync.plist"):
        shutil.copy(OPS_DIR / "launchd" / name, repo / "ops" / "launchd" / name)
    _write_executable(bin_dir / "uv", _UV_SHIM)
    _write_executable(bin_dir / "etfh", _ETFH_SHIM)
    return Sandbox(
        home=home,
        repo=repo,
        bin_dir=bin_dir,
        uv_log=tmp_path / "uv.log",
        etfh_log=tmp_path / "etfh.log",
        env_log=tmp_path / "env.log",
    )


def _run(
    script: Path,
    sandbox: Sandbox,
    *,
    args: tuple[str, ...] = (),
    path: str | None = None,
    uv_dirs: str | None = "",
    build_exit: int = 0,
    qa_exit: int = 0,
    verify_exit: int = 0,
    sync_exit: int = 0,
    sync_output: str = "",
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run ``script`` under ``env -i`` with only the values set below.

    ``uv_dirs=None`` leaves ``ETFH_UV_DIRS`` unset so the script uses its
    built-in search list; the default empty string switches that search off.
    """
    env_args = [
        f"HOME={sandbox.home}",
        f"PATH={path if path is not None else f'{sandbox.bin_dir}:/usr/bin:/bin'}",
        "LC_ALL=C",
        f"ETFH_TEST_BIN={sandbox.bin_dir}",
        f"ETFH_TEST_UV_LOG={sandbox.uv_log}",
        f"ETFH_TEST_ETFH_LOG={sandbox.etfh_log}",
        f"ETFH_TEST_ENV_LOG={sandbox.env_log}",
        "ETFH_TEST_COLLECT_EXIT=0",
        "ETFH_TEST_METRICS_EXIT=0",
        f"ETFH_TEST_BUILD_EXIT={build_exit}",
        f"ETFH_TEST_QA_EXIT={qa_exit}",
        f"ETFH_TEST_VERIFY_EXIT={verify_exit}",
        f"ETFH_TEST_SYNC_EXIT={sync_exit}",
        f"ETFH_TEST_SYNC_OUTPUT={sync_output}",
    ]
    if uv_dirs is not None:
        env_args.append(f"ETFH_UV_DIRS={uv_dirs}")
    for key, value in (extra_env or {}).items():
        env_args.append(f"{key}={value}")
    command = [str(ENV_BIN), "-i", *env_args, str(BASH), str(script), *args]
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        check=False,
        cwd=sandbox.home,
    )


def _run_collect(
    sandbox: Sandbox,
    *,
    path: str | None = None,
    uv_dirs: str | None = "",
    build_exit: int = 0,
    qa_exit: int = 0,
    collect_output: str = "",
    metrics_output: str = "",
) -> subprocess.CompletedProcess[str]:
    return _run(
        sandbox.repo / "ops" / "run_collect.sh",
        sandbox,
        path=path,
        uv_dirs=uv_dirs,
        build_exit=build_exit,
        qa_exit=qa_exit,
        extra_env={
            "ETFH_TEST_COLLECT_OUTPUT": collect_output,
            "ETFH_TEST_METRICS_OUTPUT": metrics_output,
        },
    )


def _run_guard(
    sandbox: Sandbox,
    *,
    now: str,
    args: tuple[str, ...] = (),
    collect_output: str = "",
    metrics_output: str = "",
    qa_exit: int = 0,
    sync_exit: int = 0,
    sync_output: str = "",
) -> subprocess.CompletedProcess[str]:
    return _run(
        sandbox.repo / "ops" / "collect_guard.sh",
        sandbox,
        args=args,
        qa_exit=qa_exit,
        sync_exit=sync_exit,
        sync_output=sync_output,
        extra_env={
            "ETFH_GUARD_NOW": now,
            "ETFH_TEST_COLLECT_OUTPUT": collect_output,
            "ETFH_TEST_METRICS_OUTPUT": metrics_output,
        },
    )


def _seed_env(sandbox: Sandbox) -> None:
    """A repository ``.env`` with the user agent ``run_collect.sh`` requires."""
    (sandbox.repo / ".env").write_text(
        'ETFH_USER_AGENT="etfh-tests/1 (tests@example.com)"\n', encoding="utf-8"
    )


def _stamp(sandbox: Sandbox) -> str | None:
    return sandbox.stamp.read_text(encoding="utf-8").strip() if sandbox.stamp.is_file() else None


def _load_plist() -> dict[str, object]:
    return plistlib.loads(PLIST_PATH.read_bytes())


def test_plist_has_the_expected_job_and_schedule() -> None:
    plist = _load_plist()
    assert plist["Label"] == "com.etfh.collect"
    assert plist["ProgramArguments"] == ["/bin/bash", "__REPO__/ops/collect_guard.sh"]
    assert plist["WorkingDirectory"] == "__REPO__"
    assert plist["StartInterval"] == 1800
    assert plist["RunAtLoad"] is True
    assert "StartCalendarInterval" not in plist


def test_plist_log_paths_use_the_home_placeholder() -> None:
    plist = _load_plist()
    assert plist["StandardOutPath"] == "__HOME__/Library/Logs/etfh/collect.log"
    assert plist["StandardErrorPath"] == "__HOME__/Library/Logs/etfh/collect.err.log"


def test_plist_documents_placeholders_and_hardcodes_no_paths() -> None:
    text = PLIST_PATH.read_text(encoding="utf-8")
    assert "__REPO__" in text
    assert "__HOME__" in text
    assert str(REPO_ROOT) not in text
    assert "/Users/" not in text


def test_scripts_pass_bash_syntax_check() -> None:
    for name in (
        "run_collect.sh",
        "collect_budget.sh",
        "collect_guard.sh",
        "install_launchd.sh",
        "sync_from_data_repo.sh",
    ):
        result = subprocess.run(
            [str(BASH), "-n", str(OPS_DIR / name)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"{name}: {result.stderr}"


def test_guard_script_is_executable() -> None:
    assert os.access(OPS_DIR / "collect_guard.sh", os.X_OK)


def test_run_collect_script_calls_collect_metrics_build_and_qa() -> None:
    text = (OPS_DIR / "run_collect.sh").read_text(encoding="utf-8")
    assert "set -euo pipefail" in text
    assert '. "$REPO/ops/collect_budget.sh"' in text
    assert "uv run etfh collect --kind daily --max-minutes" in text
    assert "uv run etfh collect --kind quarterly --max-minutes" in text
    assert 'uv run etfh collect-aum --date today --raw "$REPO/raw"' in text
    assert 'BUILD_ARGS=(--raw "$REPO/raw" --out "$REPO/build")' in text
    assert 'uv run etfh build "${BUILD_ARGS[@]}"' in text
    assert 'uv run etfh qa --db "$REPO/build/etfh.duckdb"' in text
    assert 'REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"' in text


@pytest.mark.parametrize(
    ("elapsed_minutes", "budget"),
    [(0, 27), (17, 10), (22, 5), (26, 5), (32, 5), (33, 0), (44, 0)],
)
def test_quarterly_budget_follows_the_daily_pass(elapsed_minutes: int, budget: int) -> None:
    script = OPS_DIR / "collect_budget.sh"
    result = subprocess.run(
        [str(BASH), "-c", f'. "{script}"; quarterly_minutes {elapsed_minutes * 60}'],
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == str(budget)


def test_run_collect_loads_dotenv_and_requires_a_user_agent() -> None:
    text = (OPS_DIR / "run_collect.sh").read_text(encoding="utf-8")
    assert 'if [ -f "$REPO/.env" ]' in text
    assert "set -a" in text
    assert '. "$REPO/.env"' in text
    assert "set +a" in text
    assert 'if [ -z "${ETFH_USER_AGENT:-}" ]' in text
    assert "ETFH_USER_AGENT is not set" in text
    assert 'if [ "${ETFH_OPENFIGI:-0}" = "1" ]' in text
    assert "BUILD_ARGS+=(--openfigi)" in text
    assert 'exit "$QA_STATUS"' in text


def test_run_collect_prepends_the_usual_uv_locations_to_path() -> None:
    text = (OPS_DIR / "run_collect.sh").read_text(encoding="utf-8")
    assert (
        'UV_DIRS="${ETFH_UV_DIRS-$HOME/.local/bin:$HOME/.cargo/bin:/opt/homebrew/bin:/usr/local/bin}"'
        in text
    )
    assert 'if [ -n "$UV_DIRS" ]' in text
    assert 'export PATH="$UV_DIRS:${PATH}"' in text


def test_run_collect_fails_clearly_without_a_user_agent(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    result = _run_collect(sandbox)
    assert result.returncode == 2
    assert "ETFH_USER_AGENT is not set" in result.stderr
    assert not sandbox.uv_log.exists()


def test_run_collect_ignores_a_user_agent_from_the_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = _sandbox(tmp_path)
    monkeypatch.setenv("ETFH_USER_AGENT", "host-agent/1 (host@example.com)")
    result = _run_collect(sandbox)
    assert result.returncode == 2
    assert "ETFH_USER_AGENT is not set" in result.stderr
    assert not sandbox.uv_log.exists()


def test_run_collect_fails_clearly_when_uv_is_missing(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    (sandbox.bin_dir / "uv").unlink()
    result = _run_collect(sandbox, uv_dirs="")
    assert result.returncode == 2
    assert "uv is not on PATH" in result.stderr
    assert not sandbox.uv_log.exists()


def test_run_collect_finds_uv_in_the_user_local_bin(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    local_bin = sandbox.home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    (sandbox.bin_dir / "uv").rename(local_bin / "uv")
    _seed_env(sandbox)
    result = _run_collect(sandbox, path="/usr/bin:/bin", uv_dirs=None)
    assert result.returncode == 0, result.stderr
    assert sandbox.etfh_log.read_text(encoding="utf-8").splitlines()[0] == (
        f"collect --kind daily --max-minutes 25 --date today --raw {sandbox.repo}/raw"
    )
    assert f"path={local_bin}:" in sandbox.env_log.read_text(encoding="utf-8")


def test_run_collect_loads_env_and_runs_collect_metrics_build_qa(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    (sandbox.repo / ".env").write_text(
        'ETFH_USER_AGENT="etfh-tests/1 (tests@example.com)"\nOPENFIGI_API_KEY=super-secret-value\n',
        encoding="utf-8",
    )
    result = _run_collect(sandbox)
    assert result.returncode == 0, result.stderr
    assert "super-secret-value" not in result.stdout + result.stderr
    assert sandbox.etfh_log.read_text(encoding="utf-8").splitlines() == [
        f"collect --kind daily --max-minutes 25 --date today --raw {sandbox.repo}/raw",
        f"collect-aum --date today --raw {sandbox.repo}/raw",
        f"collect --kind quarterly --max-minutes 27 --date today --raw {sandbox.repo}/raw",
        f"sources --health --raw {sandbox.repo}/raw --date today",
        f"build --raw {sandbox.repo}/raw --out {sandbox.repo}/build",
        f"qa --db {sandbox.repo}/build/etfh.duckdb",
    ]
    assert "--openfigi" not in sandbox.uv_log.read_text(encoding="utf-8")


def test_run_collect_child_environment_is_only_what_the_test_sets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = _sandbox(tmp_path)
    _seed_env(sandbox)
    decoy = tmp_path / "host-bin"
    decoy.mkdir()
    _write_executable(decoy / "uv", "#!/bin/bash\nexit 99\n")
    monkeypatch.setenv("ETFH_TEST_LEAK", "from-the-host")
    monkeypatch.setenv("PATH", f"{decoy}:{os.environ['PATH']}")

    result = _run_collect(sandbox)

    assert result.returncode == 0, result.stderr
    lines = sandbox.env_log.read_text(encoding="utf-8").splitlines()
    assert lines
    assert all(line == f"leak=<unset> path={sandbox.bin_dir}:/usr/bin:/bin" for line in lines)


def test_run_collect_passes_openfigi_when_the_env_asks_for_it(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    (sandbox.repo / ".env").write_text(
        'ETFH_USER_AGENT="etfh-tests/1 (tests@example.com)"\nETFH_OPENFIGI=1\n',
        encoding="utf-8",
    )
    result = _run_collect(sandbox)
    assert result.returncode == 0, result.stderr
    assert sandbox.etfh_log.read_text(encoding="utf-8").splitlines()[4] == (
        f"build --raw {sandbox.repo}/raw --out {sandbox.repo}/build --openfigi"
    )


def test_run_collect_continues_to_qa_after_a_metrics_problem(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    _seed_env(sandbox)
    result = _run(
        sandbox.repo / "ops" / "run_collect.sh",
        sandbox,
        extra_env={"ETFH_TEST_METRICS_EXIT": "1"},
    )
    assert result.returncode == 0, result.stderr
    assert "collect-aum exited 1" in result.stderr
    assert any(
        line.startswith("build --raw")
        for line in sandbox.etfh_log.read_text(encoding="utf-8").splitlines()
    )


def test_run_collect_continues_to_qa_after_a_build_problem(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    _seed_env(sandbox)
    result = _run_collect(sandbox, build_exit=1)
    assert result.returncode == 0, result.stderr
    assert "build exited 1" in result.stderr
    assert any(
        line.startswith("qa --db")
        for line in sandbox.etfh_log.read_text(encoding="utf-8").splitlines()
    )


def test_run_collect_exits_with_the_qa_status(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    _seed_env(sandbox)
    result = _run_collect(sandbox, qa_exit=3)
    assert result.returncode == 3
    assert "qa_exit=3" in result.stdout


def test_install_script_prints_bootstrap_without_running_launchctl(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    marker = tmp_path / "launchctl-was-called"
    _write_executable(sandbox.bin_dir / "launchctl", f"#!/bin/bash\ntouch {marker}\nexit 0\n")

    result = _run(sandbox.repo / "ops" / "install_launchd.sh", sandbox)

    assert result.returncode == 0, result.stderr
    assert not marker.exists()
    assert f"launchctl bootstrap gui/{os.getuid()}" in result.stdout
    assert (
        str(sandbox.home / "Library" / "LaunchAgents" / "com.etfh.collect.plist") in result.stdout
    )


def test_install_script_substitutes_placeholders(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    result = _run(sandbox.repo / "ops" / "install_launchd.sh", sandbox)
    assert result.returncode == 0, result.stderr

    installed = sandbox.home / "Library" / "LaunchAgents" / "com.etfh.collect.plist"
    assert installed.is_file()
    data = plistlib.loads(installed.read_bytes())
    assert data["ProgramArguments"] == ["/bin/bash", f"{sandbox.repo}/ops/collect_guard.sh"]
    assert data["WorkingDirectory"] == str(sandbox.repo)
    assert data["StartInterval"] == 1800
    assert data["RunAtLoad"] is True
    assert data["StandardOutPath"] == f"{sandbox.home}/Library/Logs/etfh/collect.log"
    assert data["StandardErrorPath"] == f"{sandbox.home}/Library/Logs/etfh/collect.err.log"
    text = installed.read_text(encoding="utf-8")
    assert "__REPO__" not in text
    assert "__HOME__" not in text
    assert (sandbox.home / "Library" / "Logs" / "etfh").is_dir()


# ---------------------------------------------------------------------------
# Daily guard (D64)
# ---------------------------------------------------------------------------


def test_guard_does_nothing_when_today_is_already_stamped(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    _seed_env(sandbox)
    sandbox.stamp.parent.mkdir(parents=True)
    sandbox.stamp.write_text("2026-10-23\n", encoding="utf-8")

    result = _run_guard(sandbox, now="2026-10-23 20:15")

    assert result.returncode == 0, result.stderr
    assert not sandbox.etfh_log.exists()
    assert _stamp(sandbox) == "2026-10-23"


def test_guard_waits_for_1800_when_yesterday_was_collected(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    _seed_env(sandbox)
    sandbox.stamp.parent.mkdir(parents=True)
    sandbox.stamp.write_text("2026-10-22\n", encoding="utf-8")

    result = _run_guard(sandbox, now="2026-10-23 09:30")

    assert result.returncode == 0, result.stderr
    assert not sandbox.etfh_log.exists()
    assert _stamp(sandbox) == "2026-10-22"


def test_guard_collects_after_1800_and_stamps_the_day(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    _seed_env(sandbox)
    sandbox.stamp.parent.mkdir(parents=True)
    sandbox.stamp.write_text("2026-10-22\n", encoding="utf-8")

    result = _run_guard(
        sandbox,
        now="2026-10-23 18:00",
        collect_output="fetched source=bmo_daily fund=ZEM raw/x.xlsx\n",
    )

    assert result.returncode == 0, result.stderr
    assert sandbox.etfh_log.read_text(encoding="utf-8").splitlines()[0] == (
        f"collect --kind daily --max-minutes 25 --date today --raw {sandbox.repo}/raw"
    )
    assert _stamp(sandbox) == "2026-10-23"
    log = sandbox.guard_log.read_text(encoding="utf-8")
    assert "starting collection (last=2026-10-22, now=2026-10-23 18:00)" in log
    assert "stamped 2026-10-23" in log


def test_guard_collects_immediately_after_a_missed_day(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    _seed_env(sandbox)
    sandbox.stamp.parent.mkdir(parents=True)
    sandbox.stamp.write_text("2026-10-21\n", encoding="utf-8")

    result = _run_guard(
        sandbox,
        now="2026-10-23 09:30",
        collect_output="unchanged source=purpose_daily fund=PDF\n",
    )

    assert result.returncode == 0, result.stderr
    assert _stamp(sandbox) == "2026-10-23"
    assert "stamped 2026-10-23" in sandbox.guard_log.read_text(encoding="utf-8")


def test_guard_collects_on_first_run_without_a_stamp(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    _seed_env(sandbox)

    result = _run_guard(
        sandbox,
        now="2026-10-23 10:00",
        collect_output="fetched source=syn_csv fund=SYNA raw/x.csv\n",
    )

    assert result.returncode == 0, result.stderr
    assert _stamp(sandbox) == "2026-10-23"


def test_guard_does_not_stamp_when_nothing_was_fetched(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    _seed_env(sandbox)

    result = _run_guard(sandbox, now="2026-10-23 19:00")

    assert result.returncode == 0, result.stderr
    assert _stamp(sandbox) is None
    log = sandbox.guard_log.read_text(encoding="utf-8")
    assert "not stamped; retry in 30 min" in log
    # the build and QA still ran, so the next 30-minute tick retries the day
    assert sandbox.etfh_log.read_text(encoding="utf-8").splitlines()[-1].startswith("qa --db")


def test_guard_stamps_when_only_metrics_were_collected(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    _seed_env(sandbox)

    result = _run_guard(
        sandbox,
        now="2026-10-23 19:00",
        metrics_output="unchanged source=bmo_metrics fund=ZEM\n",
    )

    assert result.returncode == 0, result.stderr
    assert _stamp(sandbox) == "2026-10-23"


def test_guard_keeps_the_day_open_when_qa_fails(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    _seed_env(sandbox)

    result = _run_guard(sandbox, now="2026-10-23 19:00", qa_exit=3)

    assert result.returncode == 0, result.stderr
    assert "qa_exit=3" in result.stdout
    assert "done rc=3; nothing fetched" in sandbox.guard_log.read_text(encoding="utf-8")


def test_guard_rejects_an_invalid_fake_clock(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    _seed_env(sandbox)

    result = _run_guard(sandbox, now="23/10/2026 09:00")

    assert result.returncode == 2
    assert "ETFH_GUARD_NOW must be 'YYYY-MM-DD HH:MM'" in result.stderr
    assert not sandbox.etfh_log.exists()
    assert _stamp(sandbox) is None


def test_guard_state_file_lives_under_the_repo_cache(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    _seed_env(sandbox)

    _run_guard(
        sandbox,
        now="2026-10-23 19:00",
        collect_output="unchanged source=syn_csv fund=SYNA\n",
    )

    assert sandbox.stamp == sandbox.repo / ".cache" / "etfh" / "last-collect-date"
    assert sandbox.stamp.is_file()
    assert Path(f"{sandbox.repo}/.cache/etfh").is_dir()


# ---------------------------------------------------------------------------
# Data-repository sync (D77, D92)
# ---------------------------------------------------------------------------

GIT = shutil.which("git")
SYNC_PLIST_PATH = OPS_DIR / "launchd" / "com.etfh.collect-sync.plist"


def _git(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    assert GIT is not None
    return subprocess.run(
        [GIT, *args],
        capture_output=True,
        text=True,
        check=False,
        cwd=cwd,
    )


def _data_checkout(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A bare remote, a seed clone that pushes to it and a consumer checkout."""
    remote = tmp_path / "data-remote.git"
    seed = tmp_path / "data-seed"
    checkout = tmp_path / "data-checkout"
    assert _git("init", "-q", "--bare", str(remote)).returncode == 0
    assert _git("-C", str(remote), "symbolic-ref", "HEAD", "refs/heads/main").returncode == 0
    assert _git("init", "-q", str(seed)).returncode == 0
    assert _git("-C", str(seed), "symbolic-ref", "HEAD", "refs/heads/main").returncode == 0
    assert _git("-C", str(seed), "config", "user.name", "Sync Test").returncode == 0
    assert _git("-C", str(seed), "config", "user.email", "sync@example.invalid").returncode == 0
    raw_file = seed / "raw" / "synthetic" / "SYNA" / "2026-10-29" / "20261029T220000Z.csv"
    raw_file.parent.mkdir(parents=True)
    raw_file.write_text("ticker,weight\nMAPL,0.5\n", encoding="utf-8")
    assert _git("-C", str(seed), "add", "-A").returncode == 0
    assert _git("-C", str(seed), "commit", "-q", "-m", "data: seed").returncode == 0
    assert _git("-C", str(seed), "remote", "add", "origin", str(remote)).returncode == 0
    assert _git("-C", str(seed), "push", "-q", "origin", "main").returncode == 0
    assert _git("clone", "-q", str(remote), str(checkout)).returncode == 0
    return remote, seed, checkout


def _push_new_day(seed: Path, ticker: str = "SYNB") -> str:
    relative = f"raw/synthetic/{ticker}/2026-10-30/20261030T220000Z.csv"
    path = seed / relative
    path.parent.mkdir(parents=True)
    path.write_text("ticker,weight\nMAPL,0.6\n", encoding="utf-8")
    assert _git("-C", str(seed), "add", "-A").returncode == 0
    assert _git("-C", str(seed), "commit", "-q", "-m", "data: next day").returncode == 0
    assert _git("-C", str(seed), "push", "-q", "origin", "main").returncode == 0
    return relative


def _run_sync(
    sandbox: Sandbox,
    checkout: Path,
    raw_dir: Path,
    *,
    path: str | None = None,
    uv_dirs: str | None = "",
    build_exit: int = 0,
    qa_exit: int = 0,
    verify_exit: int = 0,
    sync_exit: int = 0,
    sync_output: str = "",
) -> subprocess.CompletedProcess[str]:
    return _run(
        sandbox.repo / "ops" / "sync_from_data_repo.sh",
        sandbox,
        args=(str(checkout), str(raw_dir)),
        path=path,
        uv_dirs=uv_dirs,
        build_exit=build_exit,
        qa_exit=qa_exit,
        verify_exit=verify_exit,
        sync_exit=sync_exit,
        sync_output=sync_output,
    )


def test_sync_pulls_verifies_syncs_builds_and_reports_qa(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    _remote, seed, checkout = _data_checkout(tmp_path)
    relative = _push_new_day(seed)
    raw_dir = tmp_path / "mac-raw"

    result = _run_sync(sandbox, checkout, raw_dir)

    assert result.returncode == 0, result.stderr
    assert (checkout / relative).is_file()
    assert sandbox.etfh_log.read_text(encoding="utf-8").splitlines() == [
        f"verify-raw --raw {checkout}/raw",
        f"sync-raw --from {checkout}/raw --to {raw_dir}",
        f"build --raw {raw_dir} --out {sandbox.repo}/build",
        f"qa --db {sandbox.repo}/build/etfh.duckdb",
    ]
    assert f"synced raw from {checkout} to {raw_dir}" in result.stdout
    assert "etfh: sync done" in result.stdout
    assert "qa_exit=0" in result.stdout


def test_sync_loads_dotenv_for_build_options_without_echoing_secrets(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    _remote, _seed, checkout = _data_checkout(tmp_path)
    (sandbox.repo / ".env").write_text(
        "OPENFIGI_API_KEY=super-secret-value\nETFH_OPENFIGI=1\n", encoding="utf-8"
    )

    result = _run_sync(sandbox, checkout, tmp_path / "mac-raw")

    assert result.returncode == 0, result.stderr
    assert "super-secret-value" not in result.stdout + result.stderr
    lines = sandbox.etfh_log.read_text(encoding="utf-8").splitlines()
    assert lines[2] == (f"build --raw {tmp_path / 'mac-raw'} --out {sandbox.repo}/build --openfigi")


def test_sync_uses_the_same_uv_search_list_as_collect(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    _remote, _seed, checkout = _data_checkout(tmp_path)
    local_bin = sandbox.home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    (sandbox.bin_dir / "uv").rename(local_bin / "uv")

    result = _run_sync(
        sandbox,
        checkout,
        tmp_path / "mac-raw",
        path="/usr/bin:/bin",
        uv_dirs=None,
    )

    assert result.returncode == 0, result.stderr
    assert f"path={local_bin}:" in sandbox.env_log.read_text(encoding="utf-8")


def test_sync_reports_conflicts_and_exits_nonzero_before_building(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    _remote, _seed, checkout = _data_checkout(tmp_path)
    conflict_output = (
        f"sync {checkout}/raw -> {tmp_path / 'mac-raw'}: 0 copied, 0 identical, 1 conflict(s)\n"
        "conflict: synthetic/SYNA/2026-10-29/20261029T220000Z.csv: "
        "destination holds different bytes, not overwritten\n"
    )

    result = _run_sync(
        sandbox,
        checkout,
        tmp_path / "mac-raw",
        sync_exit=1,
        sync_output=conflict_output,
    )

    assert result.returncode == 1
    assert "conflict: synthetic/SYNA/" in result.stdout
    assert "sync-raw exited 1" in result.stderr
    assert "synced raw from" not in result.stdout
    assert sandbox.etfh_log.read_text(encoding="utf-8").splitlines() == [
        f"verify-raw --raw {checkout}/raw",
        f"sync-raw --from {checkout}/raw --to {tmp_path / 'mac-raw'}",
    ]


def test_sync_stops_when_verification_fails(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    _remote, _seed, checkout = _data_checkout(tmp_path)

    result = _run_sync(sandbox, checkout, tmp_path / "mac-raw", verify_exit=1)

    assert result.returncode == 1
    assert "synced raw from" not in result.stdout
    assert sandbox.etfh_log.read_text(encoding="utf-8").splitlines() == [
        f"verify-raw --raw {checkout}/raw"
    ]


def test_sync_stops_when_the_pull_cannot_fast_forward(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    _remote, seed, checkout = _data_checkout(tmp_path)
    _push_new_day(seed)
    local = checkout / "local.txt"
    local.write_text("diverged\n", encoding="utf-8")
    assert _git("-C", str(checkout), "config", "user.name", "Sync Test").returncode == 0
    assert _git("-C", str(checkout), "config", "user.email", "sync@example.invalid").returncode == 0
    assert _git("-C", str(checkout), "add", "local.txt").returncode == 0
    assert _git("-C", str(checkout), "commit", "-q", "-m", "local change").returncode == 0

    result = _run_sync(sandbox, checkout, tmp_path / "mac-raw")

    assert result.returncode != 0
    assert "synced raw from" not in result.stdout
    assert not sandbox.etfh_log.exists()


def test_sync_continues_to_qa_after_a_build_problem(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    _remote, _seed, checkout = _data_checkout(tmp_path)

    result = _run_sync(sandbox, checkout, tmp_path / "mac-raw", build_exit=1)

    assert result.returncode == 0, result.stderr
    assert "build exited 1" in result.stderr
    assert sandbox.etfh_log.read_text(encoding="utf-8").splitlines()[-1] == (
        f"qa --db {sandbox.repo}/build/etfh.duckdb"
    )


def test_sync_exits_with_the_qa_status(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    _remote, _seed, checkout = _data_checkout(tmp_path)

    result = _run_sync(sandbox, checkout, tmp_path / "mac-raw", qa_exit=3)

    assert result.returncode == 3
    assert "qa_exit=3" in result.stdout


def test_sync_fails_clearly_when_uv_is_missing(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    _remote, _seed, checkout = _data_checkout(tmp_path)
    (sandbox.bin_dir / "uv").unlink()

    result = _run_sync(sandbox, checkout, tmp_path / "mac-raw", uv_dirs="")

    assert result.returncode == 2
    assert "uv is not on PATH" in result.stderr
    assert not sandbox.etfh_log.exists()


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ((), "usage:"),
        (("only-one",), "usage:"),
        (("one", "two", "three"), "usage:"),
    ],
)
def test_sync_rejects_the_wrong_number_of_arguments(
    tmp_path: Path, args: tuple[str, ...], message: str
) -> None:
    sandbox = _sandbox(tmp_path)
    result = _run(sandbox.repo / "ops" / "sync_from_data_repo.sh", sandbox, args=args)
    assert result.returncode == 2
    assert message in result.stderr


def test_sync_rejects_a_missing_or_non_git_checkout(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    raw_dir = tmp_path / "mac-raw"

    missing = _run_sync(sandbox, tmp_path / "missing-checkout", raw_dir)
    plain = tmp_path / "plain"
    plain.mkdir()
    not_git = _run_sync(sandbox, plain, raw_dir)

    assert missing.returncode == 2
    assert "data checkout not found" in missing.stderr
    assert not_git.returncode == 2
    assert "is not a git checkout" in not_git.stderr
    assert not sandbox.etfh_log.exists()


def test_sync_rejects_a_raw_path_that_is_a_file(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    _remote, _seed, checkout = _data_checkout(tmp_path)
    raw_file = tmp_path / "not-a-directory"
    raw_file.write_text("x", encoding="utf-8")

    result = _run_sync(sandbox, checkout, raw_file)

    assert result.returncode == 2
    assert "raw store path is not a directory" in result.stderr
    assert not sandbox.etfh_log.exists()


def test_sync_script_is_executable_and_has_the_expected_steps() -> None:
    script = OPS_DIR / "sync_from_data_repo.sh"
    text = script.read_text(encoding="utf-8")
    assert os.access(script, os.X_OK)
    assert 'git -C "$DATA_CHECKOUT" pull --ff-only' in text
    assert 'uv run etfh verify-raw --raw "$DATA_RAW"' in text
    assert 'uv run etfh sync-raw --from "$DATA_RAW" --to "$RAW_DIR"' in text
    assert 'uv run etfh build "${BUILD_ARGS[@]}"' in text
    assert 'uv run etfh qa --db "$REPO/build/etfh.duckdb"' in text
    assert 'if [ -f "$REPO/.env" ]' in text
    assert 'exit "$QA_STATUS"' in text


def test_sync_plist_has_the_expected_job_and_arguments() -> None:
    data = plistlib.loads(SYNC_PLIST_PATH.read_bytes())
    assert data["Label"] == "com.etfh.collect"
    assert data["ProgramArguments"] == [
        "/bin/bash",
        "__REPO__/ops/collect_guard.sh",
        "--mode",
        "sync",
        "__DATA_CHECKOUT__",
    ]
    assert data["WorkingDirectory"] == "__REPO__"
    assert data["StartInterval"] == 1800
    assert data["RunAtLoad"] is True
    text = SYNC_PLIST_PATH.read_text(encoding="utf-8")
    assert str(REPO_ROOT) not in text
    assert "/Users/" not in text


def test_install_script_default_stays_collect_and_accepts_explicit_collect(
    tmp_path: Path,
) -> None:
    sandbox = _sandbox(tmp_path)
    result = _run(
        sandbox.repo / "ops" / "install_launchd.sh",
        sandbox,
        args=("--mode", "collect"),
    )
    assert result.returncode == 0, result.stderr
    installed = sandbox.home / "Library" / "LaunchAgents" / "com.etfh.collect.plist"
    data = plistlib.loads(installed.read_bytes())
    assert data["ProgramArguments"] == ["/bin/bash", f"{sandbox.repo}/ops/collect_guard.sh"]


def test_install_script_sync_mode_selects_sync_template_and_checkout(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    _remote, _seed, checkout = _data_checkout(tmp_path)

    result = _run(
        sandbox.repo / "ops" / "install_launchd.sh",
        sandbox,
        args=("--mode", "sync", str(checkout)),
    )

    assert result.returncode == 0, result.stderr
    installed = sandbox.home / "Library" / "LaunchAgents" / "com.etfh.collect.plist"
    data = plistlib.loads(installed.read_bytes())
    assert data["Label"] == "com.etfh.collect"
    assert data["ProgramArguments"] == [
        "/bin/bash",
        f"{sandbox.repo}/ops/collect_guard.sh",
        "--mode",
        "sync",
        str(checkout),
    ]
    assert data["WorkingDirectory"] == str(sandbox.repo)
    assert data["StartInterval"] == 1800
    assert "sync" in result.stdout
    assert "launchctl bootstrap" in result.stdout
    text = installed.read_text(encoding="utf-8")
    assert "__REPO__" not in text
    assert "__HOME__" not in text
    assert "__DATA_CHECKOUT__" not in text


@pytest.mark.parametrize(
    ("make_args", "message"),
    [
        (lambda tmp: ("--mode", "sync"), "usage:"),
        (lambda tmp: ("--mode", "bogus", "x"), "unknown mode"),
        (lambda tmp: ("--mode", "sync", str(tmp / "missing")), "data checkout not found"),
        (lambda tmp: ("only-one",), "usage:"),
    ],
)
def test_install_script_rejects_bad_modes_and_missing_checkout(
    tmp_path: Path, make_args: object, message: str
) -> None:
    sandbox = _sandbox(tmp_path)
    assert callable(make_args)
    args = make_args(tmp_path)
    result = _run(sandbox.repo / "ops" / "install_launchd.sh", sandbox, args=args)
    assert result.returncode == 2
    assert message in result.stderr
    assert not (sandbox.home / "Library" / "LaunchAgents" / "com.etfh.collect.plist").exists()


def test_install_script_sync_rejects_a_directory_that_is_not_git(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    plain = tmp_path / "plain"
    plain.mkdir()

    result = _run(
        sandbox.repo / "ops" / "install_launchd.sh",
        sandbox,
        args=("--mode", "sync", str(plain)),
    )

    assert result.returncode == 2
    assert "is not a git checkout" in result.stderr


def test_guard_sync_mode_runs_the_sync_script_and_stamps_the_day(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    _remote, _seed, checkout = _data_checkout(tmp_path)
    sandbox.stamp.parent.mkdir(parents=True)
    sandbox.stamp.write_text("2026-10-22\n", encoding="utf-8")

    result = _run_guard(
        sandbox,
        now="2026-10-23 18:00",
        args=("--mode", "sync", str(checkout)),
    )

    assert result.returncode == 0, result.stderr
    assert _stamp(sandbox) == "2026-10-23"
    lines = sandbox.etfh_log.read_text(encoding="utf-8").splitlines()
    assert lines == [
        f"verify-raw --raw {checkout}/raw",
        f"sync-raw --from {checkout}/raw --to {sandbox.repo}/raw",
        f"build --raw {sandbox.repo}/raw --out {sandbox.repo}/build",
        f"qa --db {sandbox.repo}/build/etfh.duckdb",
    ]
    log = sandbox.guard_log.read_text(encoding="utf-8")
    assert f"starting sync (last=2026-10-22, now=2026-10-23 18:00, data={checkout})" in log
    assert "stamped 2026-10-23" in log


def test_guard_sync_mode_leaves_the_day_open_on_conflict(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    _remote, _seed, checkout = _data_checkout(tmp_path)

    result = _run_guard(
        sandbox,
        now="2026-10-23 19:00",
        args=("--mode", "sync", str(checkout)),
        sync_exit=1,
        sync_output="conflict: synthetic/SYNA/x.csv: destination holds different bytes\n",
    )

    assert result.returncode == 0, result.stderr
    assert _stamp(sandbox) is None
    log = sandbox.guard_log.read_text(encoding="utf-8")
    assert "nothing synced, not stamped; retry in 30 min" in log
    assert sandbox.etfh_log.read_text(encoding="utf-8").splitlines() == [
        f"verify-raw --raw {checkout}/raw",
        f"sync-raw --from {checkout}/raw --to {sandbox.repo}/raw",
    ]


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("--mode", "sync"), "requires DATA_CHECKOUT"),
        (("--mode", "bogus", "x"), "unknown mode"),
        (("--mode", "collect", "extra"), "takes no extra arguments"),
        (("--mode",), "usage:"),
    ],
)
def test_guard_rejects_bad_mode_arguments(
    tmp_path: Path, args: tuple[str, ...], message: str
) -> None:
    sandbox = _sandbox(tmp_path)
    result = _run_guard(sandbox, now="2026-10-23 19:00", args=args)
    assert result.returncode == 2
    assert message in result.stderr
    assert not sandbox.etfh_log.exists()
