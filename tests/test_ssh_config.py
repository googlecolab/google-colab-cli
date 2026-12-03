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

import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
from unittest.mock import PropertyMock

from colab_cli import ssh_config
from colab_cli.cli import app
from colab_cli.client import PostAssignmentResponse, RuntimeProxyInfo
from colab_cli.common import State
from colab_cli.commands import ssh as ssh_module
import pytest
from typer.testing import CliRunner

runner = CliRunner()

ARGV = ["/opt/my venv/bin/python", "-m", "colab_cli.cli", "ssh", "-s", "a%hb"]
BEGIN = "# BEGIN colab-cli ssh --config colab"
END = "# END colab-cli ssh --config colab"
CONFIG_ARGV = [
    sys.executable,
    "-m",
    "colab_cli.cli",
    "ssh",
    "--proxy-mode",
    "--no-create",
]
requires_ssh = pytest.mark.skipif(shutil.which("ssh") is None, reason="needs ssh")
posix_only = pytest.mark.skipif(os.name != "posix", reason="POSIX only")


def _value(lines: list[str], keyword: str) -> str:
    prefix = f"  {keyword} "
    return next(line[len(prefix) :] for line in lines if line.startswith(prefix))


def test_render_block_quotes_argv_and_escapes_percent(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")

    block = ssh_config.render_block("colab", ARGV, None)

    proxy = _value(block, "ProxyCommand")
    assert "a%%hb" in proxy
    assert shlex.split(proxy.replace("%%", "%")) == ARGV
    assert block[:2] == [BEGIN, "Host colab"]
    assert block[-2:] == ["Host *", END]
    for line in [
        "  User root",
        "  StrictHostKeyChecking no",
        "  LogLevel ERROR",
        "  ControlMaster no",
        "  ControlPath none",
    ]:
        assert line in block
    assert f"  UserKnownHostsFile {os.devnull}" in block
    for word in [
        "ControlPersist",
        "Identit",
        "RemoteCommand",
        "RequestTTY",
        "ConnectTimeout",
    ]:
        assert not any(word in line for line in block)


def test_render_block_pins_identity_and_escapes_percent(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    block = ssh_config.render_block("colab", ARGV, "/keys/my%key")
    assert block[-4:] == [
        '  IdentityFile "/keys/my%%key"',
        "  IdentitiesOnly yes",
        "Host *",
        END,
    ]


def test_render_block_on_windows(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "devnull", "nul")
    monkeypatch.setattr(ssh_config.shutil, "which", lambda _: None)
    argv = [r"C:\Program Files\Python\python.exe", "-m", "colab_cli.cli"]

    block = ssh_config.render_block("colab", argv, r"C:\Users\me\.ssh\id_ed25519")

    assert _value(block, "ProxyCommand") == subprocess.list2cmdline(argv)
    assert _value(block, "ProxyCommand").startswith('"C:\\Program Files\\')
    assert _value(block, "IdentityFile") == '"C:/Users/me/.ssh/id_ed25519"'
    assert "  UserKnownHostsFile nul" in block


def test_render_block_uses_dev_null_for_msys_ssh_on_windows(monkeypatch, tmp_path):
    msys_bin = tmp_path / "msys-bin"
    msys_bin.mkdir()
    ssh_exe = msys_bin / "ssh.exe"
    ssh_exe.write_text("")
    (msys_bin / "msys-2.0.dll").write_text("")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "devnull", "nul")
    monkeypatch.setattr(ssh_config.shutil, "which", lambda cmd: str(ssh_exe))

    block = ssh_config.render_block("colab", ["C:/Python/python.exe"], None)

    assert "  UserKnownHostsFile /dev/null" in block


def test_render_block_uses_shlex_join_for_msys_ssh_and_blocks_bash_injection(
    monkeypatch, tmp_path
):
    bash = shutil.which("bash")
    msys_bin = tmp_path / "msys-bin"
    msys_bin.mkdir()
    ssh_exe = msys_bin / "ssh.exe"
    ssh_exe.write_text("")
    (msys_bin / "msys-2.0.dll").write_text("")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "devnull", "nul")
    monkeypatch.setattr(ssh_config.shutil, "which", lambda cmd: str(ssh_exe))

    argv = [
        "echo",
        r"D:\R&D\x$(echo INJ)\s.json",
        "D:/x`echo INJ3`/s.json",
        "a;echo INJ2",
        "a|cat",
    ]
    block = ssh_config.render_block("colab", argv, None)

    normalized = [a.replace("\\", "/") for a in argv]
    proxy = _value(block, "ProxyCommand")
    assert proxy == shlex.join(normalized)
    assert "  UserKnownHostsFile /dev/null" in block
    if bash:
        result = subprocess.run(
            [bash, "-c", f"exec {proxy}"],
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        assert result.stdout.strip() == " ".join(normalized[1:])


@pytest.mark.parametrize(
    "value",
    ["$(echo x)", "`id`", "R&D", "a;b", "a|b", "a<b", "a>b"],
    ids=[
        "cmd-subst",
        "backtick",
        "ampersand",
        "semicolon",
        "pipe",
        "lt",
        "gt",
    ],
)
def test_render_block_rejects_win32_shell_metacharacters_for_native_openssh(
    monkeypatch, value
):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ssh_config.shutil, "which", lambda _: None)
    with pytest.raises(ValueError, match="cannot be written to ssh_config"):
        ssh_config.render_block("colab", ["python.exe", value], None)


def test_render_block_allows_parens_for_native_windows_openssh(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "devnull", "nul")
    monkeypatch.setattr(ssh_config.shutil, "which", lambda _: None)
    argv = ["C:/Program Files (x86)/Python/python.exe", "-m", "colab_cli.cli"]

    block = ssh_config.render_block("colab", argv, None)

    assert _value(block, "ProxyCommand") == subprocess.list2cmdline(argv)


@pytest.mark.parametrize(
    "value",
    ['a"b', "a'b", "a${HOME}b", "a\nb", "a\rb", "a\x7fb", "a\\"],
    ids=["double-quote", "single-quote", "env-var", "lf", "cr", "del", "backslash"],
)
@pytest.mark.parametrize(
    "place",
    [
        pytest.param(lambda v: (v, ARGV, None), id="host"),
        pytest.param(lambda v: ("colab", [*ARGV, v], None), id="argv"),
        pytest.param(lambda v: ("colab", ARGV, f"/keys/{v}"), id="identity"),
    ],
)
def test_render_block_rejects_values_that_break_the_config(monkeypatch, value, place):
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(ValueError, match="cannot be written to ssh_config"):
        ssh_config.render_block(*place(value))


@pytest.mark.parametrize(
    "host",
    [
        pytest.param("colab", id="plain"),
        pytest.param("my-box.2", id="dash-dot-digit"),
        pytest.param("A_b", id="underscore-upper"),
    ],
)
def test_is_valid_host_accepts_plain_aliases(host):
    assert ssh_config.is_valid_host(host)


@pytest.mark.parametrize(
    "host",
    [
        pytest.param("", id="empty"),
        pytest.param("-s", id="leading-dash"),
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
    ],
)
def test_is_valid_host_rejects_patterns_and_paths(host):
    assert not ssh_config.is_valid_host(host)


def test_merge_inserts_at_top_and_keeps_other_bytes():
    head = b"User alice\r\nServerAliveInterval 30\r\n# caf\xe9\r\n\r\n"
    tail = b"Host box\r\n  HostName 10.0.0.1\r\n\r\nHost *\r\n  User bob"
    text = (head + tail).decode("utf-8", "surrogateescape")
    block = ssh_config.render_block("colab", ARGV, None)

    merged = ssh_config.merge(text, "colab", block)

    rendered = "\r\n".join(block).encode() + b"\r\n\r\n"
    assert merged.encode("utf-8", "surrogateescape") == rendered + head + tail


@pytest.mark.parametrize(
    "text",
    ["", "User alice", "# mine\nUser a\n", "Match host x\n  User y\n"],
    ids=["empty", "no-final-newline", "comment-and-global", "match"],
)
def test_merge_puts_a_new_block_at_the_top(text):
    block = ssh_config.render_block("colab", ARGV, None)
    merged = ssh_config.merge(text, "colab", block)
    rendered = "\n".join(block)
    assert merged == (f"{rendered}\n\n{text}" if text else f"{rendered}\n")


def test_merge_is_idempotent_and_replaces_in_place():
    text = "User alice\n\nMatch host x\n  User y\n"
    block = ssh_config.render_block("colab", ARGV, None)
    merged = ssh_config.merge(text, "colab", block)
    rendered = "\n".join(block)
    assert merged == f"{rendered}\n\n{text}"
    assert ssh_config.merge(merged, "colab", block) == merged

    changed = ssh_config.render_block("colab", ARGV, "/keys/id")
    remerged = ssh_config.merge(merged, "colab", changed)
    assert remerged == merged.replace("\n".join(block), "\n".join(changed))
    assert remerged.count(BEGIN) == 1


@pytest.mark.parametrize(
    ("text", "line"),
    [
        pytest.param("Host colab\n", 1, id="host"),
        pytest.param("User x\nhost  a colab\n", 2, id="host-list"),
        pytest.param("Host=colab\n", 1, id="host-equals"),
        pytest.param("Host = colab\n", 1, id="host-spaced-equals"),
        pytest.param("Host 'colab'\n", 1, id="host-single-quoted"),
        pytest.param("User x\nHost='colab'\n", 2, id="host-equals-single-quoted"),
        pytest.param("Host co'l'ab\n", 1, id="host-inner-quotes"),
        pytest.param('Host "co"lab\n', 1, id="host-joined-quotes"),
        pytest.param("Host colab\0junk\n", 1, id="host-nul"),
        pytest.param("Host colab #mine\n", 1, id="host-comment"),
        pytest.param("Match host colab\n", 1, id="match-host"),
        pytest.param("Match originalhost colab\n", 1, id="match-originalhost"),
        pytest.param("Match host a,colab\n", 1, id="match-host-list"),
        pytest.param("Match Host=Colab\n", 1, id="match-host-equals-case"),
        pytest.param(
            "Match user x exec true host colab\n", 1, id="match-with-other-criteria"
        ),
        pytest.param(f"User x\n{BEGIN}\nHost colab\n", 2, id="begin-without-end"),
        pytest.param(f"Host x\n{END}\n", 2, id="end-without-begin"),
        pytest.param(f"{END}\n{BEGIN}\n", 1, id="end-before-begin"),
        pytest.param(f"{BEGIN}\n{END}\n{BEGIN}\n{END}\n", 3, id="duplicate-blocks"),
        pytest.param(f"{BEGIN}\n{END}\n{END}\n", 3, id="duplicate-end"),
        pytest.param(
            f"{BEGIN}\nHost colab\n{END}\nUser x\nHost colab\n",
            5,
            id="managed-and-unmanaged",
        ),
    ],
)
def test_merge_refuses_to_touch_user_content(text, line):
    block = ssh_config.render_block("colab", ARGV, None)
    with pytest.raises(ssh_config.ConflictError, match=rf"\bline {line}\b"):
        ssh_config.merge(text, "colab", block)


def test_merge_keeps_blocks_of_other_hosts_apart():
    text = "User alice\n"
    other = ssh_config.render_block("other", ARGV, None)
    changed = ssh_config.render_block("other", ARGV, "/keys/id")
    block = ssh_config.render_block("colab", ARGV, None)

    merged = ssh_config.merge(ssh_config.merge(text, "other", other), "colab", block)
    merged = ssh_config.merge(merged, "other", changed)

    expected = "\n\n".join(["\n".join(block), "\n".join(changed), text])
    assert merged == expected


@requires_ssh
@pytest.mark.parametrize(
    ("host", "user"),
    [
        pytest.param("colab", "user root", id="managed-wins"),
        pytest.param("other", "user alice", id="other-host"),
    ],
)
def test_merged_block_wins_and_other_hosts_still_parse(tmp_path, host, user):
    text = "User alice\n\nHost other\n  HostName 10.0.0.1\n"
    block = ssh_config.render_block("colab", ARGV, None)
    path = tmp_path / "config"
    path.write_text(ssh_config.merge(text, "colab", block))

    resolved = subprocess.run(
        [shutil.which("ssh"), "-G", "-o", "BatchMode=yes", "-F", str(path), host],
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

    assert user in resolved


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("Host Colab\n", id="other-case"),
        pytest.param("Host !colab\n", id="negated"),
        pytest.param("Host col*\n", id="wildcard"),
        pytest.param("Hostname colab\n", id="hostname"),
        pytest.param("Host colab2\n", id="longer-name"),
        pytest.param("Host 'col ab'\n", id="quoted-space"),
        pytest.param("Host co\\lab\n", id="backslash"),
        pytest.param("Host x #colab\n", id="comment"),
        pytest.param("Match host colab2\n", id="match-other-host"),
        pytest.param("Match !host colab\n", id="match-negated"),
    ],
)
def test_merge_allows_hosts_that_do_not_name_the_alias(text):
    block = ssh_config.render_block("colab", ARGV, None)
    assert BEGIN in ssh_config.merge(text, "colab", block)


@posix_only
def test_write_creates_private_file_and_dir(tmp_path):
    path = tmp_path / "home" / ".ssh" / "config"
    ssh_config.write(path, "Host x\n")
    assert path.read_text() == "Host x\n"
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700


@posix_only
def test_write_keeps_mode_and_writes_through_symlink(tmp_path):
    target = tmp_path / "dotfiles" / "ssh_config"
    target.parent.mkdir()
    target.write_bytes(b"old")
    target.chmod(0o640)
    link = tmp_path / "config"
    link.symlink_to(target)
    text = b"# caf\xe9\r\n".decode("utf-8", "surrogateescape")

    ssh_config.write(link, text)

    assert link.is_symlink()
    assert target.read_bytes() == b"# caf\xe9\r\n"
    assert ssh_config.read(link) == text
    assert target.stat().st_mode & 0o777 == 0o640


def test_read_missing_file_is_empty(tmp_path):
    assert ssh_config.read(tmp_path / "missing") == ""


def test_write_skips_chmod_on_windows(tmp_path, monkeypatch):
    def no_chmod(*args, **kwargs):
        raise AssertionError("chmod must not run on win32")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "chmod", no_chmod)
    path = tmp_path / ".ssh" / "config"

    ssh_config.write(path, "Host a\n")
    ssh_config.write(path, "Host b\n")

    assert path.read_text() == "Host b\n"


def test_update_writes_once_then_is_a_no_op(tmp_path):
    path = tmp_path / ".ssh" / "config"
    block = ssh_config.render_block("colab", ARGV, None)
    assert ssh_config.update(path, "colab", block) is True
    before = path.read_bytes()
    os.utime(path, ns=(10**18, 10**18))

    assert ssh_config.update(path, "colab", block) is False
    assert path.read_bytes() == before
    assert path.stat().st_mtime_ns == 10**18


@pytest.fixture
def ssh_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    (tmp_path / ".ssh" / "conf.d").mkdir(parents=True)
    return tmp_path / ".ssh"


@pytest.mark.parametrize(
    ("include", "files"),
    [
        pytest.param(
            "Include {ssh}/conf.d/*.conf",
            {"conf.d/work.conf": "Host colab\n"},
            id="glob",
        ),
        pytest.param(
            "Include {ssh}/conf.d/*.conf",
            {"conf.d/work.conf": "User x\nHost 'colab'\n"},
            id="quoted",
        ),
        pytest.param(
            "Include conf.d/work.conf",
            {"conf.d/work.conf": "Match host colab\n"},
            id="relative",
        ),
        pytest.param(
            "Include ~/.ssh/conf.d/work.conf",
            {"conf.d/work.conf": "Host colab\n"},
            id="tilde",
        ),
        pytest.param(
            "Include conf.d/outer.conf",
            {
                "conf.d/outer.conf": "Include conf.d/work.conf\n",
                "conf.d/work.conf": "Host colab\n",
            },
            id="nested",
        ),
    ],
)
def test_update_refuses_an_included_host_of_the_same_name(ssh_dir, include, files):
    for name, text in files.items():
        (ssh_dir / name).write_text(text)
    path = ssh_dir / "config"
    path.write_text(include.format(ssh=ssh_dir) + "\nHost box\n")
    before = path.read_bytes()
    block = ssh_config.render_block("colab", ARGV, None)

    with pytest.raises(ssh_config.ConflictError, match=r"work\.conf line \d+ already"):
        ssh_config.update(path, "colab", block)

    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "include",
    [
        pytest.param("Include conf.d/work.conf", id="other-host"),
        pytest.param("Include conf.d/missing.conf", id="missing"),
        pytest.param("Include conf.d", id="directory"),
    ],
)
def test_update_allows_includes_that_do_not_name_the_alias(ssh_dir, include):
    (ssh_dir / "conf.d" / "work.conf").write_text("Host colab2\n")
    path = ssh_dir / "config"
    path.write_text(f"{include}\n")
    block = ssh_config.render_block("colab", ARGV, None)

    assert ssh_config.update(path, "colab", block)
    assert path.read_text().endswith(f"\n{include}\n")


@posix_only
@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads any file"
)
def test_update_skips_an_unreadable_included_file(ssh_dir):
    included = ssh_dir / "conf.d" / "work.conf"
    included.write_text("Host colab\n")
    included.chmod(0)
    path = ssh_dir / "config"
    path.write_text("Include conf.d/work.conf\n")
    block = ssh_config.render_block("colab", ARGV, None)

    assert ssh_config.update(path, "colab", block)


@pytest.mark.parametrize(
    ("depth", "refused"),
    [
        pytest.param(16, True, id="depth-16"),
        pytest.param(17, False, id="depth-17"),
    ],
)
def test_update_follows_includes_sixteen_levels_deep(ssh_dir, depth, refused):
    chain = [ssh_dir / "conf.d" / f"level{n}.conf" for n in range(1, depth + 1)]
    for parent, child in zip(chain, chain[1:]):
        parent.write_text(f"Include {child}\n")
    chain[-1].write_text("Host colab\n")
    path = ssh_dir / "config"
    path.write_text(f"Include {chain[0]}\n")
    block = ssh_config.render_block("colab", ARGV, None)

    try:
        ssh_config.update(path, "colab", block)
    except ssh_config.ConflictError:
        guard_refused = True
    else:
        guard_refused = False

    assert guard_refused == refused


@pytest.mark.parametrize(
    ("include", "name", "text", "where"),
    [
        pytest.param(
            "Include conf.d/%h.conf",
            "conf.d/colab.conf",
            "Host colab\n",
            r"^line 1 includes \S+colab\.conf",
            id="percent-h-host-line",
        ),
        pytest.param(
            "Include conf.d/%h.conf",
            "conf.d/colab.conf",
            "HostName box\n",
            r"^line 1 includes \S+colab\.conf",
            id="percent-h",
        ),
        pytest.param(
            "Include conf.d/%n.conf",
            "conf.d/colab.conf",
            "HostName box\n",
            r"^line 1 includes \S+colab\.conf",
            id="percent-n",
        ),
        pytest.param(
            "Include conf.d/%k.conf",
            "conf.d/colab.conf",
            "HostName box\n",
            r"^line 1 includes \S+colab\.conf",
            id="percent-k",
        ),
        pytest.param(
            "Include conf.d/%C.conf",
            "conf.d/anyone.conf",
            "HostName box\n",
            r"^line 1 includes \S+anyone\.conf, which ssh may read only for colab",
            id="percent-C",
        ),
        pytest.param(
            "Include ${XDIR}/work.conf",
            "conf.d/work.conf",
            "Host colab\n",
            r"work\.conf line 1 already",
            id="variable",
        ),
        pytest.param(
            "Include conf.d/%i.conf",
            "conf.d/anyone.conf",
            "Host colab\n",
            r"anyone\.conf line 1 already",
            id="percent-i",
        ),
        pytest.param(
            "Include conf.d/%L.conf",
            "conf.d/anyone.conf",
            "Host colab\n",
            r"anyone\.conf line 1 already",
            id="percent-L-upper",
        ),
        pytest.param(
            "Include conf.d/%l.conf",
            "conf.d/anyone.conf",
            "Host colab\n",
            r"anyone\.conf line 1 already",
            id="percent-l-lower",
        ),
        pytest.param(
            "Include conf.d/%p.conf",
            "conf.d/anyone.conf",
            "Host colab\n",
            r"anyone\.conf line 1 already",
            id="percent-p",
        ),
        pytest.param(
            "Include conf.d/%r.conf",
            "conf.d/anyone.conf",
            "Host colab\n",
            r"anyone\.conf line 1 already",
            id="percent-r",
        ),
        pytest.param(
            "Include conf.d/%u.conf",
            "conf.d/anyone.conf",
            "Host colab\n",
            r"anyone\.conf line 1 already",
            id="percent-u",
        ),
        pytest.param(
            "Include conf.d/%j.conf",
            "conf.d/.conf",
            "Host colab\n",
            r"/\.conf line 1 already",
            id="percent-j-empty",
        ),
        pytest.param(
            "Include conf.d/100%%.conf",
            "conf.d/100%.conf",
            "Host colab\n",
            r"100%\.conf line 1 already",
            id="double-percent",
        ),
        pytest.param(
            "Include %d/.ssh/conf.d/work.conf",
            "conf.d/work.conf",
            "Host colab\n",
            r"work\.conf line 1 already",
            id="home-dir",
        ),
    ],
)
def test_update_refuses_an_include_that_expands_to_the_alias(
    ssh_dir, monkeypatch, include, name, text, where
):
    monkeypatch.setenv("XDIR", str(ssh_dir / "conf.d"))
    (ssh_dir / name).write_text(text)
    path = ssh_dir / "config"
    path.write_text(f"{include}\n")
    before = path.read_bytes()
    block = ssh_config.render_block("colab", ARGV, None)

    with pytest.raises(ssh_config.ConflictError, match=where):
        ssh_config.update(path, "colab", block)

    assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("config", "files", "where"),
    [
        pytest.param(
            "Include conf.d/*.conf\nInclude conf.d/%h.conf\n",
            {"conf.d/colab.conf": "HostName box\n"},
            r"^line 2 includes \S+colab\.conf",
            id="after-a-glob-read-it",
        ),
        pytest.param(
            "Include conf.d/outer.conf\n",
            {
                "conf.d/outer.conf": "Include conf.d/%h.conf\n",
                "conf.d/colab.conf": "HostName box\n",
            },
            r"outer\.conf line 1 includes \S+colab\.conf",
            id="nested",
        ),
    ],
)
def test_update_refuses_a_per_host_include_wherever_it_is(
    ssh_dir, config, files, where
):
    for name, text in files.items():
        (ssh_dir / name).write_text(text)
    path = ssh_dir / "config"
    path.write_text(config)
    before = path.read_bytes()
    block = ssh_config.render_block("colab", ARGV, None)

    with pytest.raises(ssh_config.ConflictError, match=where):
        ssh_config.update(path, "colab", block)

    assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("include", "name"),
    [
        pytest.param(
            "Include conf.d/%h.conf", "conf.d/other.conf", id="other-host-file"
        ),
        pytest.param(
            "Include conf.d/${UNSET_VAR}work.conf",
            "conf.d/work.conf",
            id="unset-variable",
        ),
        pytest.param("Include conf.d/${XDIR", "conf.d/${XDIR", id="unclosed-variable"),
        pytest.param(
            "Include conf.d/${}work.conf", "conf.d/work.conf", id="empty-variable"
        ),
        pytest.param("Include conf.d/%z.conf", "conf.d/%z.conf", id="unknown-token"),
        pytest.param(
            "Include conf.d/work.conf%", "conf.d/work.conf%", id="trailing-percent"
        ),
    ],
)
def test_update_allows_an_include_that_ssh_skips_or_rejects(
    ssh_dir, monkeypatch, include, name
):
    monkeypatch.delenv("UNSET_VAR", raising=False)
    (ssh_dir / name).write_text("Host colab\n")
    path = ssh_dir / "config"
    path.write_text(f"{include}\n")
    block = ssh_config.render_block("colab", ARGV, None)

    assert ssh_config.update(path, "colab", block)


@pytest.mark.parametrize(
    ("include", "name"),
    [
        pytest.param("Include conf.d/${work.conf", "conf.d/work.conf", id="unclosed"),
        pytest.param("Include conf.d/${}work.conf", "conf.d/Xwork.conf", id="empty"),
    ],
)
def test_update_skips_a_malformed_variable_when_an_empty_name_is_set(
    ssh_dir, monkeypatch, include, name
):
    environ = {"": "X", "HOME": str(ssh_dir.parent)}
    monkeypatch.setattr(os, "environ", environ)
    (ssh_dir / name).write_text("Host colab\n")
    path = ssh_dir / "config"
    path.write_text(f"{include}\n")
    block = ssh_config.render_block("colab", ARGV, None)
    outcome = []
    worker = threading.Thread(
        target=lambda: outcome.append(ssh_config.update(path, "colab", block)),
        daemon=True,
    )

    worker.start()
    worker.join(timeout=5)

    assert not worker.is_alive(), "update did not return"
    assert outcome == [True]


@pytest.mark.parametrize(
    ("include", "make"),
    [
        pytest.param("Include %h", lambda ssh: (ssh / "colab").mkdir(), id="directory"),
        pytest.param(
            "Include conf.d/%h.conf",
            lambda ssh: os.mkfifo(ssh / "conf.d" / "colab.conf"),
            id="fifo",
            marks=posix_only,
        ),
    ],
)
def test_update_allows_a_per_host_include_of_a_non_regular_file(
    ssh_dir, monkeypatch, include, make
):
    make(ssh_dir)
    read = ssh_config.read
    reads = []

    def record(path):
        reads.append(path)
        return read(path)

    monkeypatch.setattr(ssh_config, "read", record)
    path = ssh_dir / "config"
    path.write_text(f"{include}\n")
    block = ssh_config.render_block("colab", ARGV, None)

    assert ssh_config.update(path, "colab", block)
    assert reads == [path]


def test_render_block_pins_the_alias_for_percent_tokens():
    block = ssh_config.render_block("colab", ARGV, None)

    start = block.index("  HostName colab")
    assert block[start : start + 3] == [
        "  HostName colab",
        "  HostKeyAlias colab",
        "  CanonicalizeHostname no",
    ]


@posix_only
def test_update_skips_an_included_fifo(ssh_dir, monkeypatch):
    fifo = ssh_dir / "conf.d" / "work.conf"
    os.mkfifo(fifo)
    read = ssh_config.read

    def read_unless_fifo(path):
        assert path != fifo, "read the FIFO"
        return read(path)

    monkeypatch.setattr(ssh_config, "read", read_unless_fifo)
    path = ssh_dir / "config"
    path.write_text("Include conf.d/*.conf\n")
    block = ssh_config.render_block("colab", ARGV, None)

    assert ssh_config.update(path, "colab", block)


def _private_ssh_options(directory) -> str:
    return (
        f"Host *\n  IdentityFile {directory}/id\n  IdentitiesOnly yes\n"
        f"  UserKnownHostsFile {directory}/known_hosts\n"
    )


def _write_private(path, text) -> None:
    """Writes with mode 0600, since ssh refuses an included file others can write."""
    path.write_text(text)
    path.chmod(0o600)


def _ssh_resolve(path, home, **env) -> subprocess.CompletedProcess:
    return subprocess.run(
        [shutil.which("ssh"), "-G", "-o", "BatchMode=yes", "-F", str(path), "colab"],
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


@pytest.fixture(scope="session")
def ssh_expands_include_tokens(tmp_path_factory):
    if os.name != "posix" or shutil.which("ssh") is None:
        return False
    tmp = tmp_path_factory.mktemp("ssh-tokens")
    _write_private(tmp / "colab.conf", "HostName box\n")
    config = tmp / "config"
    _write_private(config, f"Include {tmp}/%h.conf\n{_private_ssh_options(tmp)}")
    result = _ssh_resolve(config, tmp)
    if result.returncode != 0:
        pytest.fail(f"ssh -G failed: {result.stderr}")
    return "hostname box" in result.stdout.splitlines()


@requires_ssh
@posix_only
@pytest.mark.parametrize(
    ("include", "text", "refused", "needs_expansion"),
    [
        pytest.param(
            "Include {ssh}/conf.d/%h.conf",
            "HostName box\n",
            True,
            True,
            id="percent-h",
        ),
        pytest.param(
            "Include {ssh}/conf.d/%n.conf",
            "HostName box\n",
            True,
            True,
            id="percent-n",
        ),
        pytest.param(
            "Include ${XDIR}/colab.conf",
            "Host colab\n  HostName box\n",
            True,
            True,
            id="variable",
        ),
        pytest.param(
            "Include {ssh}/conf.d/${UNSET_VAR}colab.conf",
            "Host colab\n  HostName box\n",
            False,
            False,
            id="unset-variable",
        ),
    ],
)
def test_ssh_reads_exactly_the_includes_that_are_refused(
    ssh_dir,
    monkeypatch,
    ssh_expands_include_tokens,
    include,
    text,
    refused,
    needs_expansion,
):
    if needs_expansion and not ssh_expands_include_tokens:
        pytest.skip("this ssh does not expand Include tokens")
    monkeypatch.setenv("XDIR", str(ssh_dir / "conf.d"))
    monkeypatch.delenv("UNSET_VAR", raising=False)
    _write_private(ssh_dir / "conf.d" / "colab.conf", text)
    include_line = include.replace("{ssh}", str(ssh_dir))
    path = ssh_dir / "config"
    _write_private(path, f"{include_line}\n{_private_ssh_options(ssh_dir)}")
    result = _ssh_resolve(path, ssh_dir.parent, XDIR=os.environ["XDIR"])
    block = ssh_config.render_block("colab", ARGV, None)

    try:
        ssh_config.update(path, "colab", block)
    except ssh_config.ConflictError:
        guard_refused = True
    else:
        guard_refused = False

    assert result.returncode == 0, result.stderr
    resolved = result.stdout.splitlines()
    assert ("hostname box" in resolved, guard_refused) == (refused, refused)


@requires_ssh
@posix_only
def test_ssh_rejects_a_config_with_an_unknown_include_token(
    ssh_dir, ssh_expands_include_tokens
):
    if not ssh_expands_include_tokens:
        pytest.skip("this ssh does not expand Include tokens")
    _write_private(ssh_dir / "conf.d" / "%z.conf", "Host colab\n")
    path = ssh_dir / "config"
    include_line = f"Include {ssh_dir}/conf.d/%z.conf"
    _write_private(path, f"{include_line}\n{_private_ssh_options(ssh_dir)}")
    result = _ssh_resolve(path, ssh_dir.parent)
    block = ssh_config.render_block("colab", ARGV, None)

    assert result.returncode == 255
    assert ssh_config.update(path, "colab", block)


@requires_ssh
@posix_only
def test_pinned_hostname_keeps_percent_h_on_the_alias(
    ssh_dir, ssh_expands_include_tokens
):
    if not ssh_expands_include_tokens:
        pytest.skip("this ssh does not expand Include tokens")
    hosts = ssh_dir / "hosts"
    hosts.mkdir()
    _write_private(hosts / "colab.corp.example.conf", "ForwardAgent yes\n")
    catch_all = f"Host *\n  HostName %h.corp.example\n  Include {hosts}/%h.conf"
    text = f"{catch_all}\n{_private_ssh_options(ssh_dir)}"
    path = ssh_dir / "config"
    block = ssh_config.render_block("colab", ARGV, None)
    _write_private(path, ssh_config.merge(text, "colab", block))

    result = _ssh_resolve(path, ssh_dir.parent)

    assert result.returncode == 0, result.stderr
    resolved = result.stdout.splitlines()
    assert "hostname colab" in resolved
    assert "forwardagent no" in resolved


@posix_only
def test_write_failure_leaves_file_unchanged(tmp_path, monkeypatch):
    path = tmp_path / "ssh" / "config"
    path.parent.mkdir()
    path.write_bytes(b"Host x\n")
    path.chmod(0o640)

    def fail_replace(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError, match="disk full"):
        ssh_config.write(path, "Host y\n")

    assert path.read_bytes() == b"Host x\n"
    assert path.stat().st_mode & 0o777 == 0o640
    assert [p.name for p in path.parent.iterdir()] == ["config"]


@pytest.mark.skipif(
    sys.platform != "win32" or shutil.which("ssh") is None,
    reason="requires Windows OpenSSH",
)
def test_written_block_parses_with_windows_openssh(tmp_path):
    argv = [r"C:\Program Files\Python\python.exe", "-m", "colab_cli.cli", "a%h"]
    block = ssh_config.render_block("colab", argv, r"C:\SSH keys\id_ed25519")
    path = tmp_path / "config"
    ssh_config.update(path, "colab", block)

    resolved = subprocess.run(
        ["ssh", "-F", str(path), "-o", "BatchMode=yes", "-G", "colab"],
        env={
            **{
                k: v
                for k, v in os.environ.items()
                if k not in ("DISPLAY", "WAYLAND_DISPLAY", "SSH_ASKPASS")
            },
            "SSH_ASKPASS_REQUIRE": "never",
        },
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    ).stdout.splitlines()

    proxy = subprocess.list2cmdline(argv).replace("%", "%%")
    assert f"proxycommand {proxy}" in resolved
    assert "user root" in resolved


@pytest.fixture
def home(tmp_path, monkeypatch, mocker, mock_common_state):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr("colab_cli.cli.state", mock_common_state)
    mocker.patch("colab_cli.cli.setup_logging")
    mocker.patch("colab_cli.cli.auto_update.run_background_check")
    return tmp_path


def _proxy_argv(path) -> list[str]:
    proxy = _value(path.read_text().splitlines(), "ProxyCommand")
    return shlex.split(proxy.replace("%%", "%"))


@posix_only
def test_config_writes_host_block(home):
    result = runner.invoke(app, ["ssh", "--config", "colab"])

    assert result.exit_code == 0, result.output
    assert "It connects to session colab" in result.stdout
    assert "The host never creates a runtime." in result.stdout
    path = home / ".ssh" / "config"
    assert path.read_text().count(BEGIN) == 1
    assert [p.name for p in path.parent.iterdir()] == ["config"]
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert _proxy_argv(path) == [*CONFIG_ARGV, "-s", "colab"]
    key = home / ".ssh" / "colab_cli_ecdsa"
    assert f'  IdentityFile "{key}"' in path.read_text().splitlines()
    rerun = runner.invoke(app, ["ssh", "--config", "colab"])
    assert f"Host colab in {path} is already up to date." in rerun.stdout


@posix_only
@requires_ssh
def test_config_block_resolves_with_ssh(home):
    runner.invoke(app, ["ssh", "--config", "colab"])

    resolved = subprocess.run(
        [
            shutil.which("ssh"),
            "-G",
            "-o",
            "BatchMode=yes",
            "-F",
            str(home / ".ssh" / "config"),
            "colab",
        ],
        env={"HOME": str(home), "PATH": os.defpath, "SSH_ASKPASS_REQUIRE": "never"},
        stdin=subprocess.DEVNULL,
        timeout=15,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()

    assert f"proxycommand {shlex.join(CONFIG_ARGV)} -s colab" in resolved
    for line in [
        "user root",
        "stricthostkeychecking false",
        "controlmaster false",
    ]:
        assert line in resolved
    assert not any(
        line.startswith("controlpath ") and line != "controlpath none"
        for line in resolved
    )
    assert f"userknownhostsfile {os.devnull}" in resolved


@posix_only
@requires_ssh
def test_config_block_blocks_host_star_controlmaster(home):
    ssh_bin = shutil.which("ssh")
    assert ssh_bin is not None
    ssh_dir = home / ".ssh"
    ssh_dir.mkdir(mode=0o700)
    config_path = ssh_dir / "config"
    config_path.write_text(
        "Host *\n"
        "  ControlMaster auto\n"
        "  ControlPath ~/.ssh/cm-%C\n"
        "  ControlPersist 10m\n"
    )

    def resolve(alias: str) -> list[str]:
        return subprocess.run(
            [
                ssh_bin,
                "-G",
                "-o",
                "BatchMode=yes",
                "-F",
                str(config_path),
                alias,
            ],
            env={
                "HOME": str(home),
                "PATH": os.defpath,
                "SSH_ASKPASS_REQUIRE": "never",
            },
            stdin=subprocess.DEVNULL,
            timeout=15,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.splitlines()

    for session in ("A", "B"):
        result = runner.invoke(app, ["ssh", "--config", "work", "-s", session])
        assert result.exit_code == 0, result.output
        resolved = resolve("work")
        assert f"proxycommand {shlex.join(CONFIG_ARGV)} -s {session}" in resolved
        assert "controlmaster false" in resolved
        assert not any(
            line.startswith("controlpath ") and line != "controlpath none"
            for line in resolved
        )
        assert not any("cm-" in line for line in resolved)

    other_resolved = resolve("other")
    assert "controlmaster auto" in other_resolved
    assert any(
        line.startswith("controlpath ") and "cm-" in line for line in other_resolved
    )


@posix_only
def test_config_proxy_command_runs_without_path(home):
    runner.invoke(app, ["ssh", "--config", "colab"])
    settings = home / ".config" / "colab-cli" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text('{"enable_update_check": false}')
    proxy = shlex.join(_proxy_argv(home / ".ssh" / "config"))

    shell = subprocess.run(
        ["/bin/sh", "-c", f"{proxy} --help"],
        env={"HOME": str(home)},
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert shell.returncode == 0, shell.stderr
    assert "proxy-mode" in shell.stdout


@posix_only
def test_config_embeds_session_and_identity(home):
    key = home / "keys" / "id_test"
    key.parent.mkdir()
    key.write_text("key")

    result = runner.invoke(app, ["ssh", "--config", "h", "-s", "w", "-i", str(key)])

    assert result.exit_code == 0, result.output
    path = home / ".ssh" / "config"
    assert _proxy_argv(path) == [*CONFIG_ARGV, "-s", "w", "--identity", str(key)]
    lines = path.read_text().splitlines()
    assert f'  IdentityFile "{key}"' in lines
    assert "  IdentitiesOnly yes" in lines


@posix_only
@pytest.mark.parametrize(
    ("with_private", "expected_identity_suffix"),
    [(True, "id_pubtest"), (False, "id_pubtest.pub")],
    ids=["pub-with-private-sibling", "pub-only-agent"],
)
def test_config_handles_pub_identity_like_ssh_base_args(
    home, with_private, expected_identity_suffix
):
    key_dir = home / "keys"
    key_dir.mkdir()
    pub = key_dir / "id_pubtest.pub"
    pub.write_text("ssh-ed25519 AAAAtest u@h\n")
    if with_private:
        (key_dir / "id_pubtest").write_text("private")

    result = runner.invoke(app, ["ssh", "--config", "h", "-i", str(pub)])

    assert result.exit_code == 0, result.output
    path = home / ".ssh" / "config"
    assert _proxy_argv(path) == [*CONFIG_ARGV, "-s", "h", "--identity", str(pub)]
    lines = path.read_text().splitlines()
    expected = key_dir / expected_identity_suffix
    assert f'  IdentityFile "{expected}"' in lines
    assert "  IdentitiesOnly yes" in lines


@posix_only
@pytest.mark.parametrize(
    ("keys", "named", "pinned"),
    [
        (["colab_cli_ecdsa", "colab_cli_ecdsa.pub"], True, True),
        ([], True, False),
        (["id_ecdsa.pub"], False, False),
        (["id_ed25519.pub"], False, False),
    ],
    ids=["colab-key", "no-key", "agent-ecdsa-key", "agent-ed25519-key"],
)
def test_config_names_the_colab_key_unless_an_agent_key_exists(
    home, keys, named, pinned
):
    ssh_dir = home / ".ssh"
    ssh_dir.mkdir()
    for name in keys:
        (ssh_dir / name).write_text("key")

    result = runner.invoke(app, ["ssh", "--config", "colab"])

    assert result.exit_code == 0, result.output
    key = ssh_dir / "colab_cli_ecdsa"
    identity = ["--identity", str(key)] if pinned else []
    assert _proxy_argv(ssh_dir / "config") == [*CONFIG_ARGV, "-s", "colab", *identity]
    lines = (ssh_dir / "config").read_text().splitlines()
    assert (f'  IdentityFile "{key}"' in lines) == named
    assert ("  IdentitiesOnly yes" in lines) == named
    assert sorted(p.name for p in ssh_dir.iterdir()) == sorted([*keys, "config"])


@posix_only
def test_config_keeps_global_options(home, monkeypatch):
    monkeypatch.chdir(home)
    global_args = ["--auth", "adc", "--config", "rel/sessions.json"]

    result = runner.invoke(app, [*global_args, "ssh", "--config", "h"])

    assert result.exit_code == 0, result.output
    assert _proxy_argv(home / ".ssh" / "config") == [
        *[sys.executable, "-m", "colab_cli.cli", "--auth", "adc"],
        *["--config", str(home / "rel" / "sessions.json")],
        *[*CONFIG_ARGV[3:], "-s", "h"],
    ]


@posix_only
def test_config_keeps_a_tilde_sessions_path_as_given(home, monkeypatch):
    monkeypatch.chdir(home)

    result = runner.invoke(app, ["--config", "~/alt.json", "ssh", "--config", "h"])

    assert result.exit_code == 0, result.output
    argv = _proxy_argv(home / ".ssh" / "config")
    assert argv[argv.index("--config") + 1] == os.path.abspath("~/alt.json")


@posix_only
@pytest.mark.parametrize(
    "name", ["a\nb.json", "a\\", 'a"b.json'], ids=["newline", "backslash", "quote"]
)
def test_config_refuses_sessions_paths_that_break_the_config(home, name):
    result = runner.invoke(app, ["--config", str(home / name), "ssh", "--config", "h"])

    assert result.exit_code == 2, result.output
    assert "cannot be written to ssh_config" in result.stderr
    assert not (home / ".ssh" / "config").exists()


@pytest.mark.parametrize(
    ("args", "seed", "message"),
    [
        pytest.param(
            ["--config", "a b"], None, "--config takes a plain alias", id="bad-host"
        ),
        pytest.param(
            ["--config", "--rm"], None, "--config takes a plain alias", id="dash-host"
        ),
        pytest.param(
            ["--config", "h", "-s", "a\nb"],
            None,
            "-s takes a plain alias",
            id="session-newline",
        ),
        pytest.param(
            ["--config", "h", "-s", "a\\"],
            None,
            "-s takes a plain alias",
            id="session-backslash",
        ),
        pytest.param(
            ["--config", "h", "-s", 'a"'],
            None,
            "-s takes a plain alias",
            id="session-quote",
        ),
        pytest.param(
            ["--config", "h", "--rm"], None, "cannot be used with --rm", id="rm"
        ),
        pytest.param(
            ["--config", "h", "--proxy-mode"],
            None,
            "cannot be used with --proxy",
            id="proxy-mode",
        ),
        pytest.param(
            ["--config", "h", "--gpu", "T4"],
            None,
            "apply when creating a runtime",
            id="gpu",
        ),
        pytest.param(
            ["--config", "h", "--tpu", "v5e1"],
            None,
            "apply when creating a runtime",
            id="tpu",
        ),
        pytest.param(
            ["--config", "h", "--high-mem"],
            None,
            "apply when creating a runtime",
            id="high-mem",
        ),
        pytest.param(
            ["--config", "colab"],
            b"Host colab\n  User me\n",
            "colab did not write",
            id="unmanaged",
        ),
        pytest.param(
            ["--config", "h", "-i", "/no/such/key"], None, "file not found", id="no-key"
        ),
        pytest.param(
            ["--config", "h", "-i", ""],
            None,
            "--identity : file not found.",
            id="empty-key",
        ),
        pytest.param(
            ["--config", "h", "--", "true"],
            None,
            "cannot be used with -- CMD",
            id="command",
        ),
    ],
)
def test_config_refusals_leave_file_untouched(home, args, seed, message):
    path = home / ".ssh" / "config"
    if seed is not None:
        path.parent.mkdir()
        path.write_bytes(seed)

    result = runner.invoke(app, ["ssh", *args])

    assert result.exit_code == 2, result.output
    assert message in result.stderr
    if seed is None:
        assert not path.exists()
    else:
        assert path.read_bytes() == seed


@posix_only
@pytest.mark.parametrize(
    "name", ["my\nkey", "my\\", 'my"key'], ids=["newline", "backslash", "quote"]
)
def test_config_refuses_identity_paths_that_break_the_config(home, name):
    key = home / name
    key.write_text("key")

    result = runner.invoke(app, ["ssh", "--config", "h", "-i", str(key)])

    assert result.exit_code == 2, result.output
    assert "cannot be written to ssh_config" in result.stderr
    assert not (home / ".ssh" / "config").exists()


def test_config_never_touches_a_runtime(home, mocker, mock_common_state):
    forbidden = mocker.Mock(side_effect=AssertionError("must not be called"))
    mocker.patch("colab_cli.commands.session.new", forbidden)
    mocker.patch.object(ssh_module, "_select_proxy_session", forbidden)
    mocker.patch.object(ssh_module, "_select_interactive_session", forbidden)
    mocker.patch("subprocess.call", forbidden)
    mocker.patch("subprocess.run", forbidden)
    client = PropertyMock(side_effect=AssertionError("must not be touched"))
    type(mock_common_state).client = client

    result = runner.invoke(app, ["ssh", "--config", "colab", "-s", "work"])

    assert result.exit_code == 0, result.output
    forbidden.assert_not_called()
    assert client.call_count == 0
    mock_common_state.resolve_session.assert_not_called()


def test_config_message_for_an_existing_session(home):
    sessions = home / ".config" / "colab-cli" / "sessions.json"
    sessions.parent.mkdir(parents=True)
    sessions.write_text('{"colab": {}}')

    result = runner.invoke(app, ["ssh", "--config", "colab"])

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
    ],
)
def test_config_treats_a_non_object_sessions_file_as_no_session(home, text):
    sessions = home / ".config" / "colab-cli" / "sessions.json"
    sessions.parent.mkdir(parents=True)
    sessions.write_text(text)

    result = runner.invoke(app, ["ssh", "--config", "colab"])

    assert result.exit_code == 0, result.output
    assert "`colab new -s colab`" in result.stdout


def test_config_with_a_missing_sessions_dir_creates_nothing(home, monkeypatch):
    monkeypatch.chdir(home)
    state = State()
    monkeypatch.setattr("colab_cli.common.state", state)
    monkeypatch.setattr("colab_cli.cli.state", state)

    result = runner.invoke(app, ["--config", "rel/s.json", "ssh", "--config", "h"])

    assert result.exit_code == 0, result.output
    assert "`colab new -s h`" in result.stdout
    assert (home / ".ssh" / "config").exists()
    assert not (home / "rel").exists()
    assert not list(home.rglob("*.lock"))


def test_config_message_command_creates_the_session(home, mock_common_state):
    written = runner.invoke(app, ["ssh", "--config", "colab"])
    command = re.search(r"`colab (new -s [^`]+)`", written.stdout).group(1)
    assignment = PostAssignmentResponse.model_construct(
        endpoint="e1",
        runtime_proxy_info=RuntimeProxyInfo(
            token="t1", tokenExpiresInSeconds=3600, url="https://u1"
        ),
    )
    mock_common_state.client.assign.return_value = assignment

    result = runner.invoke(app, [*shlex.split(command), "--gpu", "T4"])

    assert result.exit_code == 0, result.output
    mock_common_state.client.assign.assert_called_once()
    created = mock_common_state.store.add.call_args[0][0]
    assert (created.name, created.accelerator) == ("colab", "T4")


def test_config_prints_block_when_write_fails(home, mocker):
    mocker.patch.object(ssh_config, "update", side_effect=PermissionError("denied"))

    result = runner.invoke(app, ["ssh", "--config", "colab"])

    assert result.exit_code == 1
    assert "Add this block at the top of" in result.stderr
    assert BEGIN in result.stderr
    assert not (home / ".ssh" / "config").exists()
