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

"""Unit tests for `/colab/ssh` bridge in `colab ssh` and `better-colab ssh`."""

from __future__ import annotations

import io
import json
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import typer
from typer.testing import CliRunner

from better_colab import ssh_commands
from better_colab.errors import ExitCode
from colab_cli.cli import app as colab_app
from colab_cli.commands import ssh as colab_ssh
from colab_cli.state import SessionState

runner = CliRunner()

SAMPLE_ED25519_PUB = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl user@host"
)
SAMPLE_ECDSA_PUB = (
    "ecdsa-sha2-nistp256 AAAAE2VjZHNhLXNoYTItbmlzdHAyNTYAAAAIbmlzdHAyNTY= user@host"
)
SAMPLE_RSA_PUB = "ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQC1234567890== user@host"


def _make_better_app() -> typer.Typer:
    cli = typer.Typer()
    ssh_commands.register(cli)
    return cli


# ---------------------------------------------------------------------------
# URL, Headers & Key Discovery
# ---------------------------------------------------------------------------


def test_build_ssh_ws_url_and_headers():
    token = "CANARY-proxy-token-secret-xyz"
    ws_url = colab_ssh.build_ssh_ws_url("https://8080-m-s-abc.prod.colab.dev/")
    assert ws_url == "wss://8080-m-s-abc.prod.colab.dev/colab/ssh"
    assert token not in ws_url

    ws_http = colab_ssh.build_ssh_ws_url("http://127.0.0.1:8080")
    assert ws_http == "ws://127.0.0.1:8080/colab/ssh"

    pubkey = colab_ssh.validate_ssh_public_key(SAMPLE_ED25519_PUB)
    headers = colab_ssh.build_ssh_ws_headers(token, pubkey)
    assert headers["X-Colab-Tunnel"] == "Google"
    assert headers["X-Colab-Runtime-Proxy-Token"] == token
    assert headers["X-Colab-Client-Agent"] == "colab-cli"
    assert headers["X-Colab-Ssh-Pubkey"] == pubkey
    assert "Origin" not in headers
    # Comment stripped so local username@host is not leaked into headers
    assert "user@host" not in headers["X-Colab-Ssh-Pubkey"]


def test_validate_ssh_public_key_rejects_rsa_and_invalid_inputs():
    with pytest.raises(colab_ssh.SshKeyError, match="RSA"):
        colab_ssh.validate_ssh_public_key(SAMPLE_RSA_PUB)

    with pytest.raises(colab_ssh.SshKeyError):
        colab_ssh.validate_ssh_public_key("")

    with pytest.raises(colab_ssh.SshKeyError):
        colab_ssh.validate_ssh_public_key(SAMPLE_ED25519_PUB + "\nX-Injected: 1")

    with pytest.raises(colab_ssh.SshKeyError):
        colab_ssh.validate_ssh_public_key("ssh-dss AAAAB3NzaC1kc3M=")

    assert colab_ssh.validate_ssh_public_key(SAMPLE_ECDSA_PUB).startswith(
        "ecdsa-sha2-nistp256 "
    )


def test_resolve_ssh_key_discovers_default_ed25519(tmp_path, monkeypatch):
    ssh_dir = tmp_path / ".ssh"
    ssh_dir.mkdir()
    priv = ssh_dir / "id_ed25519"
    pub = ssh_dir / "id_ed25519.pub"
    priv.write_text("PRIVATE")
    pub.write_text(SAMPLE_ED25519_PUB + "\n")
    monkeypatch.setenv("HOME", str(tmp_path))

    resolved_pub, resolved_priv = colab_ssh.resolve_ssh_key()
    assert resolved_pub.startswith("ssh-ed25519 ")
    assert resolved_priv == str(priv)


def test_resolve_ssh_key_derives_pubkey_from_private_key_via_ssh_keygen(
    tmp_path, mocker
):
    priv = tmp_path / "custom_key"
    priv.write_text("PRIVATE")
    mock_run = mocker.patch(
        "colab_cli.commands.ssh.subprocess.run",
        return_value=subprocess.CompletedProcess(
            args=["ssh-keygen", "-y", "-f", str(priv)],
            returncode=0,
            stdout=SAMPLE_ED25519_PUB + "\n",
            stderr="",
        ),
    )

    resolved_pub, resolved_priv = colab_ssh.resolve_ssh_key(str(priv))
    assert resolved_pub.startswith("ssh-ed25519 ")
    assert resolved_priv == str(priv)
    mock_run.assert_called_once()
    assert mock_run.call_args.args[0][:3] == ["ssh-keygen", "-y", "-f"]


def test_resolve_ssh_key_rejects_rsa_private_key(tmp_path, mocker):
    priv = tmp_path / "id_rsa"
    priv.write_text("PRIVATE")
    mocker.patch(
        "colab_cli.commands.ssh.subprocess.run",
        return_value=subprocess.CompletedProcess(
            args=["ssh-keygen", "-y", "-f", str(priv)],
            returncode=0,
            stdout=SAMPLE_RSA_PUB + "\n",
            stderr="",
        ),
    )
    with pytest.raises(colab_ssh.SshKeyError, match="RSA"):
        colab_ssh.resolve_ssh_key(str(priv))


# ---------------------------------------------------------------------------
# WebSocket Binary Bridge (`run_ssh_proxy`)
# ---------------------------------------------------------------------------


def test_run_ssh_proxy_bridges_binary_frames_and_suppresses_origin(mocker):
    sent_frames: list[bytes] = []
    recv_queue = [b"SSH-2.0-OpenSSH_9.6\r\n", b"payload-from-vm", b""]

    fake_ws = MagicMock()
    fake_ws.send_binary.side_effect = lambda data: sent_frames.append(data)

    def fake_recv():
        if recv_queue:
            return recv_queue.pop(0)
        return b""

    fake_ws.recv.side_effect = fake_recv
    create_conn = mocker.patch(
        "colab_cli.commands.ssh.websocket.create_connection",
        return_value=fake_ws,
    )

    stdin_buf = io.BytesIO(b"SSH-2.0-client\r\n")
    stdout_buf = io.BytesIO()
    token = "CANARY-proxy-tok-999"
    pubkey = colab_ssh.validate_ssh_public_key(SAMPLE_ED25519_PUB)

    rc = colab_ssh.run_ssh_proxy(
        "https://8080-m-s-test.prod.colab.dev",
        token,
        pubkey,
        stdin=stdin_buf,
        stdout=stdout_buf,
    )

    assert rc == 0
    assert b"SSH-2.0-client\r\n" in b"".join(sent_frames)
    assert stdout_buf.getvalue() == b"SSH-2.0-OpenSSH_9.6\r\npayload-from-vm"

    call = create_conn.call_args
    assert call.args[0] == "wss://8080-m-s-test.prod.colab.dev/colab/ssh"
    assert call.kwargs["suppress_origin"] is True
    assert call.kwargs["header"]["X-Colab-Runtime-Proxy-Token"] == token
    assert call.kwargs["header"]["X-Colab-Tunnel"] == "Google"
    assert call.kwargs["header"]["X-Colab-Ssh-Pubkey"] == pubkey


def test_run_ssh_proxy_error_never_leaks_proxy_token(mocker, capsys):
    token = "CANARY-super-secret-proxy-token-42"
    mocker.patch(
        "colab_cli.commands.ssh.websocket.create_connection",
        side_effect=RuntimeError(f"handshake failed with token {token}"),
    )
    pubkey = colab_ssh.validate_ssh_public_key(SAMPLE_ED25519_PUB)

    rc = colab_ssh.run_ssh_proxy(
        "https://8080-m-s-test.prod.colab.dev",
        token,
        pubkey,
        stdin=io.BytesIO(b""),
        stdout=io.BytesIO(),
    )

    assert rc == 1
    captured = capsys.readouterr()
    assert token not in captured.out
    assert token not in captured.err
    assert captured.out == ""


# ---------------------------------------------------------------------------
# `colab ssh` CLI (interactive, one-shot, proxy-mode)
# ---------------------------------------------------------------------------


def test_colab_ssh_oneshot_invokes_ssh_and_returns_exact_exit_code(
    mock_common_state, mocker, tmp_path
):
    key_pub = tmp_path / "id_ed25519.pub"
    key_priv = tmp_path / "id_ed25519"
    key_pub.write_text(SAMPLE_ED25519_PUB)
    key_priv.write_text("PRIV")

    sess = SessionState(
        name="s1",
        token="CANARY-tok",
        url="https://8080-m-s-1.prod.colab.dev",
        endpoint="m-s-1",
    )
    mock_common_state.resolve_session.return_value = "s1"
    mock_common_state.store.get.return_value = sess
    mocker.patch("colab_cli.commands.ssh.shutil.which", return_value="/usr/bin/ssh")
    mock_run = mocker.patch(
        "colab_cli.commands.ssh.subprocess.run",
        return_value=subprocess.CompletedProcess(args=["ssh"], returncode=7),
    )

    result = runner.invoke(
        colab_app, ["ssh", "-s", "s1", "-i", str(key_pub), "--", "ls", "-la"]
    )
    assert result.exit_code == 7
    cmd = mock_run.call_args.args[0]
    assert cmd[0] == "ssh"
    assert "ControlMaster=no" in cmd
    assert "ControlPath=none" in cmd
    assert "StrictHostKeyChecking=no" in cmd
    assert "UserKnownHostsFile=/dev/null" in cmd
    assert any(arg.startswith("ProxyCommand=") and "--proxy-mode" in arg for arg in cmd)
    assert "cd /content" in cmd[-1]
    assert "ls -la" in cmd[-1]
    assert "CANARY-tok" not in " ".join(cmd)


def test_colab_ssh_interactive_omits_remote_command(
    mock_common_state, mocker, tmp_path
):
    key_pub = tmp_path / "id_ed25519.pub"
    key_pub.write_text(SAMPLE_ED25519_PUB)
    sess = SessionState(
        name="s1",
        token="tok",
        url="https://8080-m-s-1.prod.colab.dev",
        endpoint="m-s-1",
    )
    mock_common_state.resolve_session.return_value = "s1"
    mock_common_state.store.get.return_value = sess
    mocker.patch("colab_cli.commands.ssh.shutil.which", return_value="/usr/bin/ssh")
    mock_run = mocker.patch(
        "colab_cli.commands.ssh.subprocess.run",
        return_value=subprocess.CompletedProcess(args=["ssh"], returncode=0),
    )

    result = runner.invoke(colab_app, ["ssh", "-s", "s1", "-i", str(key_pub)])
    assert result.exit_code == 0, result.output
    cmd = mock_run.call_args.args[0]
    assert cmd[-1] == "root@colab"


def test_colab_ssh_proxy_mode_calls_run_ssh_proxy(mock_common_state, mocker, tmp_path):
    key_pub = tmp_path / "id_ed25519.pub"
    key_pub.write_text(SAMPLE_ED25519_PUB)
    sess = SessionState(
        name="s1",
        token="CANARY-proxy-tok",
        url="https://8080-m-s-1.prod.colab.dev",
        endpoint="m-s-1",
    )
    mock_common_state.store.get.return_value = sess
    mock_proxy = mocker.patch("colab_cli.commands.ssh.run_ssh_proxy", return_value=0)

    result = runner.invoke(
        colab_app, ["ssh", "--proxy-mode", "-s", "s1", "-i", str(key_pub)]
    )
    assert result.exit_code == 0
    assert result.output == ""
    mock_proxy.assert_called_once()
    assert mock_proxy.call_args.args[0] == "https://8080-m-s-1.prod.colab.dev"
    assert mock_proxy.call_args.args[1] == "CANARY-proxy-tok"


# ---------------------------------------------------------------------------
# `better-colab ssh` (`run`, `proxy`, `forward`)
# ---------------------------------------------------------------------------


def test_better_colab_ssh_run_json_captures_bounded_output_and_exit_code(
    mocker, tmp_path
):
    key_pub = tmp_path / "id_ed25519.pub"
    key_pub.write_text(SAMPLE_ED25519_PUB)
    mocker.patch("better_colab.ssh_commands.shutil.which", return_value="/usr/bin/ssh")
    big_stdout = "A" * 2048
    mock_run = mocker.patch(
        "better_colab.ssh_commands.subprocess.run",
        return_value=subprocess.CompletedProcess(
            args=["ssh"],
            returncode=42,
            stdout=big_stdout,
            stderr="minor warning\n",
        ),
    )

    cli = _make_better_app()
    result = runner.invoke(
        cli,
        [
            "ssh",
            "run",
            "gpu1",
            "-i",
            str(key_pub),
            "--max-bytes",
            "512",
            "--format",
            "json",
            "--",
            "python3",
            "-c",
            "print(1)",
        ],
    )
    assert result.exit_code == 42
    payload = json.loads(result.output)
    assert payload["ok"] is True
    res = payload["result"]
    assert res["session"] == "gpu1"
    assert res["exit_code"] == 42
    assert res["stdout_truncated"] is True
    assert len(res["stdout"].encode("utf-8")) <= 512
    assert res["stderr"] == "minor warning\n"
    assert res["stderr_truncated"] is False

    ssh_cmd = mock_run.call_args.args[0]
    assert any("ssh proxy gpu1" in arg for arg in ssh_cmd)


def test_better_colab_ssh_proxy_uses_durable_connection_without_leaking_token(
    mocker, tmp_path
):
    key_pub = tmp_path / "id_ed25519.pub"
    key_pub.write_text(SAMPLE_ED25519_PUB)
    token = "CANARY-durable-proxy-token-xyz"
    fake_client = MagicMock()
    fake_client.__enter__.return_value = fake_client
    fake_client._session_connection.return_value = SimpleNamespace(
        name="gpu1",
        backend_url="https://8080-m-s-dur.prod.colab.dev",
        runtime_token=token,
    )
    mocker.patch(
        "better_colab.ssh_commands._client_from_cli_state",
        return_value=fake_client,
    )
    mock_proxy = mocker.patch(
        "better_colab.ssh_commands.run_ssh_proxy", return_value=0
    )

    cli = _make_better_app()
    result = runner.invoke(cli, ["ssh", "proxy", "gpu1", "-i", str(key_pub)])
    assert result.exit_code == 0
    assert result.output == ""
    assert token not in result.output
    mock_proxy.assert_called_once()
    assert mock_proxy.call_args.args[0] == "https://8080-m-s-dur.prod.colab.dev"
    assert mock_proxy.call_args.args[1] == token


def test_better_colab_ssh_forward_builds_tunnel_and_validates_ports(mocker, tmp_path):
    key_pub = tmp_path / "id_ed25519.pub"
    key_pub.write_text(SAMPLE_ED25519_PUB)
    mocker.patch("better_colab.ssh_commands.shutil.which", return_value="/usr/bin/ssh")
    mock_run = mocker.patch(
        "better_colab.ssh_commands.subprocess.run",
        return_value=subprocess.CompletedProcess(args=["ssh"], returncode=0),
    )

    cli = _make_better_app()
    res = runner.invoke(
        cli, ["ssh", "forward", "gpu1", "6006", "8888", "-i", str(key_pub)]
    )
    assert res.exit_code == 0, res.output
    cmd = mock_run.call_args.args[0]
    assert cmd[0] == "ssh"
    assert "-N" in cmd
    assert "-L" in cmd
    idx = cmd.index("-L")
    assert cmd[idx + 1] == "127.0.0.1:6006:127.0.0.1:8888"
    assert any("ssh proxy gpu1" in arg for arg in cmd)

    # Port bounds validation (1..65535)
    for bad_args in (
        ["ssh", "forward", "gpu1", "0", "8888", "-i", str(key_pub)],
        ["ssh", "forward", "gpu1", "65536", "8888", "-i", str(key_pub)],
        ["ssh", "forward", "gpu1", "6006", "0", "-i", str(key_pub)],
        ["ssh", "forward", "gpu1", "6006", "70000", "-i", str(key_pub)],
    ):
        bad_res = runner.invoke(cli, bad_args)
        assert bad_res.exit_code == int(ExitCode.USAGE)


def test_better_colab_ssh_forward_defaults_remote_port_to_local_port(mocker, tmp_path):
    key_pub = tmp_path / "id_ed25519.pub"
    key_pub.write_text(SAMPLE_ED25519_PUB)
    mocker.patch("better_colab.ssh_commands.shutil.which", return_value="/usr/bin/ssh")
    mock_run = mocker.patch(
        "better_colab.ssh_commands.subprocess.run",
        return_value=subprocess.CompletedProcess(args=["ssh"], returncode=0),
    )

    cli = _make_better_app()
    res = runner.invoke(cli, ["ssh", "forward", "gpu1", "8080", "-i", str(key_pub)])
    assert res.exit_code == 0, res.output
    cmd = mock_run.call_args.args[0]
    idx = cmd.index("-L")
    assert cmd[idx + 1] == "127.0.0.1:8080:127.0.0.1:8080"


def test_better_colab_ssh_run_text_timeout_and_rsa_rejection(mocker, tmp_path):
    key_pub = tmp_path / "id_ed25519.pub"
    key_pub.write_text(SAMPLE_ED25519_PUB)
    rsa_pub = tmp_path / "id_rsa.pub"
    rsa_pub.write_text(SAMPLE_RSA_PUB)
    mocker.patch("better_colab.ssh_commands.shutil.which", return_value="/usr/bin/ssh")

    cli = _make_better_app()

    # RSA key rejected cleanly in JSON mode
    rsa_res = runner.invoke(
        cli,
        ["ssh", "run", "gpu1", "-i", str(rsa_pub), "--format", "json", "--", "ls"],
    )
    assert rsa_res.exit_code == int(ExitCode.USAGE)
    payload = json.loads(rsa_res.output)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "SSH_KEY_INVALID"

    # Timeout returns WAIT_TIMEOUT (124)
    mocker.patch(
        "better_colab.ssh_commands.subprocess.run",
        side_effect=subprocess.TimeoutExpired(cmd=["ssh"], timeout=5.0),
    )
    to_res = runner.invoke(
        cli,
        [
            "ssh",
            "run",
            "gpu1",
            "-i",
            str(key_pub),
            "--timeout",
            "5",
            "--format",
            "json",
            "--",
            "sleep",
            "10",
        ],
    )
    assert to_res.exit_code == int(ExitCode.WAIT_TIMEOUT)
    to_payload = json.loads(to_res.output)
    assert to_payload["error"]["code"] == "SSH_TIMEOUT"

    # Text mode passes stdout and exits 0
    mocker.patch(
        "better_colab.ssh_commands.subprocess.run",
        return_value=subprocess.CompletedProcess(
            args=["ssh"], returncode=0, stdout="hello\n", stderr=""
        ),
    )
    ok_res = runner.invoke(
        cli,
        ["ssh", "run", "gpu1", "-i", str(key_pub), "--", "echo", "hello"],
    )
    assert ok_res.exit_code == 0
    assert ok_res.output == "hello\n"

