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

from concurrent import futures
import errno
import io
import itertools
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import sys
import threading
import time
from unittest import mock
from unittest.mock import MagicMock, patch

from colab_cli.auth import AuthProvider
from colab_cli.cli import app
from colab_cli.commands import session as session_cmd
from colab_cli.commands import ssh as ssh_module
from colab_cli.commands import ssh_errors
import pytest
import typer
from typer.testing import CliRunner
import websocket

runner = CliRunner()

ENTRY_MODES = pytest.mark.parametrize(
    "args",
    [[], ["--proxy-mode", "-s", "new"], ["-s", "s1", "--", "true"]],
    ids=["interactive", "proxy", "cmd"],
)
KEY = "colab_cli_ecdsa"
PARALLEL_RUNS = 6
POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX")
NON_ROOT = pytest.mark.skipif(
    getattr(os, "geteuid", lambda: 1)() == 0, reason="requires a non-root user"
)
NO_SPACE = os.strerror(errno.ENOSPC)
DENIED = os.strerror(errno.EACCES)
WRITE_FAILED = "could not write to ~/.ssh ({}); pass"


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
    args, kwargs = mock_run.call_args
    assert args[0][:3] == ["ssh-keygen", "-y", "-f"]
    assert args[0][3] == str(key)
    assert kwargs["stdin"] == subprocess.DEVNULL


@pytest.mark.parametrize(
    "arg_name", ["no-such-key", "no-such-key.pub"], ids=["priv", "pub"]
)
def test_resolve_pubkey_missing_identity_exits(tmp_path, arg_name):
    missing = tmp_path / arg_name
    with pytest.raises(typer.Exit) as exc_info:
        ssh_module._resolve_pubkey(str(missing))
    assert exc_info.value.exit_code == 2


@pytest.mark.parametrize(
    ("run_side_effect", "run_return", "message"),
    [
        (subprocess.CalledProcessError(1, ["ssh-keygen"]), None, "failed to derive"),
        (FileNotFoundError("ssh-keygen not installed"), None, "failed to derive"),
        (PermissionError(errno.EACCES, DENIED), None, "failed to derive"),
        (OSError(errno.ENOEXEC, "Exec format error"), None, "failed to derive"),
        (None, MagicMock(stdout="   \n", returncode=0), "produced no key"),
    ],
    ids=[
        "ssh-keygen-error",
        "ssh-keygen-missing",
        "ssh-keygen-not-executable",
        "ssh-keygen-bad-format",
        "empty-output",
    ],
)
def test_resolve_pubkey_identity_derivation_failures_exit_2(
    mocker, tmp_path, capsys, run_side_effect, run_return, message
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
    assert message in capsys.readouterr().err


@pytest.mark.parametrize(
    ("present", "expect_found"),
    [
        ("id_ecdsa.pub", True),
        ("id_ed25519.pub", True),
        ("id_rsa.pub", False),
        (None, False),
    ],
    ids=["ecdsa", "ed25519", "rsa-not-selected", "no-keys"],
)
def test_resolve_pubkey_default_scan_key_order(
    monkeypatch, tmp_path, capsys, present, expect_found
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
        assert "ssh-keygen -t ecdsa -b 384" in capsys.readouterr().err


def test_resolve_pubkey_default_scan_prefers_ecdsa_over_ed25519(monkeypatch, tmp_path):
    fake_home = tmp_path / "home"
    ssh_dir = fake_home / ".ssh"
    ssh_dir.mkdir(parents=True)
    ecdsa_pub = "ecdsa-sha2-nistp384 AAAAE2fake user@host"
    ed25519_pub = "ssh-ed25519 AAAAC3fake user@host"
    (ssh_dir / "id_ecdsa.pub").write_text(ecdsa_pub + "\n")
    (ssh_dir / "id_ed25519.pub").write_text(ed25519_pub + "\n")
    monkeypatch.setattr("os.path.expanduser", lambda p: p.replace("~", str(fake_home)))

    assert ssh_module._resolve_pubkey(None) == ecdsa_pub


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
    out = ssh_errors.explain_handshake_failure(status, body)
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
    out = ssh_errors.explain_handshake_failure(429, body)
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
    out = ssh_errors.explain_handshake_failure(429, body)
    assert out == _FALLBACK_429


def test_explain_handshake_failure_session_limit_past_200_char_snippet():
    pad = b"x" * 200
    body = b'{"error":"already-active-session","pad":"%s","limit":2}' % pad
    assert body.index(b'"limit"') > 200
    out = ssh_errors.explain_handshake_failure(429, body)
    assert out == _LIMIT_2_TEXT


def test_explain_handshake_failure_session_limit_invalid_utf8_elsewhere():
    body = b'{"error":"already-active-session","pad":"\xff","limit":2}'
    out = ssh_errors.explain_handshake_failure(429, body)
    assert out == _LIMIT_2_TEXT


def test_explain_handshake_failure_decodes_str_body():
    """A str resp_body is tolerated by the caller's normalization."""
    # _connect_websocket encodes str bodies before calling this; assert the
    # decode path here handles bytes with invalid utf-8 too.
    out = ssh_errors.explain_handshake_failure(400, b"\xff\xfe bad")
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
    assert "ssh-keygen -t ecdsa -b 384" in result.stderr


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


@pytest.mark.parametrize(
    ("auth", "config", "global_args"),
    [
        pytest.param(AuthProvider.OAUTH2, None, [], id="defaults"),
        pytest.param(AuthProvider.ADC, None, ["--auth", "adc"], id="auth"),
        pytest.param(AuthProvider.OAUTH2, "rel/s.json", ["--config"], id="config"),
    ],
)
def test_cli_argv_prefix_adds_only_non_default_global_options(
    mock_common_state, mocker, auth, config, global_args
):
    mocker.patch.object(ssh_module.sys, "platform", "linux")
    mock_common_state.auth_provider = auth
    mock_common_state.config_path = config
    expected_globals = (
        [*global_args, os.path.abspath(config)] if config else global_args
    )

    prefix = ssh_module.cli_argv_prefix()

    assert prefix == [sys.executable, "-m", "colab_cli.cli", *expected_globals]


def test_cli_argv_prefix_and_ssh_path_arg_convert_backslashes_on_win32(
    mock_common_state, mocker
):
    mocker.patch.object(ssh_module.sys, "platform", "win32")
    mocker.patch.object(ssh_module.sys, "executable", r"C:\Venv\Scripts\python.exe")
    mocker.patch.object(
        ssh_module.os.path, "abspath", autospec=True, return_value=r"C:\Users\me\s.json"
    )
    mock_common_state.config_path = r"s.json"

    assert ssh_module.ssh_path_arg(r"C:\a\b") == "C:/a/b"
    assert ssh_module.cli_argv_prefix() == [
        "C:/Venv/Scripts/python.exe",
        "-m",
        "colab_cli.cli",
        "--config",
        "C:/Users/me/s.json",
    ]


def _interactive_ssh_argv(mocker, session, identity):
    """Runs ``_run_interactive_ssh`` with ``ssh_module.sys.platform`` set to linux."""
    mocker.patch.object(ssh_module.sys, "platform", "linux")
    call = mocker.patch.object(subprocess, "call", autospec=True, return_value=0)
    ssh_module._run_interactive_ssh(session, identity)
    return call.call_args.args[0]


@POSIX_ONLY
@pytest.mark.parametrize(
    ("config", "name", "expected"),
    [
        pytest.param("/tmp/a%rb.json", "s", "--config /tmp/a%%rb.json", id="config-r"),
        pytest.param("/tmp/a%xb.json", "s", "--config /tmp/a%%xb.json", id="config-x"),
        pytest.param(None, "s%h", "-s s%%h", id="session-h"),
    ],
)
def test_interactive_ssh_doubles_percent_in_the_proxy_command(
    mock_common_state, mocker, config, name, expected
):
    mock_common_state.config_path = config
    session = _make_session(name=name)

    argv = _interactive_ssh_argv(mocker, session, None)

    [proxy_opt] = [
        value
        for flag, value in itertools.pairwise(argv)
        if flag == "-o" and value.startswith("ProxyCommand=")
    ]
    assert expected in proxy_opt


@POSIX_ONLY
def test_interactive_ssh_passes_a_percent_key_as_an_escaped_identity_file(
    mocker, tmp_path
):
    key = tmp_path / 'k%r "x\\y'

    argv = _interactive_ssh_argv(mocker, _make_session(name="s"), str(key))

    assert ("-o", f'IdentityFile="{tmp_path}/k%%r \\"x\\\\y"') in itertools.pairwise(
        argv
    )
    assert "-i" not in argv
    [proxy_opt] = [
        value
        for flag, value in itertools.pairwise(argv)
        if flag == "-o" and value.startswith("ProxyCommand=")
    ]
    assert f"--identity '{tmp_path}/k%%r \"x\\y'" in proxy_opt


@pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("ssh") is None, reason="needs POSIX ssh"
)
def test_openssh_reads_the_escaped_proxy_command_and_key_back(
    mock_common_state, mocker, tmp_path
):
    mock_common_state.config_path = "/tmp/a%rb%xc.json"
    key = tmp_path / 'k%r \\"x'
    session = _make_session(name="s%h")
    argv = _interactive_ssh_argv(mocker, session, str(key))
    config = tmp_path / "config"
    config.write_text(
        f"Host *\n  IdentityFile {tmp_path}/id\n  IdentitiesOnly yes\n"
        f"  UserKnownHostsFile {tmp_path}/known_hosts\n"
    )

    resolved = subprocess.run(
        [
            shutil.which("ssh"),
            "-G",
            "-o",
            "BatchMode=yes",
            "-F",
            str(config),
            *argv[1 : argv.index("-t")],
            "h",
        ],
        env={
            "HOME": str(tmp_path),
            "PATH": os.defpath,
            "SSH_ASKPASS_REQUIRE": "never",
        },
        stdin=subprocess.DEVNULL,
        timeout=15,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()

    expected_proxy = (
        f"proxycommand {shlex.quote(sys.executable)} -m colab_cli.cli "
        "--config /tmp/a%%rb%%xc.json ssh --proxy-mode -s s%%h "
        f"--identity '{tmp_path}/k%%r \\\"x' --colab-internal-mode interactive"
    )
    assert expected_proxy in resolved
    assert f'identityfile {tmp_path}/k%%r \\"x' in resolved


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


def _home(home, *names, mkdir_ssh=True):
    """Resets ``home``'s ~/.ssh to ``names``; each file holds its own name."""
    shutil.rmtree(home / ".ssh")
    if mkdir_ssh:
        (home / ".ssh").mkdir()
    for name in names:
        (home / ".ssh" / name).write_text(f"{name}\n")
    return home


def _snapshot(root):
    return {
        p: (p.stat().st_mode, p.is_file() and (p.stat().st_mtime_ns, p.read_bytes()))
        for p in root.rglob("*")
    }


def _invoke(mock_common_state, *args):
    mock_common_state.resolve_session.return_value = "s1"
    mock_common_state.store.get.return_value = _make_session()
    with (
        patch.object(subprocess, "call", autospec=True, return_value=0) as call,
        patch.object(websocket.WebSocket, "connect", autospec=True) as connect,
        patch.object(ssh_module, "_bridge_proxy_mode", autospec=True, return_value=0),
    ):
        result = runner.invoke(app, ["ssh", "-s", "s1", *args])
    return result, call, connect


@pytest.fixture
def keygen(mocker):
    def fake_run(argv, **kwargs):
        key = argv[argv.index("-f") + 1]
        Path(key).write_text("private")
        Path(f"{key}.pub").write_text("ecdsa-sha2-nistp384 AAAAgenerated colab-cli\n")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    mocker.patch.object(shutil, "which", autospec=True, return_value="ssh-keygen")
    return mocker.patch.object(subprocess, "run", autospec=True, side_effect=fake_run)


def _derive(mocker):
    """Makes ``ssh-keygen -y`` print a fake public key."""
    printed = subprocess.CompletedProcess(
        ["ssh-keygen"], 0, stdout="ssh-ed25519 AAAAderived user@host\n", stderr=""
    )
    return mocker.patch.object(subprocess, "run", autospec=True, return_value=printed)


def _make_blank(pub):
    pub.write_text(" \n")
    return pub


def _make_unreadable(pub):
    pub.write_text("ssh-ed25519 AAAApub\n")
    pub.chmod(0o000)
    return pub


def _make_not_utf8(pub):
    pub.write_bytes(b"\xff")
    return pub


def _make_symlink_loop(pub):
    pub.symlink_to(pub)
    return pub.parent


def _make_unsearchable_target(pub):
    locked = pub.parent / "locked"
    locked.mkdir()
    pub.symlink_to(locked / pub.name)
    pub.write_text("ssh-ed25519 AAAApub\n")
    locked.chmod(0o000)
    return locked


def _generate_calls(keygen):
    return [c for c in keygen.call_args_list if "-t" in c.args[0]]


def _identity_file(argv: list[str]) -> str:
    """Extracts and unescapes the sole ``-o IdentityFile="..."`` argument."""
    [option] = [
        value
        for flag, value in itertools.pairwise(argv)
        if flag == "-o" and value.startswith('IdentityFile="') and value.endswith('"')
    ]
    return shlex.split(option)[0].removeprefix("IdentityFile=").replace("%%", "%")


def _ssh_identity(mock_common_state, call):
    argv = call.call_args.args[0]
    key = _identity_file(argv)
    session = mock_common_state.store.get.return_value
    proxy = ssh_module._proxy_command(session, key, "interactive")
    assert argv[argv.index("-o") + 1] == f"ProxyCommand={proxy.replace('%', '%%')}"
    return key


def _header(connect):
    return connect.call_args.kwargs["header"][0].removeprefix(
        f"{ssh_module._PUBKEY_HEADER}: "
    )


def _exit_before_session(mock_common_state, mocker, *args):
    mock_common_state.store.list.return_value = {}
    mock_common_state.store.get.return_value = None
    new = mocker.patch.object(session_cmd, "new", autospec=True)
    call = mocker.patch.object(subprocess, "call", autospec=True, return_value=0)
    result = runner.invoke(app, ["ssh", *args])
    assert result.exit_code == 2, result.output
    new.assert_not_called()
    call.assert_not_called()
    return result.stderr


def _short_write(mocker, ok_writes=0):
    real_fdopen = os.fdopen
    writes = []

    def fdopen(fd, mode):
        writes.append(fd)
        if len(writes) <= ok_writes:
            return real_fdopen(fd, mode)
        with real_fdopen(fd, mode) as f:
            f.write(b"partial")
        raise OSError(errno.ENOSPC, NO_SPACE)

    mocker.patch.object(os, "fdopen", autospec=True, side_effect=fdopen)


@ENTRY_MODES
@pytest.mark.parametrize(
    "arg_name", ["missing", "missing.pub", "..pub"], ids=["priv", "pub", "dot-stem"]
)
def test_ssh_missing_identity_exits_before_creating_a_session(
    mock_common_state, mocker, tmp_path, args, arg_name
):
    missing = tmp_path / arg_name

    stderr = _exit_before_session(mock_common_state, mocker, "-i", str(missing), *args)

    assert f"[colab] --identity {missing}: file not found." in stderr


@pytest.mark.parametrize(
    "arg_name", ["k", "k.pub"], ids=["priv-empty-pub", "pub-empty"]
)
def test_ssh_unusable_explicit_identity_exits_before_creating_a_session(
    mock_common_state, mocker, tmp_path, arg_name
):
    (tmp_path / "k.pub").write_text("   \n")
    target = tmp_path / arg_name

    stderr = _exit_before_session(mock_common_state, mocker, "-i", str(target))

    assert (
        f"[colab] --identity {tmp_path / 'k.pub'}: "
        f"the public key is blank and there is no private key at {tmp_path / 'k'}."
    ) in stderr


def test_ssh_empty_identity_exits_before_creating_a_session(
    mock_common_state, mocker, isolated_home
):
    ssh_dir = _home(isolated_home) / ".ssh"
    before = _snapshot(ssh_dir)

    stderr = _exit_before_session(mock_common_state, mocker, "-i", "")

    assert "[colab] --identity: the path is empty." in stderr
    assert _snapshot(ssh_dir) == before


@pytest.mark.parametrize(
    "arg", ["dir", "dir.pub", ".", "/"], ids=["dir", "dir-named-pub", "dot", "root"]
)
def test_ssh_directory_identity_exits_before_creating_a_session(
    mock_common_state, mocker, monkeypatch, tmp_path, arg
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / arg).mkdir(exist_ok=True)

    stderr = _exit_before_session(mock_common_state, mocker, "-i", arg)

    assert f"[colab] --identity {arg}: is a directory." in stderr


@pytest.mark.parametrize(
    ("arg", "pub_name", "pub_text"),
    [
        ("dir", "dir.pub", "ssh-ed25519 AAAApub user@host\n"),
        ("dir", "dir.pub", " \n"),
        (".", ".pub", "ssh-ed25519 AAAApub user@host\n"),
    ],
    ids=["dir-with-pub", "dir-with-blank-pub", "dot-with-dot-pub"],
)
def test_ssh_directory_identity_with_sibling_pub_exits_as_directory(
    mock_common_state, mocker, monkeypatch, tmp_path, arg, pub_name, pub_text
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / arg).mkdir(exist_ok=True)
    (tmp_path / pub_name).write_text(pub_text)

    stderr = _exit_before_session(mock_common_state, mocker, "-i", arg)

    assert f"[colab] --identity {arg}: is a directory." in stderr


def test_ssh_identity_below_a_file_is_not_found(mock_common_state, mocker, tmp_path):
    (tmp_path / "file").write_text("x")
    target = tmp_path / "file" / "key"

    stderr = _exit_before_session(mock_common_state, mocker, "-i", str(target))

    assert f"[colab] --identity {target}: file not found." in stderr


def test_ssh_identity_read_error_names_the_pub(mock_common_state, mocker, tmp_path):
    pub = tmp_path / "k.pub"
    pub.write_text("x")
    error = OSError(errno.EIO, os.strerror(errno.EIO))
    mocker.patch.object(Path, "read_text", autospec=True, side_effect=error)

    stderr = _exit_before_session(mock_common_state, mocker, "-i", str(tmp_path / "k"))

    assert f"[colab] --identity {pub}: {os.strerror(errno.EIO)}." in stderr


@POSIX_ONLY
@NON_ROOT
@pytest.mark.parametrize(
    ("break_pub", "reason"),
    [
        (_make_unreadable, DENIED),
        (_make_not_utf8, "not valid UTF-8"),
        (_make_symlink_loop, os.strerror(errno.ELOOP)),
        (_make_unsearchable_target, DENIED),
    ],
    ids=["unreadable", "not-utf8", "symlink-loop", "unsearchable-target"],
)
def test_ssh_unusable_pub_without_private_key_exits_with_its_reason(
    mock_common_state, mocker, tmp_path, break_pub, reason
):
    pub = tmp_path / "k.pub"
    locked = break_pub(pub)
    try:
        stderr = _exit_before_session(
            mock_common_state, mocker, "-i", str(tmp_path / "k")
        )
    finally:
        locked.chmod(0o700)

    assert f"[colab] --identity {pub}: {reason}." in stderr


@ENTRY_MODES
@POSIX_ONLY
@NON_ROOT
@pytest.mark.parametrize(
    ("break_pub", "problem"),
    [
        (_make_blank, "the public key is blank and there is no private key at"),
        (_make_unreadable, DENIED),
        (_make_not_utf8, "not valid UTF-8"),
    ],
    ids=["blank", "unreadable", "not-utf8"],
)
def test_ssh_unusable_default_pub_without_private_key_exits_before_any_lookup(
    mock_common_state, mocker, isolated_home, args, break_pub, problem
):
    pub = _home(isolated_home) / ".ssh" / "id_ecdsa.pub"
    locked = break_pub(pub)
    try:
        stderr = _exit_before_session(mock_common_state, mocker, *args)
    finally:
        locked.chmod(0o700)

    assert stderr.startswith(f"[colab] default key {pub}: {problem}")
    assert "--identity" not in stderr
    mock_common_state.resolve_session.assert_not_called()
    mock_common_state.store.get.assert_not_called()
    mock_common_state.store.list.assert_not_called()


@POSIX_ONLY
@NON_ROOT
@pytest.mark.parametrize(
    "break_pub",
    [_make_blank, _make_unreadable, _make_not_utf8],
    ids=["blank", "unreadable", "not-utf8"],
)
def test_ssh_unusable_default_pub_with_private_key_derives_pubkey(
    mock_common_state, mocker, isolated_home, break_pub
):
    ssh_dir = _home(isolated_home, "id_ecdsa") / ".ssh"
    locked = break_pub(ssh_dir / "id_ecdsa.pub")
    mock_run = _derive(mocker)
    try:
        result, call, _ = _invoke(mock_common_state)
        proxy_result, _, connect = _invoke(mock_common_state, "--proxy-mode")
    finally:
        locked.chmod(0o700)

    assert (result.exit_code, proxy_result.exit_code) == (0, 0)
    assert "-i" not in call.call_args.args[0]
    assert _header(connect) == "ssh-ed25519 AAAAderived user@host"
    assert mock_run.call_args.args[0][-1] == str(ssh_dir / "id_ecdsa")
    assert result.stderr == proxy_result.stderr == ""


@pytest.mark.parametrize(
    ("directory", "names", "sent"),
    [
        ("id_ecdsa.pub", ("id_ed25519.pub",), "id_ed25519.pub"),
        ("id_ed25519.pub", (), "ecdsa-sha2-nistp384 AAAAgenerated colab-cli"),
    ],
    ids=["ecdsa-dir", "ed25519-dir"],
)
def test_ssh_directory_as_default_pub_is_skipped(
    mock_common_state, isolated_home, keygen, directory, names, sent
):
    (_home(isolated_home, *names) / ".ssh" / directory).mkdir()

    result, _, connect = _invoke(mock_common_state, "--proxy-mode")

    assert result.exit_code == 0, result.output
    assert _header(connect) == sent


@POSIX_ONLY
@NON_ROOT
def test_ssh_good_pub_is_accepted_when_its_private_key_cannot_be_reached(
    mock_common_state, mocker, tmp_path
):
    locked = tmp_path / "locked"
    locked.mkdir()
    (tmp_path / "k").symlink_to(locked / "k")
    (tmp_path / "k.pub").write_text("ssh-ed25519 AAAApub user@host\n")
    locked.chmod(0o000)
    mock_run = mocker.patch.object(subprocess, "run", autospec=True)
    try:
        result, _, connect = _invoke(
            mock_common_state, "--proxy-mode", "-i", str(tmp_path / "k")
        )
    finally:
        locked.chmod(0o700)

    assert result.exit_code == 0, result.output
    assert _header(connect) == "ssh-ed25519 AAAApub user@host"
    mock_run.assert_not_called()


@POSIX_ONLY
@pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="requires ssh-keygen")
def test_ssh_key_comment_that_is_not_utf8_is_sent_with_a_replacement(
    mock_common_state, tmp_path
):
    key = os.fsencode(tmp_path / "k")
    subprocess.run(
        [b"ssh-keygen", b"-q", b"-t", b"ed25519", b"-N", b"", b"-C", b"caf\xe9"]
        + [b"-f", key],
        check=True,
        stdin=subprocess.DEVNULL,
    )
    (tmp_path / "k.pub").unlink()

    result, _, connect = _invoke(
        mock_common_state, "--proxy-mode", "-i", str(tmp_path / "k")
    )

    assert result.exit_code == 0, result.output
    assert _header(connect).endswith(" caf\ufffd")


def test_ssh_identity_wins_over_the_colab_key(mock_common_state, isolated_home, keygen):
    names = (KEY, f"{KEY}.pub", "mine", "mine.pub")
    mine = str(_home(isolated_home, *names) / ".ssh" / "mine")

    result, call, _ = _invoke(mock_common_state, "-i", mine)
    proxy_result, _, connect = _invoke(mock_common_state, "--proxy-mode", "-i", mine)

    assert (result.exit_code, proxy_result.exit_code) == (0, 0)
    argv = call.call_args.args[0]
    assert "-i" not in argv
    assert _identity_file(argv) == mine
    assert _header(connect) == "mine.pub"
    keygen.assert_not_called()


def test_ssh_cmd_uses_the_identity_and_generates_no_key(
    mock_common_state, isolated_home, keygen, tmp_path
):
    ssh_dir = _home(isolated_home) / ".ssh"
    key = tmp_path / "mine"
    key.write_text("private")

    result, call, _ = _invoke(mock_common_state, "-i", str(key), "--", "true")

    assert result.exit_code == 0, result.output
    argv = call.call_args.args[0]
    assert "-i" not in argv
    assert _identity_file(argv) == str(key)
    keygen.assert_not_called()
    assert list(ssh_dir.iterdir()) == []


@pytest.mark.parametrize(
    ("filename", "arg_name"),
    [
        ("agent.pub", "agent.pub"),
        ("pub_only.pub", "pub_only"),
        ("dotted.pub", "dotted.pem"),
    ],
    ids=["pub-only", "pub-only-via-priv-arg", "pub-only-via-pem-arg"],
)
def test_ssh_identity_reads_pub_directly_without_keygen(
    mock_common_state, mocker, tmp_path, filename, arg_name
):
    (tmp_path / filename).write_text("ssh-ed25519 AAAApub user@host\n")
    mock_run = mocker.patch.object(subprocess, "run", autospec=True)
    arg = str(tmp_path / arg_name)

    result, call, _ = _invoke(mock_common_state, "-i", arg)
    proxy_result, _, connect = _invoke(mock_common_state, "--proxy-mode", "-i", arg)

    assert (result.exit_code, proxy_result.exit_code) == (0, 0)
    argv = call.call_args.args[0]
    assert "-i" not in argv
    assert _identity_file(argv) == arg
    assert _header(connect) == "ssh-ed25519 AAAApub user@host"
    mock_run.assert_not_called()


@pytest.mark.parametrize(
    ("files", "arg_name", "priv_name"),
    [
        ({"only_priv": "priv"}, "only_priv.pub", "only_priv"),
        (
            {"priv_empty_pub": "priv", "priv_empty_pub.pub": " \n"},
            "priv_empty_pub",
            "priv_empty_pub",
        ),
    ],
    ids=["priv-only-via-pub-arg", "priv-with-empty-pub"],
)
def test_ssh_identity_derives_pubkey_via_ssh_keygen(
    mock_common_state, mocker, tmp_path, files, arg_name, priv_name
):
    for name, content in files.items():
        (tmp_path / name).write_text(content)
    mock_run = mocker.patch.object(
        subprocess,
        "run",
        autospec=True,
        return_value=subprocess.CompletedProcess(
            ["ssh-keygen"], 0, stdout="ssh-ed25519 AAAAderived user@host\n", stderr=""
        ),
    )
    arg = str(tmp_path / arg_name)

    result, call, _ = _invoke(mock_common_state, "-i", arg)
    proxy_result, _, connect = _invoke(mock_common_state, "--proxy-mode", "-i", arg)

    assert (result.exit_code, proxy_result.exit_code) == (0, 0)
    argv = call.call_args.args[0]
    assert "-i" not in argv
    assert _identity_file(argv) == str(tmp_path / priv_name)
    assert _header(connect) == "ssh-ed25519 AAAAderived user@host"
    mock_run.assert_called_once_with(
        ["ssh-keygen", "-y", "-f", str(tmp_path / priv_name)],
        check=True,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        errors="replace",
    )


@POSIX_ONLY
def test_ssh_fifo_identity_derives_pubkey_and_succeeds(
    mock_common_state, mocker, tmp_path
):
    fifo = tmp_path / "fifo_key"
    os.mkfifo(fifo, 0o600)
    mock_run = mocker.patch.object(
        subprocess,
        "run",
        autospec=True,
        return_value=subprocess.CompletedProcess(
            ["ssh-keygen"], 0, stdout="ssh-ed25519 AAAAfifo user@host\n", stderr=""
        ),
    )

    result, _, connect = _invoke(mock_common_state, "--proxy-mode", "-i", str(fifo))

    assert result.exit_code == 0, result.output
    assert _header(connect) == "ssh-ed25519 AAAAfifo user@host"
    assert mock_run.call_args.args[0] == ["ssh-keygen", "-y", "-f", str(fifo)]


@POSIX_ONLY
def test_ssh_pub_fifo_identity_reads_once_in_proxy_mode(mock_common_state, tmp_path):
    fifo = tmp_path / "k.pub"
    os.mkfifo(fifo, 0o600)
    writer = threading.Thread(
        target=fifo.write_text,
        args=("ssh-ed25519 AAAAfifopub user@host\n",),
        daemon=True,
    )
    results = []
    args = (mock_common_state, "--proxy-mode", "-i", str(fifo))
    run = threading.Thread(target=lambda: results.append(_invoke(*args)), daemon=True)

    writer.start()
    run.start()
    run.join(timeout=30)

    assert not run.is_alive(), "the FIFO was opened twice"
    writer.join(timeout=5)
    result, _, connect = results[0]
    assert result.exit_code == 0, result.output
    assert _header(connect) == "ssh-ed25519 AAAAfifopub user@host"


@POSIX_ONLY
@NON_ROOT
@pytest.mark.parametrize(
    "break_pub",
    [_make_unreadable, _make_not_utf8, _make_unsearchable_target],
    ids=["unreadable", "not-utf8", "unsearchable-target"],
)
def test_ssh_unusable_pub_with_private_key_derives_pubkey(
    mock_common_state, mocker, tmp_path, break_pub
):
    key = tmp_path / "id_test"
    key.write_text("priv")
    locked = break_pub(tmp_path / "id_test.pub")
    mock_run = _derive(mocker)
    try:
        result, _, _ = _invoke(mock_common_state, "-i", str(key))
        proxy_result, _, connect = _invoke(
            mock_common_state, "--proxy-mode", "-i", str(key)
        )
    finally:
        locked.chmod(0o700)

    assert (result.exit_code, proxy_result.exit_code) == (0, 0)
    assert _header(connect) == "ssh-ed25519 AAAAderived user@host"
    assert mock_run.call_args.args[0] == ["ssh-keygen", "-y", "-f", str(key)]


@POSIX_ONLY
@NON_ROOT
@pytest.mark.parametrize(
    ("name", "locked_name"),
    [
        ("id_test.pub", "id_test.pub"),
        ("keys/id_test", "keys"),
        ("keys/id_test.pub", "keys"),
        ("./keys/id_test.pub", "keys"),
    ],
    ids=[
        "unreadable-pub",
        "unsearchable-dir",
        "unsearchable-pub",
        "unsearchable-dot-pub",
    ],
)
def test_ssh_unreadable_identity_exits_cleanly(
    mock_common_state, mocker, monkeypatch, tmp_path, name, locked_name
):
    monkeypatch.chdir(tmp_path)
    target = tmp_path / name
    target.parent.mkdir(exist_ok=True)
    target.write_text("ssh-ed25519 AAAAunreadable user@host\n")
    locked = tmp_path / locked_name
    locked.chmod(0o000)
    try:
        stderr = _exit_before_session(mock_common_state, mocker, "-i", name)
    finally:
        locked.chmod(0o700)

    assert f"[colab] --identity {Path(name)}: {DENIED}." in stderr


def test_publish_on_windows_never_overwrites(mocker, tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.write_text("new")
    mocker.patch.object(ssh_module.sys, "platform", "win32")

    ssh_module._publish(str(src), str(dst), 0o600)
    src.unlink()
    src.write_text("newer")
    with pytest.raises(FileExistsError):
        ssh_module._publish(str(src), str(dst), 0o600)

    assert dst.read_text() == "new"


@pytest.mark.parametrize(
    ("names", "mkdir_ssh"),
    [((), False), ((), True), (("id_rsa", "id_rsa.pub", "config"), True)],
    ids=["missing-ssh-dir", "empty-ssh-dir", "rsa-only"],
)
def test_ssh_without_usable_key_generates_one(
    mock_common_state, isolated_home, keygen, names, mkdir_ssh
):
    ssh_dir = _home(isolated_home, *names, mkdir_ssh=mkdir_ssh) / ".ssh"
    before = _snapshot(ssh_dir)

    result, call, _ = _invoke(mock_common_state)

    after = _snapshot(ssh_dir)
    assert result.exit_code == 0, result.output
    assert _ssh_identity(mock_common_state, call) == str(ssh_dir / KEY)
    assert set(after) - set(before) == {ssh_dir / KEY, ssh_dir / f"{KEY}.pub"}
    assert {p: v for p, v in after.items() if p in before} == before


def test_ssh_generates_a_384_bit_ecdsa_key(mock_common_state, isolated_home, keygen):
    _home(isolated_home)

    result, _, _ = _invoke(mock_common_state)

    assert result.exit_code == 0, result.output
    keygen.assert_called_once_with(
        [
            *["ssh-keygen", "-t", "ecdsa", "-b", "384", "-N", "", "-C", "colab-cli"],
            *["-f", mock.ANY],
        ],
        check=True,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=ssh_module._KEYGEN_TIMEOUT_S,
    )


def test_ssh_reuses_the_generated_key_silently(
    mock_common_state, isolated_home, keygen
):
    ssh_dir = _home(isolated_home) / ".ssh"
    _invoke(mock_common_state)
    generated = _snapshot(ssh_dir)

    result, call, _ = _invoke(mock_common_state)

    assert result.exit_code == 0, result.output
    assert _ssh_identity(mock_common_state, call) == str(ssh_dir / KEY)
    assert _snapshot(ssh_dir) == generated
    assert result.output == ""


@pytest.mark.parametrize(
    ("names", "explains_rsa"),
    [((), False), (("id_rsa",), True), (("id_rsa.pub",), True)],
    ids=["no-keys", "rsa-private", "rsa-public"],
)
def test_ssh_generation_notices(
    mock_common_state, isolated_home, keygen, names, explains_rsa
):
    home = _home(isolated_home, *names)

    result, _, _ = _invoke(mock_common_state)

    assert result.exit_code == 0, result.output
    assert result.stdout == ""
    assert (
        "RSA keys automatically because Colab runtimes may reject them" in result.stderr
    ) is explains_rsa
    assert result.stderr.count(f"IdentityFile {ssh_module.COLAB_KEY}") == 1
    assert str(home) not in result.stderr


@POSIX_ONLY
def test_ssh_created_ssh_dir_and_key_modes(mock_common_state, isolated_home, keygen):
    home = _home(isolated_home, mkdir_ssh=False)

    umask = os.umask(0)
    try:
        result, _, _ = _invoke(mock_common_state)
    finally:
        os.umask(umask)

    assert result.exit_code == 0, result.output
    modes = [
        stat.S_IMODE((home / ".ssh" / name).stat().st_mode)
        for name in ("", KEY, f"{KEY}.pub")
    ]
    assert modes == [0o700, 0o600, 0o644]


@POSIX_ONLY
def test_ssh_preserves_existing_ssh_dir_mode(mock_common_state, isolated_home, keygen):
    home = _home(isolated_home)
    (home / ".ssh").chmod(0o750)

    result, _, _ = _invoke(mock_common_state)

    assert result.exit_code == 0, result.output
    assert stat.S_IMODE((home / ".ssh").stat().st_mode) == 0o750
    assert stat.S_IMODE((home / ".ssh" / KEY).stat().st_mode) == 0o600


def test_ssh_no_keygen_exits_before_creating_a_session(
    mock_common_state, mocker, isolated_home
):
    ssh_dir = _home(isolated_home) / ".ssh"
    before = _snapshot(ssh_dir)
    mocker.patch.object(shutil, "which", autospec=True, return_value=None)

    stderr = _exit_before_session(mock_common_state, mocker)

    assert "ssh-keygen not found; install OpenSSH or pass --identity." in stderr
    assert _snapshot(ssh_dir) == before


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (
            subprocess.CalledProcessError(1, "ssh-keygen", stderr="Saving failed\n"),
            "Saving failed",
        ),
        (subprocess.CalledProcessError(1, "ssh-keygen", stderr=""), "exit status 1"),
        (subprocess.TimeoutExpired(["ssh-keygen"], 5), "timed out after 5 seconds"),
        (PermissionError(errno.EACCES, DENIED), DENIED),
        (OSError(errno.ENOEXEC, "Exec format error"), "Exec format error"),
    ],
    ids=["stderr", "silent", "timeout", "not-executable", "bad-format"],
)
def test_ssh_keygen_failure_exits_before_creating_a_session(
    mock_common_state, mocker, isolated_home, keygen, error, reason
):
    ssh_dir = _home(isolated_home) / ".ssh"
    before = _snapshot(ssh_dir)
    keygen.side_effect = error

    stderr = _exit_before_session(mock_common_state, mocker)

    first, second = stderr.splitlines()
    assert first == f"[colab] ssh-keygen failed for ~/.ssh/{KEY}; pass --identity."
    assert second.startswith("[colab] ssh-keygen: ")
    assert reason in second
    assert _snapshot(ssh_dir) == before


@pytest.mark.parametrize(
    ("files", "polls", "expected_message"),
    [
        ({KEY: None}, 0, "is not a usable key; remove it and any .pub or pass"),
        ({KEY: None, f"{KEY}.pub": "x"}, 0, "is not a usable key; remove it and any"),
        ({f"{KEY}.pub": "x"}, 0, ".pub exists without a private key; remove it or"),
        ({KEY: "x"}, 30, "is incomplete; remove it and any .pub or pass --identity."),
        ({KEY: "x", f"{KEY}.pub": ""}, 30, "is incomplete; remove it and any .pub"),
        ({KEY: "x", f"{KEY}.pub": None}, 30, "is incomplete; remove it and any .pub"),
    ],
    ids=["dir", "dir-and-pub", "stray-pub", "no-pub", "empty-pub", "pub-is-dir"],
)
def test_ssh_unusable_colab_key_exits_before_creating_a_session(
    mock_common_state, mocker, isolated_home, files, polls, expected_message
):
    ssh_dir = _home(isolated_home) / ".ssh"
    for name, content in files.items():
        if content is None:
            (ssh_dir / name).mkdir()
        else:
            (ssh_dir / name).write_text(content)
    sleep = mocker.patch.object(time, "sleep", autospec=True)
    before = _snapshot(ssh_dir)

    stderr = _exit_before_session(mock_common_state, mocker)

    assert expected_message in stderr
    assert sleep.call_count == polls
    assert _snapshot(ssh_dir) == before


@POSIX_ONLY
@pytest.mark.parametrize("name", [KEY, f"{KEY}.pub"], ids=["key", "pub"])
def test_ssh_dangling_colab_key_symlink_exits_before_creating_a_session(
    mock_common_state, mocker, isolated_home, name
):
    ssh_dir = _home(isolated_home) / ".ssh"
    (ssh_dir / name).symlink_to(ssh_dir / "gone")

    stderr = _exit_before_session(mock_common_state, mocker)

    assert f"~/.ssh/{name} exists" in stderr


@POSIX_ONLY
@NON_ROOT
def test_ssh_unwritable_home_exits_before_creating_a_session(
    mock_common_state, mocker, isolated_home
):
    home = _home(isolated_home, mkdir_ssh=False)
    home.chmod(0o500)
    try:
        stderr = _exit_before_session(mock_common_state, mocker)
        entries = [p.name for p in home.iterdir()]
    finally:
        home.chmod(0o700)

    assert WRITE_FAILED.format(DENIED) in stderr
    assert entries == [".config"]


@POSIX_ONLY
@NON_ROOT
def test_ssh_readonly_ssh_dir_exits_before_creating_a_session(
    mock_common_state, mocker, isolated_home
):
    ssh_dir = _home(isolated_home) / ".ssh"
    ssh_dir.chmod(0o500)
    before = _snapshot(ssh_dir)
    try:
        stderr = _exit_before_session(mock_common_state, mocker)
        after = _snapshot(ssh_dir)
    finally:
        ssh_dir.chmod(0o700)

    assert WRITE_FAILED.format(DENIED) in stderr
    assert after == before


def _parallel_run_writes(keygen, *paths):
    fake = keygen.side_effect

    def run(argv, **kwargs):
        for path in paths:
            path.write_text("other")
        return fake(argv, **kwargs)

    keygen.side_effect = run


def test_parallel_run_uses_key_completed_before_check(
    mock_common_state, mocker, isolated_home, keygen
):
    ssh_dir = _home(isolated_home) / ".ssh"
    key, pub = ssh_dir / KEY, ssh_dir / f"{KEY}.pub"
    key.write_text("other")
    pub.write_text("other")
    mocker.patch.object(time, "sleep", autospec=True)
    mocker.patch.object(
        ssh_module,
        "resolve_default_identity",
        autospec=True,
        side_effect=[None, str(key)],
    )

    result, call, _ = _invoke(mock_common_state)

    assert result.exit_code == 0, result.output
    assert _ssh_identity(mock_common_state, call) == str(key)
    keygen.assert_not_called()
    assert result.stderr == ""
    assert key.read_text() == "other"
    assert sorted(p.name for p in ssh_dir.iterdir()) == [KEY, f"{KEY}.pub"]


def test_parallel_run_uses_key_when_race_loses_to_complete_pair(
    mock_common_state, mocker, isolated_home, keygen
):
    ssh_dir = _home(isolated_home) / ".ssh"
    key, pub = ssh_dir / KEY, ssh_dir / f"{KEY}.pub"
    mocker.patch.object(time, "sleep", autospec=True)
    _parallel_run_writes(keygen, key, pub)

    result, call, _ = _invoke(mock_common_state)

    assert result.exit_code == 0, result.output
    assert _ssh_identity(mock_common_state, call) == str(key)
    assert result.stderr == ""
    assert key.read_text() == "other"
    assert sorted(p.name for p in ssh_dir.iterdir()) == [KEY, f"{KEY}.pub"]


@pytest.mark.parametrize("poll", [1, 30], ids=["first-poll", "last-poll"])
def test_parallel_run_uses_key_when_pub_appears_while_waiting(
    mock_common_state, mocker, isolated_home, keygen, poll
):
    ssh_dir = _home(isolated_home) / ".ssh"
    key, pub = ssh_dir / KEY, ssh_dir / f"{KEY}.pub"
    sleep = mocker.patch.object(time, "sleep", autospec=True)

    def publish_pub(_):
        if sleep.call_count == poll:
            pub.write_text("other")

    sleep.side_effect = publish_pub
    _parallel_run_writes(keygen, key)

    result, call, _ = _invoke(mock_common_state)

    assert result.exit_code == 0, result.output
    assert sleep.call_count == poll
    assert _ssh_identity(mock_common_state, call) == str(key)
    assert result.stderr == ""
    assert key.read_text() == "other"
    assert sorted(p.name for p in ssh_dir.iterdir()) == [KEY, f"{KEY}.pub"]


def test_parallel_runs_partial_key_is_refused(
    mock_common_state, mocker, isolated_home, keygen
):
    key = _home(isolated_home) / ".ssh" / KEY
    sleep = mocker.patch.object(time, "sleep", autospec=True)
    _parallel_run_writes(keygen, key)

    stderr = _exit_before_session(mock_common_state, mocker)

    assert "is incomplete; remove it" in stderr
    assert [p.name for p in key.parent.iterdir()] == [KEY]
    assert sleep.call_count == ssh_module._KEY_WAIT_POLLS


def test_parallel_run_key_vanished_while_waiting_exits(
    mock_common_state, mocker, isolated_home
):
    ssh_dir = _home(isolated_home) / ".ssh"
    key = ssh_dir / KEY
    key.write_text("x")
    sleep = mocker.patch.object(time, "sleep", autospec=True)
    sleep.side_effect = lambda _: key.unlink(missing_ok=True)

    stderr = _exit_before_session(mock_common_state, mocker)

    assert "was removed while waiting; retry or pass --identity." in stderr


@POSIX_ONLY
@pytest.mark.parametrize("ok_writes", [0, 1], ids=["key", "pub"])
def test_failed_write_leaves_nothing(
    mock_common_state, mocker, isolated_home, keygen, ok_writes
):
    ssh_dir = _home(isolated_home) / ".ssh"
    _short_write(mocker, ok_writes)

    stderr = _exit_before_session(mock_common_state, mocker, "--proxy-mode", "-s", "x")

    assert WRITE_FAILED.format(NO_SPACE) in stderr
    assert list(ssh_dir.iterdir()) == []


@POSIX_ONLY
def test_failing_ssh_keygen_with_undecodable_stderr_exits_cleanly(
    mock_common_state, mocker, monkeypatch, isolated_home
):
    fake = _home(isolated_home) / "ssh-keygen"
    fake.write_text("#!/bin/sh\nprintf 'bad \\377' >&2\nexit 1\n")
    fake.chmod(0o700)
    monkeypatch.setenv("PATH", str(fake.parent))

    stderr = _exit_before_session(mock_common_state, mocker)

    assert "[colab] ssh-keygen: bad \ufffd" in stderr


@POSIX_ONLY
@pytest.mark.parametrize("ok_writes", [0, 1], ids=["key", "pub"])
def test_failed_cleanup_keeps_the_write_error(
    mock_common_state, mocker, isolated_home, keygen, ok_writes
):
    _home(isolated_home)
    _short_write(mocker, ok_writes)
    denied = PermissionError(errno.EACCES, DENIED)
    mocker.patch.object(os, "remove", autospec=True, side_effect=denied)

    stderr = _exit_before_session(mock_common_state, mocker, "--proxy-mode", "-s", "x")

    assert WRITE_FAILED.format(NO_SPACE) in stderr
    assert DENIED not in stderr


@POSIX_ONLY
def test_failing_ssh_keygen_surfaces_its_stderr(
    mock_common_state, mocker, monkeypatch, isolated_home
):
    fake = _home(isolated_home) / "ssh-keygen"
    fake.write_text('#!/bin/sh\necho "$@" >&2\nexit 1\n')
    fake.chmod(0o700)
    monkeypatch.setenv("PATH", str(fake.parent))

    stderr = _exit_before_session(mock_common_state, mocker)

    assert "[colab] ssh-keygen: -t ecdsa -b 384 " in stderr
    assert f" -f {fake.parent / '.ssh'}{os.sep}" in stderr


@POSIX_ONLY
def test_failing_ssh_keygen_ignores_cleanup_error(
    mock_common_state, mocker, isolated_home, keygen
):
    _home(isolated_home)
    keygen.side_effect = subprocess.CalledProcessError(1, "ssh-keygen", stderr="err")
    mocker.patch.object(os, "rmdir", autospec=True, side_effect=PermissionError)

    stderr = _exit_before_session(mock_common_state, mocker)

    assert f"failed for ~/.ssh/{KEY}" in stderr


@pytest.mark.parametrize(
    "names",
    [
        ("id_ecdsa.pub",),
        ("id_ed25519.pub",),
        ("id_ecdsa.pub", "id_ed25519.pub"),
        ("id_ecdsa.pub", KEY),
        ("id_ed25519.pub", KEY),
    ],
    ids=[
        "ecdsa",
        "ed25519",
        "ecdsa-before-ed25519",
        "ecdsa-with-incomplete-colab-key",
        "ed25519-with-incomplete-colab-key",
    ],
)
def test_ssh_existing_key_keeps_default_argv_and_header(
    mock_common_state, isolated_home, keygen, names
):
    home = _home(isolated_home, *names)
    before = _snapshot(home / ".ssh")

    result, call, _ = _invoke(mock_common_state)
    proxy_result, _, connect = _invoke(mock_common_state, "--proxy-mode")

    assert (result.exit_code, proxy_result.exit_code) == (0, 0)
    assert "-i" not in call.call_args.args[0]
    assert not any(a.startswith("IdentityFile=") for a in call.call_args.args[0])
    assert _header(connect) == names[0]
    assert result.stderr == proxy_result.stderr == ""
    keygen.assert_not_called()
    assert _snapshot(home / ".ssh") == before


@pytest.mark.parametrize(
    ("names", "expected"),
    [
        ((KEY, f"{KEY}.pub", "id_ecdsa.pub", "id_ed25519.pub"), KEY),
        ((KEY, "id_ecdsa.pub"), "id_ecdsa"),
        ((f"{KEY}.pub", "id_ed25519.pub"), "id_ed25519"),
        (("id_ed25519.pub", "id_ecdsa.pub"), "id_ecdsa"),
        (("id_ed25519.pub",), "id_ed25519"),
        (("id_ecdsa", "id_ed25519", "id_rsa", "id_rsa.pub"), None),
        ((), None),
    ],
    ids=[
        "colab-key-first",
        "colab-key-without-pub",
        "colab-pub-without-key",
        "ecdsa-before-ed25519",
        "ed25519",
        "no-pub-or-rsa",
        "nothing",
    ],
)
def test_resolve_default_identity_order(mocker, isolated_home, names, expected):
    home = _home(isolated_home, *names)
    before = _snapshot(home)
    mocker.patch.object(
        subprocess, "run", autospec=True, side_effect=AssertionError("ran a command")
    )

    found = ssh_module.resolve_default_identity()

    assert found == (str(home / ".ssh" / expected) if expected else None)
    assert _snapshot(home) == before


def test_resolve_default_identity_skips_empty_colab_pub(mocker, isolated_home):
    home = _home(isolated_home, KEY, "id_ecdsa.pub")
    (home / ".ssh" / f"{KEY}.pub").write_text("")
    mocker.patch.object(
        subprocess, "run", autospec=True, side_effect=AssertionError("ran a command")
    )

    assert ssh_module.resolve_default_identity() == str(home / ".ssh" / "id_ecdsa")


def test_resolve_default_identity_handles_vanished_colab_pub(mocker, isolated_home):
    home = _home(isolated_home, KEY, f"{KEY}.pub", "id_ecdsa.pub")
    mocker.patch.object(
        os.path, "getsize", autospec=True, side_effect=FileNotFoundError
    )

    assert ssh_module.resolve_default_identity() == str(home / ".ssh" / "id_ecdsa")


def test_ssh_colab_key_reaches_ssh_and_header(mock_common_state, isolated_home, keygen):
    home = _home(isolated_home, KEY, "id_ecdsa.pub", "id_ed25519.pub")
    (home / ".ssh" / f"{KEY}.pub").write_text(
        "ecdsa-sha2-nistp384 AAAAcolab colab-cli\n"
    )

    result, call, _ = _invoke(mock_common_state)
    key = _ssh_identity(mock_common_state, call)
    child, _, connect = _invoke(mock_common_state, "--proxy-mode", "-i", key)

    assert (result.exit_code, child.exit_code) == (0, 0)
    assert key == str(home / ".ssh" / KEY)
    assert _header(connect) == "ecdsa-sha2-nistp384 AAAAcolab colab-cli"
    keygen.assert_not_called()
    assert result.stderr == child.stderr == ""


def test_ssh_cmd_uses_the_colab_key(mock_common_state, mocker, isolated_home):
    home = _home(isolated_home, KEY, f"{KEY}.pub", "id_ecdsa.pub", "id_ed25519.pub")
    mocker.patch.object(ssh_module.sys, "platform", "linux")

    result, call, _ = _invoke(mock_common_state, "--", "true")

    key = str(home / ".ssh" / KEY)
    argv = call.call_args.args[0]
    child = shlex.split(argv[argv.index("-o") + 1].removeprefix("ProxyCommand="))
    assert result.exit_code == 0, result.output
    assert "-i" not in argv
    assert _identity_file(argv) == key
    assert ("--identity", key) in zip(child, child[1:])


@pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="requires ssh-keygen")
def test_parallel_first_runs_share_one_real_key(tmp_path):
    home = tmp_path / "race"
    env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home)}
    code = "from colab_cli.commands import ssh; print(ssh._resolve_identity(None))"

    def first_run(_):
        return subprocess.run(
            [sys.executable, "-c", code],
            env=env,
            check=True,
            stdout=subprocess.PIPE,
            text=True,
            timeout=60,
        ).stdout.strip()

    with futures.ThreadPoolExecutor(PARALLEL_RUNS) as pool:
        used = set(pool.map(first_run, range(PARALLEL_RUNS)))

    key = home / ".ssh" / KEY
    assert used == {str(key)}
    assert sorted(p.name for p in key.parent.iterdir()) == [KEY, f"{KEY}.pub"]
    key_type, blob, comment = Path(f"{key}.pub").read_text().split()
    assert (key_type, comment) == ("ecdsa-sha2-nistp384", "colab-cli")
    derived = subprocess.run(
        ["ssh-keygen", "-y", "-f", str(key)], check=True, capture_output=True, text=True
    )
    assert derived.stdout.split()[:2] == [key_type, blob]


@POSIX_ONLY
def test_proxy_mode_generation_keeps_stdout_clean(
    mock_common_state, isolated_home, monkeypatch, tmp_path, capfd
):
    home = _home(isolated_home)
    fake = tmp_path / "bin" / "ssh-keygen"
    fake.parent.mkdir()
    fake.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "from pathlib import Path\n"
        "key = Path(sys.argv[sys.argv.index('-f') + 1])\n"
        "pub = key.with_name(key.name + '.pub')\n"
        "print('keygen-noise')\n"
        "key.write_text('private')\n"
        "pub.write_text('ecdsa-sha2-nistp384 AAAAnoisy colab-cli')\n"
    )
    fake.chmod(0o700)
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")

    result, _, connect = _invoke(mock_common_state, "--proxy-mode")

    assert result.exit_code == 0, result.output
    assert result.stdout == ""
    assert "keygen-noise" not in capfd.readouterr().out
    assert _header(connect) == "ecdsa-sha2-nistp384 AAAAnoisy colab-cli"
    assert result.stderr.count(f"IdentityFile {ssh_module.COLAB_KEY}") == 1
    assert str(home) not in result.stderr


def test_proxy_mode_hints_when_it_reuses_the_colab_key(
    mock_common_state, isolated_home, keygen
):
    _home(isolated_home, KEY, f"{KEY}.pub")

    result, _, _ = _invoke(mock_common_state, "--proxy-mode")

    assert result.exit_code == 0, result.output
    assert _generate_calls(keygen) == []
    assert result.stderr.count("\n") == 1
    assert f"IdentityFile {ssh_module.COLAB_KEY}" in result.stderr
    assert f"--identity {ssh_module.COLAB_KEY} to silence" in result.stderr


def test_proxy_mode_hints_when_another_run_created_the_key(
    mock_common_state, isolated_home, keygen
):
    ssh_dir = _home(isolated_home) / ".ssh"
    _parallel_run_writes(keygen, ssh_dir / KEY, ssh_dir / f"{KEY}.pub")

    result, _, _ = _invoke(mock_common_state, "--proxy-mode")

    assert result.exit_code == 0, result.output
    assert f"using {ssh_module.COLAB_KEY}" in result.stderr


def test_proxy_mode_hints_when_the_key_appears_before_generation(
    mock_common_state, mocker, isolated_home
):
    key = _home(isolated_home, KEY, f"{KEY}.pub") / ".ssh" / KEY
    mocker.patch.object(
        ssh_module,
        "resolve_default_identity",
        autospec=True,
        side_effect=[None, str(key)],
    )

    result, _, _ = _invoke(mock_common_state, "--proxy-mode")

    assert result.exit_code == 0, result.output
    assert f"using {ssh_module.COLAB_KEY}" in result.stderr


def test_proxy_mode_with_explicit_colab_key_prints_no_hint(
    mock_common_state, isolated_home, keygen
):
    key = str(_home(isolated_home, KEY, f"{KEY}.pub") / ".ssh" / KEY)

    result, _, _ = _invoke(mock_common_state, "--proxy-mode", "--identity", key)

    assert result.exit_code == 0, result.output
    assert _generate_calls(keygen) == []
    assert result.stderr == ""
