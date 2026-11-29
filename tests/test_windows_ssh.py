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

"""Native Windows regressions for the OpenSSH transport."""

import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock
import venv

from keyring.errors import KeyringError
import pytest
import websocket

from colab_cli.auth import KEYRING_SERVICE_NAME, KEYRING_USERNAME
from colab_cli.commands import ssh


@pytest.fixture(scope="module")
def windows_python(tmp_path_factory):
    path = tmp_path_factory.mktemp("python") / "Python with spaces"
    venv.EnvBuilder().create(path)
    return str(path / "Scripts" / "python.exe")


@pytest.fixture(scope="module")
def windows_python_nospace(tmp_path_factory):
    path = tmp_path_factory.mktemp("python") / "venv"
    venv.EnvBuilder().create(path)
    return str(path / "Scripts" / "python.exe")


def _git_root() -> Path | None:
    git = shutil.which("git")
    if not git:
        return None
    return Path(git).resolve().parent.parent


def _git_bash() -> str | None:
    root = _git_root()
    if root is None:
        return None
    for rel in (("bin", "bash.exe"), ("usr", "bin", "bash.exe")):
        bash = root.joinpath(*rel)
        if bash.exists():
            return str(bash)
    return None


def _msys_ssh() -> str | None:
    root = _git_root()
    if root is None:
        return None
    candidate = root / "usr" / "bin" / "ssh.exe"
    if candidate.exists() and (candidate.parent / "msys-2.0.dll").exists():
        return str(candidate)
    return None


def _native_windows_ssh() -> str | None:
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    candidate = Path(system_root) / "System32" / "OpenSSH" / "ssh.exe"
    if candidate.exists():
        return str(candidate)
    found = shutil.which("ssh")
    if found and not any(
        (Path(found).parent / dll).exists() for dll in ("msys-2.0.dll", "cygwin1.dll")
    ):
        return found
    return None


@pytest.mark.skipif(sys.platform != "win32", reason="requires CreateProcessW")
@pytest.mark.parametrize(
    "name",
    [
        "simple",
        "with space",
        "a'b",
        'a"b',
        "$(echo test)",
        "a;b",
        "a&b",
        "a\\b\\",
        "\u6d4b\u8bd5",
    ],
)
@pytest.mark.parametrize("identity", [None, "C:\\SSH keys\\id_ed25519"])
def test_proxy_command_launches_with_literal_arguments(
    tmp_path, windows_python, monkeypatch, name, identity
):
    package = tmp_path / "colab_cli"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "cli.py").write_text(
        "import json, sys; print(json.dumps(sys.argv[1:]))", encoding="utf-8"
    )
    monkeypatch.setattr(ssh.sys, "executable", windows_python)
    monkeypatch.setattr(ssh.shutil, "which", lambda _: None)
    command = ssh._proxy_command(SimpleNamespace(name=name), identity, "interactive")
    env = {**os.environ, "PYTHONPATH": str(tmp_path)}
    result = subprocess.run(
        command,
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    expected = ["ssh", "--proxy-mode", "-s", name]
    if identity:
        expected.extend(["--identity", identity.replace("\\", "/")])
    expected.extend(["--colab-internal-mode", "interactive"])
    assert json.loads(result.stdout) == expected


@pytest.mark.skipif(
    sys.platform != "win32" or not _git_bash(), reason="requires Git for Windows"
)
@pytest.mark.parametrize("name", ["simple", "with space"])
@pytest.mark.parametrize("identity", [None, "C:\\SSH keys\\id_ed25519"])
@pytest.mark.parametrize("python_fixture", ["windows_python", "windows_python_nospace"])
def test_proxy_command_survives_msys_ssh_shell(
    tmp_path, request, monkeypatch, name, identity, python_fixture
):
    """Git for Windows' ssh runs ProxyCommand as `bash -c "exec <cmd>"`.

    Forward slashes prevent bash from stripping Windows path backslashes even
    under native-style quoting, and MSYS detection switches to POSIX quoting.
    """
    bash = _git_bash()
    package = tmp_path / "colab_cli"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "cli.py").write_text(
        "import json, sys; print(json.dumps(sys.argv[1:]))", encoding="utf-8"
    )
    monkeypatch.setattr(ssh.sys, "executable", request.getfixturevalue(python_fixture))
    monkeypatch.setattr(ssh.shutil, "which", lambda _: None)
    command = ssh._proxy_command(SimpleNamespace(name=name), identity, "cmd")
    env = {**os.environ, "PYTHONPATH": str(tmp_path)}
    result = subprocess.run(
        [bash, "-c", f"exec {command}"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    expected = ["ssh", "--proxy-mode", "-s", name]
    if identity:
        expected.extend(["--identity", identity.replace("\\", "/")])
    expected.extend(["--colab-internal-mode", "cmd"])
    assert json.loads(result.stdout) == expected


@pytest.mark.skipif(
    sys.platform != "win32" or not _git_bash() or not _msys_ssh(),
    reason="requires Git for Windows bash and MSYS ssh",
)
@pytest.mark.parametrize(
    "name",
    [
        "simple",
        "with space",
        "a'b",
        'a"b',
        "$(echo test)",
        "a;b",
        "a&b",
        "a\\b\\",
        "\u6d4b\u8bd5",
    ],
)
@pytest.mark.parametrize("identity", [None, "C:\\SSH keys\\id_ed25519"])
def test_proxy_command_msys_quotes_hostile_session_names(
    tmp_path, windows_python, monkeypatch, name, identity
):
    bash = _git_bash()
    msys_ssh = _msys_ssh()
    package = tmp_path / "colab_cli"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "cli.py").write_text(
        "import json, sys; print(json.dumps(sys.argv[1:]))", encoding="utf-8"
    )
    monkeypatch.setattr(ssh.sys, "executable", windows_python)
    monkeypatch.setattr(ssh.shutil, "which", lambda _: msys_ssh)
    command = ssh._proxy_command(SimpleNamespace(name=name), identity, "cmd")
    env = {**os.environ, "PYTHONPATH": str(tmp_path)}
    result = subprocess.run(
        [bash, "-c", f"exec {command}"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    expected = ["ssh", "--proxy-mode", "-s", name]
    if identity:
        expected.extend(["--identity", identity.replace("\\", "/")])
    expected.extend(["--colab-internal-mode", "cmd"])
    assert json.loads(result.stdout) == expected


@pytest.mark.skipif(
    sys.platform != "win32" or not _native_windows_ssh(),
    reason="requires Windows OpenSSH",
)
def test_windows_openssh_starts_proxy(tmp_path, windows_python, monkeypatch):
    package = tmp_path / "colab_cli"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "cli.py").write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "Path(os.environ['COLAB_TEST_ARGV']).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n",
        encoding="utf-8",
    )
    native_ssh = _native_windows_ssh()
    argv_file = tmp_path / "argv.json"
    monkeypatch.setattr(ssh.sys, "executable", windows_python)
    monkeypatch.setattr(ssh.shutil, "which", lambda _: native_ssh)
    command = ssh._proxy_command(
        SimpleNamespace(name="session with spaces"),
        "C:\\SSH keys\\id_ed25519",
        "interactive",
    )
    env = {**os.environ, "PYTHONPATH": str(tmp_path), "COLAB_TEST_ARGV": str(argv_file)}
    args = ssh._ssh_base_args(command, None)
    args[0] = native_ssh
    args.extend(
        [
            "-F",
            ssh._ssh_null_device(),
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=5",
            "unused-host",
        ]
    )
    subprocess.run(
        args,
        cwd=tmp_path,
        env=env,
        capture_output=True,
        timeout=15,
    )
    assert json.loads(argv_file.read_text(encoding="utf-8")) == [
        "ssh",
        "--proxy-mode",
        "-s",
        "session with spaces",
        "--identity",
        "C:/SSH keys/id_ed25519",
        "--colab-internal-mode",
        "interactive",
    ]


@pytest.mark.skipif(
    sys.platform != "win32" or not _msys_ssh(),
    reason="requires Git for Windows MSYS ssh",
)
def test_msys_openssh_starts_proxy_without_creating_nul(
    tmp_path, windows_python, monkeypatch
):
    package = tmp_path / "colab_cli"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "cli.py").write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "Path(os.environ['COLAB_TEST_ARGV']).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n",
        encoding="utf-8",
    )
    msys_ssh = _msys_ssh()
    argv_file = tmp_path / "argv.json"
    monkeypatch.setattr(ssh.sys, "executable", windows_python)
    monkeypatch.setattr(ssh.shutil, "which", lambda _: msys_ssh)
    command = ssh._proxy_command(
        SimpleNamespace(name="$(echo test) a'b"),
        "C:\\SSH keys\\id_ed25519",
        "interactive",
    )
    env = {**os.environ, "PYTHONPATH": str(tmp_path), "COLAB_TEST_ARGV": str(argv_file)}
    args = ssh._ssh_base_args(command, None)
    args[0] = msys_ssh
    args.extend(
        [
            "-F",
            ssh._ssh_null_device(),
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=5",
            "unused-host",
        ]
    )
    subprocess.run(
        args,
        cwd=tmp_path,
        env=env,
        capture_output=True,
        timeout=15,
    )
    assert json.loads(argv_file.read_text(encoding="utf-8")) == [
        "ssh",
        "--proxy-mode",
        "-s",
        "$(echo test) a'b",
        "--identity",
        "C:/SSH keys/id_ed25519",
        "--colab-internal-mode",
        "interactive",
    ]
    assert not any(p.name.lower() == "nul" for p in tmp_path.iterdir())


def test_rm_handlers_without_sighup(mocker):
    supported = SimpleNamespace(SIGTERM=15, SIGINT=2, signal=mocker.Mock())
    mocker.patch.object(ssh, "signal", supported)
    cleanup = mocker.Mock()
    exit_process = mocker.patch.object(ssh.os, "_exit")

    ssh._install_rm_signal_handlers(cleanup)

    handlers = {call.args[0]: call.args[1] for call in supported.signal.call_args_list}
    assert set(handlers) == {supported.SIGTERM, supported.SIGINT}
    handlers[supported.SIGTERM](supported.SIGTERM, None)
    cleanup.assert_called_once_with()
    exit_process.assert_called_once_with(0)


def test_rm_handlers_registers_sigbreak_when_available(mocker):
    supported = SimpleNamespace(SIGTERM=15, SIGINT=2, SIGBREAK=21, signal=mocker.Mock())
    mocker.patch.object(ssh, "signal", supported)
    cleanup = mocker.Mock()
    exit_process = mocker.patch.object(ssh.os, "_exit")

    ssh._install_rm_signal_handlers(cleanup)

    handlers = {call.args[0]: call.args[1] for call in supported.signal.call_args_list}
    assert set(handlers) == {supported.SIGTERM, supported.SIGINT, supported.SIGBREAK}
    handlers[supported.SIGBREAK](supported.SIGBREAK, None)
    cleanup.assert_called_once_with()
    exit_process.assert_called_once_with(0)


def test_ssh_uses_local_null_device(monkeypatch):
    monkeypatch.setattr(ssh.shutil, "which", lambda _: None)
    args = ssh._ssh_base_args("proxy", None)
    assert f"UserKnownHostsFile={os.devnull}" in args


@pytest.mark.parametrize("dll", ["msys-2.0.dll", "cygwin1.dll"])
def test_msys_ssh_gets_posix_null_device(tmp_path, monkeypatch, dll):
    """Git for Windows' ssh treats `nul` as a regular file and writes the
    host key into `./nul`; it needs `/dev/null` instead."""
    (tmp_path / "ssh.exe").write_bytes(b"")
    (tmp_path / dll).write_bytes(b"")
    monkeypatch.setattr(ssh.sys, "platform", "win32")
    monkeypatch.setattr(ssh.shutil, "which", lambda _: str(tmp_path / "ssh.exe"))
    args = ssh._ssh_base_args("proxy", None)
    assert "UserKnownHostsFile=/dev/null" in args


def test_native_windows_ssh_keeps_nul(tmp_path, monkeypatch):
    (tmp_path / "ssh.exe").write_bytes(b"")
    monkeypatch.setattr(ssh.sys, "platform", "win32")
    monkeypatch.setattr(ssh.os, "devnull", "nul")
    monkeypatch.setattr(ssh.shutil, "which", lambda _: str(tmp_path / "ssh.exe"))
    args = ssh._ssh_base_args("proxy", None)
    assert "UserKnownHostsFile=nul" in args


def test_rm_handlers_register_available_signals(mocker):
    register = mocker.patch.object(ssh.signal, "signal")
    ssh._install_rm_signal_handlers(mocker.Mock())
    expected = {
        getattr(signal, name)
        for name in ("SIGHUP", "SIGTERM", "SIGINT", "SIGBREAK")
        if hasattr(signal, name)
    }
    assert {call.args[0] for call in register.call_args_list} == expected


def test_resolve_pubkey_reads_utf8_comment(tmp_path, monkeypatch):
    utf8_pub = (
        "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIDfake \u65e5\u672c\u8a9e\U0001f680@host"
    )
    explicit = tmp_path / "id_utf8.pub"
    explicit.write_text(utf8_pub + "\n", encoding="utf-8")
    assert ssh._resolve_pubkey(str(explicit)) == utf8_pub

    fake_home = tmp_path / "home"
    ssh_dir = fake_home / ".ssh"
    ssh_dir.mkdir(parents=True)
    (ssh_dir / "id_ed25519.pub").write_text(utf8_pub + "\n", encoding="utf-8")
    monkeypatch.setattr("os.path.expanduser", lambda p: p.replace("~", str(fake_home)))
    assert ssh._resolve_pubkey(None) == utf8_pub


def test_pubkey_from_identity_uses_utf8_encoding(tmp_path, mocker):
    key = tmp_path / "id_test"
    key.write_text("private", encoding="utf-8")
    mock_run = mocker.patch(
        "subprocess.run",
        return_value=MagicMock(stdout="ssh-ed25519 AAAA \u65e5\u672c\u8a9e@host\n"),
    )
    out = ssh._pubkey_from_identity(str(key))
    assert out == "ssh-ed25519 AAAA \u65e5\u672c\u8a9e@host"
    assert mock_run.call_args.kwargs["encoding"] == "utf-8"
    assert mock_run.call_args.kwargs["errors"] == "replace"


@pytest.mark.skipif(sys.platform != "win32", reason="requires msvcrt")
def test_bridge_proxy_mode_sets_binary_stdio_on_windows(mocker):
    import msvcrt

    setmode = mocker.patch.object(msvcrt, "setmode")
    mocker.patch("threading.Thread")
    fake_stdin = MagicMock()
    fake_stdin.buffer.fileno.return_value = 10
    fake_stdout = MagicMock()
    fake_stdout.buffer = io.BytesIO()
    fake_stdout.buffer.fileno = lambda: 11
    mocker.patch("sys.stdin", fake_stdin)
    mocker.patch("sys.stdout", fake_stdout)

    ws = MagicMock()
    ws.recv_data.return_value = (websocket.ABNF.OPCODE_CLOSE, b"")

    assert ssh._bridge_proxy_mode(ws) == 0
    assert setmode.call_args_list == [
        mocker.call(10, os.O_BINARY),
        mocker.call(11, os.O_BINARY),
    ]


@pytest.mark.parametrize(
    ("platform", "expected_hint"),
    [
        ("win32", "Windows OpenSSH Client"),
        ("win32", "Git for Windows"),
        ("linux", "OpenSSH client"),
    ],
)
@pytest.mark.parametrize("mode", ["interactive", "cmd"])
def test_missing_ssh_returns_actionable_error(
    mocker, monkeypatch, capsys, platform, expected_hint, mode
):
    monkeypatch.setattr(ssh.sys, "platform", platform)
    mocker.patch("subprocess.call", side_effect=FileNotFoundError("ssh"))
    session = SimpleNamespace(name="s1")

    if mode == "interactive":
        rc = ssh._run_interactive_ssh(session, None)
    else:
        rc = ssh._run_remote_command(session, None, ["true"])

    assert rc == 2
    err = capsys.readouterr().err
    assert "[colab]" in err
    assert expected_hint in err


def _load_repro_windows_ssh():
    path = (
        Path(__file__).resolve().parents[1]
        / "integration"
        / "repro_windows_ssh"
        / "test.py"
    )
    spec = importlib.util.spec_from_file_location("repro_windows_ssh", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_repro_windows_ssh_uses_ssh_null_device_for_config(monkeypatch, mocker):
    module = _load_repro_windows_ssh()
    monkeypatch.setattr(module.sys, "platform", "win32")
    mocker.patch("keyring.get_password", return_value='{"token": "cached"}')
    mocker.patch.object(module.shutil, "which", return_value="C:/Git/usr/bin/ssh.exe")
    mocker.patch.object(module, "colab")
    mocker.patch.object(module, "_ssh_null_device", return_value="/dev/null")
    mocker.patch.object(module, "_proxy_command", return_value="proxy-cmd")
    mocker.patch.object(
        module,
        "_ssh_base_args",
        return_value=["ssh", "-o", "UserKnownHostsFile=/dev/null"],
    )
    fake_session = SimpleNamespace(name="s", endpoint="ep-1")
    fake_state = MagicMock()
    fake_state.store.get.return_value = fake_session
    fake_state.client.list_assignments.return_value = []
    mocker.patch.object(module, "State", return_value=fake_state)

    captured_ssh_args = []

    def fake_run(args, **kwargs):
        if args[0] == "ssh":
            captured_ssh_args.extend(args)
            return SimpleNamespace(
                stdout="windows-ssh-ok\n",
                stderr="",
                check_returncode=lambda: None,
            )
        return SimpleNamespace(returncode=0)

    mocker.patch.object(module.subprocess, "run", side_effect=fake_run)

    assert module.main() == 0
    f_index = captured_ssh_args.index("-F")
    assert captured_ssh_args[f_index + 1] == "/dev/null"


def test_repro_windows_ssh_skips_on_non_windows(monkeypatch, capsys):
    module = _load_repro_windows_ssh()
    monkeypatch.setattr(module.sys, "platform", "linux")

    assert module.main() == 77
    assert "SKIP: requires native Windows" in capsys.readouterr().out


@pytest.mark.parametrize("token", [None, ""])
def test_repro_windows_ssh_skips_without_keyring_token(
    monkeypatch, mocker, capsys, token
):
    module = _load_repro_windows_ssh()
    monkeypatch.setattr(module.sys, "platform", "win32")
    get_password = mocker.patch("keyring.get_password", return_value=token)
    which = mocker.patch.object(module.shutil, "which")

    assert module.main() == 77
    get_password.assert_called_once_with(KEYRING_SERVICE_NAME, KEYRING_USERNAME)
    which.assert_not_called()
    assert "SKIP: no cached OAuth2 credentials" in capsys.readouterr().out


def test_repro_windows_ssh_skips_on_keyring_error(monkeypatch, mocker, capsys):
    module = _load_repro_windows_ssh()
    monkeypatch.setattr(module.sys, "platform", "win32")
    get_password = mocker.patch(
        "keyring.get_password", side_effect=KeyringError("keyring locked")
    )
    which = mocker.patch.object(module.shutil, "which")

    assert module.main() == 77
    get_password.assert_called_once_with(KEYRING_SERVICE_NAME, KEYRING_USERNAME)
    which.assert_not_called()
    out = capsys.readouterr().out
    assert "SKIP:" in out and "keyring locked" in out


def test_repro_windows_ssh_proceeds_past_credential_check(monkeypatch, mocker, capsys):
    module = _load_repro_windows_ssh()
    monkeypatch.setattr(module.sys, "platform", "win32")
    get_password = mocker.patch(
        "keyring.get_password", return_value='{"token": "cached"}'
    )
    which = mocker.patch.object(module.shutil, "which", return_value=None)
    colab = mocker.patch.object(module, "colab")

    assert module.main() == 77
    get_password.assert_called_once_with(KEYRING_SERVICE_NAME, KEYRING_USERNAME)
    which.assert_called_once_with("ssh")
    colab.assert_not_called()
    assert "Windows OpenSSH Client" in capsys.readouterr().out
