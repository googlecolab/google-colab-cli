# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from datetime import UTC, datetime, timedelta

import pytest
import requests
import typer
from mock_kernel import (
    MockKernelClient,
    connect_runtime,
    reply_message,
    status_message,
    stdout_message,
)
from typer.testing import CliRunner

from colab_cli.cli import app
from colab_cli.client import (
    Accelerator,
    Assignment,
    AssignmentVariant,
    ListedAssignment,
    RuntimeProxyInfo,
    Shape,
)
from colab_cli.lifetime import Lifetime, parse_duration
from colab_cli.runtime import ColabRuntime
from colab_cli.state import SessionState, StateStore

runner = CliRunner()
START = datetime(2026, 12, 31, 10, tzinfo=UTC)


@pytest.mark.parametrize(
    "value,seconds",
    [
        ("45", 45),
        ("45s", 45),
        ("30m", 1800),
        ("2h", 7200),
        ("1h30m", 5400),
        ("1h2m3s", 3723),
        ("2m5s", 125),
    ],
)
def test_parse_duration(value, seconds):
    assert parse_duration(value) == seconds


@pytest.mark.parametrize(
    "value",
    [
        "",
        "0",
        "0h0m0s",
        "-1",
        "-2m",
        "3.5s",
        "1d",
        "1m2h",
        "5s5s",
        "1h30",
        "1h 30m",
        "2m!",
    ],
)
def test_reject_invalid_duration(value):
    with pytest.raises(typer.BadParameter) as exc:
        parse_duration(value)
    assert exc.value.param_hint == "--max-lifetime"


@pytest.fixture
def state(mock_common_state, mocker, tmp_path):
    mocker.patch("colab_cli.cli.state", mock_common_state)
    mocker.patch("colab_cli.cli.setup_logging")
    mocker.patch("colab_cli.auto_update.run_background_check")
    mock_common_state.store = StateStore(str(tmp_path / "sessions.json"))
    mock_common_state.client.assign.return_value = Assignment(
        endpoint="created-ep",
        runtimeProxyInfo=RuntimeProxyInfo(
            token="t", tokenExpiresInSeconds=3600, url="https://runtime.invalid"
        ),
    )
    return mock_common_state


@pytest.fixture
def script(tmp_path):
    path = tmp_path / "script.py"
    path.write_text("print('from script')")
    return str(path)


@pytest.fixture
def clock(mocker):
    clock = mocker.patch("colab_cli.lifetime.time").monotonic
    clock.return_value = 0.0
    return clock


@pytest.mark.parametrize("command", ["new", "run"])
@pytest.mark.parametrize("value", ["0s", "-1", "bad", "9" * 30])
def test_invalid_lifetime_prevents_assignment(state, script, command, value):
    args = [command, "--max-lifetime", value]
    if command == "run":
        args.append(script)
    result = runner.invoke(app, args)

    assert result.exit_code == 2, result.output
    assert "--max-lifetime" in result.output
    assert "positive" in result.output
    state.client.assign.assert_not_called()
    assert state.store.list() == {}


@pytest.mark.parametrize("command", ["new", "run"])
@pytest.mark.parametrize("limited", [False, True])
def test_lifetime_starts_before_assignment(state, script, mocker, command, limited):
    clock = mocker.patch("colab_cli.lifetime.datetime")
    clock.now.return_value = START

    def assign(*args, **kwargs):
        clock.now.return_value = START + timedelta(seconds=10)
        return state.client.assign.return_value

    state.client.assign.side_effect = assign
    args = [command, "-s", "demo"]
    if limited:
        args.extend(["--max-lifetime", "1h30m"])
    if command == "run":
        args.extend(["--keep", script])
    result = runner.invoke(app, args)

    assert result.exit_code == 0, result.output
    expected = START + timedelta(minutes=90) if limited else None
    assert state.store.get("demo").lifetime_expires_at == expected
    state.client.unassign.assert_not_called()
    if limited:
        assert "after this command exits" in result.stderr


@pytest.mark.parametrize("command", ["new", "run"])
def test_expired_during_assignment(state, script, mocker, clock, command):
    runtime = mocker.patch("colab_cli.commands.run.ColabRuntime")

    def assign(*args, **kwargs):
        clock.return_value = 2.0
        return state.client.assign.return_value

    state.client.assign.side_effect = assign
    args = [command, "-s", "demo", "--max-lifetime", "2"]
    if command == "run":
        args.extend(["--keep", script])
    result = runner.invoke(app, args)

    assert result.exit_code == 1, result.output
    assert "Max lifetime" in result.stderr
    state.client.unassign.assert_called_once_with("created-ep")
    assert state.store.get("demo") is None
    runtime.return_value.execute_code.assert_not_called()


def test_kernel_startup_backoff_stops_at_deadline(state, script, mocker, clock):
    mocker.patch("colab_cli.commands.run.ColabRuntime", ColabRuntime)
    library = mocker.patch("colab_cli.runtime.jupyter_kernel_client")
    start = library.ColabKernelClient.return_value.start
    start.side_effect = requests.exceptions.ReadTimeout()

    def advance(seconds):
        clock.return_value += seconds

    sleep = mocker.patch("colab_cli.runtime.time").sleep
    sleep.side_effect = advance
    result = runner.invoke(app, ["run", "--max-lifetime", "1s", "--keep", script])

    assert result.exit_code == 1, result.output
    assert "Max lifetime" in result.stderr
    sleep.assert_called_once_with(1)
    start.assert_called_once()
    state.client.unassign.assert_called_once_with("created-ep")


def test_shorter_idle_timeout_still_applies(mocker, monkeypatch, clock):
    kernel = MockKernelClient([(6, status_message("idle"))])
    clock.side_effect = lambda: kernel.now
    mocker.patch("colab_cli.runtime.time")
    runtime = ColabRuntime("https://runtime.invalid", "t", lifetime=Lifetime(3))
    connect_runtime(runtime, kernel, monkeypatch)

    with pytest.raises(TimeoutError, match="--timeout"):
        runtime.execute_code("pass", timeout=0.5)
    assert kernel.now == 0.5


@pytest.mark.parametrize("keep", [False, True])
@pytest.mark.parametrize("phase", ["setup", "output", "reply"])
def test_run_stops_at_deadline(state, script, mocker, monkeypatch, clock, keep, phase):
    other = SessionState(name="other", endpoint="other-ep", token="t", url="u")
    state.store.add(other)
    idle = status_message("idle")
    messages = [(0.25, idle), (0.5, stdout_message("tick\n")), (1.75, idle)]
    shell = [(0.25, reply_message()), (5, reply_message())]
    if phase == "setup":
        messages = [(5, idle)]
    elif phase == "output":
        ticks = [(i + 0.5, stdout_message("tick\n")) for i in range(5)]
        messages = [(0.25, idle), *ticks, (6, idle)]
    kernel = MockKernelClient(messages, shell=shell, disconnect_at=10)
    cleanup = []
    kernel.stop_channels = lambda: cleanup.append("close")
    kernel.kernel_socket = None
    state.client.unassign.side_effect = lambda endpoint: cleanup.append(endpoint)

    def runtime(*args, **kwargs):
        instance = ColabRuntime(*args, **kwargs)
        connect_runtime(instance, kernel, monkeypatch)
        return instance

    mocker.patch("colab_cli.commands.run.ColabRuntime", side_effect=runtime)
    mocker.patch("colab_cli.runtime.time")
    clock.side_effect = lambda: kernel.now
    args = ["run", "-s", "demo", "--max-lifetime", "3s", "--timeout", "0"]
    if keep:
        args.append("--keep")
    result = runner.invoke(app, [*args, script])

    assert result.exit_code == 1, result.output
    assert "Max lifetime" in result.stderr
    assert kernel.now == 3
    if phase != "setup":
        assert "from script" in kernel.code
        assert "tick" in result.stdout
    state.client.unassign.assert_called_once_with("created-ep")
    assert cleanup == ["created-ep", "close"]
    assert state.store.list() == {"other": other}
    state.history.log_event.assert_any_call(
        "demo", "session_terminated", {"reason": "max_lifetime"}
    )


def test_expiry_still_releases_if_final_state_write_fails(state, script, mocker, clock):
    runtime = mocker.patch("colab_cli.commands.run.ColabRuntime").return_value

    def execute(code, **kwargs):
        if "from script" in code:
            clock.return_value = 3.0
            mocker.patch.object(state.store, "_write_data", side_effect=OSError())
        return []

    runtime.execute_code.side_effect = execute
    result = runner.invoke(app, ["run", "--keep", "--max-lifetime", "3s", script])

    assert result.exit_code == 1, result.output
    state.client.unassign.assert_called_once_with("created-ep")


@pytest.mark.parametrize("replacement", [False, True])
def test_expiry_at_script_return(state, script, mocker, clock, replacement):
    runtime = mocker.patch("colab_cli.commands.run.ColabRuntime").return_value

    def execute(code, **kwargs):
        if "from script" in code:
            if replacement:
                state.store.add(
                    SessionState(name="demo", endpoint="new-ep", token="t", url="u")
                )
            clock.return_value = 4.0
        return []

    runtime.execute_code.side_effect = execute
    if not replacement:
        state.client.unassign.side_effect = RuntimeError("offline")
    result = runner.invoke(
        app, ["run", "-s", "demo", "--keep", "--max-lifetime", "4s", script]
    )

    assert result.exit_code == 1, result.output
    state.client.unassign.assert_called_once_with("created-ep")
    current = state.store.get("demo")
    if replacement:
        assert current.endpoint == "new-ep"
    else:
        assert "colab stop -s demo" in result.stderr
        assert current.endpoint == "created-ep"
        assert current.running is None


@pytest.mark.parametrize("args", [["status"], ["status", "-s", "demo"], ["sessions"]])
def test_session_lines_show_only_local_expiries(state, args):
    limited = SessionState(
        name="demo",
        endpoint="created-ep",
        token="t",
        url="u",
        lifetime_expires_at=START,
    )
    ordinary = SessionState(name="other", endpoint="other-ep", token="t", url="u")
    state.store.add(limited)
    state.store.add(ordinary)
    assignments = [
        ListedAssignment(
            endpoint=endpoint,
            accelerator=Accelerator.NONE,
            variant=AssignmentVariant.DEFAULT,
            machineShape=Shape.STANDARD,
            runtimeProxyInfo=state.client.assign.return_value.runtime_proxy_info,
        )
        for endpoint in ["other-ep", "created-ep", "unknown-ep"]
    ]
    state.sync_sessions.return_value = (state.store.list(), assignments)
    result = runner.invoke(app, args)

    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    details = " | Hardware: CPU | Shape: Standard | Variant: DEFAULT"
    if args[0] == "status":
        details += " | Status: IDLE"
    assert (
        f"[demo] created-ep{details} | Max lifetime: expires 2026-12-31 10:00:00 UTC"
        in lines
    )
    if len(args) == 1:
        assert f"[other] other-ep{details}" in lines
    if args == ["sessions"]:
        assert f"[?] unknown-ep{details}" in lines
    state.client.unassign.assert_not_called()


def test_exec_does_not_accept_lifetime(state):
    result = runner.invoke(app, ["exec", "-s", "demo", "--max-lifetime", "1m"])

    assert result.exit_code == 2
    state.resolve_session.assert_not_called()
    state.client.unassign.assert_not_called()


def test_exec_does_not_enforce_an_old_deadline(state, script, mocker):
    session = SessionState(
        name="demo",
        endpoint="existing-ep",
        token="t",
        url="u",
        lifetime_expires_at=datetime(2000, 1, 1, tzinfo=UTC),
    )
    state.store.add(session)
    state.resolve_session.return_value = session.name
    runtime = mocker.patch("colab_cli.commands.execution.ColabRuntime")
    runtime.return_value.execute_code.return_value = []

    result = runner.invoke(app, ["exec", "-s", session.name, "-f", script])

    assert result.exit_code == 0, result.output
    assert runtime.call_args.kwargs.get("lifetime") is None
    current = state.store.get(session.name)
    assert current.lifetime_expires_at == session.lifetime_expires_at
    state.client.unassign.assert_not_called()
