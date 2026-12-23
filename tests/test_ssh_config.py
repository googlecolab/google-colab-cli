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

"""Tests for colab-managed ``~/.ssh/config`` blocks (``colab ssh --config``)."""

import itertools
import os
import pathlib
import re
import shlex
import shutil
import stat
import subprocess
import sys
from unittest.mock import PropertyMock

import pytest
from typer.testing import CliRunner

from colab_cli import auto_update
from colab_cli import cli
from colab_cli import common
from colab_cli import ssh_config
from colab_cli.cli import app
from colab_cli.client import PostAssignmentResponse, RuntimeProxyInfo
from colab_cli.commands import session as session_cmd
from colab_cli.commands import ssh as ssh_module
from colab_cli.common import State

runner = CliRunner()

ARGV = ("/opt/my venv/bin/python", "-m", "colab_cli.cli", "ssh", "-s", "a%hb")
BEGIN = "# BEGIN colab-cli ssh --config colab"
END = "# END colab-cli ssh --config colab"
CONFIG_ARGV = (
    sys.executable,
    "-m",
    "colab_cli.cli",
    "ssh",
    "--proxy-mode",
    "--no-create",
)
REQUIRES_SSH = pytest.mark.skipif(shutil.which("ssh") is None, reason="needs ssh")
POSIX_ONLY = pytest.mark.skipif(os.name != "posix", reason="POSIX only")
NON_ROOT = pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads any file"
)
BASH = shutil.which("bash")


def _value(lines: list[str], keyword: str) -> str:
    prefix = f"  {keyword} "
    [match] = [line.removeprefix(prefix) for line in lines if line.startswith(prefix)]
    return match


def _identity_lines(path: pathlib.Path) -> list[str]:
    return [
        line
        for line in path.read_text().splitlines()
        if line.startswith(("  IdentityFile ", "  IdentitiesOnly "))
    ]


def _proxy_argv(path: pathlib.Path) -> list[str]:
    proxy = _value(path.read_text().splitlines(), "ProxyCommand")
    return shlex.split(proxy.replace("%%", "%"))


def _write_private(path: pathlib.Path, text: str) -> None:
    """Writes with mode 0600, since ssh refuses an included file others can write."""
    path.write_text(text)
    path.chmod(0o600)


def _ssh_resolve(
    path: pathlib.Path, home: pathlib.Path, host: str = "colab", **env: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [shutil.which("ssh"), "-G", "-o", "BatchMode=yes", "-F", str(path), host],
        env={
            "HOME": str(home),
            "PATH": os.defpath,
            "SSH_ASKPASS_REQUIRE": "never",
            **env,
        },
        stdin=subprocess.DEVNULL,
        timeout=15,
        capture_output=True,
        text=True,
    )


def _ssh_options(
    path: pathlib.Path, home: pathlib.Path, host: str = "colab", **env: str
) -> list[str]:
    result = _ssh_resolve(path, home, host=host, **env)
    assert result.returncode == 0, result.stderr
    return result.stdout.splitlines()


def _write_and_update(
    ssh_dir: pathlib.Path, config: str, files: dict[str, str]
) -> tuple[pathlib.Path, bool]:
    for name, text in files.items():
        (ssh_dir / name).write_bytes(text.encode("utf-8"))
    path = ssh_dir / "config"
    path.write_bytes(config.encode("utf-8"))
    block = ssh_config.render_block("colab", ARGV)
    return path, ssh_config.update(path, "colab", block)


def _assert_update_refused(
    ssh_dir: pathlib.Path, config: str, files: dict[str, str], match: str
) -> None:
    for name, text in files.items():
        (ssh_dir / name).write_bytes(text.encode("utf-8"))
    path = ssh_dir / "config"
    before = config.encode("utf-8")
    path.write_bytes(before)
    block = ssh_config.render_block("colab", ARGV)
    with pytest.raises(ssh_config.ConflictError, match=match):
        ssh_config.update(path, "colab", block)
    assert path.read_bytes() == before


@pytest.fixture
def block():
    return ssh_config.render_block("colab", ARGV)


@pytest.fixture
def native_windows_ssh(monkeypatch, tmp_path):
    """Simulates native Win32-OpenSSH on PATH with no MSYS/Cygwin DLLs."""
    win_bin = tmp_path / "win-ssh"
    win_bin.mkdir()
    ssh_exe = win_bin / "ssh.exe"
    ssh_exe.write_bytes(b"")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "devnull", "nul")
    monkeypatch.setattr(ssh_config.shutil, "which", {"ssh": str(ssh_exe)}.get)
    return ssh_exe


@pytest.fixture
def msys_ssh(monkeypatch, tmp_path):
    """Simulates Git-for-Windows MSYS ssh on PATH."""
    msys_bin = tmp_path / "msys-bin"
    msys_bin.mkdir()
    ssh_exe = msys_bin / "ssh.exe"
    ssh_exe.write_bytes(b"")
    (msys_bin / "msys-2.0.dll").write_bytes(b"")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "devnull", "nul")
    monkeypatch.setattr(ssh_config.shutil, "which", {"ssh": str(ssh_exe)}.get)
    return ssh_exe


@pytest.fixture
def ssh_dir(isolated_home):
    """Creates ``~/.ssh/conf.d`` inside ``isolated_home`` and returns ``~/.ssh``."""
    (isolated_home / ".ssh" / "conf.d").mkdir(exist_ok=True)
    return isolated_home / ".ssh"


@pytest.fixture
def home(isolated_home, monkeypatch, mocker, mock_common_state):
    """Returns ``isolated_home`` with ``.ssh`` absent and CLI logging/update stubbed."""
    shutil.rmtree(isolated_home / ".ssh")
    monkeypatch.setattr(cli, "state", mock_common_state)
    mocker.patch.object(cli, "setup_logging", autospec=True)
    mocker.patch.object(auto_update, "run_background_check", autospec=True)
    return isolated_home


def test_render_block_default_block(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")

    rendered = ssh_config.render_block("colab", ARGV)

    assert rendered == [
        BEGIN,
        "Host colab",
        "  ProxyCommand '/opt/my venv/bin/python' -m colab_cli.cli ssh -s a%%hb",
        "  User root",
        "  StrictHostKeyChecking no",
        f"  UserKnownHostsFile {os.devnull}",
        "  ControlMaster no",
        "  ControlPath none",
        "  LogLevel ERROR",
        "  HostName colab",
        "  HostKeyAlias colab",
        "  CanonicalizeHostname no",
        "Host *",
        END,
    ]


def test_render_block_pins_identities_and_escapes_percent(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")

    rendered = ssh_config.render_block(
        "colab", ARGV, ("/keys/my%key", "/keys/second_key")
    )

    assert rendered[-5:] == [
        '  IdentityFile "/keys/my%%key"',
        '  IdentityFile "/keys/second_key"',
        "  IdentitiesOnly yes",
        "Host *",
        END,
    ]


def test_render_block_on_windows(native_windows_ssh):
    argv = [r"C:\Program Files\Python\python.exe", "-m", "colab_cli.cli", "a%h"]

    rendered = ssh_config.render_block("colab", argv, (r"C:\Users\me\.ssh\id_ed25519",))

    assert (
        _value(rendered, "ProxyCommand")
        == r'"C:\Program Files\Python\python.exe" -m colab_cli.cli a%%h'
    )
    assert _value(rendered, "IdentityFile") == '"C:/Users/me/.ssh/id_ed25519"'
    assert "  UserKnownHostsFile nul" in rendered


@pytest.mark.parametrize("dll", ["msys-2.0.dll", "cygwin1.dll"])
def test_render_block_uses_shlex_join_and_dev_null_for_msys_ssh(
    monkeypatch, tmp_path, dll
):
    msys_bin = tmp_path / "msys-bin"
    msys_bin.mkdir()
    ssh_exe = msys_bin / "ssh.exe"
    ssh_exe.write_bytes(b"")
    (msys_bin / dll).write_bytes(b"")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "devnull", "nul")
    monkeypatch.setattr(ssh_config.shutil, "which", {"ssh": str(ssh_exe)}.get)
    argv = [
        "echo",
        r"D:\R&D\x$(echo INJ)\s.json",
        "D:/x`echo INJ3`/s.json",
        "a;echo INJ2",
        "a|cat",
    ]

    rendered = ssh_config.render_block("colab", argv, (r"C:\Users\me\.ssh\id_ed25519",))

    assert (
        _value(rendered, "ProxyCommand")
        == "echo 'D:/R&D/x$(echo INJ)/s.json' 'D:/x`echo INJ3`/s.json' "
        "'a;echo INJ2' 'a|cat'"
    )
    assert _value(rendered, "IdentityFile") == '"C:/Users/me/.ssh/id_ed25519"'
    assert "  UserKnownHostsFile /dev/null" in rendered


@pytest.mark.skipif(BASH is None, reason="needs bash")
def test_render_block_msys_proxy_blocks_bash_injection(msys_ssh):
    argv = [
        "echo",
        r"D:\R&D\x$(echo INJ)\s.json",
        "D:/x`echo INJ3`/s.json",
        "a;echo INJ2",
        "a|cat",
    ]
    rendered = ssh_config.render_block("colab", argv)
    proxy = _value(rendered, "ProxyCommand")

    result = subprocess.run(
        [BASH, "-c", f"exec {proxy}"],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )

    assert (
        result.stdout
        == "D:/R&D/x$(echo INJ)/s.json D:/x`echo INJ3`/s.json a;echo INJ2 a|cat\n"
    )


@pytest.mark.parametrize(
    ("value", "bad"),
    [
        pytest.param("$(echo x)", "$", id="cmd-subst"),
        pytest.param("`id`", "`", id="backtick"),
        pytest.param("R&D", "&", id="ampersand"),
        pytest.param("a;b", ";", id="semicolon"),
        pytest.param("a|b", "|", id="pipe"),
        pytest.param("a<b", "<", id="lt"),
        pytest.param("a>b", ">", id="gt"),
        pytest.param('a"b', '"', id="double-quote"),
        pytest.param("a'b", "'", id="single-quote"),
        pytest.param("a${HOME}b", "${", id="env-var"),
    ],
)
def test_render_block_rejects_win32_values_for_native_openssh(
    native_windows_ssh, value, bad
):
    pattern = (
        rf"{re.escape(repr(value))} cannot be written to ssh_config: "
        rf"it contains {re.escape(repr(bad))}\."
    )
    with pytest.raises(ValueError, match=pattern):
        ssh_config.render_block("colab", ["python.exe", value])


@pytest.mark.parametrize(
    ("value", "bad"),
    [
        pytest.param('a"b', '"', id="double-quote"),
        pytest.param("a'b", "'", id="single-quote"),
        pytest.param("a${HOME}b", "${", id="env-var"),
    ],
)
def test_render_block_rejects_quotes_and_env_for_msys_ssh(msys_ssh, value, bad):
    pattern = (
        rf"{re.escape(repr(value))} cannot be written to ssh_config: "
        rf"it contains {re.escape(repr(bad))}\."
    )
    with pytest.raises(ValueError, match=pattern):
        ssh_config.render_block("colab", ["python.exe", value])


def test_render_block_allows_parens_for_native_windows_openssh(native_windows_ssh):
    argv = ["C:/Program Files (x86)/Python/python.exe", "-m", "colab_cli.cli"]

    rendered = ssh_config.render_block("colab", argv)

    assert (
        _value(rendered, "ProxyCommand")
        == '"C:/Program Files (x86)/Python/python.exe" -m colab_cli.cli'
    )


@pytest.mark.parametrize(
    ("value", "bad"),
    [
        pytest.param('a"b', '"', id="double-quote"),
        pytest.param("a'b", "'", id="single-quote"),
        pytest.param("a${HOME}b", "${", id="env-var"),
        pytest.param("a\nb", "\n", id="lf"),
        pytest.param("a\rb", "\r", id="cr"),
        pytest.param("a\tb", "\t", id="tab"),
        pytest.param("a\x00b", "\x00", id="nul"),
        pytest.param("a\x7fb", "\x7f", id="del"),
        pytest.param("a\\", "\\", id="backslash"),
    ],
)
@pytest.mark.parametrize(
    "place",
    [
        pytest.param(lambda v: (v, ARGV, ()), id="host"),
        pytest.param(lambda v: ("colab", [*ARGV, v], ()), id="argv"),
        pytest.param(lambda v: ("colab", ARGV, (f"/keys/{v}",)), id="identity"),
    ],
)
def test_render_block_rejects_values_that_break_the_config(
    monkeypatch, value, bad, place
):
    monkeypatch.setattr(sys, "platform", "linux")
    args = place(value)
    offending = args[0] if args[0] != "colab" else (args[2][0] if args[2] else value)
    pattern = (
        rf"{re.escape(repr(offending))} cannot be written to ssh_config: "
        rf"it contains {re.escape(repr(bad))}\."
    )
    with pytest.raises(ValueError, match=pattern):
        ssh_config.render_block(*args)


@pytest.mark.parametrize(
    "host",
    [
        pytest.param("a b", id="space"),
        pytest.param("*", id="wildcard"),
        pytest.param("", id="empty"),
    ],
)
def test_render_block_rejects_invalid_host_alias(host):
    with pytest.raises(
        ValueError,
        match=rf"{re.escape(repr(host))} cannot be written to ssh_config: invalid host alias\.",
    ):
        ssh_config.render_block(host, ARGV)


def test_render_block_rejects_empty_identity():
    with pytest.raises(ValueError, match="empty identity path"):
        ssh_config.render_block("colab", ARGV, ("",))


@pytest.mark.parametrize(
    "host",
    [
        pytest.param("colab", id="plain"),
        pytest.param("my-box.2", id="dash-dot-digit"),
        pytest.param("A_b", id="underscore-upper"),
        pytest.param("2box", id="leading-digit"),
        pytest.param("0a", id="leading-zero"),
        pytest.param("a", id="single-char"),
    ],
)
def test_is_valid_host_accepts_plain_aliases(host):
    assert ssh_config.is_valid_host(host)


@pytest.mark.parametrize(
    "host",
    [
        pytest.param("", id="empty"),
        pytest.param("-s", id="leading-dash"),
        pytest.param(".a", id="leading-dot"),
        pytest.param("_a", id="leading-underscore"),
        pytest.param("a b", id="space"),
        pytest.param("a*", id="star"),
        pytest.param("a?", id="question-mark"),
        pytest.param("!a", id="negation"),
        pytest.param("a,b", id="comma"),
        pytest.param("a%h", id="percent"),
        pytest.param("#a", id="hash"),
        pytest.param('"a"', id="quotes"),
        pytest.param("a=b", id="equals"),
        pytest.param("a/b", id="slash"),
        pytest.param("~a", id="tilde"),
        pytest.param("a\\b", id="backslash"),
        pytest.param("a\nb", id="newline"),
        pytest.param("a\n", id="trailing-newline"),
        pytest.param("b\u00f4x", id="non-ascii-letter"),
        pytest.param("caf\u00e9", id="accented"),
        pytest.param("\u0663", id="arabic-digit"),
    ],
)
def test_is_valid_host_rejects_patterns_and_paths(host):
    assert not ssh_config.is_valid_host(host)


def test_merge_inserts_at_top_and_keeps_other_bytes(block):
    head = b"User alice\r\nServerAliveInterval 30\r\n# caf\xe9\r\n\r\n"
    tail = b"Host box\r\n  HostName 10.0.0.1\r\n\r\nHost *\r\n  User bob"
    text = (head + tail).decode("utf-8", "surrogateescape")

    merged = ssh_config.merge(text, "colab", block)

    rendered = "\r\n".join(block).encode() + b"\r\n\r\n"
    assert merged.encode("utf-8", "surrogateescape") == rendered + head + tail


def test_merge_into_empty_config_adds_only_the_block(block):
    merged = ssh_config.merge("", "colab", block)
    assert merged == "\n".join(block) + "\n"


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("User alice", id="no-final-newline"),
        pytest.param("# mine\nUser a\n", id="comment-and-global"),
        pytest.param("Match host x\n  User y\n", id="match"),
    ],
)
def test_merge_puts_a_new_block_at_the_top(block, text):
    merged = ssh_config.merge(text, "colab", block)
    rendered = "\n".join(block)
    assert merged == f"{rendered}\n\n{text}"


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_merge_replaces_in_place(block, newline):
    text = newline.join(["User alice", *block, "Host box", ""])
    changed = ssh_config.render_block("colab", ARGV, ("/keys/id",))

    assert ssh_config.merge(text, "colab", block) == text
    assert ssh_config.merge(text, "colab", changed) == newline.join(
        ["User alice", *changed, "Host box", ""]
    )


@pytest.mark.parametrize(
    ("text", "line"),
    [
        pytest.param("Host colab\n", 1, id="host"),
        pytest.param("  Host colab\n", 1, id="indented"),
        pytest.param("Host colab\r\n", 1, id="crlf"),
        pytest.param("User x\nhost  a colab\n", 2, id="host-list"),
        pytest.param("Host a\tcolab\n", 1, id="host-tab"),
        pytest.param("Host=colab\n", 1, id="host-equals"),
        pytest.param("Host =colab\n", 1, id="host-space-before-equals"),
        pytest.param("Host = colab\n", 1, id="host-spaced-equals"),
        pytest.param("Host 'colab'\n", 1, id="host-single-quoted"),
        pytest.param("User x\nHost='colab'\n", 2, id="host-equals-single-quoted"),
        pytest.param("Host co'l'ab\n", 1, id="host-inner-quotes"),
        pytest.param('Host "co"lab\n', 1, id="host-joined-quotes"),
        pytest.param('Host "x\\\\" colab\n', 1, id="host-escaped-backslash"),
        pytest.param("Host colab\0junk\n", 1, id="host-nul"),
        pytest.param("Host colab #mine\n", 1, id="host-comment"),
        pytest.param('"Host" colab\n', 1, id="quoted-keyword"),
        pytest.param('  "Host" colab\n', 1, id="indented-quoted-keyword"),
        pytest.param('"Host" = colab\n', 1, id="quoted-keyword-spaced-equals"),
        pytest.param(
            f"Host colab\n{BEGIN}\nHost colab\n{END}\n",
            1,
            id="unmanaged-before-managed",
        ),
        pytest.param(
            f"{BEGIN}\nHost colab\n{END}\nUser x\nHost colab\n",
            5,
            id="unmanaged-after-managed",
        ),
    ],
)
def test_merge_refuses_unmanaged_host_line(block, text, line):
    expected = (
        f"line {line} already names colab in a Host line that colab did not write; "
        "change or remove it, or pick another alias."
    )
    with pytest.raises(ssh_config.ConflictError, match=rf"^{re.escape(expected)}$"):
        ssh_config.merge(text, "colab", block)


@pytest.mark.parametrize(
    ("text", "host"),
    [
        pytest.param("Match host colab\n", "colab", id="match-host"),
        pytest.param("Match originalhost colab\n", "colab", id="match-originalhost"),
        pytest.param("Match host a,colab\n", "colab", id="match-host-list"),
        pytest.param("Match Host=Colab\n", "colab", id="match-host-equals-case"),
        pytest.param("Match host colab\n", "Colab", id="match-mixed-case-alias"),
        pytest.param(
            "Match user x exec true host colab\n",
            "colab",
            id="match-with-other-criteria",
        ),
        pytest.param("Match canonical host colab\n", "colab", id="match-canonical"),
        pytest.param(
            "Match !canonical host colab\n", "colab", id="match-negated-canonical"
        ),
        pytest.param("Match final host colab\n", "colab", id="match-final"),
        pytest.param("Match !final host colab\n", "colab", id="match-negated-final"),
        pytest.param('"Match" host colab\n', "colab", id="quoted-match"),
        pytest.param(
            '"match" originalhost colab\n', "colab", id="quoted-match-originalhost"
        ),
    ],
)
def test_merge_refuses_unmanaged_match_line(text, host):
    rendered = ssh_config.render_block(host, ARGV)
    expected = (
        f"line 1 already names {host} in a Match line that colab did not write; "
        "change or remove it, or pick another alias."
    )
    with pytest.raises(ssh_config.ConflictError, match=rf"^{re.escape(expected)}$"):
        ssh_config.merge(text, host, rendered)


@pytest.mark.parametrize(
    ("text", "line", "kind", "marker"),
    [
        pytest.param(
            f"User x\n{BEGIN}\nHost colab\n", 2, "an unpaired", BEGIN, id="begin-only"
        ),
        pytest.param(f"Host x\n{END}\n", 2, "an unpaired", END, id="end-only"),
        pytest.param(f"{END}\n{BEGIN}\n", 1, "an out-of-order", END, id="out-of-order"),
        pytest.param(
            f"{BEGIN}\n{END}\n{BEGIN}\n{END}\n",
            3,
            "a duplicate",
            BEGIN,
            id="duplicate-begin",
        ),
        pytest.param(
            f"{BEGIN}\n{END}\n{END}\n", 3, "a duplicate", END, id="duplicate-end"
        ),
    ],
)
def test_merge_refuses_damaged_markers(block, text, line, kind, marker):
    expected = (
        f"line {line} has {kind} {marker!r}; "
        "delete that block and all of its markers, then retry."
    )
    with pytest.raises(ssh_config.ConflictError, match=rf"^{re.escape(expected)}$"):
        ssh_config.merge(text, "colab", block)


def test_merge_keeps_blocks_of_other_hosts_apart(block):
    other = ssh_config.render_block("other", ARGV)
    changed = ssh_config.render_block("other", ARGV, ("/keys/id",))
    text = "\n\n".join(["\n".join(block), "\n".join(other), "User alice\n"])

    merged = ssh_config.merge(text, "other", changed)

    expected = "\n\n".join(["\n".join(block), "\n".join(changed), "User alice\n"])
    assert merged == expected


@POSIX_ONLY
@REQUIRES_SSH
@pytest.mark.parametrize(
    ("host", "user"),
    [
        pytest.param("colab", "user root", id="managed-wins"),
        pytest.param("other", "user alice", id="other-host"),
    ],
)
def test_merged_block_wins_and_other_hosts_still_parse(tmp_path, block, host, user):
    text = "User alice\n\nHost other\n  HostName 10.0.0.1\n"
    path = tmp_path / "config"
    path.write_text(ssh_config.merge(text, "colab", block))

    resolved = _ssh_options(path, tmp_path, host=host)

    assert user in resolved


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("Host Colab\n", id="other-case"),
        pytest.param("Host !colab\n", id="negated"),
        pytest.param("Host col*\n", id="wildcard"),
        pytest.param("Hostname colab\n", id="hostname"),
        pytest.param("Host colab2\n", id="longer-name"),
        pytest.param("Host 'my colab box'\n", id="quoted-space"),
        pytest.param("Host co\\lab\n", id="backslash"),
        pytest.param("Host a\\ colab\n", id="escaped-space"),
        pytest.param('Host "a\\" colab"\n', id="escaped-quote"),
        pytest.param("Host x # colab\n", id="comment"),
        pytest.param('"Host"=colab\n', id="quoted-keyword-no-space-before-equals"),
        pytest.param("'Host' colab\n", id="single-quoted-keyword"),
        pytest.param("Match host colab2\n", id="match-other-host"),
        pytest.param("Match !host colab\n", id="match-negated"),
    ],
)
def test_merge_allows_hosts_that_do_not_name_the_alias(block, text):
    assert BEGIN in ssh_config.merge(text, "colab", block)


def test_read_and_write_keep_every_byte(tmp_path):
    path = tmp_path / "config"
    raw = b"# caf\xe9\r\nHost box\r\n"
    path.write_bytes(raw)

    text = ssh_config.read(path)
    ssh_config.write(path, text)

    assert path.read_bytes() == raw


@POSIX_ONLY
def test_write_creates_private_file_and_dir(tmp_path):
    path = tmp_path / "home" / ".ssh" / "config"
    ssh_config.write(path, "Host x\n")
    assert path.read_text() == "Host x\n"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


@POSIX_ONLY
def test_write_keeps_existing_mode(tmp_path):
    path = tmp_path / "config"
    path.write_bytes(b"old")
    path.chmod(0o640)

    ssh_config.write(path, "Host x\n")

    assert path.read_bytes() == b"Host x\n"
    assert stat.S_IMODE(path.stat().st_mode) == 0o640


@POSIX_ONLY
def test_write_through_symlink(tmp_path):
    target = tmp_path / "dotfiles" / "ssh_config"
    target.parent.mkdir()
    target.write_bytes(b"old")
    target.chmod(0o640)
    link = tmp_path / "config"
    link.symlink_to(target)

    ssh_config.write(link, "Host x\n")

    assert link.is_symlink()
    assert target.read_bytes() == b"Host x\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o640


@POSIX_ONLY
def test_write_through_dangling_symlink(tmp_path):
    target = tmp_path / "dotfiles" / "ssh_config"
    link = tmp_path / "config"
    link.symlink_to(target)

    ssh_config.write(link, "Host x\n")

    assert link.is_symlink()
    assert target.read_bytes() == b"Host x\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_read_missing_file_is_empty(tmp_path):
    assert ssh_config.read(tmp_path / "missing") == ""


def test_write_skips_chmod_on_windows(tmp_path, monkeypatch, mocker):
    chmod = mocker.patch.object(os, "chmod", autospec=True)
    monkeypatch.setattr(sys, "platform", "win32")
    path = tmp_path / ".ssh" / "config"

    ssh_config.write(path, "Host a\n")
    ssh_config.write(path, "Host b\n")

    assert path.read_text() == "Host b\n"
    chmod.assert_not_called()


def test_update_writes_once_then_is_a_no_op(tmp_path, block):
    path = tmp_path / ".ssh" / "config"
    assert ssh_config.update(path, "colab", block) is True
    before = path.read_bytes()
    os.utime(path, ns=(10**18, 10**18))

    assert ssh_config.update(path, "colab", block) is False
    assert path.read_bytes() == before
    assert path.stat().st_mtime_ns == 10**18


def test_update_ignores_self_include(ssh_dir, block):
    path = ssh_dir / "config"
    path.write_text("Include config\n")

    assert ssh_config.update(path, "colab", block) is True
    assert ssh_config.update(path, "colab", block) is False


@pytest.mark.parametrize(
    ("config", "files", "filename", "line", "keyword"),
    [
        pytest.param(
            "Include {ssh}/conf.d/*.conf\nHost box\n",
            {"conf.d/a.conf": "Host other\n", "conf.d/work.conf": "Host colab\n"},
            "work.conf",
            1,
            "Host",
            id="glob",
        ),
        pytest.param(
            "Include {ssh}/conf.d/*.conf\nHost box\n",
            {"conf.d/work.conf": "User x\nHost 'colab'\n"},
            "work.conf",
            2,
            "Host",
            id="quoted",
        ),
        pytest.param(
            "Include conf.d/work.conf\n",
            {"conf.d/work.conf": "Match host colab\n"},
            "work.conf",
            1,
            "Match",
            id="relative",
        ),
        pytest.param(
            "Include ~/.ssh/conf.d/work.conf\n",
            {"conf.d/work.conf": "Host colab\n"},
            "work.conf",
            1,
            "Host",
            id="tilde",
        ),
        pytest.param(
            '"Include" conf.d/work.conf\n',
            {"conf.d/work.conf": "Host colab\n"},
            "work.conf",
            1,
            "Host",
            id="quoted-keyword",
        ),
        pytest.param(
            "Include\tconf.d/work.conf\n",
            {"conf.d/work.conf": "Host colab\n"},
            "work.conf",
            1,
            "Host",
            id="tab-separator",
        ),
        pytest.param(
            "Include conf.d/a.conf conf.d/work.conf\n",
            {"conf.d/a.conf": "Host other\n", "conf.d/work.conf": "Host colab\n"},
            "work.conf",
            1,
            "Host",
            id="multi-arg",
        ),
        pytest.param(
            "Host other\n  Include conf.d/work.conf\n",
            {"conf.d/work.conf": "Host colab\n"},
            "work.conf",
            1,
            "Host",
            id="indented-under-host",
        ),
        pytest.param(
            "Include conf.d/work.conf\r\n",
            {"conf.d/work.conf": "Host colab\r\n"},
            "work.conf",
            1,
            "Host",
            id="crlf",
        ),
        pytest.param(
            "Include conf.d/outer.conf\r\n",
            {
                "conf.d/outer.conf": "Include conf.d/work.conf\r\n",
                "conf.d/work.conf": "Host colab\r\n",
            },
            "work.conf",
            1,
            "Host",
            id="nested-crlf",
        ),
        pytest.param(
            "Include ${XDIR}/work.conf\n",
            {"conf.d/work.conf": "Host colab\n"},
            "work.conf",
            1,
            "Host",
            id="variable",
        ),
        pytest.param(
            "Include conf.d/%i.conf\n",
            {"conf.d/a.conf": "Host other\n", "conf.d/anyone.conf": "Host colab\n"},
            "anyone.conf",
            1,
            "Host",
            id="percent-i",
        ),
        pytest.param(
            "Include conf.d/%L.conf\n",
            {"conf.d/anyone.conf": "Host colab\n"},
            "anyone.conf",
            1,
            "Host",
            id="percent-L-upper",
        ),
        pytest.param(
            "Include conf.d/%l.conf\n",
            {"conf.d/anyone.conf": "Host colab\n"},
            "anyone.conf",
            1,
            "Host",
            id="percent-l-lower",
        ),
        pytest.param(
            "Include conf.d/%p.conf\n",
            {"conf.d/anyone.conf": "Host colab\n"},
            "anyone.conf",
            1,
            "Host",
            id="percent-p",
        ),
        pytest.param(
            "Include conf.d/%r.conf\n",
            {"conf.d/anyone.conf": "Host colab\n"},
            "anyone.conf",
            1,
            "Host",
            id="percent-r",
        ),
        pytest.param(
            "Include conf.d/%u.conf\n",
            {"conf.d/anyone.conf": "Host colab\n"},
            "anyone.conf",
            1,
            "Host",
            id="percent-u",
        ),
        pytest.param(
            "Include conf.d/%j.conf\n",
            {"conf.d/.conf": "Host colab\n"},
            ".conf",
            1,
            "Host",
            id="percent-j-empty",
        ),
        pytest.param(
            "Include conf.d/100%%.conf\n",
            {"conf.d/100%.conf": "Host colab\n"},
            "100%.conf",
            1,
            "Host",
            id="double-percent",
        ),
        pytest.param(
            "Include %d/.ssh/conf.d/work.conf\n",
            {"conf.d/work.conf": "Host colab\n"},
            "work.conf",
            1,
            "Host",
            id="home-dir",
        ),
    ],
)
def test_update_refuses_an_included_host_of_the_same_name(
    ssh_dir, monkeypatch, config, files, filename, line, keyword
):
    monkeypatch.setenv("XDIR", str(ssh_dir / "conf.d"))
    match = (
        rf"{re.escape(filename)} line {line} already names colab in a "
        rf"{keyword} line that colab did not write;"
    )
    _assert_update_refused(ssh_dir, config.replace("{ssh}", str(ssh_dir)), files, match)


@POSIX_ONLY
@pytest.mark.parametrize(
    ("include", "files", "filename"),
    [
        pytest.param(
            'Include "conf.d/my\\ work.conf"\n',
            {"conf.d/my work.conf": "Host colab\n"},
            "my work.conf",
            id="quoted-escaped-space",
        ),
        pytest.param(
            "Include conf.d/my\\ work.conf\n",
            {"conf.d/my work.conf": "Host colab\n"},
            "my work.conf",
            id="unquoted-escaped-space",
        ),
        pytest.param(
            "Include conf.d/a\\*b.conf\n",
            {"conf.d/a*b.conf": "Host colab\n", "conf.d/aXb.conf": "Host other\n"},
            "a*b.conf",
            id="escaped-star",
        ),
    ],
)
def test_update_refuses_posix_glob_backslash_escaped_include(
    ssh_dir, include, files, filename
):
    match = rf"{re.escape(filename)} line 1 already names colab in a Host line"
    _assert_update_refused(ssh_dir, include, files, match)


@pytest.mark.parametrize(
    ("config", "files", "where_prefix", "filename"),
    [
        pytest.param(
            "Include conf.d/%h.conf\n",
            {"conf.d/colab.conf": "Host colab\n"},
            "line 1",
            "colab.conf",
            id="percent-h-host-line",
        ),
        pytest.param(
            "Include conf.d/%h.conf\n",
            {"conf.d/colab.conf": "HostName box\n"},
            "line 1",
            "colab.conf",
            id="percent-h",
        ),
        pytest.param(
            "Include conf.d/%n.conf\n",
            {"conf.d/colab.conf": "HostName box\n"},
            "line 1",
            "colab.conf",
            id="percent-n",
        ),
        pytest.param(
            "Include conf.d/%k.conf\n",
            {"conf.d/colab.conf": "HostName box\n"},
            "line 1",
            "colab.conf",
            id="percent-k",
        ),
        pytest.param(
            "Include conf.d/%C.conf\n",
            {"conf.d/anyone.conf": "HostName box\n"},
            "line 1",
            "anyone.conf",
            id="percent-C",
        ),
        pytest.param(
            "Include conf.d/%h-%p.conf\n",
            {"conf.d/colab-22.conf": "HostName box\n"},
            "line 1",
            "colab-22.conf",
            id="percent-h-then-percent-p",
        ),
        pytest.param(
            "Include conf.d/*.conf\nInclude conf.d/%h.conf\n",
            {"conf.d/colab.conf": "HostName box\n"},
            "line 2",
            "colab.conf",
            id="after-a-glob-read-it",
        ),
        pytest.param(
            "Include conf.d/outer.conf\n",
            {
                "conf.d/outer.conf": "Include conf.d/%h.conf\n",
                "conf.d/colab.conf": "HostName box\n",
            },
            r"outer\.conf line 1",
            "colab.conf",
            id="nested",
        ),
    ],
)
def test_update_refuses_per_host_include(
    ssh_dir, config, files, where_prefix, filename
):
    match = (
        rf"{where_prefix} includes .*{re.escape(filename)}, which ssh may read only "
        r"for colab; change that Include, or pick another alias if it uses %h, %n or %k\."
    )
    _assert_update_refused(ssh_dir, config, files, match)


@pytest.mark.parametrize(
    ("include", "files"),
    [
        pytest.param(
            "Include conf.d/work.conf",
            {"conf.d/work.conf": "Host colab2\n"},
            id="other-host",
        ),
        pytest.param("Include conf.d/missing.conf", {}, id="missing"),
        pytest.param("Include conf.d", {}, id="directory"),
        pytest.param(
            "Include conf.d/%h.conf",
            {"conf.d/other.conf": "Host colab\n"},
            id="other-host-file",
        ),
        pytest.param(
            "Include conf.d/${UNSET_VAR}work.conf",
            {"conf.d/work.conf": "Host colab\n"},
            id="unset-variable",
        ),
        pytest.param(
            "Include conf.d/${PERCENT_H}.conf",
            {"conf.d/colab.conf": "Host colab\n"},
            id="env-var-not-rescanned",
        ),
        pytest.param(
            "Include conf.d/${XDIR",
            {"conf.d/${XDIR": "Host colab\n"},
            id="unclosed-variable",
        ),
        pytest.param(
            "Include conf.d/${}work.conf",
            {"conf.d/work.conf": "Host colab\n"},
            id="empty-variable",
        ),
        pytest.param(
            "Include conf.d/%z.conf",
            {"conf.d/%z.conf": "Host colab\n"},
            id="unknown-token",
        ),
        pytest.param(
            "Include conf.d/work.conf%",
            {"conf.d/work.conf%": "Host colab\n"},
            id="trailing-percent",
        ),
    ],
)
def test_update_allows_an_include_that_cannot_affect_the_alias(
    ssh_dir, monkeypatch, include, files
):
    monkeypatch.delenv("UNSET_VAR", raising=False)
    monkeypatch.setenv("PERCENT_H", "%h")

    path, wrote = _write_and_update(ssh_dir, f"{include}\n", files)

    assert wrote is True
    assert path.read_text().endswith(f"\n{include}\n")


def test_update_reads_each_included_file_once(ssh_dir, monkeypatch):
    (ssh_dir / "conf.d" / "a.conf").write_text("Include conf.d/b.conf\n")
    (ssh_dir / "conf.d" / "b.conf").write_text("Include conf.d/a.conf\n")
    path = ssh_dir / "config"
    path.write_text("Include conf.d/a.conf conf.d/a.conf\n")
    real_read = ssh_config.read
    reads: list[pathlib.Path] = []

    def tracking_read(target: pathlib.Path) -> str:
        assert target not in reads, f"read {target} more than once"
        reads.append(target)
        return real_read(target)

    monkeypatch.setattr(ssh_config, "read", tracking_read)
    assert ssh_config.update(path, "colab", ssh_config.render_block("colab", ARGV))
    assert len(reads) == 3


@POSIX_ONLY
@NON_ROOT
def test_update_skips_an_unreadable_included_file(ssh_dir):
    included = ssh_dir / "conf.d" / "work.conf"
    included.write_text("Host colab\n")
    included.chmod(0o000)

    _, wrote = _write_and_update(ssh_dir, "Include conf.d/work.conf\n", {})

    assert wrote is True


def _make_include_chain(ssh_dir: pathlib.Path, depth: int) -> pathlib.Path:
    chain = [ssh_dir / "conf.d" / f"level{n}.conf" for n in range(1, depth + 1)]
    for parent, child in itertools.pairwise(chain):
        parent.write_text(f"Include {child}\n")
    chain[-1].write_text("Host colab\n")
    path = ssh_dir / "config"
    path.write_text(f"Include {chain[0]}\n")
    return path


def test_update_follows_includes_sixteen_levels_deep(ssh_dir, block):
    path = _make_include_chain(ssh_dir, 16)
    with pytest.raises(
        ssh_config.ConflictError, match=r"level16\.conf line 1 already names colab"
    ):
        ssh_config.update(path, "colab", block)


def test_update_stops_following_includes_past_sixteen_levels(ssh_dir, block):
    path = _make_include_chain(ssh_dir, 17)
    assert ssh_config.update(path, "colab", block) is True


def test_update_skips_empty_variable_when_empty_env_is_set(ssh_dir, monkeypatch):
    monkeypatch.setattr(os, "environ", {**os.environ, "": "X"})

    _, wrote = _write_and_update(
        ssh_dir,
        "Include conf.d/${}work.conf\n",
        {"conf.d/Xwork.conf": "Host colab\n"},
    )

    assert wrote is True


def test_update_skips_unclosed_variable_when_empty_env_is_set(ssh_dir):
    path = ssh_dir / "config"
    path.write_text("Include conf.d/${\n")
    script = (
        "import os, pathlib, sys; "
        "from colab_cli import ssh_config; "
        "os.environ = {**os.environ, '': 'X'}; "
        "path = pathlib.Path(sys.argv[1]); "
        "block = ssh_config.render_block('colab', ['python']); "
        "assert ssh_config.update(path, 'colab', block) is True"
    )
    subprocess.run(
        [sys.executable, "-c", script, str(path)],
        env={
            **os.environ,
            "HOME": str(ssh_dir.parent),
            "USERPROFILE": str(ssh_dir.parent),
        },
        timeout=5,
        check=True,
    )


def test_update_allows_a_per_host_include_of_a_directory(ssh_dir, block):
    (ssh_dir / "colab").mkdir()
    path = ssh_dir / "config"
    path.write_text("Include %h\n")

    assert ssh_config.update(path, "colab", block) is True


@POSIX_ONLY
@pytest.mark.parametrize("pattern", ["conf.d/*.conf", "conf.d/%h.conf"])
def test_update_skips_an_included_fifo(ssh_dir, monkeypatch, block, pattern):
    fifo = ssh_dir / "conf.d" / "colab.conf"
    os.mkfifo(fifo)
    real_read = ssh_config.read

    def read_unless_fifo(target: pathlib.Path) -> str:
        assert target != fifo, "read the FIFO"
        return real_read(target)

    monkeypatch.setattr(ssh_config, "read", read_unless_fifo)
    path = ssh_dir / "config"
    path.write_text(f"Include {pattern}\n")

    assert ssh_config.update(path, "colab", block) is True


@pytest.fixture(scope="session")
def needs_include_tokens(tmp_path_factory):
    """Skips the test if the host OpenSSH does not expand Include tokens."""
    tmp = tmp_path_factory.mktemp("ssh-tokens")
    _write_private(tmp / "colab.conf", "HostName box\n")
    config = tmp / "config"
    config.write_text(f"Include {tmp}/%h.conf\n")
    result = _ssh_resolve(config, tmp)
    if result.returncode != 0:
        pytest.fail(f"ssh -G failed: {result.stderr}")
    if "hostname box" not in result.stdout.splitlines():
        pytest.skip("this ssh does not expand Include tokens")


@REQUIRES_SSH
@POSIX_ONLY
@pytest.mark.usefixtures("needs_include_tokens")
@pytest.mark.parametrize(
    ("include", "text"),
    [
        pytest.param("Include {ssh}/conf.d/%h.conf", "HostName box\n", id="percent-h"),
        pytest.param("Include {ssh}/conf.d/%n.conf", "HostName box\n", id="percent-n"),
        pytest.param("Include {ssh}/conf.d/%k.conf", "HostName box\n", id="percent-k"),
        pytest.param(
            "Include ${XDIR}/colab.conf",
            "Host colab\n  HostName box\n",
            id="variable",
        ),
    ],
)
def test_ssh_reads_an_include_that_update_refuses(
    ssh_dir, monkeypatch, block, include, text
):
    monkeypatch.setenv("XDIR", str(ssh_dir / "conf.d"))
    _write_private(ssh_dir / "conf.d" / "colab.conf", text)
    include_line = include.replace("{ssh}", str(ssh_dir))
    path = ssh_dir / "config"
    path.write_text(f"{include_line}\n")

    resolved = _ssh_options(path, ssh_dir.parent, XDIR=os.environ["XDIR"])

    assert "hostname box" in resolved
    with pytest.raises(ssh_config.ConflictError, match=r"colab\.conf"):
        ssh_config.update(path, "colab", block)


@REQUIRES_SSH
@POSIX_ONLY
def test_ssh_skips_an_unset_variable_include_that_update_allows(
    ssh_dir, monkeypatch, block
):
    monkeypatch.delenv("UNSET_VAR", raising=False)
    _write_private(ssh_dir / "conf.d" / "colab.conf", "Host colab\n  HostName box\n")
    path = ssh_dir / "config"
    path.write_text(f"Include {ssh_dir}/conf.d/${{UNSET_VAR}}colab.conf\n")

    resolved = _ssh_options(path, ssh_dir.parent)

    assert "hostname colab" in resolved
    assert ssh_config.update(path, "colab", block) is True


@REQUIRES_SSH
@POSIX_ONLY
@pytest.mark.usefixtures("needs_include_tokens")
def test_ssh_rejects_a_config_with_an_unknown_include_token(ssh_dir, block):
    _write_private(ssh_dir / "conf.d" / "%z.conf", "Host colab\n")
    path = ssh_dir / "config"
    path.write_text(f"Include {ssh_dir}/conf.d/%z.conf\n")

    result = _ssh_resolve(path, ssh_dir.parent)

    assert result.returncode == 255
    assert "unknown key %z" in result.stderr
    assert ssh_config.update(path, "colab", block) is True


@REQUIRES_SSH
@POSIX_ONLY
@pytest.mark.usefixtures("needs_include_tokens")
def test_pinned_hostname_keeps_percent_h_on_the_alias(ssh_dir, block):
    hosts = ssh_dir / "hosts"
    hosts.mkdir()
    _write_private(hosts / "colab.corp.example.conf", "ForwardAgent yes\n")
    catch_all = f"Host *\n  HostName %h.corp.example\n  Include {hosts}/%h.conf\n"
    path = ssh_dir / "config"
    path.write_text(ssh_config.merge(catch_all, "colab", block))

    resolved = _ssh_options(path, ssh_dir.parent)

    assert "hostname colab" in resolved
    assert "forwardagent no" in resolved


@POSIX_ONLY
@pytest.mark.parametrize(
    "error",
    [
        pytest.param(OSError("disk full"), id="oserror"),
        pytest.param(KeyboardInterrupt(), id="keyboard-interrupt"),
    ],
)
def test_write_failure_leaves_file_unchanged(tmp_path, mocker, error):
    path = tmp_path / "ssh" / "config"
    path.parent.mkdir()
    path.write_bytes(b"Host x\n")
    path.chmod(0o640)

    def fail_replace(src, dst):
        assert os.path.dirname(src) == os.path.dirname(dst)
        raise error

    mocker.patch.object(os, "replace", autospec=True, side_effect=fail_replace)
    with pytest.raises(type(error)):
        ssh_config.write(path, "Host y\n")

    assert path.read_bytes() == b"Host x\n"
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert [p.name for p in path.parent.iterdir()] == ["config"]


@pytest.mark.skipif(
    sys.platform != "win32" or shutil.which("ssh") is None or ssh_config.is_msys_ssh(),
    reason="requires native Windows OpenSSH",
)
def test_written_block_parses_with_windows_openssh(tmp_path):
    argv = [r"C:\Program Files\Python\python.exe", "-m", "colab_cli.cli", "a%h"]
    rendered = ssh_config.render_block("colab", argv, (r"C:\SSH keys\id_ed25519",))
    path = tmp_path / "config"
    ssh_config.update(path, "colab", rendered)

    resolved = subprocess.run(
        ["ssh", "-F", str(path), "-o", "BatchMode=yes", "-G", "colab"],
        env={
            **{k: v for k, v in os.environ.items() if k != "SSH_ASKPASS"},
            "SSH_ASKPASS_REQUIRE": "never",
        },
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    ).stdout.splitlines()

    assert (
        'proxycommand "C:\\Program Files\\Python\\python.exe" -m colab_cli.cli a%%h'
        in resolved
    )
    assert "user root" in resolved
    assert "userknownhostsfile nul" in resolved
    assert "identitiesonly yes" in resolved
    files = [
        line.removeprefix("identityfile ").replace("\\", "/").lower()
        for line in resolved
        if line.startswith("identityfile ")
    ]
    assert files == ["c:/ssh keys/id_ed25519"]


@POSIX_ONLY
def test_config_writes_host_block(home):
    result = runner.invoke(app, ["ssh", "--config", "colab"])

    assert result.exit_code == 0, result.output
    assert "It connects to session colab" in result.stdout
    assert "The host never creates a runtime." in result.stdout
    path = home / ".ssh" / "config"
    text = path.read_text()
    assert text.count(BEGIN) == 1
    assert [p.name for p in path.parent.iterdir()] == ["config"]
    assert _proxy_argv(path) == [*CONFIG_ARGV, "-s", "colab"]
    ssh_dir = home / ".ssh"
    assert _identity_lines(path) == [
        f'  IdentityFile "{ssh_dir / "colab_cli_ecdsa"}"',
        f'  IdentityFile "{ssh_dir / "id_ecdsa"}"',
        f'  IdentityFile "{ssh_dir / "id_ed25519"}"',
        "  IdentitiesOnly yes",
    ]


@POSIX_ONLY
def test_config_rerun_reports_up_to_date(home):
    first = runner.invoke(app, ["ssh", "--config", "colab"])
    assert first.exit_code == 0, first.output

    rerun = runner.invoke(app, ["ssh", "--config", "colab"])

    path = home / ".ssh" / "config"
    assert rerun.exit_code == 0, rerun.output
    assert f"Host colab in {path} is already up to date." in rerun.stdout


@POSIX_ONLY
@REQUIRES_SSH
def test_config_block_resolves_with_ssh(home):
    result = runner.invoke(app, ["ssh", "--config", "colab"])
    assert result.exit_code == 0, result.output

    resolved = _ssh_options(home / ".ssh" / "config", home)

    expected = {
        f"proxycommand {shlex.join(CONFIG_ARGV)} -s colab",
        "user root",
        "stricthostkeychecking false",
        f"userknownhostsfile {os.devnull}",
        "loglevel ERROR",
        "identitiesonly yes",
    }
    assert expected <= set(resolved)
    files = [
        line.removeprefix("identityfile ")
        for line in resolved
        if line.startswith("identityfile ")
    ]
    assert files == [
        str(home / ".ssh" / "colab_cli_ecdsa"),
        str(home / ".ssh" / "id_ecdsa"),
        str(home / ".ssh" / "id_ed25519"),
    ]


@POSIX_ONLY
@REQUIRES_SSH
def test_config_default_identities_survive_post_config_keys_and_host_star(home):
    ssh_dir = home / ".ssh"
    ssh_dir.mkdir(mode=0o700)
    config_path = ssh_dir / "config"
    work_key = ssh_dir / "work"
    config_path.write_text(f"Host *\n  IdentityFile {work_key}\n  IdentitiesOnly yes\n")

    result = runner.invoke(app, ["ssh", "--config", "colab"])
    assert result.exit_code == 0, result.output
    (ssh_dir / "id_ed25519").write_text("private")
    (ssh_dir / "id_ed25519.pub").write_text("ssh-ed25519 AAAAtest u@h\n")

    colab_opts = _ssh_options(config_path, home, host="colab")
    other_opts = _ssh_options(config_path, home, host="other")

    colab_files = [
        line.removeprefix("identityfile ")
        for line in colab_opts
        if line.startswith("identityfile ")
    ]
    assert colab_files[:3] == [
        str(ssh_dir / "colab_cli_ecdsa"),
        str(ssh_dir / "id_ecdsa"),
        str(ssh_dir / "id_ed25519"),
    ]
    assert "identitiesonly yes" in colab_opts
    other_files = [
        line.removeprefix("identityfile ")
        for line in other_opts
        if line.startswith("identityfile ")
    ]
    assert other_files == [str(work_key)]


@POSIX_ONLY
@REQUIRES_SSH
def test_config_host_ignores_controlmaster_for_all_hosts(home):
    ssh_dir = home / ".ssh"
    ssh_dir.mkdir(mode=0o700)
    config_path = ssh_dir / "config"
    config_path.write_text(
        "Host *\n"
        "  ControlMaster auto\n"
        "  ControlPath ~/.ssh/cm-%C\n"
        "  ControlPersist 10m\n"
    )

    result = runner.invoke(app, ["ssh", "--config", "work", "-s", "A"])
    assert result.exit_code == 0, result.output

    resolved = _ssh_options(config_path, home, host="work")
    assert f"proxycommand {shlex.join(CONFIG_ARGV)} -s A" in resolved
    assert "controlmaster false" in resolved
    assert not any(
        line.startswith("controlpath ") and line != "controlpath none"
        for line in resolved
    )

    other_resolved = _ssh_options(config_path, home, host="other")
    assert "controlmaster auto" in other_resolved
    assert any(
        line.startswith("controlpath ") and "cm-" in line for line in other_resolved
    )


@POSIX_ONLY
def test_config_proxy_command_runs_without_path(home):
    result = runner.invoke(app, ["ssh", "--config", "colab"])
    assert result.exit_code == 0, result.output
    settings = home / ".config" / "colab-cli" / "settings.json"
    settings.write_text('{"enable_update_check": false}')
    proxy = _value(
        (home / ".ssh" / "config").read_text().splitlines(), "ProxyCommand"
    ).replace("%%", "%")

    shell = subprocess.run(
        ["/bin/sh", "-c", f"{proxy} --help"],
        env={"HOME": str(home)},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert shell.returncode == 0, shell.stderr
    assert "proxy-mode" in shell.stdout


@POSIX_ONLY
@pytest.mark.parametrize(
    ("files", "given", "forwarded", "pinned"),
    [
        pytest.param({"id_test": "priv"}, "id_test", "id_test", "id_test", id="priv"),
        pytest.param(
            {"id_pubtest": "priv", "id_pubtest.pub": "ssh-ed25519 AAAA u@h\n"},
            "id_pubtest.pub",
            "id_pubtest.pub",
            "id_pubtest",
            id="pub-with-private",
        ),
        pytest.param(
            {"id_pubtest.pub": "ssh-ed25519 AAAA u@h\n"},
            "id_pubtest.pub",
            "id_pubtest.pub",
            "id_pubtest.pub",
            id="pub-only",
        ),
        pytest.param(
            {"agent.key.pub": "ssh-ed25519 AAAA u@h\n"},
            "agent.key",
            "agent.key.pub",
            "agent.key.pub",
            id="dotted-stem-pub-only",
        ),
    ],
)
def test_config_pins_given_identity(home, files, given, forwarded, pinned):
    key_dir = home / "keys"
    key_dir.mkdir()
    for name, content in files.items():
        (key_dir / name).write_text(content)

    result = runner.invoke(
        app, ["ssh", "--config", "h", "-s", "w", "-i", str(key_dir / given)]
    )

    assert result.exit_code == 0, result.output
    assert "Wrote Host h to" in result.stdout
    assert "It connects to session w; create it with `colab new -s w`" in result.stdout
    path = home / ".ssh" / "config"
    assert _proxy_argv(path) == [
        *CONFIG_ARGV,
        "-s",
        "w",
        "--identity",
        str(key_dir / forwarded),
    ]
    assert _identity_lines(path) == [
        f'  IdentityFile "{key_dir / pinned}"',
        "  IdentitiesOnly yes",
    ]


@POSIX_ONLY
@pytest.mark.parametrize("given", ["id", "~/id"], ids=["relative", "tilde"])
def test_config_writes_absolute_identity_paths(home, monkeypatch, given):
    key = home / "id"
    key.write_text("private")
    monkeypatch.chdir(home)

    result = runner.invoke(app, ["ssh", "--config", "h", "-i", given])

    assert result.exit_code == 0, result.output
    path = home / ".ssh" / "config"
    assert _proxy_argv(path)[-2:] == ["--identity", str(key)]
    assert _identity_lines(path) == [
        f'  IdentityFile "{key}"',
        "  IdentitiesOnly yes",
    ]


@POSIX_ONLY
def test_config_pins_colab_key_when_it_exists(home):
    ssh_dir = home / ".ssh"
    ssh_dir.mkdir()
    (ssh_dir / "colab_cli_ecdsa").write_text("private")
    (ssh_dir / "colab_cli_ecdsa.pub").write_text("ecdsa-sha2-nistp384 AAAA u@h\n")

    result = runner.invoke(app, ["ssh", "--config", "colab"])

    assert result.exit_code == 0, result.output
    key = ssh_dir / "colab_cli_ecdsa"
    path = ssh_dir / "config"
    assert _proxy_argv(path) == [*CONFIG_ARGV, "-s", "colab", "--identity", str(key)]
    assert _identity_lines(path) == [
        f'  IdentityFile "{key}"',
        "  IdentitiesOnly yes",
    ]


@POSIX_ONLY
@pytest.mark.parametrize(
    "keys",
    [
        pytest.param([], id="no-key"),
        pytest.param(["id_ecdsa.pub"], id="agent-ecdsa-key"),
        pytest.param(["id_ed25519.pub"], id="agent-ed25519-key"),
    ],
)
def test_config_writes_default_identity_candidates_without_colab_key(home, keys):
    ssh_dir = home / ".ssh"
    ssh_dir.mkdir()
    for name in keys:
        (ssh_dir / name).write_text("key")

    result = runner.invoke(app, ["ssh", "--config", "colab"])

    assert result.exit_code == 0, result.output
    path = ssh_dir / "config"
    assert _proxy_argv(path) == [*CONFIG_ARGV, "-s", "colab"]
    assert _identity_lines(path) == [
        f'  IdentityFile "{ssh_dir / "colab_cli_ecdsa"}"',
        f'  IdentityFile "{ssh_dir / "id_ecdsa"}"',
        f'  IdentityFile "{ssh_dir / "id_ed25519"}"',
        "  IdentitiesOnly yes",
    ]
    assert sorted(p.name for p in ssh_dir.iterdir()) == sorted([*keys, "config"])


@POSIX_ONLY
def test_config_keeps_global_options(home, monkeypatch):
    monkeypatch.chdir(home)
    global_args = ["--auth", "adc", "--config", "rel/sessions.json"]

    result = runner.invoke(app, [*global_args, "ssh", "--config", "h"])

    assert result.exit_code == 0, result.output
    sessions = str(home / "rel" / "sessions.json")
    assert _proxy_argv(home / ".ssh" / "config") == [
        sys.executable,
        "-m",
        "colab_cli.cli",
        "--auth",
        "adc",
        "--config",
        sessions,
        "ssh",
        "--proxy-mode",
        "--no-create",
        "-s",
        "h",
    ]
    assert f"`colab --auth adc --config {sessions} new -s h`" in result.stdout


@POSIX_ONLY
def test_config_does_not_expand_tilde_in_sessions_path(home, monkeypatch):
    monkeypatch.chdir(home)

    result = runner.invoke(app, ["--config", "~/alt.json", "ssh", "--config", "h"])

    assert result.exit_code == 0, result.output
    argv = _proxy_argv(home / ".ssh" / "config")
    assert argv[argv.index("--config") + 1] == str(home / "~" / "alt.json")


@POSIX_ONLY
@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(["--config", "a\nb", "ssh", "--config", "h"], id="sessions-path"),
        pytest.param(["ssh", "--config", "h", "-i", "a\nb"], id="identity-path"),
    ],
)
def test_config_refuses_paths_that_break_the_config(home, monkeypatch, argv):
    monkeypatch.chdir(home)
    (home / "a\nb").write_text("key")

    result = runner.invoke(app, argv)

    assert result.exit_code == 2, result.output
    assert "cannot be written to ssh_config" in result.stderr
    assert not (home / ".ssh").exists()


def test_config_refuses_unmanaged_host(home):
    path = home / ".ssh" / "config"
    path.parent.mkdir()
    seed = b"Host colab\n  User me\n"
    path.write_bytes(seed)

    result = runner.invoke(app, ["ssh", "--config", "colab"])

    assert result.exit_code == 2, result.output
    assert str(path) in result.stderr
    assert "colab did not write" in result.stderr
    assert path.read_bytes() == seed


@pytest.mark.parametrize(
    ("args", "message"),
    [
        pytest.param(
            ["--config", ""], "--config takes a plain host alias", id="empty-host"
        ),
        pytest.param(
            ["--config", "a b"], "--config takes a plain host alias", id="bad-host"
        ),
        pytest.param(
            ["--config", "--rm"], "--config takes a plain host alias", id="dash-host"
        ),
        pytest.param(
            ["--config", "h", "-s", ""],
            "-s takes a plain session name",
            id="empty-session",
        ),
        pytest.param(
            ["--config", "h", "-s", "a\nb"],
            "-s takes a plain session name",
            id="session-newline",
        ),
        pytest.param(
            ["--config", "h", "-s", "a\\"],
            "-s takes a plain session name",
            id="session-backslash",
        ),
        pytest.param(
            ["--config", "h", "-s", 'a"'],
            "-s takes a plain session name",
            id="session-quote",
        ),
        pytest.param(["--config", "h", "--rm"], "cannot be used with --rm", id="rm"),
        pytest.param(
            ["--config", "h", "--force"], "cannot be used with --force", id="force"
        ),
        pytest.param(
            ["--config", "h", "--proxy-mode"],
            "cannot be used with --proxy-mode",
            id="proxy-mode",
        ),
        pytest.param(
            ["--config", "h", "--gpu", "T4"],
            "pass them to `colab new -s h`, not to --config",
            id="gpu",
        ),
        pytest.param(
            ["--config", "h", "--tpu", "v5e1"],
            "pass them to `colab new -s h`, not to --config",
            id="tpu",
        ),
        pytest.param(
            ["--config", "h", "--high-mem"],
            "pass them to `colab new -s h`, not to --config",
            id="high-mem",
        ),
        pytest.param(
            ["--config", "h", "-i", "no-such-key"], "file not found", id="no-key"
        ),
        pytest.param(
            ["--config", "h", "-i", ""],
            "--identity: the path is empty.",
            id="empty-key",
        ),
        pytest.param(
            ["--config", "h", "--", "true"], "cannot be used with -- CMD", id="command"
        ),
    ],
)
def test_config_refuses_bad_arguments(home, monkeypatch, args, message):
    monkeypatch.chdir(home)

    result = runner.invoke(app, ["ssh", *args])

    assert result.exit_code == 2, result.output
    assert message in result.stderr
    assert not (home / ".ssh").exists()


@pytest.mark.parametrize(
    ("rel_path", "msg"),
    [
        pytest.param(".", "is a directory.", id="directory"),
        pytest.param(
            "empty.pub",
            "the public key is blank and there is no private key.",
            id="blank-pub",
        ),
        pytest.param("id.pub", "file not found.", id="double-pub"),
    ],
)
def test_config_refuses_directory_blank_pub_and_double_pub_identity(
    home, rel_path, msg
):
    (home / "empty.pub").write_text(" \n")
    (home / "id.pub.pub").write_text("ssh-ed25519 AAAA u@h\n")
    target = home if rel_path == "." else home / rel_path

    result = runner.invoke(app, ["ssh", "--config", "h", "-i", str(target)])

    assert result.exit_code == 2, result.output
    assert msg in result.stderr
    assert not (home / ".ssh").exists()


def test_config_refuses_non_utf8_pub_identity(home):
    bad_pub = home / "bad.pub"
    bad_pub.write_bytes(b"\xff\xfe\xfd")

    result = runner.invoke(app, ["ssh", "--config", "h", "-i", str(bad_pub)])

    assert result.exit_code == 2, result.output
    assert "not valid UTF-8" in result.stderr
    assert not (home / ".ssh").exists()


@POSIX_ONLY
@NON_ROOT
def test_config_refuses_unreadable_pub_identity(home):
    locked_pub = home / "locked.pub"
    locked_pub.write_text("ssh-ed25519 AAAA u@h\n")
    locked_pub.chmod(0o000)
    try:
        result = runner.invoke(app, ["ssh", "--config", "h", "-i", str(locked_pub)])
    finally:
        locked_pub.chmod(0o600)

    assert result.exit_code == 2, result.output
    assert str(locked_pub) in result.stderr
    assert not (home / ".ssh").exists()


@POSIX_ONLY
def test_config_refuses_fifo_identity(home):
    fifo = home / "fifo_key"
    os.mkfifo(fifo)

    result = runner.invoke(app, ["ssh", "--config", "h", "-i", str(fifo)])

    assert result.exit_code == 2, result.output
    assert "not a regular file." in result.stderr
    assert not (home / ".ssh").exists()


@pytest.mark.usefixtures("home")
def test_config_never_touches_a_runtime(mocker, mock_common_state):
    forbidden = AssertionError("must not be called")
    new = mocker.patch.object(session_cmd, "new", autospec=True, side_effect=forbidden)
    call = mocker.patch.object(subprocess, "call", autospec=True, side_effect=forbidden)
    run = mocker.patch.object(subprocess, "run", autospec=True, side_effect=forbidden)
    client = PropertyMock(side_effect=AssertionError("must not be touched"))
    type(mock_common_state).client = client

    result = runner.invoke(app, ["ssh", "--config", "colab", "-s", "work"])

    assert result.exit_code == 0, result.output
    assert "It connects to session work" in result.stdout
    new.assert_not_called()
    call.assert_not_called()
    run.assert_not_called()
    assert client.call_count == 0
    assert mock_common_state.method_calls == []


@pytest.mark.parametrize(
    ("rel_path", "global_args"),
    [
        pytest.param(".config/colab-cli/sessions.json", [], id="default"),
        pytest.param("alt.json", ["--config", "alt.json"], id="global-config"),
    ],
)
def test_config_message_for_an_existing_session(
    home, monkeypatch, rel_path, global_args
):
    monkeypatch.chdir(home)
    sessions = home / rel_path
    sessions.write_text('{"colab": {}}')

    result = runner.invoke(app, [*global_args, "ssh", "--config", "colab"])

    assert result.exit_code == 0, result.output
    assert "It connects to the existing session colab." in result.stdout
    assert "colab new" not in result.stdout


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("null", id="null"),
        pytest.param("3", id="number"),
        pytest.param('"colab"', id="string"),
        pytest.param('["colab"]', id="list"),
        pytest.param('{"colab": ', id="not-json"),
        pytest.param('{"other": {}}', id="other-session"),
    ],
)
def test_config_treats_an_unusable_sessions_file_as_no_session(home, text):
    sessions = home / ".config" / "colab-cli" / "sessions.json"
    sessions.write_text(text)

    result = runner.invoke(app, ["ssh", "--config", "colab"])

    assert result.exit_code == 0, result.output
    assert "`colab new -s colab`" in result.stdout


def test_config_treats_an_unreadable_sessions_file_as_no_session(home):
    sessions = home / ".config" / "colab-cli" / "sessions.json"
    sessions.mkdir()

    result = runner.invoke(app, ["ssh", "--config", "colab"])

    assert result.exit_code == 0, result.output
    assert "`colab new -s colab`" in result.stdout


def test_config_does_not_create_a_missing_sessions_dir(home, monkeypatch):
    monkeypatch.chdir(home)
    state = State()
    monkeypatch.setattr(common, "state", state)
    monkeypatch.setattr(cli, "state", state)

    result = runner.invoke(app, ["--config", "rel/s.json", "ssh", "--config", "h"])

    assert result.exit_code == 0, result.output
    sessions = ssh_module.ssh_path_arg(str(home / "rel" / "s.json"))
    assert f"`colab --config {sessions} new -s h`" in result.stdout
    assert (home / ".ssh" / "config").exists()
    assert not (home / "rel").exists()
    assert not list(home.rglob("*.lock"))


@pytest.mark.usefixtures("home")
def test_config_message_command_creates_the_session(mock_common_state):
    written = runner.invoke(app, ["ssh", "--config", "colab"])
    assert written.exit_code == 0, written.output
    match = re.search(r"`colab (new -s [^`]+)`", written.stdout)
    assert match is not None, written.stdout
    assignment = PostAssignmentResponse.model_construct(
        endpoint="e1",
        runtime_proxy_info=RuntimeProxyInfo(
            token="t1", tokenExpiresInSeconds=3600, url="https://u1"
        ),
    )
    mock_common_state.client.assign.return_value = assignment

    result = runner.invoke(app, [*shlex.split(match.group(1)), "--gpu", "T4"])

    assert result.exit_code == 0, result.output
    mock_common_state.client.assign.assert_called_once()
    mock_common_state.store.add.assert_called_once()
    created = mock_common_state.store.add.call_args.args[0]
    assert (created.name, created.accelerator) == ("colab", "T4")


def test_config_prints_block_when_write_fails(home):
    (home / ".ssh").write_text("")

    result = runner.invoke(app, ["ssh", "--config", "colab"])

    assert result.exit_code == 1
    assert result.stdout == ""
    printed = result.stderr.splitlines()
    assert "could not update" in printed[0]
    assert "Add this block at the top of it yourself:" in printed[0]
    assert (printed[1], printed[-1]) == (BEGIN, END)
    assert "Host colab" in printed
