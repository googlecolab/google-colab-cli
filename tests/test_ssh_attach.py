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

from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import pytest
import websocket
from session_fakes import (
    ATT,
    CLI,
    SHARED,
    AssignmentsSession,
    fresh_session,
    use_guarded_client,
)
from typer.testing import CliRunner

from colab_cli.cli import app
from colab_cli.client import COLAB_CLIENT_AGENT_HEADER
from colab_cli.commands import ssh as ssh_module
from colab_cli.state import StateStore

runner = CliRunner()
CLI_AGENT = COLAB_CLIENT_AGENT_HEADER["value"]


@pytest.fixture
def ws_connect(mocker):
    mocker.patch.object(ssh_module, "_resolve_pubkey", return_value="pk")
    mocker.patch.object(ssh_module, "_bridge_proxy_mode", return_value=0)
    return mocker.patch.object(websocket.WebSocket, "connect")


def _listing(local_state, tmp_path, mocker, *endpoints, records=()):
    local_state._store = StateStore(str(tmp_path / "sessions.json"))
    for args in records:
        local_state.store.add(fresh_session(*args))
    use_guarded_client(local_state, mocker, AssignmentsSession(*endpoints))


def _query(connect):
    return parse_qs(urlparse(connect.call_args.args[0]).query)


@pytest.mark.parametrize(
    ("name", "agents"),
    [("cli", []), ("att", ["ssh-attach"])],
    ids=["cli-record", "attached-record"],
)
def test_only_attached_records_send_the_attach_agent(
    real_state, tmp_path, mocker, ws_connect, name, agents
):
    _listing(real_state, tmp_path, mocker, records=[CLI, ATT])

    result = runner.invoke(app, ["ssh", "--proxy-mode", "-s", name])

    assert result.exit_code == 0, result.output
    expected = [CLI_AGENT, "ssh-mode-proxy", *agents]
    assert _query(ws_connect)["colab-client-agent"] == expected


def test_handshake_body_reaches_the_terminal_printable(
    real_state, tmp_path, mocker, ws_connect
):
    _listing(real_state, tmp_path, mocker, records=[ATT])
    body = b"\x1b]52;c;aGk=\x07\x1b[2Jteapot"
    ws_connect.side_effect = websocket.WebSocketBadStatusException(
        "Handshake status 418", 418, resp_body=body
    )

    result = runner.invoke(app, ["ssh", "--proxy-mode", "-s", "att"])

    output = f"{result.stdout}{result.stderr}"
    assert result.exit_code == 1
    assert "\x1b" not in output
    assert "\x07" not in output
    expected = "WebSocket upgrade rejected (HTTP 418): ?]52;c;aGk=??[2Jteapot"
    assert result.stderr == f"[colab] {expected}\n"


@pytest.mark.parametrize(
    "argv",
    [
        ["ssh", "-s", "cli2"],
        ["ssh", "-s", "cli2", "--", "ls"],
        ["ssh", "--proxy-mode", "-s", "cli2"],
    ],
    ids=["shell", "command", "proxy"],
)
def test_ssh_refuses_cli_session_sharing_an_attached_runtime(
    real_state, tmp_path, mocker, ws_connect, argv
):
    _listing(real_state, tmp_path, mocker, "att-ep", records=[ATT])
    expired = fresh_session(*SHARED)
    expired.token_expires_at = datetime.now(timezone.utc) - timedelta(hours=1)
    real_state.store.add(expired)
    spawn = mocker.patch.object(ssh_module.subprocess, "call")

    result = runner.invoke(app, argv)

    assert result.exit_code == 1, result.output
    assert result.stdout == ""
    assert "`colab ssh -s att`" in result.stderr
    assert "`colab stop -s cli2`" in result.stderr
    assert real_state.client.session.requests == []
    ws_connect.assert_not_called()
    spawn.assert_not_called()
