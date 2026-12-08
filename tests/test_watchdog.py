"""Tests for VM-side detached auto-stop / idle-stop watchdog."""

from __future__ import annotations

import contextlib
import io
import json
import os
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from better_colab.errors import BetterColabError, ExitCode
from better_colab.watchdog import (
    WatchdogConfig,
    WatchdogStatusResult,
    build_watchdog_cancel_source,
    build_watchdog_extend_source,
    build_watchdog_install_source,
    build_watchdog_status_source,
    parse_watchdog_output,
)


def _exec_isolated(source: str) -> tuple[str, set[str]]:
    """Execute generated source in a clean dict namespace and capture stdout & leaked globals."""
    ns: dict[str, object] = {}
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        exec(compile(source, "<watchdog-test>", "exec"), ns, ns)  # noqa: S102
    leaked = set(ns.keys()) - {"__builtins__"}
    return buf.getvalue(), leaked


def _terminate_pid_if_alive(pid: int | None) -> None:
    if pid is None:
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signal.SIGKILL)


def test_watchdog_config_validation() -> None:
    cfg = WatchdogConfig(
        max_duration_seconds=3600,
        idle_timeout_seconds=600,
        check_interval_seconds=15,
        gpu_util_threshold_pct=5,
        cpu_util_threshold_pct=10,
    )
    assert cfg.max_duration_seconds == 3600

    with pytest.raises(ValidationError):
        WatchdogConfig(max_duration_seconds=59)
    with pytest.raises(ValidationError):
        WatchdogConfig(idle_timeout_seconds=10)
    with pytest.raises(ValidationError):
        WatchdogConfig(check_interval_seconds=4)
    with pytest.raises(ValidationError):
        WatchdogConfig(check_interval_seconds=301)
    with pytest.raises(ValidationError):
        WatchdogConfig(gpu_util_threshold_pct=-1)
    with pytest.raises(ValidationError):
        WatchdogConfig(cpu_util_threshold_pct=101)
    with pytest.raises(ValidationError):
        WatchdogConfig(max_duration_seconds=True)


def test_install_requires_at_least_one_limit() -> None:
    with pytest.raises(BetterColabError) as exc_info:
        build_watchdog_install_source(WatchdogConfig())
    assert exc_info.value.exit_code == ExitCode.USAGE
    assert exc_info.value.error.code == "INVALID_WATCHDOG_CONFIG"


@pytest.mark.parametrize("bad_seconds", [0, -60, 59, True])
def test_extend_validates_add_seconds(bad_seconds: object) -> None:
    with pytest.raises(BetterColabError) as exc_info:
        build_watchdog_extend_source(bad_seconds)  # type: ignore[arg-type]
    assert exc_info.value.exit_code == ExitCode.USAGE
    assert exc_info.value.error.code == "INVALID_WATCHDOG_EXTEND"


def test_watchdog_install_status_extend_cancel_end_to_end_and_zero_globals(
    tmp_path: Path,
) -> None:
    script_path = str(tmp_path / "watchdog.py")
    state_path = str(tmp_path / "watchdog_state.json")
    log_path = str(tmp_path / "watchdog.log")

    cfg = WatchdogConfig(
        max_duration_seconds=600,
        idle_timeout_seconds=300,
        check_interval_seconds=5,
        gpu_util_threshold_pct=5,
        cpu_util_threshold_pct=10,
    )

    pid: int | None = None
    try:
        # 1. Status before install -> inactive, zero leaked globals
        status_src = build_watchdog_status_source(state_path=state_path)
        stdout, leaked = _exec_isolated(status_src)
        assert leaked == set()
        before = parse_watchdog_output("train", stdout)
        assert isinstance(before, WatchdogStatusResult)
        assert before.session == "train"
        assert before.active is False
        assert before.pid is None

        # 2. Install -> spawns detached daemon, zero leaked globals
        install_src = build_watchdog_install_source(
            cfg,
            script_path=script_path,
            state_path=state_path,
            log_path=log_path,
        )
        stdout, leaked = _exec_isolated(install_src)
        assert leaked == set()
        installed = parse_watchdog_output("train", stdout)
        pid = installed.pid
        assert installed.active is True
        assert pid is not None and pid > 0
        assert installed.started_at is not None
        assert installed.deadline_at is not None
        assert installed.max_duration_seconds == 600
        assert installed.idle_timeout_seconds == 300
        assert Path(script_path).is_file()
        assert Path(state_path).is_file()

        # Verify process is alive in its own session (detached)
        assert os.getsid(pid) == pid

        # 3. Status while active -> active=True, zero leaked globals
        stdout, leaked = _exec_isolated(status_src)
        assert leaked == set()
        running = parse_watchdog_output("train", stdout)
        assert running.active is True
        assert running.pid == pid

        # 4. Extend -> advances deadline_at atomically, zero leaked globals
        orig_deadline = datetime.fromisoformat(
            installed.deadline_at.replace("Z", "+00:00")
        )
        extend_src = build_watchdog_extend_source(120, state_path=state_path)
        stdout, leaked = _exec_isolated(extend_src)
        assert leaked == set()
        extended = parse_watchdog_output("train", stdout)
        assert extended.active is True
        assert extended.max_duration_seconds == 720
        assert extended.deadline_at is not None
        new_deadline = datetime.fromisoformat(
            extended.deadline_at.replace("Z", "+00:00")
        )
        assert new_deadline >= orig_deadline + timedelta(seconds=119)

        # 5. Cancel -> sends SIGTERM, marks inactive, zero leaked globals
        cancel_src = build_watchdog_cancel_source(state_path=state_path)
        stdout, leaked = _exec_isolated(cancel_src)
        assert leaked == set()
        cancelled = parse_watchdog_output("train", stdout)
        assert cancelled.active is False

        # Wait briefly for SIGTERM exit
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)

        # 6. Status after cancel -> active=False
        stdout, leaked = _exec_isolated(status_src)
        assert leaked == set()
        after = parse_watchdog_output("train", stdout)
        assert after.active is False
    finally:
        _terminate_pid_if_alive(pid)


def test_extend_when_no_watchdog_active_raises_not_found_and_zero_globals(
    tmp_path: Path,
) -> None:
    state_path = str(tmp_path / "missing_state.json")
    extend_src = build_watchdog_extend_source(60, state_path=state_path)
    stdout, leaked = _exec_isolated(extend_src)
    assert leaked == set()
    with pytest.raises(BetterColabError) as exc_info:
        parse_watchdog_output("s1", stdout)
    assert exc_info.value.exit_code == ExitCode.NOT_FOUND
    assert exc_info.value.error.code == "WATCHDOG_NOT_ACTIVE"


def test_status_marks_inactive_when_recorded_pid_is_dead(tmp_path: Path) -> None:
    state_path = tmp_path / "dead_state.json"
    now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    state_path.write_text(
        json.dumps(
            {
                "active": True,
                "pid": 999999999,
                "started_at": now,
                "deadline_at": now,
                "max_duration_seconds": 60,
                "idle_timeout_seconds": None,
                "idle_seconds": 0.0,
                "last_check_at": now,
                "triggered_reason": None,
            }
        ),
        encoding="utf-8",
    )
    status_src = build_watchdog_status_source(state_path=str(state_path))
    stdout, leaked = _exec_isolated(status_src)
    assert leaked == set()
    status = parse_watchdog_output("s1", stdout)
    assert status.active is False
    assert status.pid == 999999999


def test_parse_watchdog_output_handles_stray_prefix_and_invalid_output() -> None:
    raw = (
        "some debug line\n"
        + json.dumps(
            {
                "active": True,
                "pid": 1234,
                "started_at": "2026-12-08T00:00:00Z",
                "deadline_at": "2026-12-08T01:00:00Z",
                "max_duration_seconds": 3600,
                "idle_timeout_seconds": None,
                "idle_seconds": 0.0,
                "last_check_at": "2026-12-08T00:05:00Z",
                "triggered_reason": None,
            }
        )
        + "\n"
    )
    parsed = parse_watchdog_output("s1", raw)
    assert parsed.active is True
    assert parsed.pid == 1234
    assert parsed.session == "s1"

    with pytest.raises(BetterColabError) as exc_info:
        parse_watchdog_output("s1", "not json at all")
    assert exc_info.value.exit_code == ExitCode.EXECUTION_FAILED
    assert exc_info.value.error.code == "WATCHDOG_OUTPUT_INVALID"


def test_watchdog_install_source_defaults_to_tmp_paths() -> None:
    src = build_watchdog_install_source(WatchdogConfig(max_duration_seconds=300))
    assert "/tmp/better_colab_watchdog.py" in src
    assert "/tmp/better_colab_watchdog_state.json" in src
    assert "google.colab" in src
    assert "nvidia-smi" in src
    assert "/proc/stat" in src


def test_watchdog_daemon_triggers_max_duration_unassign_via_colab_runtime(
    tmp_path: Path,
) -> None:
    """Verify the generated daemon script invokes google.colab.runtime.unassign on expiry."""
    from better_colab.watchdog import _DAEMON_SCRIPT

    script_path = tmp_path / "watchdog_daemon.py"
    state_path = tmp_path / "watchdog_state.json"
    marker_path = tmp_path / "unassigned.marker"
    fake_pkg = tmp_path / "google" / "colab"
    fake_pkg.mkdir(parents=True)
    (tmp_path / "google" / "__init__.py").write_text("", encoding="utf-8")
    (fake_pkg / "__init__.py").write_text("", encoding="utf-8")
    (fake_pkg / "runtime.py").write_text(
        f"from pathlib import Path\n"
        f"def unassign():\n"
        f"    Path({str(marker_path)!r}).write_text('unassigned', encoding='utf-8')\n",
        encoding="utf-8",
    )

    script_path.write_text(_DAEMON_SCRIPT, encoding="utf-8")
    past = (datetime.now(UTC) - timedelta(seconds=5)).isoformat().replace("+00:00", "Z")
    env = dict(os.environ)
    env["PYTHONPATH"] = str(tmp_path)

    # Start a helper subprocess that writes its own PID into state_path then execs the daemon
    runner = (
        f"import json, os, sys; "
        f"state = {{'active': True, 'pid': os.getpid(), 'started_at': {past!r}, "
        f"'deadline_at': {past!r}, 'max_duration_seconds': 60, 'idle_timeout_seconds': None, "
        f"'idle_seconds': 0.0, 'last_check_at': {past!r}, 'triggered_reason': None, "
        f"'check_interval_seconds': 5}}; "
        f"open({str(state_path)!r}, 'w').write(json.dumps(state)); "
        f"os.execve(sys.executable, [sys.executable, {str(script_path)!r}, {str(state_path)!r}], os.environ)"
    )
    proc = subprocess.run(
        [sys.executable, "-c", runner],
        env=env,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0
    assert marker_path.read_text(encoding="utf-8") == "unassigned"
    final_state = json.loads(state_path.read_text(encoding="utf-8"))
    assert final_state["active"] is False
    assert final_state["triggered_reason"] == "max_duration"

