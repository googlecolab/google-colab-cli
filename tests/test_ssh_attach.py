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
import io
import json
import shlex
import socket
from types import MappingProxyType
from unittest.mock import MagicMock, create_autospec
import urllib.request
from urllib.parse import parse_qs, urlparse

from google.auth.credentials import Credentials
import jupyter_kernel_client
import pytest
import websocket
from session_fakes import (
    ATT,
    ATT2,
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
    AttachedRuntimeError,
    COLAB_CLIENT_AGENT_HEADER,
    ListedAssignment,
    RuntimeProxyInfo,
    Shape,
)
from colab_cli.commands import execution
from colab_cli.commands import session as session_cmd
from colab_cli.commands import ssh as ssh_module
from colab_cli.commands import ssh_attach
from colab_cli.runtime import ColabRuntime
from colab_cli.state import SessionState, StateStore, StoreFileError, cli_command

runner = CliRunner()
ATTACH_ARGV = tuple(shlex.split("colab ssh --proxy-mode --attach att-ep")[1:])
CLI_AGENT = COLAB_CLIENT_AGENT_HEADER["value"]
REAL_RESOLVE_PUBKEY = ssh_module._resolve_pubkey


@pytest.fixture
def ws_connect(mocker):
    mocker.patch.object(ssh_module, "_resolve_pubkey", return_value="pk", autospec=True)
    mocker.patch.object(ssh_module, "_bridge_proxy_mode", return_value=0, autospec=True)
    mocker.patch.object(
        ssh_module, "_run_interactive_ssh", return_value=0, autospec=True
    )
    return mocker.patch.object(websocket.WebSocket, "connect", autospec=True)


_IMPORTED_GLOBALS = MappingProxyType(
    {m: MappingProxyType(dict(vars(m))) for m in (ssh_module, ssh_attach)}
)


@pytest.fixture(autouse=True)
def fresh_cli_modules() -> None:
    for module, imported in _IMPORTED_GLOBALS.items():
        current = vars(module)
        for name in set(current) - set(imported):
            del current[name]
        current.update(imported)


def _listing(local_state, tmp_path, mocker, *endpoints, records=()):
    local_state._store = StateStore(str(tmp_path / "sessions.json"))
    for args in records:
        local_state.store.add(fresh_session(*args))
    use_guarded_client(local_state, mocker, AssignmentsSession(*endpoints))


def _requested(local_state):
    return [url.split("/tun/m/")[-1] for _, url in local_state.client.session.requests]


def _query(connect):
    return parse_qs(urlparse(connect.call_args.args[1]).query)


def _store_files(tmp_path):
    return sorted(p.name for p in tmp_path.glob("sessions*.json"))


def test_attach_bridges_a_listed_runtime(real_state, tmp_path, mocker, ws_connect):
    _listing(real_state, tmp_path, mocker, "other-ep", "att-ep")

    result = runner.invoke(app, list(ATTACH_ARGV))

    assert result.exit_code == 0, result.output
    assert urlparse(ws_connect.call_args.args[1]).netloc == "att-ep"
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
    mocker.patch.object(
        real_state.client, "list_assignments", return_value=[listed], autospec=True
    )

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
    mocker.patch.object(ssh_module, "_resolve_pubkey", new=REAL_RESOLVE_PUBKEY)
    before = _session_bytes(tmp_path)

    result = runner.invoke(app, list(ATTACH_ARGV))

    assert result.exit_code == 2
    assert _session_bytes(tmp_path) == before
    ws_connect.assert_not_called()


def test_on_connect_error_closes_websocket_without_bridging(
    real_state, tmp_path, mocker, ws_connect
):
    _listing(real_state, tmp_path, mocker, "att-ep")
    close = mocker.patch.object(websocket.WebSocket, "close", autospec=True)
    bridge = ssh_module._bridge_proxy_mode
    mocker.patch.object(
        real_state.store,
        "save_attached",
        side_effect=StoreFileError("sessions.json", "it is damaged"),
        autospec=True,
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
    assert "No runtime 'att-ep' found for" in result.output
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


SHELL_AND_COMMAND = pytest.mark.parametrize(
    "cmd", [[], ["--", "ls"]], ids=["shell", "command"]
)


@pytest.mark.parametrize(
    "argv",
    [
        ["ssh", "--proxy-mode", "--attach", "att-ep", "--", "ls"],
        ["ssh", "--proxy-mode", "--attach", "../att-ep"],
        ["ssh", "--attach", "../att-ep", "--", "ls"],
        [*ATTACH_ARGV, "-s", "att"],
        [*ATTACH_ARGV, "--gpu", "T4"],
        [*ATTACH_ARGV, "--gpu", ""],
        [*ATTACH_ARGV, "--tpu", "v5e1"],
        [*ATTACH_ARGV, "--tpu", ""],
        [*ATTACH_ARGV, "--high-mem"],
        [*ATTACH_ARGV, "--force"],
        ["ssh", "--attach", "att-ep", "--force"],
        ["ssh", "--attach", "att-ep", "--force", "--", "ls"],
    ],
    ids=[
        "p-cmd",
        "bad",
        "bad-cmd",
        "s",
        "gpu",
        "gpu-empty",
        "tpu",
        "tpu-empty",
        "ram",
        "f-p",
        "f-s",
        "f-c",
    ],
)
def test_attach_takes_no_session_shape_or_force(
    real_state, tmp_path, mocker, ws_connect, argv
):
    _listing(real_state, tmp_path, mocker, "att-ep")
    kill_sshd = mocker.patch.object(ssh_module, "_killStaleSshd", autospec=True)
    spawn = mocker.patch.object(ssh_module.subprocess, "call", autospec=True)

    result = runner.invoke(app, argv)

    assert result.exit_code == 2, result.output
    assert _requested(real_state) == []
    ws_connect.assert_not_called()
    kill_sshd.assert_not_called()
    spawn.assert_not_called()


def _child_of(ssh_call) -> list[str]:
    proxy = next(a for a in ssh_call.args[0] if a.startswith("ProxyCommand="))
    words = shlex.split(proxy.removeprefix("ProxyCommand="))
    return words[words.index("colab_cli.cli") + 1 :]


def _setup_attach_shell_test(real_state, tmp_path, mocker, listed, records, spawn_code):
    _listing(real_state, tmp_path, mocker, *(listed or []), records=records)
    if listed is None:
        use_guarded_client(real_state, mocker)
    mocker.patch.object(ssh_module, "_resolve_pubkey", return_value="pk", autospec=True)
    mocker.patch.object(ssh_module, "_bridge_proxy_mode", return_value=0, autospec=True)
    mocker.patch.object(websocket.WebSocket, "connect", autospec=True)
    refusal = AssertionError("attach never creates a runtime")
    mocker.patch.object(session_cmd, "new", side_effect=refusal, autospec=True)
    mocker.patch.object(
        ssh_module, "_auto_create_session", side_effect=refusal, autospec=True
    )
    guards = _block_other_traffic(mocker)
    spawn = mocker.patch.object(
        ssh_module.subprocess, "call", return_value=spawn_code, autospec=True
    )
    return guards, spawn


@SHELL_AND_COMMAND
@pytest.mark.parametrize(
    ("listed", "records"),
    [
        (["other-ep"], [CLI]),
        (None, [CLI]),
        (["other-ep"], [CLI, ("att-ep", "att-ep", True)]),
        (None, [CLI, ("att-ep", "att-ep", True)]),
    ],
    ids=["unlisted", "listing-error", "stale-unlisted", "stale-listing-error"],
)
def test_attach_shell_and_command_refuse_without_spawning_ssh(
    real_state, tmp_path, mocker, listed, records, cmd
):
    guards, spawn = _setup_attach_shell_test(
        real_state, tmp_path, mocker, listed, records, 1
    )
    cli_record = real_state.store.get("cli")
    before = _session_bytes(tmp_path)

    result = runner.invoke(app, ["ssh", "--attach", "att-ep", *cmd])

    assert result.exit_code == 1, result.output
    assert _session_bytes(tmp_path) == before
    spawn.assert_not_called()
    assert _requested(real_state) == ["assignments"]
    for guard in guards:
        guard.assert_not_called()
    assert real_state.store.get("cli") == cli_record


@SHELL_AND_COMMAND
def test_attach_shell_and_command_connect_and_reuse_attach_child(
    real_state, tmp_path, mocker, cmd
):
    guards, spawn = _setup_attach_shell_test(
        real_state, tmp_path, mocker, ["att-ep"], [CLI], 7
    )
    cli_record = real_state.store.get("cli")
    before = _session_bytes(tmp_path)

    result = runner.invoke(app, ["ssh", "--attach", "att-ep", *cmd])

    assert result.exit_code == 7, result.output
    assert _session_bytes(tmp_path) == before
    spawn.assert_called_once()
    assert spawn.call_args.args[0][-1].endswith("; ls" if cmd else " -l")
    child = _child_of(spawn.call_args)
    mode = "cmd" if cmd else "interactive"
    assert child == [*ATTACH_ARGV, "--colab-internal-mode", mode]
    assert runner.invoke(app, child).exit_code == 0
    assert _requested(real_state) == ["assignments", "assignments"]
    for guard in guards:
        guard.assert_not_called()
    assert real_state.store.get("cli") == cli_record


@SHELL_AND_COMMAND
def test_attach_shell_and_command_propagate_ssh_exit_code(
    real_state, tmp_path, mocker, cmd
):
    guards, spawn = _setup_attach_shell_test(
        real_state, tmp_path, mocker, ["att-ep"], [], 255
    )
    before = _session_bytes(tmp_path)

    result = runner.invoke(app, ["ssh", "--attach", "att-ep", *cmd])

    assert result.exit_code == 255, result.output
    assert _session_bytes(tmp_path) == before
    spawn.assert_called_once()
    assert _requested(real_state) == ["assignments"]
    for guard in guards:
        guard.assert_not_called()


@SHELL_AND_COMMAND
@pytest.mark.parametrize(
    ("listed", "child_code"),
    [(["att-ep"], 0), ([], 1)],
    ids=["pruned", "pruned-ended"],
)
def test_attached_record_shell_and_command_child_follows_listing(
    real_state, tmp_path, mocker, listed, child_code, cmd
):
    guards, spawn = _setup_attach_shell_test(
        real_state,
        tmp_path,
        mocker,
        listed,
        [CLI, ("att-ep", "att-ep", True)],
        7,
    )
    cli_record = real_state.store.get("cli")
    before = _session_bytes(tmp_path)

    result = runner.invoke(app, ["ssh", "-s", "att-ep", *cmd])

    assert result.exit_code == 7, result.output
    assert _session_bytes(tmp_path) == before
    spawn.assert_called_once()
    child = _child_of(spawn.call_args)
    mode = "cmd" if cmd else "interactive"
    assert child == [*ATTACH_ARGV, "--colab-internal-mode", mode]
    real_state.store.remove("att-ep", attached=True)
    real_state.client.session.endpoints = listed
    assert runner.invoke(app, child).exit_code == child_code
    assert _requested(real_state) == ["assignments"]
    for guard in guards:
        guard.assert_not_called()
    assert real_state.store.get("cli") == cli_record


@SHELL_AND_COMMAND
def test_attach_shell_and_command_ignore_rm_once(real_state, tmp_path, mocker, cmd):
    _listing(real_state, tmp_path, mocker, "att-ep", records=[ATT])
    spawn = mocker.patch.object(
        ssh_module.subprocess, "call", return_value=0, autospec=True
    )
    before = _session_bytes(tmp_path)

    result = runner.invoke(app, ["ssh", "--attach", "att-ep", "--rm", *cmd])

    assert result.exit_code == 0, result.output
    assert result.output.count("--rm ignored") == 1
    spawn.assert_called_once()
    assert unassigned_endpoints(real_state) == set()
    assert _session_bytes(tmp_path) == before


@SHELL_AND_COMMAND
def test_bare_ssh_on_a_sole_attached_record_attaches(real_state, tmp_path, mocker, cmd):
    _listing(real_state, tmp_path, mocker, "att-ep", records=[ATT])
    spawn = mocker.patch.object(
        ssh_module.subprocess, "call", return_value=0, autospec=True
    )

    result = runner.invoke(app, ["ssh", *cmd])

    assert result.exit_code == 0, result.output
    mode = "cmd" if cmd else "interactive"
    assert _child_of(spawn.call_args) == [*ATTACH_ARGV, "--colab-internal-mode", mode]
    assert _requested(real_state) == ["assignments"]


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
    kill_sshd = mocker.patch.object(ssh_module, "_killStaleSshd", autospec=True)
    spawn = mocker.patch.object(ssh_module.subprocess, "call", autospec=True)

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
    "tokeninfo, account",
    [
        ({"email": "me@example.com"}, "the account me@example.com"),
        (OSError("offline"), "the account this CLI uses (see `colab whoami`)"),
        ({"aud": "x"}, "the account this CLI uses (see `colab whoami`)"),
        ({"email": None}, "the account this CLI uses (see `colab whoami`)"),
        ({"email": ""}, "the account this CLI uses (see `colab whoami`)"),
        ({"email": "   "}, "the account this CLI uses (see `colab whoami`)"),
        (
            {"email": "me@example.com\u202e\x07"},
            "the account this CLI uses (see `colab whoami`)",
        ),
    ],
    ids=[
        "named",
        "unnamed",
        "no-email",
        "non-string-email",
        "empty-email",
        "whitespace-email",
        "unprintable",
    ],
)
def test_unlisted_endpoint_names_the_account(
    real_state, tmp_path, mocker, ws_connect, tokeninfo, account
):
    _listing(real_state, tmp_path, mocker, "other-ep")
    credentials = create_autospec(Credentials, instance=True)
    credentials.token = None
    credentials.valid = False

    def refresh_token(_request):
        credentials.token = "cli-token"

    credentials.refresh.side_effect = refresh_token
    real_state.client.session.credentials = credentials
    real_state.client.colab_domain = "https://colab.example.test"
    urlopen = mocker.patch.object(urllib.request, "urlopen", autospec=True)
    if isinstance(tokeninfo, Exception):
        urlopen.side_effect = tokeninfo
    else:
        urlopen.return_value = io.BytesIO(json.dumps(tokeninfo).encode())

    result = runner.invoke(app, list(ATTACH_ARGV))

    assert result.exit_code == 1
    assert result.output.replace("\n", "").isprintable(), result.output
    expected = (
        f"No runtime 'att-ep' found for {account} on colab.example.test. "
        "Sandbox, local and custom GCE runtimes are not listed. Open the "
        "runtime with that account on that site, or check the endpoint id."
    )
    assert expected in result.output
    assert "cli-token" not in result.output
    assert "access_token=cli-token" in urlopen.call_args.args[0]
    ws_connect.assert_not_called()


def _block_other_traffic(mocker) -> list[MagicMock]:
    blocked = [
        (socket, "getaddrinfo"),
        (socket, "create_connection"),
        (socket.socket, "connect"),
        (socket.socket, "connect_ex"),
        (websocket, "create_connection"),
    ]
    built = [
        (ColabRuntime, "__init__"),
        (jupyter_kernel_client.KernelClient, "__init__"),
    ]
    refusal = OSError("network use outside the test's fakes")
    guards = [
        mocker.patch.object(o, a, side_effect=refusal, autospec=True)
        for o, a in blocked
    ]
    guards.extend(
        mocker.patch.object(o, a, return_value=None, autospec=True) for o, a in built
    )
    return guards


def test_proxy_mode_connects_stored_cli_session_without_listing(
    real_state, tmp_path, mocker, ws_connect
):
    _listing(real_state, tmp_path, mocker, "cli-ep", records=[CLI])

    result = runner.invoke(app, ["ssh", "--proxy-mode", "-s", "cli"])

    assert result.exit_code == 0, result.output
    assert _requested(real_state) == []


def test_proxy_mode_creates_runtime_when_name_is_unlisted(
    real_state, tmp_path, mocker, ws_connect
):
    _listing(real_state, tmp_path, mocker, "other-ep", records=[CLI])

    result = runner.invoke(app, ["ssh", "--proxy-mode", "-s", "job"])

    assert result.exit_code == 1, result.output
    assert "/tun/m/assign?" in str(result.exception)
    assert "Creating runtime 'job'" in result.output
    paths = [request.partition("?")[0] for request in _requested(real_state)]
    assert paths == ["assignments", "assign"]


def test_proxy_mode_refuses_to_create_runtime_named_after_listed_one(
    real_state, tmp_path, mocker, ws_connect
):
    _listing(real_state, tmp_path, mocker, "m-s-abc123", records=[CLI])

    result = runner.invoke(app, ["ssh", "--proxy-mode", "-s", "m-s-abc123"])

    assert result.exit_code == 1, result.output
    assert _requested(real_state) == ["assignments"]
    assert "Creating runtime" not in result.output
    attach = cli_command("ssh --proxy-mode", "m-s-abc123", option="--attach")
    assert attach in result.output


def test_proxy_mode_refuses_to_create_runtime_on_listing_error(
    real_state, tmp_path, mocker, ws_connect
):
    _listing(real_state, tmp_path, mocker, records=[CLI])
    use_guarded_client(real_state, mocker)

    result = runner.invoke(app, ["ssh", "--proxy-mode", "-s", "m-s-abc123"])

    assert result.exit_code == 1, result.output
    assert _requested(real_state) == ["assignments"]
    assert "Creating runtime" not in result.output
    attach = cli_command("ssh --proxy-mode", "m-s-abc123", option="--attach")
    assert attach not in result.output


@pytest.mark.parametrize("flag", ["--gpu", "--tpu"])
def test_proxy_mode_refuses_a_bad_accelerator_before_listing(
    real_state, tmp_path, mocker, ws_connect, flag
):
    real_state._store = StateStore(str(tmp_path / "sessions.json"))
    use_guarded_client(real_state, mocker, AssignmentsSession("job"))
    argv = ["ssh", "--proxy-mode", "-s", "job", flag, "typo"]

    result = runner.invoke(app, argv)

    assert result.exit_code == 2, result.output
    assert f"Invalid value for {flag}: unsupported value 'typo'" in result.output
    assert _requested(real_state) == []
    ws_connect.assert_not_called()


def test_attach_keeps_other_attached_sessions(real_state, tmp_path, mocker, ws_connect):
    _listing(real_state, tmp_path, mocker, "att-ep", ATT2[1], records=[ATT2])

    assert runner.invoke(app, list(ATTACH_ARGV)).exit_code == 0

    kept = real_state.store.get(ATT2[0])
    assert kept is not None and kept.attached is True
    with pytest.raises(AttachedRuntimeError):
        real_state.client.unassign(ATT2[1])
    assert unassigned_endpoints(real_state) == set()


@pytest.mark.parametrize(
    "listed, child, code, lookups",
    [
        (["att-ep"], False, 0, 0),
        (["other-ep"], False, 1, 1),
        (None, False, 1, 0),
        (["att-ep"], True, 0, 0),
    ],
    ids=["listed", "unlisted", "listing-error", "pruned-child"],
)
def test_attach_sends_only_the_listing_and_one_ssh_websocket(
    real_state, tmp_path, mocker, ws_connect, listed, child, code, lookups
):
    others = [CLI, ATT2]
    _listing(real_state, tmp_path, mocker, *(listed or []), records=others)
    if listed is None:
        use_guarded_client(real_state, mocker)
    credentials = create_autospec(Credentials, instance=True)
    credentials.token = "cli-token"
    credentials.valid = False
    real_state.client.session.credentials = credentials
    tokeninfo = mocker.patch.object(
        ssh_attach,
        "token_info",
        return_value={"email": "me@example.com"},
        autospec=True,
    )
    kept = {name: real_state.store.get(name) for name, _, _ in others}
    guards = _block_other_traffic(mocker)
    argv = _child_argv("cmd") if child else list(ATTACH_ARGV)

    result = runner.invoke(app, argv)

    assert result.exit_code == code, result.output
    assert _requested(real_state) == ["assignments"]
    paths = [urlparse(c.args[1]).path for c in ws_connect.call_args_list]
    assert paths == (["/colab/ssh"] if code == 0 else [])
    assert tokeninfo.call_count == credentials.refresh.call_count == lookups
    for guard in guards:
        guard.assert_not_called()
    assert {name: real_state.store.get(name) for name in kept} == kept


def test_sync_never_stores_a_runtime_it_does_not_know(real_state, tmp_path, mocker):
    _listing(real_state, tmp_path, mocker, "cli-ep", "browser-ep", records=[CLI])

    real_state.sync_sessions()

    assert list(json.loads((tmp_path / "sessions.json").read_text())) == ["cli"]
    assert _store_files(tmp_path) == ["sessions.json"]


ATTACHED_ADVICE = MappingProxyType(
    {
        (401, b""): (
            "Run `colab status` to refresh saved tokens",
            "reconnect it in the notebook",
        ),
        (404, b""): ("a past runtime version", "SSH is not enabled", "disconnected"),
        (429, b""): ("Already-active SSH session (HTTP 429)", "Disconnect it"),
        (429, b'{"error":"already-active-session","limit":2}'): (
            "2 of 2 SSH sessions in use",
        ),
        (502, b""): ("SSH server did not answer", "Try again"),
    }
)
FORBIDDEN_ON_ATTACH = ("colab new", "colab stop", "--attach", "--force")
ATTACHED_ENTRY_POINTS = MappingProxyType(
    {
        "attach": lambda: ([CLI, ATT], list(ATTACH_ARGV)),
        "shell-child": lambda: ([CLI, ATT], _child_argv("interactive")),
        "command-child": lambda: ([CLI, ATT], _child_argv("cmd")),
        "stored-name": lambda: ([CLI, ATT], ["ssh", "--proxy-mode", "-s", "att"]),
        "bare-sole-attached": lambda: ([ATT], ["ssh", "--proxy-mode"]),
    }
)
CLI_ADVICE = (
    (401, b"", "colab new"),
    (404, b"", "colab new"),
    (429, b"", "--force"),
    (429, b'{"error":"already-active-session","limit":2}', "--force"),
    (502, b"", "colab new"),
)


def _assert_attached_advice(output: str, status: int, body: bytes) -> None:
    assert f"(HTTP {status})" in output
    for expected in ATTACHED_ADVICE[(status, body)]:
        assert expected in output
    for forbidden in FORBIDDEN_ON_ATTACH:
        assert forbidden not in output


@pytest.mark.parametrize(
    ("status", "body"),
    list(ATTACHED_ADVICE),
    ids=["401", "404", "429", "429-limit", "502"],
)
@pytest.mark.parametrize("entry", sorted(ATTACHED_ENTRY_POINTS))
def test_attached_handshake_advice_matches_the_session(
    real_state, tmp_path, mocker, ws_connect, status, body, entry
):
    records, argv = ATTACHED_ENTRY_POINTS[entry]()
    _listing(real_state, tmp_path, mocker, "att-ep", records=records)
    ws_connect.side_effect = websocket.WebSocketBadStatusException(
        f"Handshake status {status}", status, resp_body=body
    )

    result = runner.invoke(app, argv)

    assert result.exit_code == 1
    _assert_attached_advice(result.output, status, body)


@pytest.mark.parametrize(
    ("status", "body"),
    list(ATTACHED_ADVICE),
    ids=["401", "404", "429", "429-limit", "502"],
)
def test_expired_attached_session_gets_attached_handshake_advice(
    real_state, tmp_path, mocker, ws_connect, status, body
):
    _listing(real_state, tmp_path, mocker, "att-ep", records=[CLI, ATT])
    expired = fresh_session(*ATT)
    expired.token_expires_at = datetime.now(timezone.utc) - timedelta(hours=1)
    real_state.store.add(expired)
    ws_connect.side_effect = websocket.WebSocketBadStatusException(
        f"Handshake status {status}", status, resp_body=body
    )

    result = runner.invoke(app, ["ssh", "--proxy-mode", "-s", "att"])

    assert result.exit_code == 1
    _assert_attached_advice(result.output, status, body)


@pytest.mark.parametrize(
    ("status", "body", "expected_cli"),
    CLI_ADVICE,
    ids=["401", "404", "429", "429-limit", "502"],
)
def test_cli_handshake_advice_matches_the_session(
    real_state, tmp_path, mocker, ws_connect, status, body, expected_cli
):
    _listing(real_state, tmp_path, mocker, "att-ep", records=[CLI, ATT])
    ws_connect.side_effect = websocket.WebSocketBadStatusException(
        f"Handshake status {status}", status, resp_body=body
    )

    result = runner.invoke(app, ["ssh", "--proxy-mode", "-s", "cli"])

    assert result.exit_code == 1
    assert f"(HTTP {status})" in result.output
    assert expected_cli in result.output


def test_stored_token_401_then_status_refreshes_it(
    real_state, tmp_path, mocker, ws_connect
):
    _listing(real_state, tmp_path, mocker, "att-ep", records=[ATT])
    ws_connect.side_effect = _bad_status(401)

    result = runner.invoke(app, ["ssh", "--proxy-mode", "-s", "att"])

    assert result.exit_code == 1
    assert "Run `colab status`" in result.output
    assert _query(ws_connect)["colab-runtime-proxy-token"] == ["t"]
    assert runner.invoke(app, ["status"]).exit_code == 0
    record = real_state.store.get("att")
    assert record is not None and record.attached and record.token == "token-att-ep"


def test_attached_session_gets_generic_advice_on_other_statuses(
    real_state, tmp_path, mocker, ws_connect
):
    _listing(real_state, tmp_path, mocker, records=[ATT])
    ws_connect.side_effect = _bad_status(403)

    result = runner.invoke(app, ["ssh", "--proxy-mode", "-s", "att"])

    assert result.exit_code == 1
    expected = (
        "[colab] Forbidden (HTTP 403): the server refused this request; the "
        "runtime-proxy token may lack permission for this action. (A runtime "
        "without SSH enabled returns 404, not 403.)\n"
    )
    assert result.output == expected


SECRET_RECORDS = MappingProxyType(
    {
        "endpoint": ("mine", "att-ep", False),
        "name": ("att-ep", "mine-ep", False),
        "attached-name": ("att-ep", "mine-ep", True),
    }
)
SECRET_ARGVS = MappingProxyType(
    {
        "proxy": ATTACH_ARGV,
        "shell": ("ssh", "--attach", "att-ep"),
        "command": ("ssh", "--attach", "att-ep", "--", "ls"),
    }
)


def _secret_record(kind: str) -> SessionState:
    name, endpoint, attached = SECRET_RECORDS[kind]
    secrets = {"url": f"https://{endpoint}", "token": f"token-{endpoint}"}
    return fresh_session(name, endpoint, attached).model_copy(update=secrets)


def _assert_no_attach_secrets(result, tmp_path, listed=()):
    secrets = ["wss://", "colab-runtime-proxy-token=", "Set-Cookie", "Cookie:"]
    for ep in ["att-ep", "mine-ep", *listed]:
        secrets.extend([f"token-{ep}", f"https://{ep}"])
    for text in (result.output, (tmp_path / "colab.log").read_text()):
        for secret in secrets:
            assert secret not in text


@pytest.mark.parametrize("argv", SECRET_ARGVS.values(), ids=SECRET_ARGVS)
@pytest.mark.parametrize(
    ("listed", "failure"),
    [
        (["att-ep"], None),
        (["other-ep"], None),
        (["att-ep"], _bad_status(404)),
    ],
    ids=["attached", "unlisted", "no-ssh"],
)
def test_attach_never_shows_or_logs_secrets(
    real_state, tmp_path, mocker, ws_connect, listed, failure, argv
):
    _listing(real_state, tmp_path, mocker, *listed)
    ws_connect.side_effect = failure
    mocker.patch.object(ssh_module.subprocess, "call", return_value=0, autospec=True)

    result = runner.invoke(app, list(argv))

    _assert_no_attach_secrets(result, tmp_path, listed)


@pytest.mark.parametrize("argv", SECRET_ARGVS.values(), ids=SECRET_ARGVS)
def test_attach_listing_error_never_shows_or_logs_secrets(
    real_state, tmp_path, mocker, ws_connect, argv
):
    _listing(real_state, tmp_path, mocker)
    use_guarded_client(real_state, mocker)
    mocker.patch.object(ssh_module.subprocess, "call", return_value=0, autospec=True)

    result = runner.invoke(app, list(argv))

    _assert_no_attach_secrets(result, tmp_path)


@pytest.mark.parametrize("argv", SECRET_ARGVS.values(), ids=SECRET_ARGVS)
@pytest.mark.parametrize(
    "kind",
    ["endpoint", "name", "attached-name"],
    ids=["cli-record", "cli-name", "attached-name"],
)
def test_attach_stored_clash_never_shows_or_logs_secrets(
    real_state, tmp_path, mocker, ws_connect, kind, argv
):
    _listing(real_state, tmp_path, mocker, "att-ep")
    real_state.store.add(_secret_record(kind))
    mocker.patch.object(ssh_module.subprocess, "call", return_value=0, autospec=True)

    result = runner.invoke(app, list(argv))

    _assert_no_attach_secrets(result, tmp_path, ["att-ep"])


@pytest.mark.parametrize("argv", SECRET_ARGVS.values(), ids=SECRET_ARGVS)
@pytest.mark.parametrize(
    "kind", ["endpoint", "name"], ids=["save-conflict", "save-conflict-by-name"]
)
def test_attach_listing_clash_never_shows_or_logs_secrets(
    real_state, tmp_path, mocker, ws_connect, kind, argv
):
    _listing(real_state, tmp_path, mocker, "att-ep")
    real_req = real_state.client.session.request

    def add_clash_before_request(method, url, **kwargs):
        if url.endswith("/assignments"):
            StateStore(str(tmp_path / "sessions.json")).add(_secret_record(kind))
        return real_req(method, url, **kwargs)

    real_state.client.session.request = add_clash_before_request
    mocker.patch.object(ssh_module.subprocess, "call", return_value=0, autospec=True)

    result = runner.invoke(app, list(argv))

    _assert_no_attach_secrets(result, tmp_path, ["att-ep"])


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
    spawn = mocker.patch.object(ssh_module.subprocess, "call", autospec=True)

    result = runner.invoke(app, argv)

    assert result.exit_code == 1, result.output
    assert result.stdout == ""
    assert "`colab ssh -s att`" in result.stderr
    assert "`colab stop -s cli2`" in result.stderr
    assert real_state.client.session.requests == []
    ws_connect.assert_not_called()
    spawn.assert_not_called()


NO_FORWARDING = tuple(
    item
    for opt in (
        "ForwardAgent=no",
        "ForwardX11=no",
        "ClearAllForwardings=yes",
        "GSSAPIDelegateCredentials=no",
        "Tunnel=no",
    )
    for item in ("-o", opt)
)
FORWARDING_ENTRIES = MappingProxyType(
    {
        "typed-attach": (("--attach", "att-ep"), (), True),
        "stored-name": (("-s", "att"), (CLI, ATT), True),
        "bare-sole-attached": ((), (ATT,), True),
        "cli-session": (("-s", "cli"), (CLI, ATT), False),
    }
)
ARGV_SHAPES = MappingProxyType(
    {
        "command-tty": (("--", "ls"), True, ()),
        "shell-key": ((), False, ("-i", "/k")),
        "command-key": (("--", "ls"), False, ("-i", "/k")),
    }
)


@SHELL_AND_COMMAND
@pytest.mark.parametrize("entry", FORWARDING_ENTRIES)
def test_attached_sessions_turn_forwarding_off(
    real_state, tmp_path, mocker, entry, cmd
):
    target, records, attached = FORWARDING_ENTRIES[entry]
    _listing(real_state, tmp_path, mocker, "att-ep", "cli-ep", records=records)
    spawn = mocker.patch.object(
        ssh_module.subprocess, "call", return_value=0, autospec=True
    )

    result = runner.invoke(app, ["ssh", *target, *cmd])

    assert result.exit_code == 0, result.output
    argv = spawn.call_args.args[0]
    head = argv[: argv.index("root@colab-runtime")]
    pairs = list(zip(head, head[1:]))
    assert pairs.count(("-o", "ControlMaster=no")) == 1
    assert pairs.count(("-o", "ControlPath=none")) == 1
    windows = [tuple(head[i : i + len(NO_FORWARDING)]) for i in range(len(head))]
    assert (NO_FORWARDING in windows) is attached
    assert ("ForwardAgent=no" in argv) is attached


@pytest.mark.parametrize("shape", ARGV_SHAPES)
@pytest.mark.parametrize("entry", ["typed-attach", "stored-name", "bare-sole-attached"])
def test_attached_forwarding_stays_off_with_a_tty_or_key(
    real_state, tmp_path, mocker, entry, shape
):
    target, records, _ = FORWARDING_ENTRIES[entry]
    cmd, tty, key = ARGV_SHAPES[shape]
    _listing(real_state, tmp_path, mocker, "att-ep", "cli-ep", records=records)
    mocker.patch.object(execution, "is_stdin_tty", return_value=tty, autospec=True)
    mocker.patch.object(execution, "is_stdout_tty", return_value=tty, autospec=True)
    spawn = mocker.patch.object(
        ssh_module.subprocess, "call", return_value=0, autospec=True
    )

    result = runner.invoke(app, ["ssh", *target, *key, *cmd])

    assert result.exit_code == 0, result.output
    argv = spawn.call_args.args[0]
    host = argv.index("root@colab-runtime")
    assert argv[host - 1] == ("-t" if tty or not cmd else "-T")
    start = argv.index("LogLevel=ERROR") + 1
    assert argv[start : host - 1] == [*NO_FORWARDING, *key]


def _shared_attached_session(real_state, tmp_path, mocker):
    _listing(real_state, tmp_path, mocker, "att-ep", records=[ATT, SHARED])
    shared = real_state.store.get("cli2")
    assert shared is not None and shared.attached is False
    assert real_state.store.is_attached_endpoint(shared.endpoint) is True
    return shared


def test_interactive_shell_hardens_shared_attached_endpoint(
    real_state, tmp_path, mocker
):
    shared = _shared_attached_session(real_state, tmp_path, mocker)
    spawn = mocker.patch.object(
        ssh_module.subprocess, "call", return_value=0, autospec=True
    )

    rc = ssh_module._run_interactive_shell(shared, None, created=False, rm=False)

    assert rc == 0
    argv = spawn.call_args.args[0]
    host = argv.index("root@colab-runtime")
    start = argv.index("LogLevel=ERROR") + 1
    assert tuple(argv[start : host - 1]) == NO_FORWARDING


def test_remote_command_hardens_shared_attached_endpoint(real_state, tmp_path, mocker):
    shared = _shared_attached_session(real_state, tmp_path, mocker)
    spawn = mocker.patch.object(
        ssh_module.subprocess, "call", return_value=0, autospec=True
    )

    rc = ssh_module._run_remote_command(shared, None, ["ls"])

    assert rc == 0
    argv = spawn.call_args.args[0]
    host = argv.index("root@colab-runtime")
    start = argv.index("LogLevel=ERROR") + 1
    assert tuple(argv[start : host - 1]) == NO_FORWARDING
