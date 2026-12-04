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
this command created. In --proxy-mode every flag still applies: `-s NAME`
creates the session if missing, and --rm stops the bridged session on
disconnect (installing SIGHUP/SIGTERM/SIGINT handlers so teardown survives the
way OpenSSH ends a ProxyCommand).
"""

import datetime
import json
import pathlib
import re
import shlex
import signal
import subprocess
import sys
from unittest.mock import MagicMock

from click import unstyle
from colab_cli.cli import app
from colab_cli.client import PostAssignmentResponse, RuntimeProxyInfo
from colab_cli.common import State
from colab_cli.history import HistoryLogger, SSH_AUTO_CREATE, SSH_UPGRADED
from colab_cli.commands import session as session_cmd, ssh as ssh_module, ssh_create
from colab_cli.state import SessionState
import pytest
from typer.testing import CliRunner
import typer
import websocket

runner = CliRunner()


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
        ssh_module, "_resolve_pubkey", return_value="ssh-ed25519 AAAA u@h"
    )
    return mocker.patch.object(ssh_module, "_run_interactive_ssh", return_value=0)


def _patch_proxy(mocker):
    mocker.patch.object(
        ssh_module, "_resolve_pubkey", return_value="ssh-ed25519 AAAA u@h"
    )
    mocker.patch.object(ssh_module, "_connect_websocket", return_value=MagicMock())
    mocker.patch.object(ssh_module, "_bridge_proxy_mode", return_value=0)


# --- bare `colab ssh`: create / reuse / ambiguous ---------------------------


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

    new = mocker.patch("colab_cli.commands.session.new")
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
    new = mocker.patch("colab_cli.commands.session.new")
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


# --- --proxy-mode -s NAME: create-if-missing / reuse ------------------------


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

    new = mocker.patch("colab_cli.commands.session.new", side_effect=after_new)
    _patch_proxy(mocker)

    args = ["ssh", "--proxy-mode", "-s", "colab"]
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
    new = mocker.patch("colab_cli.commands.session.new")
    connect = mocker.patch.object(ssh_module, "_connect_websocket")
    mocker.patch.object(
        ssh_module, "_resolve_pubkey", return_value="ssh-ed25519 AAAA u@h"
    )

    result = runner.invoke(app, ["ssh", "--proxy-mode"])
    assert result.exit_code != 0
    new.assert_not_called()
    connect.assert_not_called()


# --- --gpu/--tpu ignored when not creating ----------------------------------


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
    mocker.patch.object(ssh_module, "_run_interactive_ssh", return_value=0)

    result = runner.invoke(app, ["ssh", *extra_args])
    assert result.exit_code == 0
    assert expect_msg in result.stderr


# --- --rm teardown ----------------------------------------------------------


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

    mocker.patch("colab_cli.commands.session.new", side_effect=after_new)
    stop = mocker.patch("colab_cli.commands.session.stop")
    mocker.patch("signal.signal")  # don't install real handlers during tests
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

    mocker.patch("colab_cli.commands.session.new")
    stop = mocker.patch("colab_cli.commands.session.stop")
    _patch_interactive(mocker)

    result = runner.invoke(app, ["ssh", "--rm"])
    assert result.exit_code == 0
    if expect_stop:
        stop.assert_called_once_with(session="auto-rm")
    else:
        stop.assert_not_called()


# --- signal-handler installation (proxy-mode --rm) --------------------------


@pytest.mark.parametrize(
    ("rm", "names"),
    [(True, ("SIGHUP", "SIGTERM", "SIGINT")), (False, ("SIGHUP", "SIGTERM"))],
    ids=["rm-installs-all", "no-rm-hup-term"],
)
def test_proxy_mode_signal_handler_installation(mock_common_state, mocker, rm, names):
    """--proxy-mode routes SIGHUP/SIGTERM to its close handling so a
    connection OpenSSH HUPs is still logged; --rm adds SIGINT and the stop."""
    import signal as _signal

    mock_common_state.store.get.return_value = _make_session("colab")
    mock_common_state.resolve_session.return_value = "colab"
    sigmock = mocker.patch("signal.signal")
    mocker.patch("colab_cli.commands.session.stop")
    _patch_proxy(mocker)

    args = ["ssh", "--proxy-mode", "-s", "colab"]
    if rm:
        args.append("--rm")
    result = runner.invoke(app, args)
    assert result.exit_code == 0
    registered = {c.args[0] for c in sigmock.call_args_list}
    assert registered == {getattr(_signal, n) for n in names if hasattr(_signal, n)}


# --- help --------------------------------------------------------------------


@pytest.mark.parametrize("force_color", [False, True])
def test_ssh_help_advertises_autocreate_flags(mocker, force_color):
    """`colab ssh --help` advertises --rm, --gpu, and --tpu."""
    mocker.patch("typer.rich_utils.FORCE_TERMINAL", force_color)
    mocker.patch("colab_cli.cli.auto_update.run_background_check")
    result = runner.invoke(app, ["ssh", "--help"])
    assert result.exit_code == 0
    for flag in ("--rm", "--gpu", "--tpu"):
        assert flag in unstyle(result.output)


@pytest.fixture
def quiet_cli(mocker):
    mocker.patch("colab_cli.cli.setup_logging")
    mocker.patch("colab_cli.cli.auto_update.run_background_check")


@pytest.mark.usefixtures("quiet_cli")
def test_proxy_mode_no_create_refuses_a_missing_session(mock_common_state, mocker):
    mock_common_state.store.get.return_value = None
    new = mocker.patch("colab_cli.commands.session.new")
    bridge = mocker.patch.object(ssh_module, "_run_proxy_bridge")

    result = runner.invoke(app, ["ssh", "--proxy-mode", "--no-create", "-s", "colab"])

    assert result.exit_code == 2
    assert (
        "[colab] session 'colab' not found; create it with "
        "`colab new -s colab`." in result.stderr
    )
    new.assert_not_called()
    bridge.assert_not_called()
    assert mock_common_state.client.method_calls == []
    mock_common_state.sync_sessions.assert_not_called()


@pytest.mark.usefixtures("quiet_cli")
def test_proxy_mode_no_create_bridges_an_existing_session(mock_common_state, mocker):
    session = _make_session(name="colab")
    mock_common_state.store.get.return_value = session
    mock_common_state.resolve_session.return_value = "colab"
    new = mocker.patch("colab_cli.commands.session.new")
    bridge = mocker.patch.object(ssh_module, "_run_proxy_bridge", return_value=0)

    result = runner.invoke(app, ["ssh", "--proxy-mode", "--no-create", "-s", "colab"])

    assert result.exit_code == 0, result.output
    new.assert_not_called()
    bridge.assert_called_once_with(session, None, False, "proxy")


@pytest.mark.usefixtures("quiet_cli")
def test_no_create_requires_proxy_mode(mocker):
    select = mocker.patch.object(ssh_module, "_select_interactive_session")

    result = runner.invoke(app, ["ssh", "--no-create", "-s", "colab"])

    assert result.exit_code == 2
    assert "--no-create only applies with --proxy-mode." in result.stderr
    select.assert_not_called()
    assert "--no-create" in unstyle(runner.invoke(app, ["ssh", "--help"]).output)


@pytest.mark.usefixtures("quiet_cli")
def test_no_create_message_command_creates_the_session(mock_common_state):
    mock_common_state.store.get.return_value = None
    refused = runner.invoke(app, ["ssh", "--proxy-mode", "--no-create", "-s", "colab"])
    command = re.search(r"`colab (new -s [^`]+)`", refused.stderr).group(1)
    assignment = PostAssignmentResponse.model_construct(
        endpoint="e1",
        runtime_proxy_info=RuntimeProxyInfo(
            token="t1", tokenExpiresInSeconds=3600, url="https://u1"
        ),
    )
    mock_common_state.client.assign.return_value = assignment

    result = runner.invoke(app, shlex.split(command))

    assert result.exit_code == 0, result.output
    mock_common_state.client.assign.assert_called_once()
    assert mock_common_state.store.add.call_args[0][0].name == "colab"


@pytest.mark.parametrize(
    "name",
    [
        pytest.param("src/colab_cli/commands/ssh.py", id="ssh-module"),
        pytest.param("docs/06_ssh_access.md", id="ssh-doc"),
        pytest.param("README.md", id="readme"),
    ],
)
def test_no_message_or_doc_recommends_colab_ssh_to_create(name):
    text = (pathlib.Path(__file__).resolve().parents[1] / name).read_text()
    assert not re.search(r"creat\w*[^.\n]{0,60}colab ssh -s", text, re.I)


@pytest.mark.parametrize(
    ("status", "seconds", "logged"),
    [(404, 60, []), (429, 60, []), (None, 59, []), (None, 60, ["ssh_upgraded"])],
    ids=["404", "429", "short", "lasting"],
)
def test_proxy_bridge_logs_only_lasting_connections(
    tmp_path, mock_common_state, mocker, status, seconds, logged
):
    logger = HistoryLogger(str(tmp_path / "history"))
    mock_common_state.history = logger
    mocker.patch.object(
        ssh_module, "_resolve_pubkey", return_value="ssh-ed25519 AAAA u@h"
    )
    mocker.patch.object(ssh_module, "_bridge_proxy_mode", return_value=0)
    ws = mocker.patch.object(ssh_module.websocket, "WebSocket").return_value
    if status:
        ws.connect.side_effect = websocket.WebSocketBadStatusException(
            "Handshake status %d", status
        )
    clock = iter([0.0, float(seconds)]).__next__

    if status:
        with pytest.raises(typer.Exit):
            ssh_module._run_proxy_bridge(
                _make_session("colab"), None, False, clock=clock
            )
    else:
        ssh_module._run_proxy_bridge(_make_session("colab"), None, False, clock=clock)

    assert [e["event_type"] for e in logger.get_history("colab")] == logged


def test_proxy_bridge_ignores_a_history_write_error(mock_common_state, mocker):
    mock_common_state.history.log_event.side_effect = OSError("read-only")
    _patch_proxy(mocker)
    clock = iter([0.0, 60.0]).__next__

    code = ssh_module._run_proxy_bridge(
        _make_session("colab"), None, False, clock=clock
    )

    assert code == 0
    mock_common_state.history.log_event.assert_called_once()


_SIGHUP_CHILD = """
import pathlib
import sys
import time
import types
from colab_cli.commands import ssh
from colab_cli.common import state

tmp, rm = pathlib.Path(sys.argv[1]), sys.argv[2] == "rm"
state.config_path = str(tmp / "sessions.json")
ssh._resolve_pubkey = lambda identity: "ssh-ed25519 AAAA u@h"
ssh._build_ws_url = lambda s, mode: "wss://runtime/colab/ssh"
ssh._connect_websocket = lambda url, pubkey: object()
ssh._stop_session = lambda name: (tmp / "stopped").write_text(name)


def bridge(ws):
    print("bridging", flush=True)
    time.sleep(60)
    return 0


ssh._bridge_proxy_mode = bridge
times = iter([0.0, 61.0])
session = types.SimpleNamespace(name="colab")
ssh._run_proxy_bridge(session, None, rm, clock=lambda: next(times))
"""


@pytest.mark.skipif(not hasattr(signal, "SIGHUP"), reason="needs SIGHUP")
@pytest.mark.parametrize("rm", [False, True], ids=["no-rm", "rm"])
def test_proxy_bridge_logs_a_lasting_connection_on_a_real_sighup(tmp_path, rm):
    child = subprocess.Popen(
        [sys.executable, "-c", _SIGHUP_CHILD, str(tmp_path), "rm" if rm else "keep"],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout.readline() == "bridging\n"
        child.send_signal(signal.SIGHUP)
        assert child.wait(timeout=30) == 0
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
        child.stdout.close()

    lines = (tmp_path / "history" / "colab.jsonl").read_text().splitlines()
    assert [json.loads(line)["event_type"] for line in lines] == ["ssh_upgraded"]
    assert (tmp_path / "stopped").exists() == rm


PROXY = ["ssh", "--proxy-mode", "-s", "colab"]


@pytest.fixture
def history(tmp_path, quiet_cli, mock_common_state, mocker):
    logger = HistoryLogger(str(tmp_path / "history"))
    mock_common_state.history = logger
    mock_common_state.store.get.return_value = None
    created = _make_session("colab")
    last_event_at_create = []

    def after_new(*args, **kwargs):
        events = logger.get_history("colab")
        last = events[-1]["event_type"] if events else None
        last_event_at_create.append((len(events), last))
        mock_common_state.store.get.return_value = created

    _patch_proxy(mocker)
    new = mocker.patch("colab_cli.commands.session.new", side_effect=after_new)
    return logger, new, last_event_at_create


def _log(logger, entries):
    now = datetime.datetime.now(datetime.timezone.utc)
    with open(pathlib.Path(logger.log_dir, "colab.jsonl"), "a") as f:
        for entry in entries:
            if isinstance(entry, str):
                f.write(entry + "\n")
                continue
            hours_ago, event_type, data = entry
            when = now - datetime.timedelta(hours=hours_ago)
            event = {"timestamp": when.isoformat(), "event_type": event_type, **data}
            f.write(json.dumps(event) + "\n")


@pytest.mark.parametrize(
    ("entries", "reason"),
    [
        (
            [
                (30, "session_created", {}),
                (2, "session_terminated", {"reason": "pruned"}),
            ],
            "ended on Colab",
        ),
        ([(1, "ssh_auto_create", {})], "auto-created in the last 6 hours"),
        (
            [
                (1, "ssh_auto_create", {}),
                (1, "session_created", {}),
                (0.5, "session_terminated", {"reason": "user_requested"}),
            ],
            "auto-created in the last 6 hours",
        ),
        (
            [
                (3, "ssh_auto_create", {}),
                (3, "ssh_upgraded", {}),
                (2.5, "session_terminated", {"reason": "user_requested"}),
                (1, "ssh_auto_create", {}),
                (0.5, "session_terminated", {"reason": "user_requested"}),
            ],
            "auto-created in the last 6 hours",
        ),
    ],
    ids=["pruned", "killed-mid-create", "rm-without-connection", "earlier-connection"],
)
def test_proxy_mode_refuses_until_recreate(history, mock_common_state, entries, reason):
    logger, new, _ = history
    _log(logger, entries)

    result = runner.invoke(app, PROXY)

    assert result.exit_code == 2
    assert reason in result.stderr
    assert "`colab new -s colab`" in result.stderr
    assert "--recreate" in result.stderr
    new.assert_not_called()
    assert mock_common_state.client.method_calls == []
    assert runner.invoke(app, [*PROXY, "--recreate"]).exit_code == 0
    new.assert_called_once()


@pytest.mark.parametrize(
    "entries",
    [
        [],
        ["not json", "[1]"],
        [
            (1, "ssh_auto_create", {}),
            (1, "session_created", {}),
            (1, "ssh_upgraded", {}),
            (0.5, "session_terminated", {"reason": "user_requested"}),
        ],
        [(7, "ssh_auto_create", {})],
    ],
    ids=["never-seen", "corrupt-lines", "rm-after-lasting-connection", "after-window"],
)
def test_proxy_mode_logs_the_intent_then_creates(history, entries):
    logger, new, last_event_at_create = history
    _log(logger, entries)

    result = runner.invoke(app, PROXY)

    assert result.exit_code == 0, result.output
    new.assert_called_once()
    logged = len([entry for entry in entries if isinstance(entry, tuple)])
    assert last_event_at_create == [(logged + 1, "ssh_auto_create")]


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--proxy-mode", "--no-create"], "cannot be used together"),
        (["--config", "h"], "--recreate only applies with --proxy-mode"),
        ([], "--recreate only applies with --proxy-mode"),
    ],
    ids=["no-create", "config", "no-proxy-mode"],
)
@pytest.mark.usefixtures("quiet_cli")
def test_recreate_requires_plain_proxy_mode(mocker, args, message):
    new = mocker.patch("colab_cli.commands.session.new")

    result = runner.invoke(app, ["ssh", *args, "-s", "colab", "--recreate"])

    assert result.exit_code == 2
    assert message in result.stderr
    new.assert_not_called()
    assert "--recreate" in unstyle(runner.invoke(app, ["ssh", "--help"]).output)


@pytest.mark.parametrize(
    ("seconds", "recreates"), [(59, False), (60, True)], ids=["short", "lasting"]
)
def test_rm_stop_lifts_the_guard_only_after_a_lasting_connection(
    history, mocker, seconds, recreates
):
    logger, new, last_event_at_create = history
    _log(logger, [(1, "ssh_auto_create", {})])
    mocker.patch.object(ssh_module, "_install_rm_signal_handlers")
    mocker.patch.object(
        ssh_module,
        "_stop_session",
        side_effect=lambda name: logger.log_event(
            name, "session_terminated", {"reason": "user_requested"}
        ),
    )
    clock = iter([0.0, float(seconds)]).__next__
    ssh_module._run_proxy_bridge(_make_session("colab"), None, True, clock=clock)

    result = runner.invoke(app, [*PROXY, "--rm"])

    assert result.exit_code == (0 if recreates else 2), result.output
    assert new.call_count == int(recreates)
    assert ("--recreate" in result.stderr) != recreates
    assert last_event_at_create == ([(4, "ssh_auto_create")] if recreates else [])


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
    real_state._client.list_assignments.return_value = [
        MagicMock(
            endpoint="ep-123",
            runtime_proxy_info=RuntimeProxyInfo(
                token="tok", tokenExpiresInSeconds=3600, url="https://url"
            ),
        )
    ]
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
    mocker.patch("colab_cli.common.state", real_state)
    mocker.patch("colab_cli.commands.session.ColabRuntime")

    assert ssh_create.auto_create_refusal("colab") is not None

    session_cmd.stop(session=target)

    real_state._client.unassign.assert_called_once_with("ep-123")
    assert real_state.store.get("colab") is None
    assert ssh_create.auto_create_refusal("colab") is None
