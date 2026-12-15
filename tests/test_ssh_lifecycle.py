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

"""Lifecycle & dispatch guarantees for `colab ssh`.

Complements the unit suite (test_ssh.py), the autocreate/flag suite
(test_ssh_autocreate.py), and the real-wire suite (test_ssh_wire_contract.py)
by pinning the command's *lifecycle* contracts -- the same class of guarantees
test_run.py enforces for `colab run`:

* A. --rm teardown runs even when the bridge/shell raises (try/finally).
* B. the ssh/bridge exit code propagates to the process exit code.
* C. in --proxy-mode, create + --rm chatter stays on stderr so stdout remains
  the clean ssh byte stream (a dropped redirect would corrupt every real
  connection yet pass the mocked suite -- cf. test_ssh_wire_contract.py).
* D. auto-create failure aborts before any WebSocket connect (don't burn a VM
  then fail).
* E. --gpu/--tpu are forwarded verbatim to `colab new` (which owns precedence).
* F. --rm teardown is idempotent across the signal path and the finally path.
* G. --proxy-mode --rm stops a *reused* session too, not just an auto-created
  one.
* H. `colab status` shows a session BUSY while any live `colab ssh` process
  holds it (`ssh`, then `ssh(cmd)`, then `ssh(proxy)`; a `running` label wins)
  and IDLE once none does, however the holders ended.
* I. an interactive shell holds its session (`ssh`) from just before ssh starts
  until it returns, logs `ssh_started`, and never writes sessions.json.
* J. a --proxy-mode bridge holds its session only after a successful handshake
  and keeps stdout the raw ssh byte stream.
"""

import contextlib
import io
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
from types import MappingProxyType, SimpleNamespace
from unittest.mock import MagicMock

from colab_cli.cli import app
from colab_cli.commands import session as session_cmd
from colab_cli.commands import ssh as ssh_module
from colab_cli.state import SessionState, StateStore
import filelock
import pytest
import typer
from typer.testing import CliRunner
import websocket

runner = CliRunner()


def _make_session(
    name: str = "s1",
    url: str = "https://abc.colab.googleusercontent.com",
    token: str = "TOK",
    endpoint: str = "ep",
):
    s = MagicMock()
    s.name = name
    s.url = url
    s.token = token
    s.endpoint = endpoint
    return s


def _patch_proxy(mocker):
    """Stub the proxy-mode I/O seams (pubkey, connect, bridge)."""
    mocker.patch.object(ssh_module, "_resolve_pubkey", return_value="pk")
    mocker.patch.object(ssh_module, "_connect_websocket", return_value=MagicMock())
    mocker.patch.object(ssh_module, "_bridge_proxy_mode", return_value=0)


# --- A. --rm teardown survives an exception (try/finally guarantee) ----------


def test_proxy_mode_rm_stops_even_if_bridge_raises(mock_common_state, mocker):
    """If _bridge_proxy_mode raises, the --rm stop still runs (finally)."""
    sess = _make_session("colab-ephem")
    mock_common_state.store.get.return_value = sess
    mock_common_state.resolve_session.return_value = "colab-ephem"
    mocker.patch("signal.signal")
    stop = mocker.patch("colab_cli.commands.session.stop")
    mocker.patch.object(ssh_module, "_resolve_pubkey", return_value="pk")
    mocker.patch.object(ssh_module, "_connect_websocket", return_value=MagicMock())
    mocker.patch.object(
        ssh_module, "_bridge_proxy_mode", side_effect=RuntimeError("ws died")
    )

    result = runner.invoke(app, ["ssh", "--proxy-mode", "-s", "colab-ephem", "--rm"])
    assert result.exit_code != 0
    stop.assert_called_once_with(session="colab-ephem")


def test_interactive_rm_stops_even_if_shell_raises(mock_common_state, mocker):
    """If _run_interactive_ssh raises, an auto-created runtime is still
    stopped (finally)."""
    sess = _make_session("auto-rm")
    mock_common_state.store.list.return_value = {}  # empty -> auto-create
    mock_common_state.store.get.return_value = sess
    mocker.patch("colab_cli.commands.session.new")
    stop = mocker.patch("colab_cli.commands.session.stop")
    mocker.patch.object(ssh_module, "_resolve_pubkey", return_value="pk")
    mocker.patch.object(
        ssh_module, "_run_interactive_ssh", side_effect=RuntimeError("boom")
    )

    result = runner.invoke(app, ["ssh", "--rm"])
    assert result.exit_code != 0
    stop.assert_called_once_with(session="auto-rm")


# --- B. exit-code propagation ------------------------------------------------


@pytest.mark.parametrize("code", [0, 1, 255], ids=["ok", "err", "ssh-fail"])
def test_interactive_exit_code_propagates(mock_common_state, mocker, code):
    """The interactive ssh subprocess's exit code becomes the CLI exit code."""
    sess = _make_session("s1")
    mock_common_state.store.get.return_value = sess
    mock_common_state.resolve_session.return_value = "s1"
    mocker.patch.object(ssh_module, "_resolve_pubkey", return_value="pk")
    mocker.patch.object(ssh_module, "_run_interactive_ssh", return_value=code)

    result = runner.invoke(app, ["ssh", "-s", "s1"])
    assert result.exit_code == code


@pytest.mark.parametrize("code", [0, 42], ids=["ok", "nonzero"])
def test_proxy_mode_exit_code_propagates(mock_common_state, mocker, code):
    """The proxy-mode bridge's return code becomes the CLI exit code."""
    sess = _make_session("s1")
    mock_common_state.store.get.return_value = sess
    mock_common_state.resolve_session.return_value = "s1"
    _patch_proxy(mocker)
    mocker.patch.object(ssh_module, "_bridge_proxy_mode", return_value=code)

    result = runner.invoke(app, ["ssh", "--proxy-mode", "-s", "s1"])
    assert result.exit_code == code


# --- C. --proxy-mode keeps stdout clean (byte-stream integrity) --------------


def test_proxy_select_routes_create_output_to_stderr(mocker, capsys):
    """Auto-create chatter must land on stderr, never stdout -- in
    --proxy-mode stdout IS the ssh byte stream."""
    sess = _make_session("newname")
    mocker.patch.object(ssh_module, "_session_exists", return_value=False)
    mocker.patch.object(ssh_module, "_resolve_session", return_value=sess)
    mocker.patch("colab_cli.commands.session.new")

    s, created = ssh_module._select_proxy_session("newname", "T4", None)
    assert created is True and s is sess

    captured = capsys.readouterr()
    assert "Creating runtime" in captured.err
    assert "Creating runtime" not in captured.out


def test_proxy_bridge_routes_rm_output_to_stderr(mocker, capsys):
    """--rm stop chatter must land on stderr, never stdout."""
    sess = _make_session("colab")
    mocker.patch("signal.signal")
    mocker.patch.object(ssh_module, "_resolve_pubkey", return_value="pk")
    mocker.patch.object(ssh_module, "_connect_websocket", return_value=MagicMock())
    mocker.patch.object(ssh_module, "_bridge_proxy_mode", return_value=0)

    def stop_echo(session=None):
        typer.echo("STOP-MARKER")

    mocker.patch("colab_cli.commands.session.stop", side_effect=stop_echo)

    rc = ssh_module._run_proxy_bridge(sess, None, rm=True)
    assert rc == 0

    captured = capsys.readouterr()
    assert "STOP-MARKER" in captured.err
    assert "STOP-MARKER" not in captured.out


# --- D. auto-create failure aborts before any WebSocket connect --------------


def test_proxy_mode_autocreate_failure_skips_connect(mock_common_state, mocker):
    """A failed `colab new` in --proxy-mode must not proceed to connect."""
    mock_common_state.store.get.return_value = None  # session missing
    mocker.patch("colab_cli.commands.session.new", side_effect=typer.Exit(1))
    connect = mocker.patch.object(ssh_module, "_connect_websocket")
    mocker.patch.object(ssh_module, "_resolve_pubkey", return_value="pk")

    result = runner.invoke(app, ["ssh", "--proxy-mode", "-s", "new"])
    assert result.exit_code != 0
    connect.assert_not_called()


def test_interactive_autocreate_failure_skips_ssh(mock_common_state, mocker):
    """A failed `colab new` in interactive mode must not spawn ssh."""
    mock_common_state.store.list.return_value = {}  # empty -> auto-create
    mocker.patch("colab_cli.commands.session.new", side_effect=typer.Exit(1))
    interactive = mocker.patch.object(ssh_module, "_run_interactive_ssh")
    mocker.patch.object(ssh_module, "_resolve_pubkey", return_value="pk")

    result = runner.invoke(app, ["ssh"])
    assert result.exit_code != 0
    interactive.assert_not_called()


# --- E. --gpu + --tpu are both forwarded to `colab new` ----------------------


def test_gpu_and_tpu_both_forwarded_to_new(mock_common_state, mocker):
    """`colab ssh --gpu T4 --tpu v5e1` forwards both to `colab new`, which
    resolves precedence -- SSH does not silently drop either."""
    sess = _make_session("auto")
    mock_common_state.store.list.return_value = {}  # empty -> auto-create
    mock_common_state.store.get.return_value = sess
    new = mocker.patch("colab_cli.commands.session.new")
    mocker.patch.object(ssh_module, "_resolve_pubkey", return_value="pk")
    mocker.patch.object(ssh_module, "_run_interactive_ssh", return_value=0)

    result = runner.invoke(app, ["ssh", "--gpu", "T4", "--tpu", "v5e1"])
    assert result.exit_code == 0
    new.assert_called_once()
    assert new.call_args.kwargs.get("gpu") == "T4"
    assert new.call_args.kwargs.get("tpu") == "v5e1"


# --- F. --rm teardown is idempotent (signal path + finally path) -------------


def test_proxy_mode_rm_teardown_idempotent(mock_common_state, mocker):
    """If a signal fires mid-bridge AND the finally clean-close path runs, the
    session is stopped exactly once (the `done` guard)."""
    import signal as _signal

    sess = _make_session("colab-ephem")
    mock_common_state.store.get.return_value = sess
    mock_common_state.resolve_session.return_value = "colab-ephem"

    handlers = {}
    mocker.patch(
        "signal.signal",
        side_effect=lambda sig, h: handlers.__setitem__(sig, h),
    )
    mocker.patch("os._exit")  # keep the handler from killing the test process
    stop = mocker.patch("colab_cli.commands.session.stop")
    mocker.patch.object(ssh_module, "_resolve_pubkey", return_value="pk")
    mocker.patch.object(ssh_module, "_connect_websocket", return_value=MagicMock())

    def bridge_then_hup(ws):
        sig = getattr(_signal, "SIGHUP", _signal.SIGTERM)
        handlers[sig](sig, None)
        return 0

    mocker.patch.object(ssh_module, "_bridge_proxy_mode", side_effect=bridge_then_hup)

    result = runner.invoke(app, ["ssh", "--proxy-mode", "-s", "colab-ephem", "--rm"])
    assert result.exit_code == 0
    stop.assert_called_once_with(session="colab-ephem")


# --- G. --proxy-mode --rm stops a *reused* session too -----------------------


def test_proxy_mode_rm_stops_reused_session(mock_common_state, mocker):
    """proxy-mode --rm stops the bridged session on disconnect even when it
    already existed (ephemeral ~/.ssh/config host)."""
    sess = _make_session("colab")
    mock_common_state.store.get.return_value = sess  # already exists
    mock_common_state.resolve_session.return_value = "colab"
    mocker.patch("signal.signal")
    stop = mocker.patch("colab_cli.commands.session.stop")
    _patch_proxy(mocker)

    result = runner.invoke(app, ["ssh", "--proxy-mode", "-s", "colab", "--rm"])
    assert result.exit_code == 0
    stop.assert_called_once_with(session="colab")


def _session():
    return SessionState(name="s1", token="TOK", url="https://x", endpoint="ep")


@pytest.fixture
def store(mock_common_state, tmp_path):
    store = StateStore(str(tmp_path / "sessions.json"))
    store.add(_session())
    mock_common_state.store = store
    mock_common_state.resolve_session.return_value = "s1"
    return store


@pytest.fixture
def other_holder(store):
    """Holds s1 the way another live colab ssh process does."""
    held = []

    def hold(label):
        name = f"{len(held) + 1}-0000beef.{label}"
        path = os.path.join(store.ssh_holders.session_dir("s1"), name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        held.append(filelock.FileLock(path))
        held[-1].acquire()

    yield hold
    for lock in held:
        lock.release()


def _status(store):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        session_cmd._print_status_for(store.get("s1"))
    return out.getvalue().partition("Status: ")[2].strip()


def _poll_status(store, expected):
    deadline = time.monotonic() + 10
    while _status(store) != expected and time.monotonic() < deadline:
        time.sleep(0.05)
    return _status(store)


def _set_running(store, label):
    record = store.get("s1")
    record.running = label
    store.add(record)


@pytest.mark.parametrize(
    ("running", "live", "dead", "expected"),
    [
        pytest.param(None, [], [], "IDLE", id="idle"),
        pytest.param(None, [], ["ssh", "ssh(proxy)"], "IDLE", id="dead-holders-only"),
        pytest.param(None, ["ssh(proxy)"], [], "BUSY (ssh(proxy))", id="proxy"),
        pytest.param(
            None,
            ["ssh(proxy)", "ssh"],
            [],
            "BUSY (ssh)",
            id="shell-over-proxy",
        ),
        pytest.param(
            "exec(x.py)",
            ["ssh"],
            [],
            "BUSY (exec(x.py))",
            id="running-over-shell",
        ),
        pytest.param(
            None, ["ssh(proxy)", "ssh(cmd)"], [], "BUSY (ssh(cmd))", id="cmd-over-proxy"
        ),
        pytest.param(
            None,
            ["ssh(cmd)", "ssh"],
            [],
            "BUSY (ssh)",
            id="shell-over-cmd",
        ),
        pytest.param(
            "exec(x.py)", ["ssh(cmd)"], [], "BUSY (exec(x.py))", id="running-over-cmd"
        ),
    ],
)
def test_status_shows_live_ssh_holders(
    store, other_holder, running, live, dead, expected
):
    _set_running(store, running)
    for label in live:
        other_holder(label)
    session_dir = store.ssh_holders.session_dir("s1")
    os.makedirs(session_dir, exist_ok=True)
    for label in dead:
        Path(session_dir, f"7-0000beef.{label}").touch()

    assert _status(store) == expected


_HOLDER_PROCESS = """
import subprocess, sys
from colab_cli.state import SshHolders
directory, label, child = sys.argv[1], sys.argv[2], sys.argv[3:]
holder = SshHolders(directory).register("s1", label)
print("held", flush=True)
if child:
    subprocess.Popen([sys.executable, __file__, directory, *child])
sys.stdin.read()
"""


@pytest.mark.parametrize(
    ("labels", "before", "after_kill"),
    [
        (["ssh"], "BUSY (ssh)", "IDLE"),
        (
            ["ssh", "ssh(proxy)"],
            "BUSY (ssh)",
            "BUSY (ssh(proxy))",
        ),
        (["ssh(proxy)"], "BUSY (ssh(proxy))", "IDLE"),
    ],
    ids=["shell", "shell-with-proxy-child", "bridge"],
)
def test_status_after_kill_9_of_a_holder(tmp_path, store, labels, before, after_kill):
    """A killed holder drops at the next read; its live child still holds."""
    script = tmp_path / "holder.py"
    script.write_text(_HOLDER_PROCESS)
    argv = [sys.executable, str(script), store.ssh_holders.directory, *labels]
    pipes = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "text": True}

    with subprocess.Popen(argv, **pipes) as holder:
        try:
            ready = [holder.stdout.readline() for _ in labels]
            assert ready == ["held\n"] * len(labels)
            assert _status(store) == before

            store.ssh_holders.unregister("s1", store.ssh_holders.register("s1", "ssh"))
            assert _status(store) == before

            holder.kill()
            holder.wait(timeout=10)
            assert _poll_status(store, after_kill) == after_kill

            holder.stdin.close()
            assert _poll_status(store, "IDLE") == "IDLE"
            assert os.listdir(store.ssh_holders.session_dir("s1")) == []
        finally:
            holder.kill()


def _events(mock_common_state):
    return [c.args[1] for c in mock_common_state.history.log_event.call_args_list]


@pytest.fixture
def connect(mocker):
    mocker.patch.object(signal, "signal", autospec=True)
    mocker.patch.object(ssh_module, "_resolve_pubkey", autospec=True, return_value="pk")
    return mocker.patch.object(
        ssh_module,
        "_connect_websocket",
        autospec=True,
        return_value=MagicMock(spec=websocket.WebSocket),
    )


def _invoke(mocker, during, *args):
    """Runs `colab ssh *args -s s1` with `during()` as the shell or bridge."""
    seam = "_bridge_proxy_mode" if "--proxy-mode" in args else "_run_interactive_ssh"
    mocker.patch.object(
        ssh_module, seam, autospec=True, side_effect=lambda *_: during()
    )
    return runner.invoke(app, ["ssh", *args, "-s", "s1"])


_BOOM = RuntimeError("boom")


@pytest.mark.parametrize(
    ("other", "after"),
    [(None, "IDLE"), ("ssh(proxy)", "BUSY (ssh(proxy))")],
    ids=["alone", "beside-proxy"],
)
@pytest.mark.parametrize(
    "outcome", [0, 1, 255, _BOOM], ids=["ok", "remote-error", "ssh-error", "raises"]
)
def test_interactive_shell_shows_busy_while_open(
    mock_common_state, mocker, store, other_holder, outcome, other, after
):
    """BUSY (ssh) inside the shell; after it, only other holders keep it busy."""
    if other:
        other_holder(other)
    add, remove = mocker.spy(store, "add"), mocker.spy(store, "remove")
    unregister = mocker.spy(store.ssh_holders, "unregister")
    seen = []

    def shell():
        seen.append(_status(store))
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    result = _invoke(mocker, shell)

    assert seen == ["BUSY (ssh)"]
    assert _status(store) == after
    unregister.assert_called_once()
    assert _events(mock_common_state) == ["ssh_started"]
    add.assert_not_called()
    remove.assert_not_called()
    if isinstance(outcome, Exception):
        assert result.exception is outcome
    else:
        assert result.exit_code == outcome


def test_interactive_shell_shows_concurrent_exec_then_clears(mocker, store):
    """A running label shows while set; clearing it reveals BUSY (ssh)."""
    seen = []

    def shell():
        _set_running(store, "exec(x.py)")
        seen.append(_status(store))
        record = store.get("s1")
        record.running, record.kernel_id = None, "K1"
        store.add(record)
        seen.append(_status(store))
        return 0

    result = _invoke(mocker, shell)

    assert result.exit_code == 0
    assert seen == ["BUSY (exec(x.py))", "BUSY (ssh)"]
    assert store.get("s1").kernel_id == "K1"
    assert _status(store) == "IDLE"


def test_interactive_shell_does_not_resurrect_stopped_session(mocker, store):
    """A concurrent stop removes the record and the shell does not rewrite it."""
    seen = []

    def shell():
        seen.append(_status(store))
        record = store.get("s1")
        record.running, record.kernel_id = None, "K1"
        store.add(record)
        seen.append(_status(store))
        store.remove("s1")
        return 0

    result = _invoke(mocker, shell)

    assert result.exit_code == 0
    assert seen == ["BUSY (ssh)", "BUSY (ssh)"]
    assert store.get("s1") is None


@pytest.mark.parametrize(
    "mode",
    [[], ["--proxy-mode"], ["--proxy-mode", "--colab-internal-mode", "cmd"]],
    ids=["via-shell", "via-proxy", "via-cmd"],
)
@pytest.mark.parametrize(
    ("running", "holder"),
    [
        pytest.param("ssh", None, id="running-ssh"),
        pytest.param("ssh(proxy)", None, id="running-ssh-proxy"),
        pytest.param("exec(x.py)", None, id="running-exec"),
        pytest.param("repl", None, id="running-repl"),
        pytest.param(None, "ssh", id="holder-ssh"),
        pytest.param(None, "ssh(proxy)", id="holder-ssh-proxy"),
        pytest.param(None, "ssh(cmd)", id="holder-ssh-cmd"),
    ],
)
def test_busy_session_never_blocks_a_connect(
    mocker, store, other_holder, connect, running, holder, mode
):
    _set_running(store, running)
    if holder:
        other_holder(holder)
    shell = mocker.Mock(return_value=0)

    result = _invoke(mocker, shell, *mode)

    assert result.exit_code == 0
    shell.assert_called_once_with()
    assert connect.call_count == (1 if mode else 0)


@pytest.mark.parametrize("failing", ["register", "unregister", "log_event"])
def test_bookkeeping_failure_is_reported_on_stderr(
    mock_common_state, mocker, store, failing
):
    """The shell still runs, with its own exit code, when bookkeeping fails."""
    owner = mock_common_state.history if failing == "log_event" else store.ssh_holders
    mocker.patch.object(owner, failing, side_effect=OSError("disk full"))
    shell = mocker.Mock(return_value=3)

    result = _invoke(mocker, shell)

    shell.assert_called_once_with()
    assert result.exit_code == 3
    assert "disk full" in result.stderr
    assert "disk full" not in result.stdout


@pytest.fixture
def stopped(mocker, store):
    """Fakes `colab stop`: records the status it saw, then removes the record."""
    seen = []

    def stop(session=None, **_):
        seen.append(_status(store))
        store.remove(session)

    mocker.patch.object(session_cmd, "stop", autospec=True, side_effect=stop)
    return seen


def test_interactive_rm_stops_after_releasing_the_holder(mocker, store, stopped):
    store.remove("s1")
    mocker.patch.object(
        session_cmd, "new", autospec=True, side_effect=lambda **_: store.add(_session())
    )
    seen = []
    mocker.patch.object(
        ssh_module,
        "_run_interactive_ssh",
        autospec=True,
        side_effect=lambda *_: seen.append(_status(store)) or 0,
    )

    result = runner.invoke(app, ["ssh", "--rm"])

    assert result.exit_code == 0
    assert seen == ["BUSY (ssh)"]
    assert stopped == ["IDLE"]
    assert store.get("s1") is None


_BRIDGE_MODES = pytest.mark.parametrize("mode", ["proxy", "cmd"])
_MODE_LABELS = MappingProxyType({"proxy": "ssh(proxy)", "cmd": "ssh(cmd)"})


def _mode_args(mode):
    return ["--colab-internal-mode", "cmd"] if mode == "cmd" else []


@_BRIDGE_MODES
@pytest.mark.parametrize("other", [None, "ssh(proxy)"], ids=["alone", "beside-proxy"])
@pytest.mark.parametrize("rm", [False, True], ids=["no-rm", "rm"])
def test_proxy_bridge_shows_busy_while_open(
    mock_common_state, mocker, store, other_holder, connect, stopped, rm, other, mode
):
    """BUSY (ssh(<mode>)) during the bridge; afterwards only others keep it busy."""
    if other:
        other_holder(other)
    after = f"BUSY ({other})" if other else "IDLE"
    add = mocker.spy(store, "add")
    seen = []
    args = ["--proxy-mode", *_mode_args(mode), *(["--rm"] if rm else [])]

    result = _invoke(mocker, lambda: seen.append(_status(store)) or 0, *args)

    assert seen == [f"BUSY ({_MODE_LABELS[mode]})"]
    assert result.exit_code == 0
    assert _events(mock_common_state) == ["ssh_proxy_started"]
    add.assert_not_called()
    if rm:
        assert stopped == [after]
        assert store.get("s1") is None
    else:
        assert _status(store) == after


@pytest.mark.parametrize(
    ("other", "status"),
    [(None, "IDLE"), ("ssh(proxy)", "BUSY (ssh(proxy))")],
    ids=["idle", "refused-second-session"],
)
@_BRIDGE_MODES
def test_proxy_failed_handshake_holds_nothing(
    mock_common_state, store, other_holder, connect, other, status, mode
):
    if other:
        other_holder(other)
    during = []

    def refuse(url, pubkey):
        during.append(_status(store))
        raise typer.Exit(1)

    connect.side_effect = refuse

    result = runner.invoke(app, ["ssh", "--proxy-mode", *_mode_args(mode), "-s", "s1"])

    assert result.exit_code == 1
    assert during == [status]
    assert _status(store) == status
    connect.assert_called_once()
    assert _events(mock_common_state) == []


@pytest.mark.parametrize("log_fails", [False, True], ids=["logged", "log-fails"])
def test_proxy_bridge_over_stdin_eof_keeps_stdout_raw(
    mock_common_state, mocker, capsys, store, connect, log_fails
):
    """The real bridge: stdout is exactly the received frames, IDLE after EOF."""
    if log_fails:
        error = OSError("read-only file system")
        mock_common_state.history.log_event.side_effect = error
    frames = [b"SSH-2.0-OpenSSH_9.6\r\n", b"\x00\x00\x01\x0c\n\x14\xff\xfe"]
    pending, seen, closed = list(frames), [], threading.Event()

    def recv_data(control_frame=False):
        if pending:
            return websocket.ABNF.OPCODE_BINARY, pending.pop(0)
        seen.append(_status(store))
        assert closed.wait(5), "the bridge never closed the WebSocket"
        raise websocket.WebSocketConnectionClosedException("closed")

    connect.return_value = SimpleNamespace(
        recv_data=recv_data, send_binary=lambda data: None, close=closed.set
    )
    read_fd, write_fd = os.pipe()
    os.close(write_fd)
    stdin = SimpleNamespace(buffer=SimpleNamespace(fileno=lambda: read_fd))
    mocker.patch.object(sys, "stdin", stdin)
    stdout = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
    mocker.patch.object(sys, "stdout", stdout)

    try:
        rc = ssh_module._run_proxy_bridge(store.get("s1"), None, rm=False)
    finally:
        for thread in threading.enumerate():
            if thread.name.endswith("(stdin_to_ws)"):
                thread.join(5)
        os.close(read_fd)

    stdout.flush()
    assert rc == 0
    assert seen == ["BUSY (ssh(proxy))"]
    assert stdout.buffer.getvalue() == b"".join(frames)
    assert _status(store) == "IDLE"
    assert ("read-only file system" in capsys.readouterr().err) == log_fails
