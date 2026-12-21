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

"""Tests for `colab ssh`.

Covers WebSocket URL construction, pubkey resolution (--identity vs ~/.ssh
scan, including its failure paths), per-status error-message mapping, the
connect-failure path, the proxy-mode byte bridge, shell quoting, session
resolution, --rm teardown error handling, and end-to-end dispatch (interactive
vs --proxy-mode).
"""

import io
import os
import shlex
import subprocess
import sys
import threading
from unittest.mock import MagicMock

from colab_cli.auth import AuthProvider
from colab_cli.cli import app
from colab_cli.commands import ssh as ssh_module
import pytest
import typer
from typer.testing import CliRunner
import websocket

runner = CliRunner()


def _make_session(
    name: str = "s1",
    url: str = "https://abc-foo.colab.googleusercontent.com",
    token: str = "FAKE_TOKEN",
    endpoint: str = "abc123def",
):
    s = MagicMock()
    s.name = name
    s.url = url
    s.token = token
    s.endpoint = endpoint
    return s


# --- WS URL construction -----------------------------------------------------


@pytest.mark.parametrize(
    ("url", "scheme"),
    [
        ("https://abc.colab.googleusercontent.com", "wss"),
        ("http://localhost:8080", "ws"),
    ],
    ids=["https->wss", "http->ws"],
)
def test_build_ws_url_scheme(url, scheme):
    s = _make_session(url=url)
    out = ssh_module._build_ws_url(s)
    netloc = url.split("://", 1)[1]
    assert out.startswith(f"{scheme}://{netloc}/colab/ssh")
    assert "colab-runtime-proxy-token=FAKE_TOKEN" in out


# --- Pubkey resolution -------------------------------------------------------


@pytest.mark.parametrize(
    "pass_pub_suffix", [True, False], ids=["with-pub", "without-pub"]
)
def test_resolve_pubkey_with_identity_reads_pub_file_first(
    mocker, tmp_path, pass_pub_suffix
):
    """When `<key>.pub` exists, `_resolve_pubkey` reads it directly (whether
    `--identity` was passed with or without `.pub`) before calling
    `_pubkey_from_identity`."""
    key = tmp_path / "id_test"
    pub = tmp_path / "id_test.pub"
    key.write_text("(fake private key)")
    fake_pub = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIDfake user@host"
    pub.write_text(fake_pub + "\n")
    spy_from_identity = mocker.spy(ssh_module, "_pubkey_from_identity")
    mock_run = mocker.patch("subprocess.run")

    arg = str(pub if pass_pub_suffix else key)
    out = ssh_module._resolve_pubkey(arg)
    assert out == fake_pub
    spy_from_identity.assert_not_called()
    mock_run.assert_not_called()


def test_resolve_pubkey_with_pub_only_identity_needs_no_private_key(mocker, tmp_path):
    """A standalone `.pub` file (no private key on disk) works without
    invoking `_pubkey_from_identity`."""
    pub = tmp_path / "agent_only.pub"
    fake_pub = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAGENT user@host"
    pub.write_text(fake_pub + "\n")
    spy_from_identity = mocker.spy(ssh_module, "_pubkey_from_identity")

    assert ssh_module._resolve_pubkey(str(pub)) == fake_pub
    spy_from_identity.assert_not_called()


@pytest.mark.parametrize("pass_pub_suffix", [False, True], ids=["priv-arg", "pub-arg"])
def test_resolve_pubkey_with_identity_calls_ssh_keygen_when_no_pub_file(
    mocker, tmp_path, pass_pub_suffix
):
    """When no `.pub` file exists on disk, `_resolve_pubkey` falls back to
    `_pubkey_from_identity` (`ssh-keygen -y -f`) using the private key path."""
    key = tmp_path / "id_test"
    key.write_text("(fake private key)")
    fake_pub = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIDfake user@host"
    mock_run = mocker.patch(
        "subprocess.run",
        return_value=MagicMock(stdout=fake_pub + "\n", returncode=0),
    )
    arg = f"{key}.pub" if pass_pub_suffix else str(key)
    out = ssh_module._resolve_pubkey(arg)
    assert out == fake_pub
    args, _ = mock_run.call_args
    assert args[0][:3] == ["ssh-keygen", "-y", "-f"]
    assert args[0][3] == str(key)


@pytest.mark.parametrize(
    "arg_name", ["no-such-key", "no-such-key.pub"], ids=["priv", "pub"]
)
def test_resolve_pubkey_missing_identity_exits(tmp_path, arg_name):
    missing = tmp_path / arg_name
    with pytest.raises(typer.Exit) as exc_info:
        ssh_module._resolve_pubkey(str(missing))
    assert exc_info.value.exit_code == 2


@pytest.mark.parametrize(
    ("run_side_effect", "run_return"),
    [
        (subprocess.CalledProcessError(1, ["ssh-keygen"]), None),
        (FileNotFoundError("ssh-keygen not installed"), None),
        (None, MagicMock(stdout="   \n", returncode=0)),
    ],
    ids=["ssh-keygen-error", "ssh-keygen-missing", "empty-output"],
)
def test_resolve_pubkey_identity_derivation_failures_exit_2(
    mocker, tmp_path, run_side_effect, run_return
):
    """--identity given but key derivation fails -> clean exit 2 (no traceback).

    The empty-output case is a regression guard: it used to raise an uncaught
    RuntimeError instead of a `typer.Exit`.
    """
    key = tmp_path / "id_test"
    key.write_text("(fake private key)")
    if run_side_effect is not None:
        mocker.patch("subprocess.run", side_effect=run_side_effect)
    else:
        mocker.patch("subprocess.run", return_value=run_return)
    with pytest.raises(typer.Exit) as exc_info:
        ssh_module._resolve_pubkey(str(key))
    assert exc_info.value.exit_code == 2


@pytest.mark.parametrize(
    ("present", "expect_found"),
    [
        ("id_ed25519.pub", True),
        ("id_ecdsa.pub", True),
        ("id_rsa.pub", False),  # RSA is server-rejected -> not auto-selected
        (None, False),  # no keys at all
    ],
    ids=["ed25519", "ecdsa", "rsa-not-selected", "no-keys"],
)
def test_resolve_pubkey_default_scan_key_order(
    monkeypatch, tmp_path, present, expect_found
):
    fake_home = tmp_path / "home"
    ssh_dir = fake_home / ".ssh"
    ssh_dir.mkdir(parents=True)
    content = ""
    if present:
        content = f"ssh-key-content-for-{present}\n"
        (ssh_dir / present).write_text(content)
    monkeypatch.setattr("os.path.expanduser", lambda p: p.replace("~", str(fake_home)))
    if expect_found:
        assert ssh_module._resolve_pubkey(None) == content.strip()
    else:
        with pytest.raises(typer.Exit) as exc_info:
            ssh_module._resolve_pubkey(None)
        assert exc_info.value.exit_code == 2


# --- Per-failure-mode error mapping -----------------------------------------


@pytest.mark.parametrize(
    ("status", "body", "must_contain"),
    [
        (400, b"missing pubkey", "missing pubkey header"),
        (400, b"unsupported key type", "unsupported key type"),
        (400, b"invalid pubkey: bad base64", "Re-check your key"),
        (401, b"", "token is invalid"),
        (403, b"", "Forbidden"),
        (404, b"", "Endpoint not found"),
        (429, b'{"error":"already-active-session"}', "Already-active SSH"),
        (502, b"sshd unreachable", "Bad gateway"),
        (503, b"", "WebSocket upgrade rejected (HTTP 503)"),
        (None, b"", "WebSocket upgrade failed without an HTTP status"),
    ],
)
def test_explain_handshake_failure_mapping(status, body, must_contain):
    out = ssh_module._explain_handshake_failure(status, body)
    assert must_contain in out


_FALLBACK_429 = (
    "Already-active SSH session (HTTP 429): another `colab ssh` is "
    "connected to this runtime. Disconnect it and retry. "
    "If the previous client died, retry with `--force`."
)
_LIMIT_BODY_PREFIX = b'{"error":"already-active-session","limit":'
_LIMIT_1_TEXT = (
    "SSH session limit reached (HTTP 429): 1 of 1 SSH sessions in use on "
    "this runtime. Close another `colab ssh` or IDE connection to it and "
    "retry. If the previous client died, retry with `--force`. "
    "The limit depends on your Colab plan."
)
_LIMIT_2_TEXT = (
    "SSH session limit reached (HTTP 429): 2 of 2 SSH sessions in use on "
    "this runtime. Close another `colab ssh` or IDE connection to it and "
    "retry. If the previous client died, retry with `--force`. "
    "The limit depends on your Colab plan."
)
_LIMIT_4_TEXT = (
    "SSH session limit reached (HTTP 429): 4 of 4 SSH sessions in use on "
    "this runtime. Close another `colab ssh` or IDE connection to it and "
    "retry. If the previous client died, retry with `--force`. "
    "The limit depends on your Colab plan."
)


@pytest.mark.parametrize(
    ("limit", "expected"),
    [
        (1, _LIMIT_1_TEXT),
        (2, _LIMIT_2_TEXT),
        (4, _LIMIT_4_TEXT),
    ],
    ids=["limit-1", "limit-2", "limit-4"],
)
def test_explain_handshake_failure_session_limit(limit, expected):
    body = b"%s%d}" % (_LIMIT_BODY_PREFIX, limit)
    out = ssh_module._explain_handshake_failure(429, body)
    assert out == expected


@pytest.mark.parametrize(
    "body",
    [
        b'{"error":"already-active-session"}',
        _LIMIT_BODY_PREFIX + b"true}",
        _LIMIT_BODY_PREFIX + b"false}",
        _LIMIT_BODY_PREFIX + b"3.0}",
        _LIMIT_BODY_PREFIX + b'"3"}',
        _LIMIT_BODY_PREFIX + b"null}",
        _LIMIT_BODY_PREFIX + b"0}",
        _LIMIT_BODY_PREFIX + b"-1}",
        _LIMIT_BODY_PREFIX + b"6}",
        _LIMIT_BODY_PREFIX + b"9" * 5000 + b"}",
        b"[" * 200_000,
        b"<html><body>Too Many Requests</body></html>",
        b"",
        _LIMIT_BODY_PREFIX + b"\xff\xfe}",
        b'[{"error":"already-active-session","limit":2}]',
        b'{"limit":2}',
        b'{"error":"rate-limited","limit":2}',
    ],
    ids=[
        "no-limit",
        "bool-true",
        "bool-false",
        "float",
        "str",
        "null",
        "zero",
        "negative",
        "six",
        "5000-digit",
        "deep-nesting",
        "html",
        "empty",
        "non-utf8",
        "list",
        "no-error",
        "wrong-error",
    ],
)
def test_explain_handshake_failure_429_without_usable_limit(body):
    out = ssh_module._explain_handshake_failure(429, body)
    assert out == _FALLBACK_429


def test_explain_handshake_failure_session_limit_past_200_char_snippet():
    pad = b"x" * 200
    body = b'{"error":"already-active-session","pad":"%s","limit":2}' % pad
    assert body.index(b'"limit"') > 200
    out = ssh_module._explain_handshake_failure(429, body)
    assert out == _LIMIT_2_TEXT


def test_explain_handshake_failure_session_limit_invalid_utf8_elsewhere():
    body = b'{"error":"already-active-session","pad":"\xff","limit":2}'
    out = ssh_module._explain_handshake_failure(429, body)
    assert out == _LIMIT_2_TEXT


def test_explain_handshake_failure_decodes_str_body():
    """A str resp_body is tolerated by the caller's normalization."""
    # _connect_websocket encodes str bodies before calling this; assert the
    # decode path here handles bytes with invalid utf-8 too.
    out = ssh_module._explain_handshake_failure(400, b"\xff\xfe bad")
    assert "HTTP 400" in out


# --- connect failure (non-HTTP-status network errors) ------------------------


@pytest.mark.parametrize(
    "exc",
    [
        websocket.WebSocketAddressException("bad address"),
        websocket.WebSocketTimeoutException("timed out"),
        ConnectionRefusedError("connection refused"),
        OSError("network is down"),
    ],
    ids=["address", "timeout", "refused", "oserror"],
)
def test_connect_websocket_network_failure_exits_1(mocker, capsys, exc):
    mocker.patch.object(websocket.WebSocket, "connect", side_effect=exc)
    with pytest.raises(typer.Exit) as exc_info:
        ssh_module._connect_websocket("wss://host/colab/ssh?x=1", "pk")
    assert exc_info.value.exit_code == 1
    assert "WebSocket connection failed" in capsys.readouterr().err


# --- proxy-mode byte bridge (ws <-> stdout) ---------------------------------


def test_bridge_proxy_mode_pumps_ws_to_stdout(mocker):
    """Binary + text frames reach stdout; a non-data opcode is ignored; CLOSE
    ends the loop; the socket is closed and 0 is returned."""
    # The stdin->ws pump reads a real fd in a thread; stub the thread out so the
    # test deterministically exercises only the ws->stdout direction.
    mocker.patch("threading.Thread")
    mocker.patch("sys.stdin")
    fake_stdout = MagicMock()
    fake_stdout.buffer = io.BytesIO()
    mocker.patch("sys.stdout", fake_stdout)

    abnf = websocket.ABNF
    ws = MagicMock()
    ws.recv_data.side_effect = [
        (abnf.OPCODE_BINARY, b"hello "),
        (abnf.OPCODE_TEXT, "world"),
        (abnf.OPCODE_PING, b""),  # ignored (not BINARY/TEXT/CLOSE)
        (abnf.OPCODE_CLOSE, b""),
    ]

    rc = ssh_module._bridge_proxy_mode(ws)
    assert rc == 0
    assert fake_stdout.buffer.getvalue() == b"hello world"
    ws.close.assert_called()


def test_bridge_proxy_mode_pumps_stdin_to_ws(mocker):
    """os.read() chunks leave as binary frames; EOF ends the pump and closes
    the socket.

    Regression test: the pump used select() on the stdin fd before reading.
    Windows select() only accepts sockets, so there the OSError killed the
    pump thread and the remote side saw no input at all; a plain blocking
    read works on every platform.
    """
    reads = iter([b"ping ", b"hello", b""])
    stdin_eof = threading.Event()

    def fake_read(fd, size):
        chunk = next(reads)
        if not chunk:
            stdin_eof.set()
        return chunk

    mocker.patch("sys.stdin")
    sys.stdin.buffer.fileno.return_value = 0
    mocker.patch.object(ssh_module.os, "read", side_effect=fake_read)
    fake_stdout = MagicMock()
    fake_stdout.buffer = io.BytesIO()
    mocker.patch("sys.stdout", fake_stdout)

    # Hold the ws->stdout loop until the pump has drained stdin, so the
    # send_binary assertions below can't race the reader thread.
    def recv_data(control_frame):
        stdin_eof.wait(timeout=5)
        return (websocket.ABNF.OPCODE_CLOSE, b"")

    ws = MagicMock()
    ws.recv_data.side_effect = recv_data

    rc = ssh_module._bridge_proxy_mode(ws)
    assert rc == 0
    assert [call.args[0] for call in ws.send_binary.call_args_list] == [
        b"ping ",
        b"hello",
    ]
    ws.close.assert_called()


# --- ProxyCommand shell quoting ---------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "simple",
        "with space",
        "a'b",
        "a@b.c:d=e,f",
        "$(touch /tmp/pwned)",
        "a;rm -rf /",
        "ünïcode",
    ],
    ids=[
        "word",
        "space",
        "single-quote",
        "safe-punct",
        "cmd-substitution",
        "semicolon",
        "non-ascii",
    ],
)
@pytest.mark.parametrize(
    "identity", [None, "/k/id ed25519"], ids=["no-identity", "identity-space"]
)
def test_proxy_command_round_trips_through_the_shell(name, identity, mocker):
    """The ProxyCommand string must re-parse into the exact argv.

    `ssh` hands the ProxyCommand to /bin/sh, so every argument has to survive
    word-splitting verbatim -- a hostile session name must arrive as one
    literal argument, never as a new word or a substitution.
    """
    mocker.patch.object(ssh_module.sys, "platform", "linux")
    cmd = ssh_module._proxy_command(_make_session(name=name), identity, "interactive")
    argv = shlex.split(cmd)

    assert argv[:7] == [
        sys.executable,
        "-m",
        "colab_cli.cli",
        "ssh",
        "--proxy-mode",
        "-s",
        name,
    ]
    mode_args = ["--colab-internal-mode", "interactive"]
    if identity:
        assert argv[7:] == ["--identity", identity, *mode_args]
    else:
        assert argv[7:] == mode_args


# --- session resolution ------------------------------------------------------


@pytest.mark.parametrize("found", [True, False], ids=["existing", "missing"])
def test_resolve_session(mock_common_state, found):
    sess = _make_session(name="x")
    mock_common_state.resolve_session.return_value = "x"
    mock_common_state.store.get.return_value = sess if found else None
    if found:
        assert ssh_module._resolve_session("x") is sess
        mock_common_state.store.get.assert_called_with("x")
    else:
        with pytest.raises(typer.Exit) as exc_info:
            ssh_module._resolve_session("x")
        assert exc_info.value.exit_code == 2


# --- --rm teardown error handling -------------------------------------------


@pytest.mark.parametrize(
    ("exc", "expect_raises"),
    [
        (RuntimeError("boom"), False),
        (typer.Exit(3), True),
    ],
    ids=["generic-swallowed", "typer-exit-reraised"],
)
def test_stop_session_error_handling(mocker, capsys, exc, expect_raises):
    """A failed `colab stop` during --rm must not crash the shell, except that
    a `typer.Exit` (a deliberate exit) is allowed to propagate."""
    mocker.patch("colab_cli.commands.session.stop", side_effect=exc)
    if expect_raises:
        with pytest.raises(typer.Exit):
            ssh_module._stop_session("s1")
    else:
        ssh_module._stop_session("s1")  # must not raise
        assert "failed to stop 's1'" in capsys.readouterr().err


# --- end-to-end CLI dispatch ------------------------------------------------


def test_ssh_proxy_mode_calls_websocket(mock_common_state, mocker):
    """--proxy-mode calls _connect_websocket + _bridge_proxy_mode (no ssh)."""
    sess = _make_session()
    mock_common_state.resolve_session.return_value = "s1"
    mock_common_state.store.get.return_value = sess

    fake_pub = "ssh-ed25519 AAAAfakefakefake user@host"
    mocker.patch.object(ssh_module, "_resolve_pubkey", return_value=fake_pub)

    fake_ws = MagicMock()
    connect = mocker.patch.object(
        ssh_module, "_connect_websocket", return_value=fake_ws
    )
    bridge = mocker.patch.object(ssh_module, "_bridge_proxy_mode", return_value=0)
    ssh_subprocess = mocker.patch.object(ssh_module, "_run_interactive_ssh")

    result = runner.invoke(app, ["ssh", "--proxy-mode", "-s", "s1"])
    assert result.exit_code == 0
    connect.assert_called_once()
    args, _ = connect.call_args
    assert args[0].startswith("wss://abc-foo.colab.googleusercontent.com/colab/ssh")
    assert args[1] == fake_pub
    bridge.assert_called_once_with(fake_ws)
    ssh_subprocess.assert_not_called()


def test_ssh_interactive_mode_calls_ssh_subprocess(mock_common_state, mocker):
    """Bare `colab ssh -s S` spawns ssh subprocess; does NOT bridge directly."""
    sess = _make_session()
    mock_common_state.resolve_session.return_value = "s1"
    mock_common_state.store.get.return_value = sess

    mocker.patch.object(
        ssh_module, "_resolve_pubkey", return_value="ssh-ed25519 AAAAfake u@h"
    )
    interactive = mocker.patch.object(
        ssh_module, "_run_interactive_ssh", return_value=0
    )
    bridge = mocker.patch.object(ssh_module, "_bridge_proxy_mode")

    result = runner.invoke(app, ["ssh", "-s", "s1"])
    assert result.exit_code == 0
    interactive.assert_called_once_with(sess, None)
    bridge.assert_not_called()


def test_ssh_pubkey_passes_through_verbatim(mock_common_state, mocker):
    """The bytes from _resolve_pubkey reach _connect_websocket unchanged.

    Adversarial: confirms there is no intermediate substitution, prefix,
    suffix, or constant - the pubkey arg seen by _connect_websocket is exactly
    the bytes _resolve_pubkey returned.
    """
    sess = _make_session()
    mock_common_state.resolve_session.return_value = "s1"
    mock_common_state.store.get.return_value = sess

    payload = "ssh-ed25519 AAAAUNIQUEMARKER1234567890 user@host"
    mocker.patch.object(ssh_module, "_resolve_pubkey", return_value=payload)

    captured = {}

    def fake_connect(url, pubkey):
        captured["pubkey"] = pubkey
        captured["url"] = url
        return MagicMock()

    mocker.patch.object(ssh_module, "_connect_websocket", side_effect=fake_connect)
    mocker.patch.object(ssh_module, "_bridge_proxy_mode", return_value=0)

    runner.invoke(app, ["ssh", "--proxy-mode", "-s", "s1"])
    assert captured["pubkey"] == payload  # verbatim


@pytest.mark.parametrize(
    "resp_body",
    [b"unsupported key type", "unsupported key type"],
    ids=["bytes-body", "str-body"],
)
def test_ssh_handshake_400_emits_actionable_message(
    mock_common_state, mocker, resp_body
):
    """A 400 'unsupported key type' surfaces the keygen remediation hint.

    Parametrized over a bytes vs str resp_body so the str-normalization path in
    _connect_websocket is exercised too.
    """
    sess = _make_session()
    mock_common_state.resolve_session.return_value = "s1"
    mock_common_state.store.get.return_value = sess
    mocker.patch.object(
        ssh_module, "_resolve_pubkey", return_value="ssh-rsa AAAAfake u@h"
    )

    err = websocket.WebSocketBadStatusException("Handshake status 400 Bad Request", 400)
    err.status_code = 400
    err.resp_body = resp_body
    mocker.patch.object(websocket.WebSocket, "connect", side_effect=err)
    mocker.patch.object(ssh_module, "_bridge_proxy_mode", return_value=0)

    result = runner.invoke(app, ["ssh", "--proxy-mode", "-s", "s1"])
    assert result.exit_code == 1
    assert "unsupported key type" in result.stderr
    assert "ssh-keygen -t ed25519" in result.stderr


@pytest.mark.parametrize(
    ("argv", "code"), [(["--help"], 0), (["--ssh", "-s", "x"], 2), (["--high-men"], 2)]
)
def test_hidden_mode_option_stays_out_of_help_and_suggestions(argv, code):
    result = runner.invoke(app, ["ssh", *argv])
    assert result.exit_code == code
    assert "ssh-mode" not in result.output
    assert "--colab-internal-mode" not in result.output


@pytest.mark.parametrize(
    ("auth", "config", "global_args"),
    [
        (AuthProvider.OAUTH2, "~/alt.json", ["--config"]),
        (AuthProvider.ADC, "rel/s.json", ["--auth", "adc", "--config"]),
    ],
    ids=["tilde-config", "auth-and-config"],
)
def test_proxy_command_keeps_global_options(
    mock_common_state, mocker, auth, config, global_args
):
    mocker.patch.object(ssh_module.sys, "platform", "linux")
    mock_common_state.auth_provider = auth
    mock_common_state.config_path = config
    session = _make_session(name="s")
    argv = shlex.split(ssh_module._proxy_command(session, None, "interactive"))
    if config:
        global_args = [*global_args, os.path.abspath(config)]
    assert argv == [
        *[sys.executable, "-m", "colab_cli.cli", *global_args, "ssh"],
        *["--proxy-mode", "-s", "s", "--colab-internal-mode", "interactive"],
    ]


# --- --force flag -----------------------------------------------------------


@pytest.mark.parametrize(
    ("argv", "kills"),
    [
        (["--force"], 1),
        (["--proxy-mode", "--force"], 1),
        (["--force", "--", "true"], 1),
        ([], 0),
    ],
    ids=["interactive", "proxy-mode", "cmd", "no-force"],
)
def test_force_kills_stale_sshd(mock_common_state, mocker, argv, kills):
    """--force calls _killStaleSshd; without it, the helper is skipped."""
    sess = _make_session()
    mock_common_state.resolve_session.return_value = "s1"
    mock_common_state.store.get.return_value = sess
    mock_common_state.store.list.return_value = [sess]

    killSshd = mocker.patch.object(ssh_module, "_killStaleSshd")
    mocker.patch.object(ssh_module, "_run_interactive_ssh", return_value=0)
    mocker.patch.object(ssh_module, "_run_proxy_bridge", return_value=0)
    mocker.patch.object(ssh_module, "_run_remote_command", return_value=0)

    result = runner.invoke(app, ["ssh", "-s", "s1", *argv])
    assert result.exit_code == 0
    assert killSshd.call_count == kills


def test_kill_stale_sshd_body(mock_common_state, mocker):
    """_killStaleSshd passes kernel_id and calls rt.stop()."""
    sess = _make_session()
    sess.kernel_id = "k123"
    mockRt = MagicMock()
    mockRt.execute_code.return_value = []
    rtCls = mocker.patch("colab_cli.runtime.ColabRuntime", return_value=mockRt)

    ssh_module._killStaleSshd(sess)

    rtCls.assert_called_once_with(sess.url, sess.token, kernel_id="k123")
    mockRt.execute_code.assert_called_once()
    mockRt.stop.assert_called_once()


def test_ssh_base_args_disables_control_multiplexing():
    argv = ssh_module._ssh_base_args("proxy-cmd", None)
    pairs = list(zip(argv, argv[1:]))
    assert ("-o", "ControlMaster=no") in pairs
    assert ("-o", "ControlPath=none") in pairs


# --- --wait-busy (HTTP 429 retry/backoff) ------------------------------------


def _http_status_err(status: int, body: bytes = b'{"error":"already-active-session"}'):
    return websocket.WebSocketBadStatusException(
        f"Handshake status {status}",
        status_code=status,
        resp_headers={},
        resp_body=body,
    )


def test_connect_websocket_default_does_not_retry_429(mocker, capsys):
    connect = mocker.patch.object(
        websocket.WebSocket, "connect", side_effect=_http_status_err(429)
    )
    sleep = mocker.patch.object(ssh_module.time, "sleep")
    with pytest.raises(typer.Exit) as exc_info:
        ssh_module._connect_websocket("wss://host/colab/ssh?x=1", "pk")
    assert exc_info.value.exit_code == 1
    assert connect.call_count == 1
    sleep.assert_not_called()
    assert "Already-active SSH" in capsys.readouterr().err


def test_connect_websocket_wait_busy_retries_transient_429(mocker, capsys):
    connect = mocker.patch.object(
        websocket.WebSocket,
        "connect",
        side_effect=[_http_status_err(429), _http_status_err(429), None],
    )
    now = [100.0]

    def fake_monotonic():
        return now[0]

    def fake_sleep(secs):
        now[0] += secs

    mocker.patch.object(ssh_module.time, "monotonic", side_effect=fake_monotonic)
    sleep = mocker.patch.object(ssh_module.time, "sleep", side_effect=fake_sleep)

    ws = ssh_module._connect_websocket(
        "wss://host/colab/ssh?x=1", "pk", wait_busy=5.0
    )
    assert isinstance(ws, websocket.WebSocket)
    assert connect.call_count == 3
    assert [call.args[0] for call in sleep.call_args_list] == [0.5, 1.0]
    assert "SSH slot busy (HTTP 429); retrying" in capsys.readouterr().err


def test_connect_websocket_wait_busy_exhausts_deadline_on_persistent_429(
    mocker, capsys
):
    connect = mocker.patch.object(
        websocket.WebSocket, "connect", side_effect=_http_status_err(429)
    )
    now = [10.0]

    def fake_monotonic():
        return now[0]

    def fake_sleep(secs):
        now[0] += secs

    mocker.patch.object(ssh_module.time, "monotonic", side_effect=fake_monotonic)
    sleep = mocker.patch.object(ssh_module.time, "sleep", side_effect=fake_sleep)

    with pytest.raises(typer.Exit) as exc_info:
        ssh_module._connect_websocket(
            "wss://host/colab/ssh?x=1", "pk", wait_busy=1.0
        )
    assert exc_info.value.exit_code == 1
    assert connect.call_count == 3
    assert [call.args[0] for call in sleep.call_args_list] == [0.5, 0.5]
    assert "Already-active SSH" in capsys.readouterr().err


@pytest.mark.parametrize("status", [401, 403, 404, 502])
def test_connect_websocket_wait_busy_never_retries_non_429(
    mocker, status
):
    connect = mocker.patch.object(
        websocket.WebSocket, "connect", side_effect=_http_status_err(status, b"")
    )
    sleep = mocker.patch.object(ssh_module.time, "sleep")

    with pytest.raises(typer.Exit) as exc_info:
        ssh_module._connect_websocket(
            "wss://host/colab/ssh?x=1", "pk", wait_busy=10.0
        )
    assert exc_info.value.exit_code == 1
    assert connect.call_count == 1
    sleep.assert_not_called()


def test_proxy_command_forwards_wait_busy_only_when_positive(mock_common_state):
    mock_common_state.auth_provider = AuthProvider.OAUTH2
    mock_common_state.config_path = None
    sess = _make_session("s1")

    default_cmd = shlex.split(ssh_module._proxy_command(sess, None, "cmd"))
    assert "--wait-busy" not in default_cmd

    busy_cmd = shlex.split(
        ssh_module._proxy_command(sess, None, "cmd", wait_busy=10.0)
    )
    idx = busy_cmd.index("--wait-busy")
    assert busy_cmd[idx + 1] == "10"


def test_force_enables_grace_wait_busy_by_default(mock_common_state, mocker):
    sess = _make_session()
    mock_common_state.resolve_session.return_value = "s1"
    mock_common_state.store.get.return_value = sess
    mock_common_state.store.list.return_value = [sess]

    mocker.patch.object(ssh_module, "_killStaleSshd")
    run_bridge = mocker.patch.object(ssh_module, "_run_proxy_bridge", return_value=0)

    res = runner.invoke(app, ["ssh", "-s", "s1", "--proxy-mode", "--force"])
    assert res.exit_code == 0
    assert run_bridge.call_args.kwargs["wait_busy"] == ssh_module._FORCE_BUSY_GRACE_SECONDS

    res2 = runner.invoke(
        app, ["ssh", "-s", "s1", "--proxy-mode", "--force", "--wait-busy", "15"]
    )
    assert res2.exit_code == 0
    assert run_bridge.call_args.kwargs["wait_busy"] == 15.0
