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
import json
import subprocess
from types import MappingProxyType
from unittest.mock import create_autospec

import pytest
import typer.main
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
    Client,
    PostAssignmentResponse,
    RuntimeProxyInfo,
)
from colab_cli.commands import automation as automation_cmd
from colab_cli.commands import execution as execution_cmd
from colab_cli.commands import run as run_cmd
from colab_cli.commands import session as session_cmd
from colab_cli import contents
from colab_cli.repl import ColabREPL
from colab_cli.runtime import ColabRuntime
from colab_cli.state import StateStore, StoreFileError

runner = CliRunner()

ATTACHED_ALLOWED = frozenset({"ssh", "stop", "sessions", "status"})
SESSION_INDEPENDENT = frozenset(
    {
        "help",
        "readme",
        "README",
        "skill",
        "SKILL",
        "version",
        "update",
        "whoami",
        "test-public-api",
        "pay",
        "usage",
        "log",
        "logout",
    }
)
ARGLESS = (
    "auth",
    "drivemount",
    "exec",
    "ls",
    "new",
    "repl",
    "restart-kernel",
    "start",
    "url",
)
ATTACHED_REFUSED = MappingProxyType(
    dict.fromkeys(ARGLESS, ())
    | {
        "download": ("x", "y"),
        "edit": ("x",),
        "install": ("pkg",),
        "rm": ("x",),
        "run": ("job.py",),
        "upload": ("job.py", "x"),
    }
)


def _assert_no_kernel_or_contents_request(local_state, contents):
    assert local_state.client.session.requests == []
    contents.assert_not_called()
    session_cmd.ColabRuntime.assert_not_called()
    execution_cmd.ColabRuntime.assert_not_called()
    automation_cmd.ColabRuntime.assert_not_called()
    run_cmd.ColabRuntime.assert_not_called()


def test_every_command_is_classified_for_attached_sessions():
    registered = set(typer.main.get_group(app).commands)

    listed = ATTACHED_ALLOWED | SESSION_INDEPENDENT | set(ATTACHED_REFUSED)
    assert registered == listed


@pytest.mark.parametrize("command", sorted(ATTACHED_REFUSED))
def test_attached_session_is_ssh_only(
    real_state, tmp_path, monkeypatch, mocker, command
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "job.py").write_text("print(1)\n")
    real_state.store.add(fresh_session(*ATT))
    real_state.store.add(fresh_session(*CLI))
    contents_request = mocker.patch.object(contents.requests, "request", autospec=True)
    before = (tmp_path / "sessions.json").read_bytes()

    args = [command, "-s", "att", *ATTACHED_REFUSED[command]]
    result = runner.invoke(app, args, input="print(1)\n")

    assert result.exit_code == 1, result.output
    assert "colab ssh -s att" in result.output
    _assert_no_kernel_or_contents_request(real_state, contents_request)
    assert (tmp_path / "sessions.json").read_bytes() == before


@pytest.mark.parametrize(
    "command", sorted(set(ATTACHED_REFUSED) - {"new", "run", "start"})
)
def test_cli_session_on_an_attached_runtime_is_refused(
    real_state, tmp_path, monkeypatch, mocker, command
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "job.py").write_text("print(1)\n")
    real_state.store.add(fresh_session(*ATT))
    real_state.store.add(fresh_session(*SHARED))
    contents_request = mocker.patch.object(contents.requests, "request", autospec=True)
    before = (tmp_path / "sessions.json").read_bytes()

    args = [command, "-s", "cli2", *ATTACHED_REFUSED[command]]
    result = runner.invoke(app, args, input="print(1)\n")

    assert result.exit_code == 1, result.output
    assert "colab ssh -s att" in result.output
    assert "colab stop -s cli2" in result.output
    _assert_no_kernel_or_contents_request(real_state, contents_request)
    assert (tmp_path / "sessions.json").read_bytes() == before


def test_refusal_precedes_token_refresh(real_state, tmp_path):
    expired = fresh_session(*ATT)
    expired.token_expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    real_state.store.add(fresh_session(*CLI))
    real_state.store.add(expired)
    before = (tmp_path / "sessions.json").read_bytes()

    result = runner.invoke(app, ["exec", "-s", "att"], input="print(1)\n")

    assert result.exit_code == 1, result.output
    assert "colab ssh -s att" in result.output
    assert real_state.client.session.requests == []
    assert (tmp_path / "sessions.json").read_bytes() == before


def test_url_refuses_attached_session(real_state, tmp_path):
    real_state.store.add(fresh_session(*ATT))
    before = (tmp_path / "sessions.json").read_bytes()

    result = runner.invoke(app, ["url", "-s", "att"])

    assert result.exit_code == 1, result.output
    assert "colab ssh -s att" in result.output
    assert "dbu=" not in result.output
    assert (tmp_path / "sessions.json").read_bytes() == before


def test_teardown_reads_attached_record_without_ssh_only_refusal(
    real_state, tmp_path, mocker
):
    use_guarded_client(real_state, mocker)
    mocker.patch.object(
        real_state.client,
        "assign",
        return_value=PostAssignmentResponse(
            accelerator=Accelerator.NONE,
            endpoint="job-ep",
            runtimeProxyInfo=RuntimeProxyInfo(
                token="t", tokenExpiresInSeconds=3600, url="https://job-ep"
            ),
            variant=AssignmentVariant.DEFAULT,
        ),
        autospec=True,
    )
    script = tmp_path / "job.py"
    script.write_text("print(1)\n")

    def attach_same_endpoint_mid_run(code, **kwargs):
        if "print(1)" in code:
            real_state.store.add(fresh_session("att", "job-ep", True))
        return []

    run_cmd.ColabRuntime.return_value.execute_code.side_effect = (
        attach_same_endpoint_mid_run
    )

    result = runner.invoke(app, ["run", "-s", "job", str(script)])

    assert result.exit_code == 0, result.output
    assert "colab ssh -s att" not in result.output
    assert real_state.client.session.requests == []
    run_cmd.ColabRuntime.return_value.stop.assert_called_once_with()
    assert real_state.store.get("att").attached is True
    assert real_state.store.get("job") is None
    assert "Forgot session 'job'; its runtime is attached" in result.output


PICK_COMMANDS = ("stop", *sorted(set(ATTACHED_REFUSED) - {"new", "run", "start"}))
BOTH_ASSIGNED = ("att-ep", "cli-ep")


def _seed_store(local_state, mocker, records, assigned):
    for record in records:
        local_state.store.add(fresh_session(*record))
    use_guarded_client(local_state, mocker, AssignmentsSession(*assigned))


@pytest.mark.parametrize("command", ["restart-kernel", "url"])
def test_unique_pick_skips_attached_and_shared_records(real_state, mocker, command):
    _seed_store(real_state, mocker, (ATT, SHARED, CLI), BOTH_ASSIGNED)

    result = runner.invoke(app, [command])

    assert result.exit_code == 0, result.output
    assert "Using unique session 'cli'" in result.output
    assert "att-ep" not in result.output


def test_bare_stop_releases_only_the_cli_runtime(real_state, mocker):
    _seed_store(real_state, mocker, (ATT, CLI), BOTH_ASSIGNED)

    result = runner.invoke(app, ["stop"])

    assert result.exit_code == 0, result.output
    assert unassigned_endpoints(real_state) == {"cli-ep"}
    assert real_state.store.get("att").attached is True


def _assert_only_attached_refusal(real_state, tmp_path, mocker, command, records):
    (tmp_path / "job.py").write_text("print(1)\n")
    _seed_store(real_state, mocker, records, ())
    contents_request = mocker.patch.object(contents.requests, "request", autospec=True)
    before = (tmp_path / "sessions.json").read_bytes()

    args = [command, *ATTACHED_REFUSED.get(command, ())]
    result = runner.invoke(app, args, input="print(1)\n")

    assert result.exit_code == 1, result.output
    assert "colab ssh -s att" in result.output
    assert "colab stop -s att" in result.output
    _assert_no_kernel_or_contents_request(real_state, contents_request)
    assert (tmp_path / "sessions.json").read_bytes() == before
    return result.output


@pytest.mark.parametrize("command", PICK_COMMANDS)
def test_single_attached_session_needs_explicit_command(
    real_state, tmp_path, monkeypatch, mocker, command
):
    monkeypatch.chdir(tmp_path)
    output = _assert_only_attached_refusal(
        real_state, tmp_path, mocker, command, (ATT,)
    )
    assert "also attached" not in output


@pytest.mark.parametrize("command", PICK_COMMANDS)
def test_multiple_attached_sessions_need_explicit_command(
    real_state, tmp_path, monkeypatch, mocker, command
):
    monkeypatch.chdir(tmp_path)
    output = _assert_only_attached_refusal(
        real_state, tmp_path, mocker, command, (ATT, ATT2)
    )
    assert "(also attached: att2)" in output


def test_stale_cli_and_attached_session_need_explicit_command(real_state, mocker):
    _seed_store(real_state, mocker, (ATT, CLI), ("att-ep",))

    result = runner.invoke(app, ["restart-kernel"])

    assert result.exit_code == 1, result.output
    assert "colab ssh -s att" in result.output
    assert "colab stop -s att" in result.output
    session_cmd.ColabRuntime.assert_not_called()


def test_bare_ssh_with_cli_and_attached_is_ambiguous(real_state, mocker):
    _seed_store(real_state, mocker, (ATT, CLI), BOTH_ASSIGNED)
    ssh_call = mocker.patch.object(subprocess, "call", return_value=0, autospec=True)

    result = runner.invoke(app, ["ssh"])

    assert result.exit_code == 1
    assert "Multiple active sessions found" in result.output
    ssh_call.assert_not_called()


@pytest.mark.parametrize(
    "args", [["ssh", "-s", "att"], ["ssh"]], ids=["named", "unique"]
)
def test_ssh_resolves_attached_session(real_state, mocker, args):
    _seed_store(real_state, mocker, (ATT,), ("att-ep",))
    ssh_call = mocker.patch.object(subprocess, "call", return_value=0, autospec=True)

    result = runner.invoke(app, args)

    assert result.exit_code == 0, result.output
    ssh_call.assert_called_once()
    ssh_args = ssh_call.call_args.args[0]
    assert any(
        arg.startswith("ProxyCommand=") and "--attach att-ep" in arg for arg in ssh_args
    )


@pytest.mark.parametrize("command", ["status", "sessions"])
def test_bare_listing_shows_attached(real_state, mocker, command):
    _seed_store(real_state, mocker, (ATT,), ("att-ep",))

    result = runner.invoke(app, [command])

    assert result.exit_code == 0, result.output
    assert result.output.startswith("[att] att-ep |")


def test_unsafe_store_file_is_a_one_line_error(real_state, tmp_path):
    (tmp_path / "real.json").write_text("{}")
    (tmp_path / "link.json").symlink_to(tmp_path / "real.json")

    result = runner.invoke(app, ["--config", str(tmp_path / "link.json"), "sessions"])

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert result.output.startswith("[colab] Error: Refusing to use")
    assert result.output.count("\n") == 1


def test_attached_runtime_error_is_a_one_line_error(real_state, mocker):
    refusal = AttachedRuntimeError("Refusing to unassign 'att-ep'")
    mocker.patch.object(real_state, "sync_sessions", side_effect=refusal, autospec=True)

    result = runner.invoke(app, ["status"])

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert result.output == "[colab] Error: Refusing to unassign 'att-ep'\n"


def test_attached_record_written_after_the_client_is_guarded(
    real_state, tmp_path, mocker
):
    _seed_store(real_state, mocker, (CLI,), ("cli-ep", "att-ep"))
    client = real_state.client
    assert real_state.store.is_attached_endpoint("att-ep") is False

    StateStore(str(tmp_path / "sessions.json")).add(fresh_session(*ATT))

    with pytest.raises(AttachedRuntimeError):
        client.unassign("att-ep")
    assert unassigned_endpoints(real_state) == set()


def test_damaged_sessions_file_blocks_unassign_and_stop(real_state, tmp_path, mocker):
    _seed_store(real_state, mocker, (CLI, SHARED, ATT), BOTH_ASSIGNED)
    sessions_file = tmp_path / "sessions.json"
    sessions_file.write_text("not json")
    before = sessions_file.read_bytes()

    with pytest.raises(StoreFileError, match="damaged"):
        real_state.client.unassign("cli-ep")
    with pytest.raises(StoreFileError, match="damaged"):
        real_state.get_session("cli2")
    status_res = runner.invoke(app, ["status"])
    stop_res = runner.invoke(app, ["stop", "-s", "cli2"])

    assert status_res.exit_code == 1
    assert stop_res.exit_code == 1
    assert stop_res.output.startswith("[colab] Error: Refusing to use")
    assert real_state.client.session.requests == []
    session_cmd.ColabRuntime.assert_not_called()
    assert sessions_file.read_bytes() == before


def _stub_assign(real_state, mocker, endpoint: str, expires_in: int = 3600) -> None:
    mocker.patch.object(
        real_state.client,
        "assign",
        return_value=PostAssignmentResponse(
            accelerator=Accelerator.NONE,
            endpoint=endpoint,
            runtimeProxyInfo=RuntimeProxyInfo(
                token="t", tokenExpiresInSeconds=expires_in, url=f"https://{endpoint}"
            ),
            variant=AssignmentVariant.DEFAULT,
        ),
        autospec=True,
    )


def test_teardown_never_reaches_attached_endpoint(real_state, tmp_path, mocker):
    _seed_store(real_state, mocker, (ATT,), ("att-ep",))
    _stub_assign(real_state, mocker, SHARED[1])
    script = tmp_path / "job.py"
    script.write_text("print(1)\n")

    result = runner.invoke(app, ["run", "-s", "cli2", str(script)])

    assert result.exit_code == 0, result.output
    assert unassigned_endpoints(real_state) == set()
    run_cmd.ColabRuntime.return_value.stop.assert_called_once_with()
    assert real_state.store.get("cli2") is None
    assert real_state.store.get("att").attached is True
    assert "Forgot session 'cli2'; its runtime is attached" in result.output
    assert "Error" not in result.output


def test_cleanup_forgets_an_ended_attached_runtime(real_state, tmp_path, mocker):
    _seed_store(real_state, mocker, (CLI,), ("cli-ep",))
    _stub_assign(real_state, mocker, "job-ep", expires_in=0)
    script = tmp_path / "job.py"
    script.write_text("print(1)\n")

    def replace_with_ended_attached(code: str, **kwargs) -> list[dict]:
        if "print(1)" in code:
            ended = fresh_session("job", "att-ep", True)
            ended.token_expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
            real_state.store.add(ended)
        return []

    run_cmd.ColabRuntime.return_value.execute_code.side_effect = (
        replace_with_ended_attached
    )

    result = runner.invoke(app, ["run", "-s", "job", str(script)])

    assert result.exit_code == 0, result.output
    assert "att-ep" not in unassigned_endpoints(real_state)
    assert list(json.loads((tmp_path / "sessions.json").read_text())) == ["cli"]
    run_cmd.ColabRuntime.return_value.stop.assert_called_once_with()


def test_cleanup_retry_hint_quotes_the_name(real_state, tmp_path, mocker):
    real_state._store = StateStore(str(tmp_path / "sessions.json"))
    use_guarded_client(real_state, mocker)
    _stub_assign(real_state, mocker, "my-ep")
    script = tmp_path / "job.py"
    script.write_text("print(1)\n")

    result = runner.invoke(app, ["run", "-s", "my run", str(script)])

    assert result.exit_code == 0, result.output
    assert "`colab stop -s 'my run'`" in result.output


def _fake_run_client(real_state, tmp_path):
    real_state._store = StateStore(str(tmp_path / "sessions.json"))
    client = real_state._client = create_autospec(Client, instance=True)
    info = RuntimeProxyInfo(token="t", tokenExpiresInSeconds=3600, url="https://run-ep")
    client.assign.return_value = PostAssignmentResponse(
        accelerator=Accelerator.NONE,
        endpoint="run-ep",
        runtimeProxyInfo=info,
        variant=AssignmentVariant.DEFAULT,
    )
    script = tmp_path / "job.py"
    script.write_text("print(1)\n")
    return client, script


@pytest.mark.parametrize(("script_exit", "expected"), [("0", 1), ("7", 7)])
def test_run_handles_damaged_sessions_file_during_cleanup(
    real_state, tmp_path, script_exit, expected
):
    client, script = _fake_run_client(real_state, tmp_path)

    def damage_while_running(*args, **kwargs):
        (tmp_path / "sessions.json").write_text("not json")
        return [{"output_type": "error", "ename": "SystemExit", "evalue": script_exit}]

    run_cmd.ColabRuntime.return_value.execute_code.side_effect = damage_while_running

    result = runner.invoke(app, ["run", str(script)])

    assert result.exit_code == expected, result.output
    assert result.output.count("[colab] Error:") == 1
    assert "it is damaged" in result.output
    assert "Runtime 'run-ep' may still be assigned" in result.output
    assert "colab stop -s run-" in result.output
    client.unassign.assert_not_called()


@pytest.mark.parametrize(("script_exit", "expected"), [("0", 1), ("7", 7)])
def test_run_handles_attached_runtime_refusal_during_cleanup(
    real_state, tmp_path, script_exit, expected
):
    client, script = _fake_run_client(real_state, tmp_path)
    client.unassign.side_effect = AttachedRuntimeError(
        "Refusing to unassign 'run-ep': it is an attached runtime."
    )
    run_cmd.ColabRuntime.return_value.execute_code.return_value = [
        {"output_type": "error", "ename": "SystemExit", "evalue": script_exit}
    ]

    result = runner.invoke(app, ["run", str(script)])

    assert result.exit_code == expected, result.output
    assert "Kept session 'run-" in result.output
    assert "may still be assigned" not in result.output
    names = list(json.loads((tmp_path / "sessions.json").read_text()))
    assert len(names) == 1 and names[0].startswith("run-")


def test_run_does_not_readd_pruned_session(real_state, tmp_path, mocker):
    _, script = _fake_run_client(real_state, tmp_path)
    mocker.patch.object(run_cmd, "is_terminal_error", return_value=True, autospec=True)
    run_cmd.ColabRuntime.return_value.execute_code.side_effect = RuntimeError("404")

    result = runner.invoke(app, ["run", "-s", "job", str(script)])

    assert result.exit_code == 1
    assert real_state.store.get("job") is None


def test_run_save_run_state_does_not_overwrite_attached(real_state, tmp_path):
    _, script = _fake_run_client(real_state, tmp_path)

    def replace_with_attached(code, **kwargs):
        if "print(1)" in code:
            real_state.store.add(fresh_session("job", "att-ep", True))
        return []

    run_cmd.ColabRuntime.return_value.execute_code.side_effect = replace_with_attached

    result = runner.invoke(app, ["run", "-s", "job", str(script)])

    assert result.exit_code == 0, result.output
    stored = real_state.store.get("job")
    assert stored is not None and stored.attached is True


def test_run_logs_warning_when_save_run_state_hits_store_error(
    real_state, tmp_path, caplog
):
    _, script = _fake_run_client(real_state, tmp_path)

    def damage_while_running(*args, **kwargs):
        (tmp_path / "sessions.json").write_text("not json")
        return []

    run_cmd.ColabRuntime.return_value.execute_code.side_effect = damage_while_running

    with caplog.at_level("WARNING", logger="colab_cli.commands.run"):
        result = runner.invoke(app, ["run", str(script)])

    assert result.exit_code == 1
    assert "Could not save session state:" in caplog.text


@pytest.mark.parametrize(
    ("argv", "rt_mod"),
    [
        (["exec", "-s", "cli"], execution_cmd),
        (["repl", "-s", "cli"], execution_cmd),
        (["install", "-s", "cli", "pkg"], automation_cmd),
    ],
    ids=["exec", "repl", "install"],
)
def test_mid_command_writes_do_not_overwrite_attached(
    real_state, tmp_path, mocker, argv, rt_mod
):
    _seed_store(real_state, mocker, (CLI,), ("cli-ep",))

    def replace_with_attached(code: str, **kwargs) -> list[dict]:
        if "makedirs" not in code:
            real_state.store.add(fresh_session("cli", "att-ep", True))
        return []

    rt_mod.ColabRuntime.return_value.execute_code.side_effect = replace_with_attached

    result = runner.invoke(app, argv, input="print(1)\n")

    assert result.exit_code == 0, result.output
    stored = real_state.store.get("cli")
    assert stored is not None and stored.attached is True


@pytest.mark.parametrize(
    ("argv", "rt_mod", "log_name"),
    [
        (["exec", "-s", "cli"], execution_cmd, "colab_cli.commands.execution"),
        (["repl", "-s", "cli"], execution_cmd, "colab_cli.commands.execution"),
        (
            ["install", "-s", "cli", "pkg"],
            automation_cmd,
            "colab_cli.commands.automation",
        ),
    ],
    ids=["exec", "repl", "install"],
)
def test_mid_command_writes_warn_on_store_error(
    real_state, tmp_path, mocker, caplog, argv, rt_mod, log_name
):
    _seed_store(real_state, mocker, (CLI,), ("cli-ep",))

    def damage_store(code: str, **kwargs) -> list[dict]:
        if "makedirs" not in code:
            (tmp_path / "sessions.json").write_text("not json")
        return []

    rt_mod.ColabRuntime.return_value.execute_code.side_effect = damage_store

    with caplog.at_level("WARNING", logger=log_name):
        result = runner.invoke(app, argv, input="print(1)\n")

    assert result.exit_code == 0, result.output
    assert "Could not save session state:" in caplog.text


def test_restart_kernel_keeps_concurrent_attached_record(real_state, mocker):
    _seed_store(real_state, mocker, (CLI,), ("cli-ep",))

    def restart_after_attach() -> None:
        on_started = session_cmd.ColabRuntime.call_args.kwargs["on_kernel_started"]
        real_state.store.add(fresh_session("cli", "att-ep", True))
        on_started("k2")

    session_cmd.ColabRuntime.return_value.restart.side_effect = restart_after_attach

    result = runner.invoke(app, ["restart-kernel", "-s", "cli"])

    assert result.exit_code == 0, result.output
    stored = real_state.store.get("cli")
    assert stored is not None and stored.attached is True


def test_restart_kernel_warns_on_store_error(real_state, tmp_path, mocker, caplog):
    _seed_store(real_state, mocker, (CLI,), ("cli-ep",))

    def restart_after_damage() -> None:
        on_started = session_cmd.ColabRuntime.call_args.kwargs["on_kernel_started"]
        (tmp_path / "sessions.json").write_text("not json")
        on_started("k2")

    session_cmd.ColabRuntime.return_value.restart.side_effect = restart_after_damage

    with caplog.at_level("WARNING", logger="colab_cli.commands.session"):
        result = runner.invoke(app, ["restart-kernel", "-s", "cli"])

    assert result.exit_code == 0, result.output
    assert "Could not save session state:" in caplog.text


def test_repl_execute_runs_when_sessions_file_damaged(real_state, tmp_path, caplog):
    (tmp_path / "sessions.json").write_text("not json")
    runtime = create_autospec(ColabRuntime, instance=True)
    runtime.execute_code.return_value = [{"text": "2\n"}]
    repl_inst = ColabREPL(runtime, session_name="cli")

    with caplog.at_level("WARNING", logger="colab_cli.repl"):
        repl_inst.execute("print(2)")

    runtime.execute_code.assert_called_once()
    assert "Could not read session state:" in caplog.text
    assert "Could not save session state:" not in caplog.text
