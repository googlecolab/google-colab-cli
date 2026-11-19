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

"""Suggested commands, and messages that show values from the store file."""

import contextlib
import re
import shlex

import pytest
import typer
from session_fakes import fresh_session

from colab_cli.common import exit_attached_runtime, exit_ssh_only
from colab_cli.state import AttachConflictError, attached_target, cli_command

UNPRINTABLE = ["\x1b", "\x07", "\r", "\n", "\x7f", "\x85", "\u2028"]


@pytest.mark.parametrize("option", ["-s", "--attach"])
@pytest.mark.parametrize("char", UNPRINTABLE, ids=[hex(ord(c)) for c in UNPRINTABLE])
def test_a_name_with_an_unprintable_character_is_not_shown(char, option):
    hint = cli_command("stop", f"x{char}y", option=option)

    placeholder = "<endpoint>" if option == "--attach" else "<name>"
    assert hint == f"`colab stop {option} {placeholder}`"


@pytest.mark.parametrize("name", ["job", "my run", "it's", 'a"b', "-x"])
def test_a_printable_name_survives_the_shell(name):
    words = shlex.split(cli_command("stop", name).strip("`"))

    assert words == ["colab", "stop", "-s", name]


UNSAFE = "x\x1b]0;t\x07y"


def _clash(cli, attached, endpoint):
    """Returns the refusal to attach `endpoint` over rows of (key, endpoint)."""
    sessions = {
        key: fresh_session(key, ep, flag)
        for rows, flag in ((cli, False), (attached, True))
        for key, ep in rows
    }
    with pytest.raises(AttachConflictError) as error:
        attached_target(sessions, endpoint)
    return str(error.value)


def _echoed(capsys, call):
    with contextlib.suppress(typer.Exit):
        call()
    return capsys.readouterr().err


NAME, ENDPOINT = {"<name>"}, {"<endpoint>"}
MESSAGES = {
    "cli-uses-endpoint": (NAME, lambda _: _clash([(UNSAFE, "ep")], [], "ep")),
    "cli-has-the-name": (
        NAME | ENDPOINT,
        lambda _: _clash([(UNSAFE, "other")], [], UNSAFE),
    ),
    "attached-name": (NAME, lambda _: _clash([], [(UNSAFE, "other")], UNSAFE)),
    "ssh-only": (NAME, lambda capsys: _echoed(capsys, lambda: exit_ssh_only(UNSAFE))),
    "attached-runtime": (
        NAME,
        lambda capsys: _echoed(capsys, lambda: exit_attached_runtime(UNSAFE, "att")),
    ),
}


@pytest.mark.parametrize("placeholders, message", MESSAGES.values(), ids=MESSAGES)
def test_messages_hide_unprintable_store_values(capsys, placeholders, message):
    text = message(capsys)

    assert "\x1b" not in text and "\x07" not in text
    assert set(re.findall("<name>|<endpoint>", text)) == placeholders
    assert text.count("cannot be shown") == 1
