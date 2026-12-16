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
import json
import os
from pathlib import Path
import signal
import shutil
import subprocess
import sys
from types import SimpleNamespace
import venv

from keyring.errors import KeyringError
import pytest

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


_LITERAL_SESSION_NAMES = [
    "simple",
    "with space",
    "a'b",
    'a"b',
    "$(echo test)",
    "a;b",
    "a&b",
    "a\\b\\",
    "\u6d4b\u8bd5",
]


@pytest.mark.skipif(sys.platform != "win32", reason="requires CreateProcessW")
@pytest.mark.parametrize("name", _LITERAL_SESSION_NAMES)
@pytest.mark.parametrize("identity", [None, "C:\\SSH keys\\id_ed25519"])
def test_proxy_command_launches_with_literal_arguments(
    tmp_path, windows_python, monkeypatch, name, identity
):
    monkeypatch.setattr(ssh.shutil, "which", lambda _: None)
    # A real child process parses the command using Windows argument rules.
    package = tmp_path / "colab_cli"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "cli.py").write_text(
        "import json, sys; print(json.dumps(sys.argv[1:]))", encoding="utf-8"
    )
    monkeypatch.setattr(ssh.sys, "executable", windows_python)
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


def _git_bash() -> str | None:
    git = shutil.which("git")
    if not git:
        return None
    root = Path(git).resolve().parent.parent
    bash = root / "bin" / "bash.exe"
    return str(bash) if bash.exists() else None


@pytest.mark.skipif(
    sys.platform != "win32" or not _git_bash(), reason="requires Git for Windows"
)
@pytest.mark.parametrize("name", _LITERAL_SESSION_NAMES)
@pytest.mark.parametrize("identity", [None, "C:\\SSH keys\\id_ed25519"])
@pytest.mark.parametrize("python_fixture", ["windows_python", "windows_python_nospace"])
def test_proxy_command_survives_msys_ssh_shell(
    tmp_path, request, monkeypatch, name, identity, python_fixture
):
    """Git for Windows' ssh runs ProxyCommand as `bash -c "exec <cmd>"`.

    POSIX shell quoting is required so paths and arguments containing shell
    metacharacters are passed literally instead of being expanded or split by
    bash.
    """
    msys_bin = tmp_path / "msys_bin"
    msys_bin.mkdir()
    (msys_bin / "ssh.exe").write_bytes(b"")
    (msys_bin / "msys-2.0.dll").write_bytes(b"")
    package = tmp_path / "colab_cli"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "cli.py").write_text(
        "import json, sys; print(json.dumps(sys.argv[1:]))", encoding="utf-8"
    )
    bash = _git_bash()
    monkeypatch.setattr(ssh.shutil, "which", lambda _: str(msys_bin / "ssh.exe"))
    monkeypatch.setattr(ssh.sys, "executable", request.getfixturevalue(python_fixture))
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
    sys.platform != "win32" or not shutil.which("ssh"),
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
    argv_file = tmp_path / "argv.json"
    monkeypatch.setattr(ssh.sys, "executable", windows_python)
    command = ssh._proxy_command(
        SimpleNamespace(name="session with spaces"),
        "C:\\SSH keys\\id_ed25519",
        "interactive",
    )
    env = {**os.environ, "PYTHONPATH": str(tmp_path), "COLAB_TEST_ARGV": str(argv_file)}
    # The stub exits before the handshake; only the actual ProxyCommand launch
    # and its arguments are under test. No network connection is made.
    subprocess.run(
        [
            "ssh",
            "-F",
            os.devnull,
            "-o",
            f"ProxyCommand={command}",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=5",
            "unused-host",
        ],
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


@pytest.mark.parametrize("dll", ["msys-2.0.dll", "cygwin1.dll"])
def test_msys_ssh_proxy_command_uses_posix_quoting(tmp_path, monkeypatch, dll):
    (tmp_path / "ssh.exe").write_bytes(b"")
    (tmp_path / dll).write_bytes(b"")
    monkeypatch.setattr(ssh.sys, "platform", "win32")
    monkeypatch.setattr(ssh.sys, "executable", r"D:\Python with spaces\python.exe")
    monkeypatch.setattr(ssh.shutil, "which", lambda _: str(tmp_path / "ssh.exe"))
    command = ssh._proxy_command(SimpleNamespace(name="$(echo test);a&b"), None, "cmd")
    assert "'$(echo test);a&b'" in command
    assert "'D:/Python with spaces/python.exe'" in command


def test_native_windows_ssh_proxy_command_uses_list2cmdline(tmp_path, monkeypatch):
    (tmp_path / "ssh.exe").write_bytes(b"")
    monkeypatch.setattr(ssh.sys, "platform", "win32")
    monkeypatch.setattr(ssh.sys, "executable", r"D:\Python with spaces\python.exe")
    monkeypatch.setattr(ssh.shutil, "which", lambda _: str(tmp_path / "ssh.exe"))
    command = ssh._proxy_command(SimpleNamespace(name="$(echo test)"), None, "cmd")
    assert '"$(echo test)"' in command
    assert '"D:/Python with spaces/python.exe"' in command


def test_rm_handlers_register_available_signals(mocker):
    register = mocker.patch.object(ssh.signal, "signal")
    ssh._install_rm_signal_handlers(mocker.Mock())
    expected = {
        getattr(signal, name)
        for name in ("SIGHUP", "SIGTERM", "SIGINT")
        if hasattr(signal, name)
    }
    assert {call.args[0] for call in register.call_args_list} == expected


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
