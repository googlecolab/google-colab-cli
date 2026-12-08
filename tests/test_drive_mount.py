"""Tests for opt-in headless DriveFS mount and CLI commands."""

from __future__ import annotations

import builtins
import io
import json
import os
import stat
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
import typer
from typer.testing import CliRunner

from better_colab.drive_mount import (
    DEFAULT_DRIVEFS_CREDENTIALS_PATH,
    DriveFsConsentStatus,
    DriveFsCredentialStore,
    DriveMountConfig,
    DriveMountResult,
    build_drivefs_mount_source,
    build_drivefs_status_source,
    build_drivefs_umount_source,
    parse_drivefs_output,
    validate_drive_mount_config,
    validate_mountpoint,
)
from better_colab.drive_mount_commands import drive_mount_app, register
from better_colab.errors import BetterColabError, ExitCode
from better_colab.models import (
    ExecutionState,
    ExecutionWaitResult,
    OutputEvent,
    OutputPage,
)


runner = CliRunner()


def _make_cli_app() -> typer.Typer:
    root = typer.Typer()
    register(root)
    return root


def _sample_creds(
    *,
    refresh_token: str = "1//CANARY_REFRESH_TOKEN_DRIVEFS_001",
    client_id: str = "12345-canary.apps.googleusercontent.com",
    client_secret: str = "GOCSPX-CANARY_CLIENT_SECRET_002",
    scopes: list[str] | None = None,
    account_hint: str | None = "user@example.com",
) -> dict[str, Any]:
    return {
        "refresh_token": refresh_token,
        "client_id": client_id,
        "client_secret": client_secret,
        "scopes": scopes or ["https://www.googleapis.com/auth/drive"],
        "account_hint": account_hint,
    }


def _execution_result(
    stdout: str,
    *,
    state: ExecutionState = ExecutionState.FINISHED,
    wait_timed_out: bool = False,
) -> ExecutionWaitResult:
    return ExecutionWaitResult(
        execution_id="exec-1",
        session="sess-1",
        state=state,
        source_sha256="sha256:" + ("0" * 64),
        output_complete=True,
        created_at="2026-01-01T00:00:00+00:00",
        updated_at="2026-01-01T00:00:01+00:00",
        wait_timed_out=wait_timed_out,
        output=OutputPage(
            execution_id="exec-1",
            events=[
                OutputEvent(
                    cursor="c1_0",
                    event_type="stream",
                    stream="stdout",
                    text=stdout,
                )
            ],
        ),
    )


def test_credential_store_strict_separation_from_control_plane_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rule 32: DriveFS store must be separate and NEVER read colab-cli/token.json."""
    fake_home = tmp_path / "home"
    colab_dir = fake_home / ".config" / "colab-cli"
    colab_dir.mkdir(parents=True, mode=0o700)
    cp_canary = "CANARY_CONTROL_PLANE_TOKEN_NEVER_USE"
    (colab_dir / "token.json").write_text(
        json.dumps({"refresh_token": cp_canary, "client_id": "cp", "client_secret": "cp"}),
        encoding="utf-8",
    )

    monkeypatch.delenv("BETTER_COLAB_DRIVEFS_CREDENTIALS", raising=False)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: fake_home))

    store = DriveFsCredentialStore()
    assert store.path == fake_home / ".config" / "better-colab" / "drivefs_credentials.json"
    assert DEFAULT_DRIVEFS_CREDENTIALS_PATH.endswith("better-colab/drivefs_credentials.json")
    assert "colab-cli/token.json" not in str(store.path)

    status = store.status()
    assert status.configured is False
    assert status.scopes == []
    assert cp_canary not in json.dumps(status.to_wire())

    with pytest.raises(BetterColabError) as exc_info:
        store.load_for_mount()
    assert exc_info.value.error.code == "DRIVEFS_NOT_CONFIGURED"
    assert exc_info.value.exit_code == ExitCode.AUTH
    assert cp_canary not in str(exc_info.value)


def test_credential_store_save_status_clear_and_no_secret_leak(tmp_path: Path) -> None:
    cred_path = tmp_path / "better-colab" / "drivefs_credentials.json"
    store = DriveFsCredentialStore(path=cred_path)
    creds = _sample_creds()

    saved_status = store.save_credentials(creds)
    assert isinstance(saved_status, DriveFsConsentStatus)
    assert saved_status.configured is True
    assert saved_status.scopes == creds["scopes"]
    assert saved_status.account_hint == "user@example.com"
    assert saved_status.updated_at is not None
    assert saved_status.path == str(cred_path)

    # Check permissions: dir 0o700, file 0o600
    assert stat.S_IMODE(cred_path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(cred_path.stat().st_mode) == 0o600

    # Negative canary checks on status()
    status = store.status()
    wire = json.dumps(status.to_wire())
    for secret in (creds["refresh_token"], creds["client_secret"], creds["client_id"]):
        assert secret not in wire
        assert secret not in repr(status)
        assert secret not in repr(saved_status)

    loaded = store.load_for_mount()
    assert loaded["refresh_token"] == creds["refresh_token"]

    assert store.clear() is True
    assert not cred_path.exists()
    assert store.clear() is False
    assert store.status().configured is False


def test_credential_store_rejects_invalid_payload_without_echoing_secrets(
    tmp_path: Path,
) -> None:
    store = DriveFsCredentialStore(path=tmp_path / "creds.json")
    secret_canary = "CANARY_PARTIAL_SECRET_DO_NOT_ECHO"
    with pytest.raises(BetterColabError) as exc_info:
        store.save_credentials({"refresh_token": secret_canary})
    assert exc_info.value.error.code == "INVALID_DRIVEFS_CREDENTIALS"
    assert exc_info.value.exit_code == ExitCode.USAGE
    assert secret_canary not in str(exc_info.value)
    assert secret_canary not in json.dumps(exc_info.value.error.to_wire())


def test_credential_store_rejects_symlink(tmp_path: Path) -> None:
    real_file = tmp_path / "real.json"
    real_file.write_text("{}", encoding="utf-8")
    link = tmp_path / "link.json"
    link.symlink_to(real_file)

    store = DriveFsCredentialStore(path=link)
    with pytest.raises(BetterColabError) as exc_info:
        store.status()
    assert exc_info.value.error.code == "DRIVEFS_CREDENTIAL_UNSAFE"


def test_writable_mount_safety_gate_requires_confirm_full_drive() -> None:
    ro_config = DriveMountConfig()
    assert ro_config.read_only is True
    assert ro_config.confirm_full_drive is False
    validate_drive_mount_config(ro_config)

    rw_unconfirmed = DriveMountConfig(read_only=False, confirm_full_drive=False)
    with pytest.raises(BetterColabError) as exc_info:
        validate_drive_mount_config(rw_unconfirmed)
    assert exc_info.value.error.code == "DRIVE_MOUNT_CONFIRMATION_REQUIRED"
    assert exc_info.value.exit_code == ExitCode.USAGE
    assert (
        exc_info.value.error.suggested_action
        == "use_read_only_or_pass_confirm_full_drive"
    )

    rw_confirmed = DriveMountConfig(read_only=False, confirm_full_drive=True)
    validate_drive_mount_config(rw_confirmed)


@pytest.mark.parametrize(
    "bad_path",
    [
        "",
        "/",
        "///",
        "relative/drive",
        "/content/../etc",
        "/content/./drive",
        "/content/drive;id",
        "/content/drive with space",
        "/content/drive\x00",
        "/content/$(whoami)",
    ],
)
def test_validate_mountpoint_rejects_unsafe_paths(bad_path: str) -> None:
    with pytest.raises(BetterColabError) as exc_info:
        validate_mountpoint(bad_path)
    assert exc_info.value.error.code == "INVALID_MOUNTPOINT"
    assert exc_info.value.exit_code == ExitCode.USAGE


def test_build_drivefs_mount_source_localhost_only_and_read_only_flags() -> None:
    creds = _sample_creds()
    ro_src = build_drivefs_mount_source(DriveMountConfig(read_only=True), creds)
    compile(ro_src, "<drivefs-ro>", "exec")
    assert "127.0.0.1" in ro_src
    assert "0.0.0.0" not in ro_src  # noqa: S104
    assert "read_only_mode:true" in ro_src

    rw_src = build_drivefs_mount_source(
        DriveMountConfig(read_only=False, confirm_full_drive=True), creds
    )
    compile(rw_src, "<drivefs-rw>", "exec")
    assert "read_only_mode:false" in rw_src
    assert "0.0.0.0" not in rw_src  # noqa: S104


def test_mount_source_missing_binary_cleans_notebook_globals_rule_33(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rule 33: Even when /opt/google/drive/drive is missing, globals must hold zero canaries."""
    creds = _sample_creds(
        refresh_token="1//CANARY_RT_MISSING_BIN_777",
        client_id="777-canary.apps.googleusercontent.com",
        client_secret="GOCSPX-CANARY_CS_MISSING_BIN_888",
    )
    source = build_drivefs_mount_source(
        DriveMountConfig(mountpoint="/content/drive", read_only=True, timeout_seconds=5),
        creds,
    )

    real_exists = os.path.exists
    monkeypatch.setattr(
        os.path,
        "exists",
        lambda p: False if str(p) == "/opt/google/drive/drive" else real_exists(p),
    )

    ns: dict[str, Any] = {}
    buf = io.StringIO()
    with redirect_stdout(buf):
        exec(compile(source, "<mount-missing-bin>", "exec"), ns, ns)  # noqa: S102

    stdout = buf.getvalue()
    parsed = parse_drivefs_output("sess-1", stdout)
    assert parsed.mounted is False
    assert parsed.mountpoint == "/content/drive"
    assert parsed.read_only is True
    assert parsed.error == "drivefs_binary_not_found"

    # Negative canary assertions: stdout AND notebook globals must contain zero secrets!
    ns_dump = repr({k: v for k, v in ns.items() if k != "__builtins__"})
    for secret in (creds["refresh_token"], creds["client_secret"], creds["client_id"]):
        assert secret not in stdout
        assert secret not in ns_dump
    assert [k for k in ns if k != "__builtins__"] == []


def test_mount_source_success_path_and_globals_cleanup_rule_33(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rule 33: Successful mount cleans all transient credential variables from globals."""
    creds = _sample_creds(
        refresh_token="1//CANARY_RT_SUCCESS_111",
        client_id="111-canary.apps.googleusercontent.com",
        client_secret="GOCSPX-CANARY_CS_SUCCESS_222",
    )
    mountpoint = tmp_path / "drive"
    mountpoint.mkdir()
    secret_drive_filename = "TOP_SECRET_TAX_RETURN_CANARY.pdf"
    (mountpoint / secret_drive_filename).write_text("private", encoding="utf-8")

    source = build_drivefs_mount_source(
        DriveMountConfig(
            mountpoint=str(mountpoint), read_only=True, timeout_seconds=5
        ),
        creds,
    )

    spawned_calls: list[dict[str, Any]] = []
    shim_config_modes: list[int] = []
    real_exists = os.path.exists
    real_open = builtins.open

    def fake_exists(path: Any) -> bool:
        if str(path) == "/opt/google/drive/drive":
            return True
        return real_exists(path)

    class FakeProc:
        def __init__(self, cmd: Any, env: dict[str, str] | None = None) -> None:
            self.pid = 42424
            self.cmd = cmd
            self.env = env or {}

        def poll(self) -> int | None:
            return None

        def terminate(self) -> None:
            return None

    mounted_flag = {"mounted": False}

    def fake_popen(cmd: Any, **kwargs: Any) -> FakeProc:
        spawned_calls.append({"cmd": list(cmd), "env": dict(kwargs.get("env") or {})})
        # First Popen is the localhost shim; write its port file so wait succeeds.
        if len(spawned_calls) == 1:
            cfg_path = Path(cmd[2])
            port_file = Path(cmd[3])
            shim_config_modes.append(stat.S_IMODE(cfg_path.stat().st_mode))
            port_file.write_text("45123", encoding="utf-8")
        elif len(spawned_calls) == 2:
            mounted_flag["mounted"] = True
        return FakeProc(cmd, kwargs.get("env"))

    fake_mounts = f"drivefs {mountpoint} fuse.drivefs ro,nosuid,nodev 0 0\n"

    def fake_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        if str(file) == "/proc/mounts":
            return io.StringIO(fake_mounts if mounted_flag["mounted"] else "tmpfs /tmp tmpfs rw 0 0\n")
        return real_open(file, *args, **kwargs)

    import subprocess
    import tempfile

    real_isdir = os.path.isdir
    monkeypatch.setattr(
        os.path,
        "isdir",
        lambda p: False if str(p) == "/dev/shm" else real_isdir(p),
    )
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "shm"))
    (tmp_path / "shm").mkdir(exist_ok=True)
    monkeypatch.setattr(os.path, "exists", fake_exists)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(builtins, "open", fake_open)

    ns: dict[str, Any] = {}
    buf = io.StringIO()
    with redirect_stdout(buf):
        exec(compile(source, "<mount-success>", "exec"), ns, ns)  # noqa: S102

    stdout = buf.getvalue()
    assert len(stdout.strip().splitlines()) == 1
    parsed = parse_drivefs_output("sess-1", stdout)
    assert parsed.mounted is True
    assert parsed.mountpoint == str(mountpoint)
    assert parsed.read_only is True
    assert parsed.error is None

    # Verify shim config was created 0o600 and drivefs received DRIVE_FEATURES/DRIVE_PREFS
    assert shim_config_modes == [0o600]
    assert len(spawned_calls) == 2
    drivefs_env = spawned_calls[1]["env"]
    assert "read_only_mode:true" in drivefs_env["DRIVE_FEATURES"]
    assert str(mountpoint) in drivefs_env["DRIVE_PREFS"]
    assert "127.0.0.1:45123" in drivefs_env["DRIVE_PREFS"]

    # Negative canary checks: ZERO secrets and ZERO Drive filenames in stdout or globals!
    ns_dump = repr({k: v for k, v in ns.items() if k != "__builtins__"})
    for canary in (
        creds["refresh_token"],
        creds["client_secret"],
        creds["client_id"],
        secret_drive_filename,
    ):
        assert canary not in stdout
        assert canary not in ns_dump
    assert [k for k in ns if k != "__builtins__"] == []


def test_status_and_umount_sources_never_list_drive_filenames(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mountpoint = tmp_path / "drive"
    mountpoint.mkdir()
    secret_file = "CONFIDENTIAL_DRIVE_DOC_CANARY.docx"
    (mountpoint / secret_file).write_text("secret", encoding="utf-8")

    # Fail if os.listdir is ever called during status!
    def forbid_listdir(path: Any = ".") -> list[str]:
        raise AssertionError("os.listdir must never be called on mountpoint")

    real_open = builtins.open
    mounted_state = {"mounted": True}

    def fake_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        if str(file) == "/proc/mounts":
            if mounted_state["mounted"]:
                return io.StringIO(f"drivefs {mountpoint} fuse.drivefs ro,nosuid 0 0\n")
            return io.StringIO("tmpfs /tmp tmpfs rw 0 0\n")
        return real_open(file, *args, **kwargs)

    import subprocess

    def fake_run(cmd: Any, **kwargs: Any) -> MagicMock:
        mounted_state["mounted"] = False
        result = MagicMock()
        result.returncode = 0
        return result

    monkeypatch.setattr(os, "listdir", forbid_listdir)
    monkeypatch.setattr(builtins, "open", fake_open)
    monkeypatch.setattr(subprocess, "run", fake_run)

    # Status when mounted read-only
    status_src = build_drivefs_status_source(str(mountpoint))
    ns: dict[str, Any] = {}
    buf = io.StringIO()
    with redirect_stdout(buf):
        exec(compile(status_src, "<status>", "exec"), ns, ns)  # noqa: S102
    status_result = parse_drivefs_output("sess-1", buf.getvalue())
    assert status_result.mounted is True
    assert status_result.read_only is True
    assert secret_file not in buf.getvalue()
    assert [k for k in ns if k != "__builtins__"] == []

    # Umount
    umount_src = build_drivefs_umount_source(str(mountpoint))
    ns2: dict[str, Any] = {}
    buf2 = io.StringIO()
    with redirect_stdout(buf2):
        exec(compile(umount_src, "<umount>", "exec"), ns2, ns2)  # noqa: S102
    umount_result = parse_drivefs_output("sess-1", buf2.getvalue())
    assert umount_result.mounted is False
    assert umount_result.error is None
    assert secret_file not in buf2.getvalue()
    assert [k for k in ns2 if k != "__builtins__"] == []


def test_parse_drivefs_output_rejects_malformed_without_leaking_stdout() -> None:
    canary = "CANARY_GARBAGE_STDOUT_999"
    with pytest.raises(BetterColabError) as exc_info:
        parse_drivefs_output("sess-1", f"not json {canary}")
    assert exc_info.value.error.code == "DRIVEFS_OUTPUT_INVALID"
    assert canary not in str(exc_info.value)


def test_drive_mount_cli_commands_and_safety_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mocker: Any
) -> None:
    cred_path = tmp_path / "drivefs_credentials.json"
    monkeypatch.setenv("BETTER_COLAB_DRIVEFS_CREDENTIALS", str(cred_path))
    app = _make_cli_app()

    # consent-status before configure
    res = runner.invoke(app, ["drive-mount", "consent-status", "--format=json"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout)["result"]["configured"] is False

    # Save credentials with canaries
    creds = _sample_creds(
        refresh_token="1//CANARY_CLI_RT_555",
        client_secret="GOCSPX-CANARY_CLI_CS_666",
    )
    DriveFsCredentialStore(path=cred_path).save_credentials(creds)

    res_cs = runner.invoke(app, ["drive-mount", "consent-status", "--format=json"])
    assert res_cs.exit_code == 0, res_cs.output
    assert json.loads(res_cs.stdout)["result"]["configured"] is True
    assert creds["refresh_token"] not in res_cs.stdout
    assert creds["client_secret"] not in res_cs.stdout

    # Patch client
    ctx = MagicMock()
    client = ctx.__enter__.return_value
    mocker.patch(
        "better_colab.drive_mount_commands._client_from_cli_state",
        return_value=ctx,
    )

    # Writable mount WITHOUT --confirm-full-drive must be rejected BEFORE start_execution
    res_denied = runner.invoke(
        app,
        [
            "drive-mount",
            "mount",
            "--session",
            "gpu-1",
            "--writable",
            "--format=json",
        ],
    )
    assert res_denied.exit_code == int(ExitCode.USAGE)
    assert (
        json.loads(res_denied.stdout)["error"]["code"]
        == "DRIVE_MOUNT_CONFIRMATION_REQUIRED"
    )
    client.start_execution.assert_not_called()

    # Read-only mount executes via client.start_execution(..., detach=False)
    client.start_execution.return_value = _execution_result(
        json.dumps(
            {
                "mounted": True,
                "mountpoint": "/content/drive",
                "read_only": True,
                "error": None,
            }
        )
        + "\n"
    )
    res_mount = runner.invoke(
        app,
        [
            "drive-mount",
            "mount",
            "--session",
            "gpu-1",
            "--format=json",
        ],
    )
    assert res_mount.exit_code == 0, res_mount.output
    mount_json = json.loads(res_mount.stdout)
    assert mount_json["ok"] is True
    assert mount_json["result"]["mounted"] is True
    assert mount_json["result"]["read_only"] is True
    assert creds["refresh_token"] not in res_mount.stdout
    assert creds["client_secret"] not in res_mount.stdout
    assert client.start_execution.call_args.kwargs["detach"] is False
    assert client.start_execution.call_args.kwargs["session"] == "gpu-1"

    # Status
    res_status = runner.invoke(
        app,
        ["drive-mount", "status", "--session", "gpu-1", "--format=text"],
    )
    assert res_status.exit_code == 0, res_status.output
    assert "mounted" in res_status.stdout.lower()

    # Umount
    client.start_execution.return_value = _execution_result(
        json.dumps(
            {
                "mounted": False,
                "mountpoint": "/content/drive",
                "read_only": True,
                "error": None,
            }
        )
        + "\n"
    )
    res_umount = runner.invoke(
        app,
        ["drive-mount", "umount", "--session", "gpu-1", "--format=json"],
    )
    assert res_umount.exit_code == 0, res_umount.output
    assert json.loads(res_umount.stdout)["result"]["mounted"] is False

    # Clear
    res_clear = runner.invoke(app, ["drive-mount", "clear", "--format=json"])
    assert res_clear.exit_code == 0, res_clear.output
    assert json.loads(res_clear.stdout)["result"]["cleared"] is True
    assert isinstance(
        DriveMountResult(
            session="gpu-1", mounted=False, mountpoint="/content/drive", read_only=True
        ),
        DriveMountResult,
    )
    assert drive_mount_app is not None


def test_mount_source_exception_path_cleans_notebook_globals_rule_33(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rule 33: Even when subprocess.Popen raises unexpectedly, globals hold zero canaries."""
    creds = _sample_creds(
        refresh_token="1//CANARY_RT_CRASH_999",
        client_id="999-canary.apps.googleusercontent.com",
        client_secret="GOCSPX-CANARY_CS_CRASH_888",
    )
    mountpoint = tmp_path / "crash_drive"
    source = build_drivefs_mount_source(
        DriveMountConfig(mountpoint=str(mountpoint), read_only=True, timeout_seconds=5),
        creds,
    )

    import subprocess
    import tempfile

    real_isdir = os.path.isdir
    monkeypatch.setattr(
        os.path,
        "isdir",
        lambda p: False if str(p) == "/dev/shm" else real_isdir(p),
    )
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "shm"))
    (tmp_path / "shm").mkdir(exist_ok=True)
    real_exists = os.path.exists
    monkeypatch.setattr(
        os.path,
        "exists",
        lambda p: True if str(p) == "/opt/google/drive/drive" else real_exists(p),
    )

    def explode(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("spawn boom")

    monkeypatch.setattr(subprocess, "Popen", explode)

    ns: dict[str, Any] = {}
    buf = io.StringIO()
    with redirect_stdout(buf):
        exec(compile(source, "<mount-crash>", "exec"), ns, ns)  # noqa: S102

    stdout = buf.getvalue()
    parsed = parse_drivefs_output("sess-1", stdout)
    assert parsed.mounted is False
    assert parsed.error == "drivefs_mount_error"

    ns_dump = repr({k: v for k, v in ns.items() if k != "__builtins__"})
    for secret in (creds["refresh_token"], creds["client_secret"], creds["client_id"]):
        assert secret not in stdout
        assert secret not in ns_dump
    assert [k for k in ns if k != "__builtins__"] == []


def test_drive_mount_config_validates_port_and_timeout() -> None:
    with pytest.raises(BetterColabError) as port_exc:
        validate_drive_mount_config(DriveMountConfig(port=80))
    assert port_exc.value.error.code == "INVALID_DRIVE_MOUNT_PORT"
    assert port_exc.value.exit_code == ExitCode.USAGE

    with pytest.raises(BetterColabError) as timeout_exc:
        validate_drive_mount_config(DriveMountConfig(timeout_seconds=0))
    assert timeout_exc.value.error.code == "INVALID_DRIVE_MOUNT_TIMEOUT"
    assert timeout_exc.value.exit_code == ExitCode.USAGE

