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

import ast
import contextlib
import pathlib
import re
import shlex
from types import MappingProxyType, SimpleNamespace
from unittest import mock

from google.auth.transport.requests import AuthorizedSession
import pytest
import typer
from session_fakes import fresh_session
from typer.testing import CliRunner

from colab_cli import state
from colab_cli.cli import app
from colab_cli.client import (
    Accelerator,
    AssignmentVariant,
    AttachedRuntimeError,
    Client,
    ColabRequestError,
    PostAssignmentResponse,
    Prod,
    RuntimeProxyInfo,
)
from colab_cli.commands import run as run_cmd
from colab_cli.commands import ssh_attach
from colab_cli.common import exit_attached_runtime, exit_ssh_only
from colab_cli.runtime import ColabRuntime
from colab_cli.state import AttachConflictError, attached_target, cli_command

runner = CliRunner()
SRC = pathlib.Path(state.__file__).parent
UNPRINTABLE = ("\x1b", "\x07", "\r", "\n", "\x7f", "\x85", "\u2028")
FORMATTED_VALUE = "\x00"
HAND_BUILT = re.compile(rf"colab [a-z -]*(?:-s|--session|--attach) {FORMATTED_VALUE}")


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


def _listed_name(capsys, _real_state, _tmp_path):
    listing = [SimpleNamespace(endpoint=UNSAFE)]
    with mock.patch.object(
        ssh_attach, "_list_runtimes", return_value=listing, autospec=True
    ):
        return _echoed(capsys, lambda: ssh_attach.refuse_listed_name(UNSAFE))


def _only_attached(_capsys, real_state, _tmp_path):
    real_state.store.add(fresh_session("a", "ep1", True))
    real_state.store.add(fresh_session(UNSAFE, "ep2", True))
    result = runner.invoke(app, ["restart-kernel"])
    assert result.exit_code == 1
    return result.stderr


def _run_hint(_capsys, real_state, tmp_path, session_name=UNSAFE):
    script = tmp_path / "job.py"
    script.write_text("print(1)\n")
    real_state._client = mock.create_autospec(Client, instance=True)
    real_state._client.assign.return_value = PostAssignmentResponse(
        accelerator=Accelerator.NONE,
        endpoint=UNSAFE,
        runtimeProxyInfo=RuntimeProxyInfo(
            token="t", tokenExpiresInSeconds=3600, url="http://u"
        ),
        variant=AssignmentVariant.DEFAULT,
    )
    real_state._client.unassign.side_effect = ColabRequestError(
        f"Failed to issue request GET https://colab.research.google.com/tun/m/unassign/{UNSAFE}: Not Found",
        None,
        None,
    )
    result = runner.invoke(app, ["run", "-s", session_name, str(script)])
    return next(
        line for line in result.stderr.splitlines() if "Failed to stop session" in line
    )


def _unassign_error(_capsys, _real_state, _tmp_path):
    client = Client(
        Prod(),
        mock.create_autospec(AuthorizedSession, instance=True),
        is_attached=lambda ep: ep == UNSAFE,
    )
    with pytest.raises(AttachedRuntimeError) as error:
        client.unassign(UNSAFE)
    return str(error.value)


NAME, ENDPOINT, ERROR = (
    frozenset({"<name>"}),
    frozenset({"<endpoint>"}),
    frozenset({"<error>"}),
)
MESSAGES = MappingProxyType(
    {
        "cli-uses-endpoint": (NAME, lambda *_: _clash([(UNSAFE, "ep")], [], "ep")),
        "cli-has-the-name": (
            NAME | ENDPOINT,
            lambda *_: _clash([(UNSAFE, "other")], [], UNSAFE),
        ),
        "attached-name": (NAME, lambda *_: _clash([], [(UNSAFE, "other")], UNSAFE)),
        "ssh-only": (
            NAME,
            lambda capsys, *_: _echoed(capsys, lambda: exit_ssh_only(UNSAFE)),
        ),
        "attached-runtime": (
            NAME,
            lambda capsys, *_: _echoed(
                capsys, lambda: exit_attached_runtime(UNSAFE, "att")
            ),
        ),
        "attached-runtime-target": (
            NAME,
            lambda capsys, *_: _echoed(
                capsys, lambda: exit_attached_runtime("cli", UNSAFE)
            ),
        ),
        "only-attached": (NAME, _only_attached),
        "run-hint": (NAME | ERROR, _run_hint),
        "run-hint-error": (
            ERROR,
            lambda capsys, real_state, tmp_path: _run_hint(
                capsys, real_state, tmp_path, session_name="job"
            ),
        ),
        "listed-name": (NAME | ENDPOINT, _listed_name),
        "unassign-attached": (ENDPOINT, _unassign_error),
    }
)


@pytest.mark.parametrize("placeholders, message", MESSAGES.values(), ids=MESSAGES)
def test_messages_hide_unprintable_store_values(
    capsys, real_state, tmp_path, placeholders, message
):
    text = message(capsys, real_state, tmp_path)

    assert "\x1b" not in text and "\x07" not in text
    assert set(re.findall("<name>|<endpoint>|<error>", text)) == placeholders
    assert text.count("cannot be shown") == 1


def _setup_run_assign(real_state):
    real_state._client = mock.create_autospec(Client, instance=True)
    real_state._client.assign.return_value = PostAssignmentResponse(
        accelerator=Accelerator.NONE,
        endpoint="ep1",
        runtimeProxyInfo=RuntimeProxyInfo(
            token="t", tokenExpiresInSeconds=3600, url="http://u"
        ),
        variant=AssignmentVariant.DEFAULT,
    )


def _setup_forgot(real_state, mocker):
    _setup_run_assign(real_state)

    def add_attached(code, **_kwargs):
        if "print(1)" in code:
            real_state.store.add(fresh_session("att", "ep1", True))
        return []

    runtime = mocker.patch.object(
        run_cmd, "ColabRuntime", autospec=ColabRuntime
    ).return_value
    runtime.execute_code.side_effect = add_attached


def _setup_kept(real_state, mocker):
    _setup_run_assign(real_state)
    runtime = mocker.patch.object(
        run_cmd, "ColabRuntime", autospec=ColabRuntime
    ).return_value
    runtime.execute_code.return_value = []
    real_state._client.unassign.side_effect = AttachedRuntimeError("attached")


TEARDOWN_CASES = MappingProxyType(
    {
        "forgot": (_setup_forgot, "Forgot session '<name>'"),
        "kept": (_setup_kept, "Kept session '<name>'"),
    }
)


@pytest.mark.parametrize("setup, phrase", TEARDOWN_CASES.values(), ids=TEARDOWN_CASES)
def test_teardown_hides_unprintable_session_name(
    real_state, tmp_path, mocker, setup, phrase
):
    script = tmp_path / "job.py"
    script.write_text("print(1)\n")
    setup(real_state, mocker)

    result = runner.invoke(app, ["run", "-s", UNSAFE, str(script)])
    err = result.stderr[result.stderr.index("[colab] Stopping session") :]

    assert "\x1b" not in err and "\x07" not in err
    assert phrase in err and "cannot be shown" in err


def test_suggested_commands_are_built_by_cli_command():
    hand_built = []
    for path in sorted(SRC.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.JoinedStr):
                continue
            text = "".join(
                part.value
                if isinstance(part, ast.Constant) and isinstance(part.value, str)
                else FORMATTED_VALUE
                for part in node.values
            )
            if HAND_BUILT.search(text):
                hand_built.append(f"{path.name}:{node.lineno}")

    assert hand_built == []
