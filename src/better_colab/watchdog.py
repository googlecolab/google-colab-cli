"""VM-side detached auto-stop / idle-stop watchdog for Google Colab runtimes."""

from __future__ import annotations

import json
from typing import Any, ClassVar

from pydantic import ValidationError, field_validator

from better_colab.errors import ExitCode, api_error
from better_colab.models import PublicModel

WATCHDOG_SCRIPT_PATH = "/tmp/better_colab_watchdog.py"  # noqa: S108
WATCHDOG_STATE_PATH = "/tmp/better_colab_watchdog_state.json"  # noqa: S108
WATCHDOG_LOG_PATH = "/tmp/better_colab_watchdog.log"  # noqa: S108

_STATUS_KEYS: tuple[str, ...] = (
    "active",
    "pid",
    "started_at",
    "deadline_at",
    "max_duration_seconds",
    "idle_timeout_seconds",
    "idle_seconds",
    "last_check_at",
    "triggered_reason",
)


def _check_required_int(
    value: Any,
    *,
    name: str,
    minimum: int,
    maximum: int | None = None,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    if maximum is not None and value > maximum:
        raise ValueError(f"{name} must be <= {maximum}")
    return value


def _check_optional_int(
    value: Any,
    *,
    name: str,
    minimum: int,
    maximum: int | None = None,
) -> int | None:
    if value is None:
        return None
    return _check_required_int(value, name=name, minimum=minimum, maximum=maximum)


class WatchdogConfig(PublicModel):
    """Configuration for the detached VM-side billing safety watchdog."""

    max_duration_seconds: int | None = None
    idle_timeout_seconds: int | None = None
    check_interval_seconds: int = 30
    gpu_util_threshold_pct: int = 5
    cpu_util_threshold_pct: int = 10

    @field_validator("max_duration_seconds", mode="before")
    @classmethod
    def _validate_max_duration(cls, value: Any) -> int | None:
        return _check_optional_int(
            value, name="max_duration_seconds", minimum=60
        )

    @field_validator("idle_timeout_seconds", mode="before")
    @classmethod
    def _validate_idle_timeout(cls, value: Any) -> int | None:
        return _check_optional_int(
            value, name="idle_timeout_seconds", minimum=60
        )

    @field_validator("check_interval_seconds", mode="before")
    @classmethod
    def _validate_check_interval(cls, value: Any) -> int:
        return _check_required_int(
            value, name="check_interval_seconds", minimum=5, maximum=300
        )

    @field_validator("gpu_util_threshold_pct", mode="before")
    @classmethod
    def _validate_gpu_threshold(cls, value: Any) -> int:
        return _check_required_int(
            value, name="gpu_util_threshold_pct", minimum=0, maximum=100
        )

    @field_validator("cpu_util_threshold_pct", mode="before")
    @classmethod
    def _validate_cpu_threshold(cls, value: Any) -> int:
        return _check_required_int(
            value, name="cpu_util_threshold_pct", minimum=0, maximum=100
        )


class WatchdogStatusResult(PublicModel):
    """Status snapshot of a VM-side watchdog process."""

    wire_mandatory: ClassVar[tuple[str, ...]] = ("session", "active")

    session: str
    active: bool
    pid: int | None = None
    started_at: str | None = None
    deadline_at: str | None = None
    max_duration_seconds: int | None = None
    idle_timeout_seconds: int | None = None
    idle_seconds: float | None = None
    last_check_at: str | None = None
    triggered_reason: str | None = None


_DAEMON_SCRIPT = r'''"""Detached Better Colab VM watchdog daemon (stdlib-only)."""

import datetime
import json
import os
import signal
import subprocess
import sys
import time
import urllib.request

_STOP_REQUESTED = False


def _utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _iso_z(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso(value: str | None) -> datetime.datetime | None:
    if not value:
        return None
    try:
        return datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except Exception:
        return None


def _read_state(path: str) -> dict | None:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _write_state_atomic(path: str, state: dict) -> None:
    tmp_path = f"{path}.tmp.{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(state, fh, sort_keys=True)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, path)


def _read_cpu_totals() -> tuple[int, int] | None:
    try:
        with open("/proc/stat", "r", encoding="utf-8") as fh:
            line = fh.readline()
        parts = line.split()
        if not parts or parts[0] != "cpu":
            return None
        nums = [int(p) for p in parts[1:]]
        idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
        total = sum(nums)
        return idle, total
    except Exception:
        return None


def _gpu_busy(threshold_pct: int) -> bool:
    try:
        proc = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=utilization.gpu",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode != 0:
            return False
        for line in proc.stdout.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                if float(stripped) >= float(threshold_pct):
                    return True
            except ValueError:
                continue
    except Exception:
        return False
    return False


def _has_running_compute_process(my_pid: int) -> bool:
    try:
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            pid = int(entry)
            if pid == my_pid or pid <= 1:
                continue
            try:
                with open(f"/proc/{pid}/stat", "r", encoding="utf-8") as fh:
                    stat_text = fh.read()
                rparen = stat_text.rfind(")")
                if rparen == -1:
                    continue
                fields = stat_text[rparen + 2 :].split()
                if not fields or fields[0] != "R":
                    continue
                ppid = int(fields[1]) if len(fields) > 1 else 0
                if ppid == my_pid:
                    continue
                with open(f"/proc/{pid}/cmdline", "rb") as fh:
                    cmdline = fh.read()
                if not cmdline:
                    continue
                if b"better_colab_watchdog" in cmdline or b"nvidia-smi" in cmdline:
                    continue
                return True
            except Exception:
                continue
    except Exception:
        return False
    return False


def _trigger_unassign(reason: str, state_path: str, state: dict) -> None:
    state["active"] = False
    state["triggered_reason"] = reason
    state["last_check_at"] = _iso_z(_utc_now())
    try:
        _write_state_atomic(state_path, state)
    except Exception:
        pass

    try:
        from google.colab import runtime  # type: ignore[import-not-found]

        runtime.unassign()
        return
    except Exception:
        pass

    unassign_url = os.environ.get("COLAB_UNASSIGN_URL")
    if unassign_url:
        try:
            req = urllib.request.Request(unassign_url, method="POST")
            with urllib.request.urlopen(req, timeout=5):
                return
        except Exception:
            pass

    try:
        os.kill(1, signal.SIGTERM)
    except Exception:
        pass


def _handle_signal(_signum: int, _frame: object) -> None:
    global _STOP_REQUESTED
    _STOP_REQUESTED = True


def main() -> None:
    if len(sys.argv) < 2:
        sys.exit(2)
    state_path = sys.argv[1]
    my_pid = os.getpid()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    prev_cpu = _read_cpu_totals()
    last_mono = time.monotonic()

    while not _STOP_REQUESTED:
        state = _read_state(state_path)
        if state is None or not state.get("active", False):
            return
        if state.get("pid") != my_pid:
            return

        check_interval = int(state.get("check_interval_seconds") or 30)
        check_interval = max(5, min(300, check_interval))
        gpu_threshold = int(state.get("gpu_util_threshold_pct", 5))
        cpu_threshold = int(state.get("cpu_util_threshold_pct", 10))

        now_dt = _utc_now()
        now_mono = time.monotonic()
        elapsed = max(0.0, now_mono - last_mono)
        last_mono = now_mono

        deadline_dt = _parse_iso(state.get("deadline_at"))
        if deadline_dt is not None and now_dt >= deadline_dt:
            _trigger_unassign("max_duration", state_path, state)
            return

        idle_timeout = state.get("idle_timeout_seconds")
        if idle_timeout is not None:
            curr_cpu = _read_cpu_totals()
            cpu_busy = False
            if prev_cpu is not None and curr_cpu is not None:
                d_idle = curr_cpu[0] - prev_cpu[0]
                d_total = curr_cpu[1] - prev_cpu[1]
                if d_total > 0:
                    cpu_pct = 100.0 * (1.0 - (d_idle / float(d_total)))
                    cpu_busy = cpu_pct >= float(cpu_threshold)
            prev_cpu = curr_cpu

            busy = (
                _gpu_busy(gpu_threshold)
                or cpu_busy
                or _has_running_compute_process(my_pid)
            )
            if busy:
                idle_seconds = 0.0
            else:
                idle_seconds = float(state.get("idle_seconds") or 0.0) + elapsed

            state["idle_seconds"] = round(idle_seconds, 3)
            state["last_check_at"] = _iso_z(now_dt)

            if idle_seconds >= float(idle_timeout):
                _trigger_unassign("idle_timeout", state_path, state)
                return
        else:
            state["last_check_at"] = _iso_z(now_dt)

        # Re-read deadline_at before writing so concurrent extend updates are preserved.
        latest = _read_state(state_path)
        if latest is None or not latest.get("active", False) or latest.get("pid") != my_pid:
            return
        latest["idle_seconds"] = state.get("idle_seconds")
        latest["last_check_at"] = state.get("last_check_at")
        try:
            _write_state_atomic(state_path, latest)
        except Exception:
            pass

        sleep_until = time.monotonic() + float(check_interval)
        while not _STOP_REQUESTED and time.monotonic() < sleep_until:
            time.sleep(min(0.5, max(0.05, sleep_until - time.monotonic())))

    final_state = _read_state(state_path)
    if final_state is not None and final_state.get("pid") == my_pid:
        final_state["active"] = False
        final_state["last_check_at"] = _iso_z(_utc_now())
        try:
            _write_state_atomic(state_path, final_state)
        except Exception:
            pass


if __name__ == "__main__":
    main()
'''


def build_watchdog_install_source(
    config: WatchdogConfig,
    *,
    script_path: str = WATCHDOG_SCRIPT_PATH,
    state_path: str = WATCHDOG_STATE_PATH,
    log_path: str = WATCHDOG_LOG_PATH,
) -> str:
    """Build namespace-clean VM kernel Python source that installs and starts the watchdog."""
    if config.max_duration_seconds is None and config.idle_timeout_seconds is None:
        raise api_error(
            "INVALID_WATCHDOG_CONFIG",
            "At least one of max_duration_seconds or idle_timeout_seconds must be set",
            exit_code=ExitCode.USAGE,
            retryable=False,
            suggested_action="specify_max_duration_or_idle_timeout",
        )

    return f"""def _bc_install_watchdog():
    import datetime
    import json
    import os
    import signal
    import subprocess
    import sys

    script_path = {script_path!r}
    state_path = {state_path!r}
    log_path = {log_path!r}
    daemon_source = {_DAEMON_SCRIPT!r}
    max_duration_seconds = {config.max_duration_seconds!r}
    idle_timeout_seconds = {config.idle_timeout_seconds!r}
    check_interval_seconds = {config.check_interval_seconds!r}
    gpu_util_threshold_pct = {config.gpu_util_threshold_pct!r}
    cpu_util_threshold_pct = {config.cpu_util_threshold_pct!r}

    def _is_pid_alive(pid):
        if not isinstance(pid, int) or pid <= 0:
            return False
        try:
            os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            pass
        except Exception:
            pass
        proc_dir = f"/proc/{{pid}}"
        if not os.path.isdir(proc_dir):
            return False
        try:
            with open(f"{{proc_dir}}/stat", "r", encoding="utf-8") as fh:
                stat_text = fh.read()
            rparen = stat_text.rfind(")")
            if rparen != -1:
                fields = stat_text[rparen + 2 :].split()
                if fields and fields[0] in ("Z", "X", "x"):
                    return False
        except Exception:
            return False
        return True

    def _write_atomic(path, content):
        tmp_path = f"{{path}}.tmp.{{os.getpid()}}"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)

    # Terminate any prior watchdog before installing a new one.
    if os.path.exists(state_path):
        try:
            with open(state_path, "r", encoding="utf-8") as fh:
                prev = json.load(fh)
            old_pid = prev.get("pid") if isinstance(prev, dict) else None
            if _is_pid_alive(old_pid):
                try:
                    os.kill(old_pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
        except Exception:
            pass

    _write_atomic(script_path, daemon_source)

    now = datetime.datetime.now(datetime.timezone.utc)
    started_at = now.isoformat().replace("+00:00", "Z")
    deadline_at = (
        (now + datetime.timedelta(seconds=max_duration_seconds))
        .isoformat()
        .replace("+00:00", "Z")
        if max_duration_seconds is not None
        else None
    )

    state = {{
        "active": True,
        "pid": None,
        "started_at": started_at,
        "deadline_at": deadline_at,
        "max_duration_seconds": max_duration_seconds,
        "idle_timeout_seconds": idle_timeout_seconds,
        "idle_seconds": 0.0,
        "last_check_at": started_at,
        "triggered_reason": None,
        "check_interval_seconds": check_interval_seconds,
        "gpu_util_threshold_pct": gpu_util_threshold_pct,
        "cpu_util_threshold_pct": cpu_util_threshold_pct,
    }}

    with open(log_path, "a", encoding="utf-8") as log_fh:
        proc = subprocess.Popen(
            [sys.executable, script_path, state_path],
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=log_fh,
            start_new_session=True,
            close_fds=True,
        )

    state["pid"] = proc.pid
    _write_atomic(state_path, json.dumps(state, sort_keys=True))

    output = {{k: state[k] for k in {_STATUS_KEYS!r}}}
    print(json.dumps(output, sort_keys=True))


try:
    _bc_install_watchdog()
finally:
    del _bc_install_watchdog
"""


def build_watchdog_extend_source(
    add_seconds: int,
    *,
    state_path: str = WATCHDOG_STATE_PATH,
) -> str:
    """Build namespace-clean VM kernel source that atomically extends watchdog deadline."""
    if isinstance(add_seconds, bool) or not isinstance(add_seconds, int) or add_seconds < 60:
        raise api_error(
            "INVALID_WATCHDOG_EXTEND",
            "add_seconds must be an integer >= 60",
            exit_code=ExitCode.USAGE,
            retryable=False,
            suggested_action="specify_extend_at_least_60_seconds",
        )

    return f"""def _bc_extend_watchdog():
    import datetime
    import json
    import os

    state_path = {state_path!r}
    add_seconds = {add_seconds!r}

    def _is_pid_alive(pid):
        if not isinstance(pid, int) or pid <= 0:
            return False
        try:
            os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            pass
        except Exception:
            pass
        proc_dir = f"/proc/{{pid}}"
        if not os.path.isdir(proc_dir):
            return False
        try:
            with open(f"{{proc_dir}}/stat", "r", encoding="utf-8") as fh:
                stat_text = fh.read()
            rparen = stat_text.rfind(")")
            if rparen != -1:
                fields = stat_text[rparen + 2 :].split()
                if fields and fields[0] in ("Z", "X", "x"):
                    return False
        except Exception:
            return False
        return True

    if not os.path.exists(state_path):
        print(json.dumps({{"error": "WATCHDOG_NOT_ACTIVE", "message": "No active watchdog found"}}, sort_keys=True))
        return

    with open(state_path, "r", encoding="utf-8") as fh:
        state = json.load(fh)

    if not isinstance(state, dict) or not state.get("active") or not _is_pid_alive(state.get("pid")):
        print(json.dumps({{"error": "WATCHDOG_NOT_ACTIVE", "message": "No active watchdog found"}}, sort_keys=True))
        return

    now = datetime.datetime.now(datetime.timezone.utc)
    existing_deadline = state.get("deadline_at")
    if existing_deadline:
        base = datetime.datetime.fromisoformat(str(existing_deadline).replace("Z", "+00:00"))
        if base < now:
            base = now
        new_deadline = base + datetime.timedelta(seconds=add_seconds)
    else:
        new_deadline = now + datetime.timedelta(seconds=add_seconds)

    state["deadline_at"] = new_deadline.astimezone(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
    prev_max = state.get("max_duration_seconds")
    state["max_duration_seconds"] = (int(prev_max) + add_seconds) if isinstance(prev_max, int) else add_seconds

    tmp_path = f"{{state_path}}.tmp.{{os.getpid()}}"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(state, fh, sort_keys=True)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, state_path)

    output = {{k: state.get(k) for k in {_STATUS_KEYS!r}}}
    print(json.dumps(output, sort_keys=True))


try:
    _bc_extend_watchdog()
finally:
    del _bc_extend_watchdog
"""


def build_watchdog_status_source(
    *,
    state_path: str = WATCHDOG_STATE_PATH,
) -> str:
    """Build namespace-clean VM kernel source that inspects watchdog state & PID liveness."""
    return f"""def _bc_watchdog_status():
    import json
    import os

    state_path = {state_path!r}

    def _is_pid_alive(pid):
        if not isinstance(pid, int) or pid <= 0:
            return False
        try:
            os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            pass
        except Exception:
            pass
        proc_dir = f"/proc/{{pid}}"
        if not os.path.isdir(proc_dir):
            return False
        try:
            with open(f"{{proc_dir}}/stat", "r", encoding="utf-8") as fh:
                stat_text = fh.read()
            rparen = stat_text.rfind(")")
            if rparen != -1:
                fields = stat_text[rparen + 2 :].split()
                if fields and fields[0] in ("Z", "X", "x"):
                    return False
        except Exception:
            return False
        return True

    if not os.path.exists(state_path):
        output = {{k: None for k in {_STATUS_KEYS!r}}}
        output["active"] = False
        print(json.dumps(output, sort_keys=True))
        return

    with open(state_path, "r", encoding="utf-8") as fh:
        state = json.load(fh)

    if not isinstance(state, dict):
        output = {{k: None for k in {_STATUS_KEYS!r}}}
        output["active"] = False
        print(json.dumps(output, sort_keys=True))
        return

    alive = bool(state.get("active")) and _is_pid_alive(state.get("pid"))
    output = {{k: state.get(k) for k in {_STATUS_KEYS!r}}}
    output["active"] = alive
    print(json.dumps(output, sort_keys=True))


try:
    _bc_watchdog_status()
finally:
    del _bc_watchdog_status
"""


def build_watchdog_cancel_source(
    *,
    state_path: str = WATCHDOG_STATE_PATH,
) -> str:
    """Build namespace-clean VM kernel source that cancels a running watchdog."""
    return f"""def _bc_cancel_watchdog():
    import json
    import os
    import signal

    state_path = {state_path!r}

    def _is_pid_alive(pid):
        if not isinstance(pid, int) or pid <= 0:
            return False
        try:
            os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            pass
        except Exception:
            pass
        proc_dir = f"/proc/{{pid}}"
        if not os.path.isdir(proc_dir):
            return False
        try:
            with open(f"{{proc_dir}}/stat", "r", encoding="utf-8") as fh:
                stat_text = fh.read()
            rparen = stat_text.rfind(")")
            if rparen != -1:
                fields = stat_text[rparen + 2 :].split()
                if fields and fields[0] in ("Z", "X", "x"):
                    return False
        except Exception:
            return False
        return True

    if not os.path.exists(state_path):
        output = {{k: None for k in {_STATUS_KEYS!r}}}
        output["active"] = False
        print(json.dumps(output, sort_keys=True))
        return

    with open(state_path, "r", encoding="utf-8") as fh:
        state = json.load(fh)

    if not isinstance(state, dict):
        output = {{k: None for k in {_STATUS_KEYS!r}}}
        output["active"] = False
        print(json.dumps(output, sort_keys=True))
        return

    pid = state.get("pid")
    if _is_pid_alive(pid):
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass

    state["active"] = False
    tmp_path = f"{{state_path}}.tmp.{{os.getpid()}}"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(state, fh, sort_keys=True)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, state_path)

    output = {{k: state.get(k) for k in {_STATUS_KEYS!r}}}
    output["active"] = False
    print(json.dumps(output, sort_keys=True))


try:
    _bc_cancel_watchdog()
finally:
    del _bc_cancel_watchdog
"""


def parse_watchdog_output(session: str, stdout: str) -> WatchdogStatusResult:
    """Parse the single JSON status line produced by watchdog VM commands."""
    payload: dict[str, Any] | None = None
    for line in reversed(stdout.splitlines()):
        stripped = line.strip()
        if not stripped or not stripped.startswith("{"):
            continue
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            payload = parsed
            break

    if payload is None:
        raise api_error(
            "WATCHDOG_OUTPUT_INVALID",
            "Watchdog command did not produce valid JSON status output",
            exit_code=ExitCode.EXECUTION_FAILED,
            retryable=False,
            suggested_action="inspect_watchdog_logs",
        )

    if "error" in payload:
        code = str(payload.get("error") or "WATCHDOG_ERROR")
        message = str(payload.get("message") or "Watchdog operation failed")
        exit_code = (
            ExitCode.NOT_FOUND
            if code == "WATCHDOG_NOT_ACTIVE"
            else ExitCode.EXECUTION_FAILED
        )
        raise api_error(
            code,
            message,
            exit_code=exit_code,
            retryable=False,
            suggested_action="install_watchdog",
        )

    filtered: dict[str, Any] = {k: payload.get(k) for k in _STATUS_KEYS if k in payload}
    filtered["session"] = session
    try:
        return WatchdogStatusResult.model_validate(filtered)
    except ValidationError as exc:
        first_msg = exc.errors()[0].get("msg", "Invalid watchdog status payload")
        raise api_error(
            "WATCHDOG_OUTPUT_INVALID",
            f"Invalid watchdog status payload: {first_msg}",
            exit_code=ExitCode.EXECUTION_FAILED,
            retryable=False,
            suggested_action="inspect_watchdog_logs",
        ) from None
