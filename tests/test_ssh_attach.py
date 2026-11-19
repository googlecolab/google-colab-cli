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
import shlex
from urllib.parse import parse_qs, urlparse

import pytest
import websocket
from session_fakes import (
    ATT,
    CLI,
    SHARED,
    AssignmentsSession,
    fresh_session,
    unassigned_endpoints,
    use_guarded_client,
)
from typer.testing import CliRunner

from colab_cli.cli import app
from colab_cli.client import (
    Accelerator,
    AssignmentVariant,
    COLAB_CLIENT_AGENT_HEADER,
    ListedAssignment,
    RuntimeProxyInfo,
    Shape,
)
from colab_cli.commands import execution
from colab_cli.commands import ssh as ssh_module
from colab_cli.state import StateStore, StoreFileError

runner = CliRunner()
ATTACH_ARGV = tuple(shlex.split("colab ssh --proxy-mode --attach att-ep")[1:])
CLI_AGENT = COLAB_CLIENT_AGENT_HEADER["value"]
REAL_RESOLVE_PUBKEY = ssh_module._resolve_pubkey


@pytest.fixture
def ws_connect(mocker):
    mocker.patch.object(ssh_module, "_resolve_pubkey", return_value="pk")
    mocker.patch.object(ssh_module, "_bridge_proxy_mode", return_value=0)
    mocker.patch.object(ssh_module, "_run_interactive_ssh", return_value=0)
    return mocker.patch.object(websocket.WebSocket, "connect")


def _listing(local_state, tmp_path, mocker, *endpoints, records=()):
    local_state._store = StateStore(str(tmp_path / "sessions.json"))
    for args in records:
        local_state.store.add(fresh_session(*args))
    use_guarded_client(local_state, mocker, AssignmentsSession(*endpoints))


def _requested(local_state):
    return [url.split("/tun/m/")[-1] for _, url in local_state.client.session.requests]


def _query(connect):
    return parse_qs(urlparse(connect.call_args.args[0]).query)


def _store_files(tmp_path):
    return sorted(p.name for p in tmp_path.glob("sessions*.json"))


def test_attach_bridges_a_listed_runtime(real_state, tmp_path, mocker, ws_connect):
    _listing(real_state, tmp_path, mocker, "other-ep", "att-ep")

    result = runner.invoke(app, list(ATTACH_ARGV))

    assert result.exit_code == 0, result.output
    assert urlparse(ws_connect.call_args.args[0]).netloc == "att-ep"
    query = _query(ws_connect)
    assert query["colab-runtime-proxy-token"] == ["token-att-ep"]
    assert query["colab-client-agent"] == [CLI_AGENT, "ssh-mode-proxy", "ssh-attach"]
    assert _requested(real_state) == ["assignments"]
    assert _store_files(tmp_path) == ["sessions.json"]
    record = real_state.store.get("att-ep")
    assert record is not None
    assert record.attached is True
    assert record.token == "token-att-ep"


def test_attach_saves_the_listed_variant_and_shape(
    real_state, tmp_path, mocker, ws_connect
):
    _listing(real_state, tmp_path, mocker)
    listed = ListedAssignment(
        accelerator=Accelerator.T4,
        endpoint="att-ep",
        variant=AssignmentVariant.GPU,
        machineShape=Shape.HIGH_RAM,
        runtimeProxyInfo=RuntimeProxyInfo(
            token="t", tokenExpiresInSeconds=3600, url="https://att-ep"
        ),
    )
    mocker.patch.object(real_state.client, "list_assignments", return_value=[listed])

    result = runner.invoke(app, list(ATTACH_ARGV))

    assert result.exit_code == 0, result.output
    record = real_state.store.get("att-ep")
    assert record is not None
    assert (record.variant, record.machine_shape) == (
        AssignmentVariant.GPU.name,
        Shape.HIGH_RAM.name,
    )


def _bad_status(status: int) -> websocket.WebSocketBadStatusException:
    return websocket.WebSocketBadStatusException(
        f"Handshake status {status}", status, resp_body=b""
    )


def _session_bytes(tmp_path) -> bytes | None:
    path = tmp_path / "sessions.json"
    return path.read_bytes() if path.exists() else None


@pytest.mark.parametrize("records", [(), (ATT,)], ids=["new", "known"])
@pytest.mark.parametrize(
    "failure",
    [
        _bad_status(401),
        _bad_status(403),
        _bad_status(404),
        _bad_status(502),
        OSError("unreachable"),
    ],
    ids=["401", "403", "404", "502", "connect-error"],
)
def test_failed_handshake_leaves_the_store(
    real_state, tmp_path, mocker, ws_connect, failure, records
):
    _listing(real_state, tmp_path, mocker, "att-ep", records=records)
    ws_connect.side_effect = failure
    before = _session_bytes(tmp_path)

    result = runner.invoke(app, list(ATTACH_ARGV))

    assert result.exit_code == 1
    assert _session_bytes(tmp_path) == before
    assert _requested(real_state) == ["assignments"]


def test_missing_key_on_attach_leaves_the_store(
    real_state, tmp_path, mocker, ws_connect
):
    _listing(real_state, tmp_path, mocker, "att-ep", records=(ATT,))
    mocker.patch.object(ssh_module, "_resolve_pubkey", REAL_RESOLVE_PUBKEY)
    before = _session_bytes(tmp_path)

    result = runner.invoke(app, list(ATTACH_ARGV))

    assert result.exit_code == 2
    assert _session_bytes(tmp_path) == before
    ws_connect.assert_not_called()


def test_on_connect_error_closes_websocket_without_bridging(
    real_state, tmp_path, mocker, ws_connect
):
    _listing(real_state, tmp_path, mocker, "att-ep")
    close = mocker.patch.object(websocket.WebSocket, "close")
    bridge = mocker.patch.object(ssh_module, "_bridge_proxy_mode")
    mocker.patch.object(
        real_state.store,
        "add",
        side_effect=StoreFileError("sessions.json", "it is damaged"),
    )

    result = runner.invoke(app, list(ATTACH_ARGV))

    assert result.exit_code == 1
    bridge.assert_not_called()
    close.assert_called_once()


def test_attach_refreshes_the_known_record(real_state, tmp_path, mocker, ws_connect):
    _listing(real_state, tmp_path, mocker, "att-ep", records=[ATT])

    result = runner.invoke(app, list(ATTACH_ARGV))

    assert result.exit_code == 0, result.output
    assert list(real_state.store.list()) == ["att"]
    refreshed = real_state.store.get("att")
    assert refreshed is not None
    assert refreshed.token == "token-att-ep"


def _child_argv(mode: str) -> list[str]:
    argv = shlex.split(ssh_module._proxy_command(fresh_session(*ATT), None, mode))
    return argv[argv.index("colab_cli.cli") + 1 :]


def test_child_of_a_pruned_record_listed_saves_attached_record(
    real_state, tmp_path, mocker, ws_connect
):
    _listing(real_state, tmp_path, mocker, "att-ep")
    child = _child_argv("cmd")

    result = runner.invoke(app, child)

    assert "-s" not in child
    assert result.exit_code == 0, result.output
    assert _requested(real_state) == ["assignments"]
    assert _query(ws_connect)["colab-client-agent"] == [
        CLI_AGENT,
        "ssh-mode-cmd",
        "ssh-attach",
    ]
    saved = real_state.store.list()
    assert {k: s.endpoint for k, s in saved.items()} == {"att-ep": "att-ep"}
    assert saved["att-ep"].attached is True


def test_child_of_a_pruned_record_ended_fails_without_connecting(
    real_state, tmp_path, mocker, ws_connect
):
    _listing(real_state, tmp_path, mocker)
    child = _child_argv("cmd")

    result = runner.invoke(app, child)

    assert "-s" not in child
    assert result.exit_code == 1
    assert _requested(real_state) == ["assignments"]
    ws_connect.assert_not_called()


@pytest.mark.parametrize(
    ("argv", "remaining"),
    [
        (["stop", "-s", "att-ep"], []),
        (["ssh", "--proxy-mode", "--rm", "-s", "att-ep"], []),
        (["ssh", "--rm", "-s", "att-ep"], ["att-ep"]),
    ],
    ids=["stop", "proxy-rm", "interactive-rm"],
)
def test_attached_runtime_outlives_stop_and_rm(
    real_state, tmp_path, mocker, ws_connect, argv, remaining
):
    _listing(real_state, tmp_path, mocker, "att-ep")
    assert runner.invoke(app, list(ATTACH_ARGV)).exit_code == 0

    result = runner.invoke(app, argv)

    assert result.exit_code == 0, result.output
    assert unassigned_endpoints(real_state) == set()
    assert list(real_state.store.list()) == remaining
    assert _store_files(tmp_path) == ["sessions.json"]


@pytest.mark.parametrize("listed", [(), ("other-ep",)], ids=["none", "other"])
def test_unlisted_endpoint_creates_nothing(
    real_state, tmp_path, mocker, ws_connect, listed
):
    _listing(real_state, tmp_path, mocker, *listed)

    result = runner.invoke(app, list(ATTACH_ARGV))

    assert result.exit_code == 1
    assert "'att-ep' is not one of your runtimes" in result.output
    ws_connect.assert_not_called()
    assert _requested(real_state) == ["assignments"]
    assert _store_files(tmp_path) == []


def test_listing_error_creates_nothing(real_state, tmp_path, mocker, ws_connect):
    real_state._store = StateStore(str(tmp_path / "sessions.json"))
    use_guarded_client(real_state, mocker)

    result = runner.invoke(app, list(ATTACH_ARGV))

    assert result.exit_code == 1
    assert "could not list your runtimes (RuntimeError)" in result.output
    assert "tun/m" not in result.output
    ws_connect.assert_not_called()
    assert _requested(real_state) == ["assignments"]
    assert _store_files(tmp_path) == []


@pytest.mark.parametrize("cmd", [[], ["--", "ls"]], ids=["shell", "command"])
def test_attach_without_proxy_mode_is_refused(
    real_state, tmp_path, mocker, ws_connect, cmd
):
    _listing(real_state, tmp_path, mocker, "att-ep", records=[CLI, ATT])
    spawn = mocker.patch.object(ssh_module.subprocess, "call")
    before = _session_bytes(tmp_path)

    result = runner.invoke(app, ["ssh", "--attach", "att-ep", *cmd])

    assert result.exit_code == 2
    assert result.output == "[colab] --attach needs --proxy-mode.\n"
    assert _requested(real_state) == []
    spawn.assert_not_called()
    ws_connect.assert_not_called()
    assert _session_bytes(tmp_path) == before


@pytest.mark.parametrize(
    "argv",
    [
        ["ssh", "--proxy-mode", "--attach", "../att-ep"],
        [*ATTACH_ARGV, "-s", "att"],
        [*ATTACH_ARGV, "--gpu", "T4"],
        [*ATTACH_ARGV, "--tpu", "v5e1"],
        [*ATTACH_ARGV, "--high-mem"],
        [*ATTACH_ARGV, "--force"],
    ],
    ids=["bad-ep", "session", "gpu", "tpu", "high-mem", "force"],
)
def test_attach_takes_no_session_shape_or_force(
    real_state, tmp_path, mocker, ws_connect, argv
):
    _listing(real_state, tmp_path, mocker, "att-ep")
    kill_sshd = mocker.patch.object(ssh_module, "_killStaleSshd")

    result = runner.invoke(app, argv)

    assert result.exit_code == 2, result.output
    assert _requested(real_state) == []
    ws_connect.assert_not_called()
    kill_sshd.assert_not_called()


def test_attach_ignores_rm(real_state, tmp_path, mocker, ws_connect):
    _listing(real_state, tmp_path, mocker, "att-ep")

    result = runner.invoke(app, [*ATTACH_ARGV, "--rm"])

    assert result.exit_code == 0, result.output
    assert "--rm ignored with --attach" in result.output
    assert unassigned_endpoints(real_state) == set()


@pytest.mark.parametrize(
    "argv",
    [
        ["ssh", "-s", "att", "--force"],
        ["ssh", "--proxy-mode", "-s", "att", "--force"],
        ["ssh", "-s", "att", "--force", "--", "ls"],
        ["ssh", "--force"],
    ],
    ids=["shell", "proxy", "cmd", "bare"],
)
def test_force_on_stored_attached_session_is_refused(
    real_state, tmp_path, mocker, ws_connect, argv
):
    _listing(real_state, tmp_path, mocker, "att-ep", records=[ATT])
    kill_sshd = mocker.patch.object(ssh_module, "_killStaleSshd")
    spawn = mocker.patch.object(ssh_module.subprocess, "call")

    result = runner.invoke(app, argv)

    assert result.exit_code == 2, result.output
    assert "--force cannot be used on an attached session" in result.stderr
    kill_sshd.assert_not_called()
    ws_connect.assert_not_called()
    spawn.assert_not_called()


@pytest.mark.parametrize(
    "record",
    [("my run", "att-ep", False), ("att-ep", "mine-ep", False)],
    ids=["endpoint", "name"],
)
def test_attach_refuses_a_cli_session(real_state, tmp_path, mocker, ws_connect, record):
    _listing(real_state, tmp_path, mocker, "att-ep", records=[record])
    before = _session_bytes(tmp_path)

    result = runner.invoke(app, list(ATTACH_ARGV))

    assert result.exit_code == 1
    assert f"`colab ssh -s {shlex.quote(record[0])}`" in result.output
    assert _requested(real_state) == []
    ws_connect.assert_not_called()
    assert _session_bytes(tmp_path) == before


def test_attach_refuses_a_damaged_sessions_file(
    real_state, tmp_path, mocker, ws_connect
):
    _listing(real_state, tmp_path, mocker, "att-ep")
    (tmp_path / "sessions.json").write_text("not json")

    result = runner.invoke(app, list(ATTACH_ARGV))

    assert result.exit_code == 1
    assert "damaged" in result.output
    assert _requested(real_state) == []
    ws_connect.assert_not_called()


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


SHELL_AND_COMMAND = pytest.mark.parametrize(
    "cmd", [[], ["--", "ls"]], ids=["shell", "command"]
)
NO_FORWARDING = [
    item
    for opt in (
        "ForwardAgent=no",
        "ForwardX11=no",
        "ControlMaster=no",
        "ControlPath=none",
        "ClearAllForwardings=yes",
        "GSSAPIDelegateCredentials=no",
        "Tunnel=no",
    )
    for item in ("-o", opt)
]
FORWARDING_ENTRIES = {
    "stored-name": (["-s", "att"], [CLI, ATT], True),
    "bare-sole-attached": ([], [ATT], True),
    "cli-session": (["-s", "cli"], [CLI, ATT], False),
}
ARGV_SHAPES = {
    "command-tty": (["--", "ls"], True, []),
    "shell-key": ([], False, ["-i", "/k"]),
    "command-key": (["--", "ls"], False, ["-i", "/k"]),
}


@SHELL_AND_COMMAND
@pytest.mark.parametrize("entry", FORWARDING_ENTRIES)
def test_attached_sessions_turn_forwarding_off(
    real_state, tmp_path, mocker, entry, cmd
):
    target, records, attached = FORWARDING_ENTRIES[entry]
    _listing(real_state, tmp_path, mocker, "att-ep", "cli-ep", records=records)
    spawn = mocker.patch.object(ssh_module.subprocess, "call", return_value=0)

    result = runner.invoke(app, ["ssh", *target, *cmd])

    assert result.exit_code == 0, result.output
    argv = spawn.call_args.args[0]
    head = argv[: argv.index("root@colab-runtime")]
    windows = [head[i : i + len(NO_FORWARDING)] for i in range(len(head))]
    assert (NO_FORWARDING in windows) is attached
    assert ("ForwardAgent=no" in argv) is attached


@pytest.mark.parametrize("shape", ARGV_SHAPES)
@pytest.mark.parametrize("entry", ["stored-name", "bare-sole-attached"])
def test_attached_forwarding_stays_off_with_a_tty_or_key(
    real_state, tmp_path, mocker, entry, shape
):
    target, records, _ = FORWARDING_ENTRIES[entry]
    cmd, tty, key = ARGV_SHAPES[shape]
    _listing(real_state, tmp_path, mocker, "att-ep", "cli-ep", records=records)
    mocker.patch.object(execution, "is_stdin_tty", return_value=tty)
    mocker.patch.object(execution, "is_stdout_tty", return_value=tty)
    mocker.patch("colab_cli.auto_update.run_background_check")
    spawn = mocker.patch.object(ssh_module.subprocess, "call", return_value=0)

    result = runner.invoke(app, ["ssh", *target, *key, *cmd])

    assert result.exit_code == 0, result.output
    argv = spawn.call_args.args[0]
    host = argv.index("root@colab-runtime")
    assert argv[host - 1] == ("-t" if tty or not cmd else "-T")
    start = argv.index("LogLevel=ERROR") + 1
    assert argv[start : host - 1] == [*NO_FORWARDING, *key]
