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

"""Tests for `colab ssh` auto-create + --proxy-mode flag behavior.

Bare `colab ssh` (no -s): ssh into the single existing session, auto-create one
when there are none, or error when there are several. `--gpu/--tpu` pass through
to an auto-created runtime (and are ignored otherwise); `--rm` stops a runtime
this command created. In --proxy-mode every flag except --config applies:
`-s NAME` creates a missing session unless `--no-create` is given or the
pruned/6-hour guard blocks it (`--recreate` overrides the guard), and
SIGHUP/SIGTERM handlers run close logging (plus SIGINT and stop with `--rm`).
"""

import datetime
import json
import os
import pathlib
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import threading
from unittest.mock import MagicMock

from click import unstyle
import pytest
import typer
from typer.testing import CliRunner
import websocket

from colab_cli import auto_update
from colab_cli import cli
from colab_cli import common
from colab_cli.cli import app
from colab_cli.client import PostAssignmentResponse, RuntimeProxyInfo
from colab_cli.commands import session as session_cmd
from colab_cli.commands import ssh as ssh_module
from colab_cli.commands import ssh_create
from colab_cli.commands import ssh_host
from colab_cli.common import State
from colab_cli.history import HistoryLogger, SSH_AUTO_CREATE, SSH_UPGRADED
from colab_cli.state import SessionState

runner = CliRunner()
_PROXY_ARGV = ("ssh", "--proxy-mode", "-s", "colab")


def _make_session(
    name: str = "auto1",
    url: str = "https://abc.colab.googleusercontent.com",
    token: str = "TOK",
    endpoint: str = "ep1",
):
    s = MagicMock()
    s.name = name
    s.url = url
    s.token = token
    s.endpoint = endpoint
    return s


def _patch_interactive(mocker):
    mocker.patch.object(
        ssh_module,
        "_resolve_pubkey",
        autospec=True,
        return_value="ssh-ed25519 AAAA u@h",
    )
    return mocker.patch.object(
        ssh_module, "_run_interactive_ssh", autospec=True, return_value=0
    )


def _patch_proxy(mocker):
    mocker.patch.object(
        ssh_module,
        "_resolve_pubkey",
        autospec=True,
        return_value="ssh-ed25519 AAAA u@h",
    )
    mocker.patch.object(
        ssh_module, "_connect_websocket", autospec=True, return_value=MagicMock()
    )
    mocker.patch.object(ssh_module, "_bridge_proxy_mode", autospec=True, return_value=0)


@pytest.mark.parametrize(
    ("sessions", "resolve_raises", "gpu", "expect_create", "expect_ok"),
    [
        ({}, False, None, True, True),
        ({}, False, "T4", True, True),
        ({"only": 1}, False, None, False, True),
        ({"a": 1, "b": 1}, True, None, False, False),
    ],
    ids=["zero-creates", "zero-creates-gpu", "one-reuses", "many-errors"],
)
def test_bare_ssh_session_resolution(
    mock_common_state,
    mocker,
    sessions,
    resolve_raises,
    gpu,
    expect_create,
    expect_ok,
):
    mock_common_state.store.list.return_value = sessions
    sess = _make_session()
    mock_common_state.store.get.return_value = sess
    if resolve_raises:
        mock_common_state.resolve_session.side_effect = typer.Exit(1)
    else:
        mock_common_state.resolve_session.return_value = "only"

    new = mocker.patch.object(session_cmd, "new", autospec=True)
    interactive = _patch_interactive(mocker)

    args = ["ssh"] + (["--gpu", gpu] if gpu else [])
    result = runner.invoke(app, args)

    if expect_ok:
        assert result.exit_code == 0
        interactive.assert_called_once_with(sess, None)
    else:
        assert result.exit_code != 0
        interactive.assert_not_called()

    if expect_create:
        new.assert_called_once()
        assert new.call_args.kwargs.get("gpu") == gpu
        assert new.call_args.kwargs.get("tpu") is None
        assert new.call_args.kwargs.get("high_mem") is False
    else:
        new.assert_not_called()


def test_bare_ssh_forwards_high_mem_on_autocreate(mock_common_state, mocker):
    mock_common_state.store.list.return_value = {}
    sess = _make_session()
    mock_common_state.store.get.return_value = sess
    new = mocker.patch.object(session_cmd, "new", autospec=True)
    _patch_interactive(mocker)

    result = runner.invoke(app, ["ssh", "--gpu", "A100", "--high-mem"])
    assert result.exit_code == 0
    new.assert_called_once()
    assert new.call_args.kwargs == {
        "session": new.call_args.kwargs["session"],
        "gpu": "A100",
        "tpu": None,
        "high_mem": True,
    }


@pytest.mark.parametrize(
    ("exists", "gpu", "expect_new"),
    [
        (False, None, True),
        (False, "T4", True),
        (True, None, False),
    ],
    ids=["missing-creates", "missing-creates-gpu", "existing-reuses"],
)
def test_proxy_mode_create_or_reuse(mock_common_state, mocker, exists, gpu, expect_new):
    created = _make_session("colab")
    if exists:
        mock_common_state.store.get.return_value = created
        mock_common_state.resolve_session.return_value = "colab"
    else:
        mock_common_state.store.get.return_value = None

    def after_new(*a, **k):
        mock_common_state.store.get.return_value = created

    new = mocker.patch.object(session_cmd, "new", autospec=True, side_effect=after_new)
    _patch_proxy(mocker)

    args = [*_PROXY_ARGV]
    if gpu:
        args += ["--gpu", gpu]
    result = runner.invoke(app, args)
    assert result.exit_code == 0

    if expect_new:
        new.assert_called_once()
        assert new.call_args.kwargs.get("session") == "colab"
        assert new.call_args.kwargs.get("gpu") == gpu
    else:
        new.assert_not_called()


def test_proxy_mode_no_session_does_not_autocreate(mock_common_state, mocker):
    """--proxy-mode with no -s does not auto-create (nothing to name)."""
    mock_common_state.store.list.return_value = {}
    mock_common_state.resolve_session.side_effect = typer.Exit(2)
    new = mocker.patch.object(session_cmd, "new", autospec=True)
    connect = mocker.patch.object(ssh_module, "_connect_websocket", autospec=True)
    mocker.patch.object(
        ssh_module,
        "_resolve_pubkey",
        autospec=True,
        return_value="ssh-ed25519 AAAA u@h",
    )

    result = runner.invoke(app, ["ssh", "--proxy-mode"])
    assert result.exit_code != 0
    new.assert_not_called()
    connect.assert_not_called()


@pytest.mark.parametrize(
    ("extra_args", "expect_msg"),
    [
        (
            ["--proxy-mode", "-s", "colab", "--gpu", "T4"],
            "only applies to a created runtime",
        ),
        (
            ["-s", "colab", "--tpu", "v5e1"],
            "only applies to a created runtime",
        ),
    ],
    ids=["proxy-existing", "interactive-reuse"],
)
def test_gpu_tpu_ignored_when_not_creating(
    mock_common_state, mocker, extra_args, expect_msg
):
    sess = _make_session("colab")
    mock_common_state.store.get.return_value = sess
    mock_common_state.store.list.return_value = {"colab": sess}
    mock_common_state.resolve_session.return_value = "colab"
    _patch_proxy(mocker)
    mocker.patch.object(
        ssh_module, "_run_interactive_ssh", autospec=True, return_value=0
    )

    result = runner.invoke(app, ["ssh", *extra_args])
    assert result.exit_code == 0
    assert expect_msg in result.stderr


@pytest.mark.parametrize(
    ("rm", "expect_stop"),
    [(True, True), (False, False)],
    ids=["rm-stops", "no-rm-keeps"],
)
def test_proxy_mode_rm_teardown(mock_common_state, mocker, rm, expect_stop):
    created = _make_session("colab-ephem")
    mock_common_state.store.get.return_value = None

    def after_new(*a, **k):
        mock_common_state.store.get.return_value = created

    mocker.patch.object(session_cmd, "new", autospec=True, side_effect=after_new)
    stop = mocker.patch.object(session_cmd, "stop", autospec=True)
    mocker.patch.object(signal, "signal", autospec=True)
    _patch_proxy(mocker)

    args = ["ssh", "--proxy-mode", "-s", "colab-ephem"]
    if rm:
        args.append("--rm")
    result = runner.invoke(app, args)
    assert result.exit_code == 0
    if expect_stop:
        stop.assert_called_once_with(session="colab-ephem")
    else:
        stop.assert_not_called()


@pytest.mark.parametrize(
    ("has_existing", "expect_stop"),
    [(False, True), (True, False)],
    ids=["autocreated-stops", "reused-keeps"],
)
def test_interactive_rm_teardown(mock_common_state, mocker, has_existing, expect_stop):
    """Interactive --rm stops only a runtime `colab ssh` auto-created."""
    if has_existing:
        sess = _make_session("only")
        mock_common_state.store.list.return_value = {"only": sess}
        mock_common_state.resolve_session.return_value = "only"
    else:
        sess = _make_session("auto-rm")
        mock_common_state.store.list.return_value = {}
    mock_common_state.store.get.return_value = sess

    mocker.patch.object(session_cmd, "new", autospec=True)
    stop = mocker.patch.object(session_cmd, "stop", autospec=True)
    _patch_interactive(mocker)

    result = runner.invoke(app, ["ssh", "--rm"])
    assert result.exit_code == 0
    if expect_stop:
        stop.assert_called_once_with(session="auto-rm")
    else:
        stop.assert_not_called()


@pytest.mark.parametrize(
    ("rm", "names"),
    [(True, ("SIGHUP", "SIGTERM", "SIGINT")), (False, ("SIGHUP", "SIGTERM"))],
    ids=["rm-installs-all", "no-rm-hup-term"],
)
def test_proxy_mode_signal_handler_installation(mock_common_state, mocker, rm, names):
    """Routes SIGHUP/SIGTERM to close handling (plus SIGINT when --rm is set)."""
    mock_common_state.store.get.return_value = _make_session("colab")
    mock_common_state.resolve_session.return_value = "colab"
    sigmock = mocker.patch.object(signal, "signal", autospec=True)
    mocker.patch.object(session_cmd, "stop", autospec=True)
    _patch_proxy(mocker)

    args = [*_PROXY_ARGV]
    if rm:
        args.append("--rm")
    result = runner.invoke(app, args)
    assert result.exit_code == 0
    registered = {c.args[0] for c in sigmock.call_args_list}
    assert registered == {getattr(signal, n) for n in names if hasattr(signal, n)}


@pytest.mark.parametrize("force_color", [False, True])
def test_ssh_help_advertises_autocreate_flags(mocker, force_color):
    """`colab ssh --help` advertises --rm, --gpu, --tpu, --no-create, and --recreate."""
    mocker.patch("typer.rich_utils.FORCE_TERMINAL", force_color)
    mocker.patch.object(auto_update, "run_background_check", autospec=True)
    result = runner.invoke(app, ["ssh", "--help"])
    assert result.exit_code == 0
    rows = [line.lstrip(" │") for line in unstyle(result.output).splitlines()]
    for flag in ("--rm", "--gpu", "--tpu", "--no-create", "--recreate"):
        assert any(row.startswith(flag) for row in rows), flag


@pytest.fixture
def quiet_cli(mocker):
    """Stubs logging setup and background update checks for CLI tests."""
    mocker.patch.object(cli, "setup_logging", autospec=True)
    mocker.patch.object(auto_update, "run_background_check", autospec=True)


@pytest.mark.usefixtures("quiet_cli")
def test_proxy_mode_no_create_refuses_a_missing_session(mock_common_state, mocker):
    mock_common_state.store.get.return_value = None
    new = mocker.patch.object(session_cmd, "new", autospec=True)
    bridge = mocker.patch.object(ssh_module, "_run_proxy_bridge", autospec=True)

    result = runner.invoke(app, [*_PROXY_ARGV, "--no-create"])

    assert result.exit_code == 2
    assert result.stdout == ""
    assert (
        result.stderr
        == "[colab] session 'colab' not found; create it with `colab new -s colab`.\n"
    )
    new.assert_not_called()
    bridge.assert_not_called()


@pytest.mark.usefixtures("quiet_cli")
def test_proxy_mode_no_create_bridges_an_existing_session(mock_common_state, mocker):
    session = _make_session(name="colab")
    mock_common_state.store.get.return_value = session
    mock_common_state.resolve_session.return_value = "colab"
    new = mocker.patch.object(session_cmd, "new", autospec=True)
    bridge = mocker.patch.object(
        ssh_module, "_run_proxy_bridge", autospec=True, return_value=0
    )

    result = runner.invoke(app, [*_PROXY_ARGV, "--no-create"])

    assert result.exit_code == 0, result.output
    new.assert_not_called()
    bridge.assert_called_once_with(session, None, False, "proxy")


@pytest.mark.usefixtures("quiet_cli")
def test_no_create_message_command_creates_the_session(mock_common_state):
    mock_common_state.store.get.return_value = None
    refused = runner.invoke(app, [*_PROXY_ARGV, "--no-create"])
    assert refused.exit_code == 2, refused.stderr
    match = re.search(r"`colab (new -s [^`]+)`", refused.stderr)
    assert match is not None, refused.stderr
    assignment = PostAssignmentResponse.model_construct(
        endpoint="e1",
        runtime_proxy_info=RuntimeProxyInfo(
            token="t1", tokenExpiresInSeconds=3600, url="https://u1"
        ),
    )
    mock_common_state.client.assign.return_value = assignment

    result = runner.invoke(app, shlex.split(match.group(1)))

    assert result.exit_code == 0, result.output
    mock_common_state.client.assign.assert_called_once()
    assert mock_common_state.store.add.call_args.args[0].name == "colab"


@pytest.mark.usefixtures("quiet_cli")
def test_proxy_mode_refusal_remedy_carries_globals_accelerators_and_quoting(
    tmp_path, mock_common_state, monkeypatch, mocker
):
    monkeypatch.setattr(cli, "state", mock_common_state)
    mocker.patch.object(ssh_module.sys, "platform", "linux")
    mock_common_state.store.get.return_value = None
    cfg = str(tmp_path / "alt.json")

    result = runner.invoke(
        app,
        [
            "--auth",
            "adc",
            "--config",
            cfg,
            "ssh",
            "--proxy-mode",
            "--no-create",
            "-s",
            "my box",
            "--gpu",
            "T4",
            "--high-mem",
        ],
    )

    assert result.exit_code == 2
    assert (
        f"`colab --auth adc --config {cfg} new -s 'my box' --gpu T4 --high-mem`"
        in result.stderr
    )


@pytest.mark.parametrize(
    "name",
    [
        pytest.param("src/colab_cli/commands/ssh.py", id="ssh-module"),
        pytest.param("src/colab_cli/commands/ssh_create.py", id="ssh-create-module"),
        pytest.param("src/colab_cli/commands/ssh_host.py", id="ssh-host-module"),
        pytest.param("src/colab_cli/commands/ssh_errors.py", id="ssh-errors-module"),
        pytest.param("docs/06_ssh_access.md", id="ssh-doc"),
        pytest.param("README.md", id="readme"),
        pytest.param("skills", id="skills"),
    ],
)
def test_no_message_or_doc_recommends_colab_ssh_to_create(name):
    target = pathlib.Path(__file__).resolve().parents[1] / name
    paths = sorted(target.rglob("*.md")) if target.is_dir() else [target]
    assert paths
    pattern = (
        r"(?:creat\w*[^.]{0,60}colab ssh -s(?!\s+\S+\s+--)"
        r"|colab ssh -s(?!\s+\S+\s+--)[^.]{0,60}creat\w*)"
    )
    for path in paths:
        collapsed = " ".join(path.read_text(encoding="utf-8").split())
        assert not re.search(pattern, collapsed, re.I), path


@pytest.mark.parametrize(
    ("seconds", "logged"),
    [(59, []), (60, ["ssh_upgraded"])],
    ids=["short", "lasting"],
)
def test_proxy_bridge_logs_only_lasting_connections(
    tmp_path, mock_common_state, mocker, seconds, logged
):
    logger = HistoryLogger(str(tmp_path / "history"))
    mock_common_state.history = logger
    _patch_proxy(mocker)
    clock = MagicMock(side_effect=[0.0, float(seconds)])

    ssh_module._run_proxy_bridge(_make_session("colab"), None, False, clock=clock)

    assert [e["event_type"] for e in logger.get_history("colab")] == logged


@pytest.mark.parametrize("status", [404, 429], ids=["404", "429"])
def test_proxy_bridge_does_not_log_a_rejected_handshake(
    tmp_path, mock_common_state, mocker, status
):
    logger = HistoryLogger(str(tmp_path / "history"))
    mock_common_state.history = logger
    mocker.patch.object(
        ssh_module,
        "_resolve_pubkey",
        autospec=True,
        return_value="ssh-ed25519 AAAA u@h",
    )
    ws = mocker.patch.object(
        ssh_module.websocket, "WebSocket", autospec=True
    ).return_value
    ws.connect.side_effect = websocket.WebSocketBadStatusException(
        "Handshake status %d", status
    )
    clock = MagicMock(side_effect=[0.0, 60.0])

    with pytest.raises(typer.Exit) as exc_info:
        ssh_module._run_proxy_bridge(_make_session("colab"), None, False, clock=clock)

    assert exc_info.value.exit_code == 1
    assert logger.get_history("colab") == []


def test_proxy_bridge_starts_timer_after_websocket_connect(mock_common_state, mocker):
    now = {"t": 0.0}

    def slow_connect(url, pubkey):
        now["t"] += 60.0
        return MagicMock()

    mocker.patch.object(
        ssh_module,
        "_resolve_pubkey",
        autospec=True,
        return_value="ssh-ed25519 AAAA u@h",
    )
    mocker.patch.object(
        ssh_module, "_connect_websocket", autospec=True, side_effect=slow_connect
    )
    mocker.patch.object(ssh_module, "_bridge_proxy_mode", autospec=True, return_value=0)

    ssh_module._run_proxy_bridge(
        _make_session("colab"), None, False, clock=lambda: now["t"]
    )

    mock_common_state.history.log_event.assert_not_called()


def test_proxy_bridge_on_close_is_idempotent_for_upgrade_and_stop(
    mock_common_state, mocker
):
    handlers = {}
    mocker.patch.object(
        signal,
        "signal",
        autospec=True,
        side_effect=lambda sig, h: handlers.__setitem__(sig, h),
    )
    mocker.patch.object(ssh_module.os, "_exit", autospec=True)
    stop = mocker.patch.object(session_cmd, "stop", autospec=True)
    mocker.patch.object(
        ssh_module,
        "_resolve_pubkey",
        autospec=True,
        return_value="ssh-ed25519 AAAA u@h",
    )
    mocker.patch.object(
        ssh_module, "_connect_websocket", autospec=True, return_value=MagicMock()
    )

    def bridge_then_signal(ws):
        sig = getattr(signal, "SIGHUP", signal.SIGTERM)
        handlers[sig](sig, None)
        return 0

    mocker.patch.object(
        ssh_module, "_bridge_proxy_mode", autospec=True, side_effect=bridge_then_signal
    )
    clock = MagicMock(side_effect=[0.0, 60.0, 120.0])

    code = ssh_module._run_proxy_bridge(_make_session("colab"), None, True, clock=clock)

    assert code == 0
    mock_common_state.history.log_event.assert_called_once_with(
        "colab", SSH_UPGRADED, {}
    )
    stop.assert_called_once_with(session="colab")


def test_proxy_bridge_ignores_a_history_write_error(mock_common_state, mocker):
    mock_common_state.history.log_event.side_effect = OSError("read-only")
    stop = mocker.patch.object(session_cmd, "stop", autospec=True)
    _patch_proxy(mocker)
    clock = MagicMock(side_effect=[0.0, 60.0])

    code = ssh_module._run_proxy_bridge(_make_session("colab"), None, True, clock=clock)

    assert code == 0
    mock_common_state.history.log_event.assert_called_once_with(
        "colab", SSH_UPGRADED, {}
    )
    stop.assert_called_once_with(session="colab")


def test_proxy_bridge_rm_stops_when_history_raises_value_error(
    tmp_path, mock_common_state, mocker
):
    mock_common_state.history = HistoryLogger(
        str(tmp_path / "history"), tighten_existing=False
    )
    spy = mocker.spy(mock_common_state.history, "log_event")
    stop = mocker.patch.object(session_cmd, "stop", autospec=True)
    _patch_proxy(mocker)
    clock = MagicMock(side_effect=[0.0, 60.0])

    code = ssh_module._run_proxy_bridge(_make_session("a/b"), None, True, clock=clock)

    assert code == 0
    spy.assert_called_once_with("a/b", SSH_UPGRADED, {})
    stop.assert_called_once_with(session="a/b")


_SIGHUP_CHILD = """
import pathlib
import signal
import sys
import types
from unittest import mock
from colab_cli.commands import ssh
from colab_cli.common import state

tmp, rm = pathlib.Path(sys.argv[1]), sys.argv[2] == "rm"
state.config_path = str(tmp / "sessions.json")


def bridge(ws):
    signal.raise_signal(signal.SIGHUP)
    sys.exit("still running after SIGHUP")


times = iter([0.0, 60.0])
session = types.SimpleNamespace(name="colab")
with mock.patch.multiple(
    ssh,
    _resolve_pubkey=lambda identity: "ssh-ed25519 AAAA u@h",
    _build_ws_url=lambda s, mode: "wss://runtime/colab/ssh",
    _connect_websocket=lambda url, pubkey: object(),
    _stop_session=lambda name: (tmp / "stopped").write_text(name, encoding="utf-8"),
    _bridge_proxy_mode=bridge,
):
    ssh._run_proxy_bridge(session, None, rm, clock=lambda: next(times))
"""


@pytest.mark.skipif(not hasattr(signal, "SIGHUP"), reason="needs SIGHUP")
@pytest.mark.parametrize("rm", [False, True], ids=["no-rm", "rm"])
def test_proxy_bridge_logs_a_lasting_connection_on_a_real_sighup(tmp_path, rm):
    subprocess.run(
        [sys.executable, "-c", _SIGHUP_CHILD, str(tmp_path), "rm" if rm else "keep"],
        check=True,
        timeout=30,
    )

    events = HistoryLogger(str(tmp_path / "history")).get_history("colab")
    assert [e["event_type"] for e in events] == ["ssh_upgraded"]
    assert (tmp_path / "stopped").exists() is rm


@pytest.fixture
def history(tmp_path, quiet_cli, mock_common_state, mocker):
    """Provides a real HistoryLogger paired with a mocked proxy-mode session.new."""
    logger = HistoryLogger(str(tmp_path / "history"))
    mock_common_state.history = logger
    mock_common_state.store.get.return_value = None
    created = _make_session("colab")
    last_event_at_create: list[tuple[int, str | None]] = []

    def after_new(*args, **kwargs):
        events = logger.get_history("colab")
        last = events[-1]["event_type"] if events else None
        last_event_at_create.append((len(events), last))
        mock_common_state.store.get.return_value = created

    _patch_proxy(mocker)
    new = mocker.patch.object(session_cmd, "new", autospec=True, side_effect=after_new)
    return logger, new, last_event_at_create


def _log(logger: HistoryLogger, entries: list[tuple[float, str, dict]]) -> None:
    """Appends backdated history entries for ``colab``."""
    now = datetime.datetime.now(datetime.timezone.utc)
    with open(pathlib.Path(logger.log_dir, "colab.jsonl"), "a", encoding="utf-8") as f:
        for hours_ago, event_type, data in entries:
            when = now - datetime.timedelta(hours=hours_ago)
            event = {"timestamp": when.isoformat(), "event_type": event_type, **data}
            f.write(json.dumps(event) + "\n")


_REFUSAL_CASES = [
    pytest.param(
        [
            (30, "session_created", {}),
            (10, "session_terminated", {"reason": "pruned"}),
        ],
        "ended on Colab",
        id="pruned",
    ),
    pytest.param(
        [(5.9, "ssh_auto_create", {})],
        "already had an auto-create attempt in the last 6 hours",
        id="killed-mid-create",
    ),
    pytest.param(
        [
            (1, "ssh_auto_create", {}),
            (1, "session_created", {}),
            (0.5, "session_terminated", {"reason": "user_requested"}),
        ],
        "already had an auto-create attempt in the last 6 hours",
        id="rm-without-connection",
    ),
    pytest.param(
        [
            (3, "ssh_auto_create", {}),
            (3, "ssh_upgraded", {}),
            (2.5, "session_terminated", {"reason": "user_requested"}),
            (1, "ssh_auto_create", {}),
            (0.5, "session_terminated", {"reason": "user_requested"}),
        ],
        "already had an auto-create attempt in the last 6 hours",
        id="earlier-connection",
    ),
]


@pytest.mark.parametrize(("entries", "reason"), _REFUSAL_CASES)
def test_proxy_mode_refuses_when_guarded(history, entries, reason):
    logger, new, _ = history
    _log(logger, entries)

    result = runner.invoke(app, list(_PROXY_ARGV))

    assert result.exit_code == 2
    assert result.stdout == ""
    assert result.stderr == (
        f"[colab] session 'colab' {reason}; not creating a new runtime. "
        "Create it with `colab new -s colab` (uses compute units), then "
        "reconnect; --recreate overrides this for one hand-run command.\n"
    )
    new.assert_not_called()


@pytest.mark.parametrize(("entries", "reason"), _REFUSAL_CASES)
def test_recreate_logs_intent_then_creates(history, entries, reason):
    logger, new, last_event_at_create = history
    _log(logger, entries)

    result = runner.invoke(app, [*_PROXY_ARGV, "--recreate"])

    assert result.exit_code == 0, result.output
    new.assert_called_once()
    assert last_event_at_create == [(len(entries) + 1, "ssh_auto_create")]


@pytest.mark.parametrize(
    "entries",
    [
        pytest.param([], id="never-seen"),
        pytest.param(
            [
                (1, "ssh_auto_create", {}),
                (1, "session_created", {}),
                (1, "ssh_upgraded", {}),
                (0.5, "session_terminated", {"reason": "user_requested"}),
            ],
            id="rm-after-lasting-connection",
        ),
        pytest.param([(6.1, "ssh_auto_create", {})], id="after-window"),
        pytest.param([(-24 * 365, "ssh_auto_create", {})], id="future-clock-skew"),
    ],
)
def test_proxy_mode_logs_the_intent_then_creates(history, entries):
    logger, new, last_event_at_create = history
    _log(logger, entries)

    result = runner.invoke(app, list(_PROXY_ARGV))

    assert result.exit_code == 0, result.output
    new.assert_called_once()
    assert last_event_at_create == [(len(entries) + 1, "ssh_auto_create")]


@pytest.mark.parametrize(
    ("args", "message"),
    [
        pytest.param(
            ["--no-create", "-s", "colab"],
            "--no-create only applies with --proxy-mode.",
            id="no-create-without-proxy",
        ),
        pytest.param(
            ["--no-create", "--config", "h"],
            "--no-create only applies with --proxy-mode.",
            id="no-create-with-config",
        ),
        pytest.param(
            ["--recreate", "-s", "colab"],
            "--recreate only applies with --proxy-mode.",
            id="recreate-without-proxy",
        ),
        pytest.param(
            ["--recreate", "--config", "h"],
            "--recreate only applies with --proxy-mode.",
            id="recreate-with-config",
        ),
        pytest.param(
            ["--proxy-mode", "--no-create", "--recreate", "-s", "colab"],
            "--no-create and --recreate cannot be used together.",
            id="both-flags",
        ),
    ],
)
@pytest.mark.usefixtures("quiet_cli")
def test_create_policy_flag_validation(
    isolated_home, mock_common_state, mocker, args, message
):
    configure = mocker.patch.object(ssh_host, "configure_host", autospec=True)
    select = mocker.patch.object(
        ssh_module, "_select_interactive_session", autospec=True
    )

    result = runner.invoke(app, ["ssh", *args])

    assert result.exit_code == 2
    assert message in result.stderr
    mock_common_state.store.get.assert_not_called()
    configure.assert_not_called()
    select.assert_not_called()
    assert not (isolated_home / ".ssh" / "config").exists()


@pytest.mark.parametrize(
    ("seconds", "expected_refusal"),
    [
        pytest.param(
            59,
            "already had an auto-create attempt in the last 6 hours",
            id="short",
        ),
        pytest.param(60, None, id="lasting"),
    ],
)
def test_rm_stop_lifts_the_guard_only_after_a_lasting_connection(
    tmp_path, mocker, seconds, expected_refusal
):
    real_state = State()
    real_state.config_path = str(tmp_path / "sessions.json")
    real_state._client = MagicMock()
    real_state.store.add(
        SessionState(
            name="colab",
            token="tok",
            url="https://url",
            endpoint="ep-123",
            token_expires_at=datetime.datetime.now(datetime.timezone.utc)
            + datetime.timedelta(hours=1),
        )
    )
    real_state.history.log_event("colab", SSH_AUTO_CREATE, {})
    mocker.patch.object(common, "state", real_state)
    _patch_proxy(mocker)
    clock = MagicMock(side_effect=[0.0, float(seconds)])

    ssh_module._run_proxy_bridge(_make_session("colab"), None, True, clock=clock)

    assert ssh_create.auto_create_refusal("colab") == expected_refusal


@pytest.mark.parametrize(
    "target",
    [
        pytest.param("colab", id="by-name"),
        pytest.param("ep-123", id="by-endpoint"),
    ],
)
def test_stop_clears_auto_create_refusal_after_lasting_connection(
    tmp_path, mocker, target
):
    real_state = State()
    real_state.config_path = str(tmp_path / "sessions.json")
    real_state._client = MagicMock()
    real_state._client.list_assignments.return_value = [MagicMock(endpoint="ep-123")]
    real_state.store.add(
        SessionState(
            name="colab",
            token="tok",
            url="https://url",
            endpoint="ep-123",
            token_expires_at=datetime.datetime.now(datetime.timezone.utc)
            + datetime.timedelta(hours=1),
        )
    )
    real_state.history.log_event("colab", SSH_AUTO_CREATE, {})
    real_state.history.log_event("colab", SSH_UPGRADED, {})
    mocker.patch.object(common, "state", real_state)

    assert (
        ssh_create.auto_create_refusal("colab")
        == "already had an auto-create attempt in the last 6 hours"
    )

    session_cmd.stop(session=target)

    real_state._client.unassign.assert_called_once_with("ep-123")
    assert real_state.store.get("colab") is None
    assert ssh_create.auto_create_refusal("colab") is None
    assert not (tmp_path / "history" / "ep-123.jsonl").exists()


def test_proxy_mode_invalid_gpu_does_not_log_auto_create(history):
    logger, new, _ = history

    result = runner.invoke(app, [*_PROXY_ARGV, "--gpu", "NOPE"])

    assert result.exit_code != 0
    new.assert_not_called()
    assert logger.get_history("colab") == []


def test_proxy_mode_history_oserror_exits_2_without_creating(
    mock_common_state, quiet_cli, mocker
):
    mock_common_state.store.get.return_value = None
    mock_common_state.history.last_termination_reason.return_value = None
    mock_common_state.history.uncleared_auto_creates.return_value = []
    mock_common_state.history.log_event.side_effect = PermissionError("read-only")
    new = mocker.patch.object(session_cmd, "new", autospec=True)
    _patch_proxy(mocker)

    result = runner.invoke(app, list(_PROXY_ARGV))

    assert result.exit_code == 2
    assert "could not record auto-create history" in result.stderr
    new.assert_not_called()


def test_proxy_mode_concurrent_ensure_creatable_allows_only_one(tmp_path, mocker):
    real_state = State()
    real_state.config_path = str(tmp_path / "sessions.json")
    mocker.patch.object(common, "state", real_state)
    barrier = threading.Barrier(2)
    results: list[str] = []
    lock = threading.Lock()

    def worker():
        barrier.wait()
        try:
            assert ssh_create.ensure_creatable("colab", ssh_create.CreatePolicy.GUARDED)
            outcome = "created"
        except typer.Exit as e:
            outcome = f"exit:{e.exit_code}"
        with lock:
            results.append(outcome)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    assert sorted(results) == ["created", "exit:2"]
    events = real_state.history.get_history("colab")
    assert [e["event_type"] for e in events] == [SSH_AUTO_CREATE]


@pytest.mark.parametrize(
    ("extra_args", "expected_code", "expected_new", "expected_stderr"),
    [
        pytest.param(["--no-create"], 2, 0, "new -s colab", id="no-create"),
        pytest.param(["--recreate"], 0, 1, "", id="recreate"),
    ],
)
@pytest.mark.usefixtures("quiet_cli")
def test_proxy_mode_stale_pruned_session_falls_through_to_create_policy(
    tmp_path, mocker, extra_args, expected_code, expected_new, expected_stderr
):
    real_state = State()
    real_state.config_path = str(tmp_path / "sessions.json")
    real_state._client = MagicMock()
    real_state._client.list_assignments.return_value = []
    real_state.store.add(
        SessionState(
            name="colab",
            token="tok",
            url="https://url",
            endpoint="ep-expired",
            token_expires_at=datetime.datetime.now(datetime.timezone.utc)
            - datetime.timedelta(hours=1),
        )
    )
    mocker.patch.object(common, "state", real_state)
    mocker.patch.object(cli, "state", real_state)
    fresh = SessionState(
        name="colab",
        token="tok2",
        url="https://url2",
        endpoint="ep-fresh",
        token_expires_at=datetime.datetime.now(datetime.timezone.utc)
        + datetime.timedelta(hours=1),
    )

    def after_new(*args, **kwargs):
        real_state.store.add(fresh)

    new = mocker.patch.object(session_cmd, "new", autospec=True, side_effect=after_new)
    _patch_proxy(mocker)

    result = runner.invoke(
        app, ["--config", str(tmp_path / "sessions.json"), *_PROXY_ARGV, *extra_args]
    )

    assert result.exit_code == expected_code, result.output
    assert new.call_count == expected_new
    if expected_stderr:
        assert expected_stderr in result.stderr


@pytest.mark.parametrize(
    ("extra_args", "seed_pruned"),
    [
        pytest.param(["--no-create"], False, id="no-create"),
        pytest.param([], True, id="guarded-refusal"),
    ],
)
@pytest.mark.usefixtures("quiet_cli")
def test_proxy_mode_refusal_does_not_generate_colab_key(
    isolated_home, tmp_path, mock_common_state, mocker, extra_args, seed_pruned
):
    shutil.rmtree(isolated_home / ".ssh")
    logger = HistoryLogger(str(tmp_path / "history"))
    if seed_pruned:
        logger.log_event("colab", "session_terminated", {"reason": "pruned"})
    mock_common_state.history = logger
    mock_common_state.store.get.return_value = None
    keygen = mocker.patch.object(ssh_module, "_generate_colab_key", autospec=True)

    result = runner.invoke(app, [*_PROXY_ARGV, *extra_args])

    assert result.exit_code == 2
    keygen.assert_not_called()
    assert not (isolated_home / ".ssh").exists()


@pytest.mark.usefixtures("quiet_cli")
def test_proxy_mode_history_read_oserror_exits_2_before_keygen_or_create(
    isolated_home, mock_common_state, mocker
):
    shutil.rmtree(isolated_home / ".ssh")
    mock_common_state.store.get.return_value = None
    mock_common_state.history.last_termination_reason.side_effect = PermissionError(
        "denied"
    )
    keygen = mocker.patch.object(ssh_module, "_generate_colab_key", autospec=True)
    new = mocker.patch.object(session_cmd, "new", autospec=True)

    result = runner.invoke(app, list(_PROXY_ARGV))

    assert result.exit_code == 2
    assert "could not read auto-create history" in result.stderr
    keygen.assert_not_called()
    new.assert_not_called()
    assert not (isolated_home / ".ssh" / "colab_cli_ecdsa").exists()
    assert not (isolated_home / ".ssh").exists()


def test_proxy_mode_reuses_session_created_under_lock(
    tmp_path, mock_common_state, mocker
):
    logger = HistoryLogger(str(tmp_path / "history"))
    mock_common_state.history = logger
    existing = _make_session("colab")
    mock_common_state.store.get.side_effect = [None, existing, existing]
    mock_common_state.resolve_session.return_value = "colab"
    new = mocker.patch.object(session_cmd, "new", autospec=True)
    spy = mocker.spy(ssh_create, "ensure_creatable")

    selected, created = ssh_module._select_proxy_session("colab", None, None)

    assert selected is existing
    assert created is False
    assert spy.spy_return is False
    new.assert_not_called()
    assert logger.get_history("colab") == []


@pytest.mark.parametrize(
    ("extra_args", "seed_pruned"),
    [
        pytest.param([], False, id="guarded-missing"),
        pytest.param([], True, id="guarded-refused"),
        pytest.param(["--recreate"], True, id="recreate"),
    ],
)
@pytest.mark.usefixtures("quiet_cli")
def test_proxy_mode_invalid_gpu_fails_before_keygen_or_refusal_remedy(
    isolated_home, tmp_path, mock_common_state, mocker, extra_args, seed_pruned
):
    shutil.rmtree(isolated_home / ".ssh")
    logger = HistoryLogger(str(tmp_path / "history"))
    if seed_pruned:
        logger.log_event("colab", "session_terminated", {"reason": "pruned"})
    mock_common_state.history = logger
    mock_common_state.store.get.return_value = None
    keygen = mocker.patch.object(ssh_module, "_generate_colab_key", autospec=True)
    new = mocker.patch.object(session_cmd, "new", autospec=True)

    result = runner.invoke(app, [*_PROXY_ARGV, *extra_args, "--gpu", "NOPE"])

    assert result.exit_code == 2
    assert "unsupported value 'NOPE'" in result.stderr
    assert "colab new" not in result.stderr
    keygen.assert_not_called()
    new.assert_not_called()
    assert not (isolated_home / ".ssh" / "colab_cli_ecdsa").exists()
    assert not (isolated_home / ".ssh").exists()
    assert all(e["event_type"] != SSH_AUTO_CREATE for e in logger.get_history("colab"))


@pytest.mark.parametrize(
    "extra_args",
    [
        pytest.param([], id="guarded"),
        pytest.param(["--recreate"], id="recreate"),
    ],
)
@pytest.mark.usefixtures("quiet_cli")
def test_proxy_mode_rejects_path_traversal_session_name(
    tmp_path, mock_common_state, mocker, extra_args
):
    log_dir = tmp_path / "history"
    mock_common_state.history = HistoryLogger(
        log_dir=str(log_dir), tighten_existing=False
    )
    mock_common_state.store.get.return_value = None
    new = mocker.patch.object(session_cmd, "new", autospec=True)

    result = runner.invoke(app, ["ssh", "--proxy-mode", *extra_args, "-s", "../evil"])

    assert result.exit_code == 2
    assert "invalid session name for history log" in result.stderr
    new.assert_not_called()
    assert not (tmp_path / "evil.jsonl").exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions only")
def test_ensure_creatable_creates_lock_file_with_mode_0600(tmp_path, mocker):
    real_state = State()
    real_state.config_path = str(tmp_path / "sessions.json")
    mocker.patch.object(common, "state", real_state)
    old_umask = os.umask(0o002)
    try:
        assert ssh_create.ensure_creatable("colab", ssh_create.CreatePolicy.GUARDED)
    finally:
        os.umask(old_umask)

    lock_path = tmp_path / "history" / ".auto-create.lock"
    assert lock_path.exists()
    assert stat.S_IMODE(lock_path.stat().st_mode) == 0o600
