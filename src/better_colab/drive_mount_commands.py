"""Typed CLI surface for opt-in headless DriveFS mounting."""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated

import typer

from better_colab.commands import _emit_json_operation
from better_colab.drive_mount import (
    DriveFsClearResult,
    DriveFsConsentStatus,
    DriveFsCredentialStore,
    DriveMountConfig,
    DriveMountResult,
    build_drivefs_mount_source,
    build_drivefs_status_source,
    build_drivefs_umount_source,
    parse_drivefs_output,
    validate_drive_mount_config,
)
from better_colab.durable_commands import _client_from_cli_state
from better_colab.errors import BetterColabError, ExitCode, api_error
from better_colab.models import ExecutionResult, ExecutionState, ExecutionWaitResult


drive_mount_app = typer.Typer(
    help="Opt-in headless DriveFS mounting (separate from drive-auth)",
    no_args_is_help=True,
)


def _credential_store() -> DriveFsCredentialStore:
    return DriveFsCredentialStore()


def _format_operation[T](
    output_format: str,
    operation: Callable[[], T],
    render: Callable[[T], None],
) -> None:
    normalized = output_format.lower()
    if normalized == "json":
        _emit_json_operation(operation)
        return
    if normalized != "text":
        typer.echo("format must be 'text' or 'json'", err=True)
        raise typer.Exit(code=int(ExitCode.USAGE))
    try:
        result = operation()
    except BetterColabError as error:
        typer.echo(error.error.message, err=True)
        raise typer.Exit(code=int(error.exit_code)) from error
    render(result)


def _extract_stdout(execution: ExecutionResult | ExecutionWaitResult) -> str:
    if isinstance(execution, ExecutionWaitResult) and execution.wait_timed_out:
        raise api_error(
            "DRIVEFS_EXECUTION_TIMEOUT",
            "DriveFS command timed out while waiting for the runtime",
            exit_code=ExitCode.WAIT_TIMEOUT,
            retryable=True,
            suggested_action="retry_drive_mount_command",
        )
    if execution.state != ExecutionState.FINISHED:
        raise api_error(
            "DRIVEFS_EXECUTION_FAILED",
            f"DriveFS runtime execution did not finish cleanly (state={execution.state.value})",
            exit_code=ExitCode.UNAVAILABLE,
            retryable=True,
            suggested_action="probe_session_and_retry",
        )
    if not isinstance(execution, ExecutionWaitResult):
        raise api_error(
            "DRIVEFS_OUTPUT_INVALID",
            "DriveFS execution returned without output",
            exit_code=ExitCode.UNAVAILABLE,
            retryable=True,
            suggested_action="retry_drive_mount_command",
        )
    parts: list[str] = []
    for event in execution.output.events:
        if event.event_type == "error":
            raise api_error(
                "DRIVEFS_EXECUTION_FAILED",
                "DriveFS command raised an error inside the runtime",
                exit_code=ExitCode.UNAVAILABLE,
                retryable=True,
                suggested_action="probe_session_and_retry",
            )
        if event.text and event.stream in (None, "stdout"):
            parts.append(event.text)
    return "".join(parts)


def _render_consent_status(result: DriveFsConsentStatus) -> None:
    typer.echo("Configured: " + ("yes" if result.configured else "no"))
    typer.echo(f"Path: {result.path}")
    if result.account_hint:
        typer.echo(f"Account: {result.account_hint}")
    if result.scopes:
        typer.echo("Scopes: " + ", ".join(result.scopes))
    if result.updated_at:
        typer.echo(f"Updated: {result.updated_at}")


def _render_clear(result: DriveFsClearResult) -> None:
    if result.cleared:
        typer.echo(f"Cleared DriveFS credentials at {result.path}.")
    else:
        typer.echo(f"No DriveFS credentials present at {result.path}.")


def _render_mount_result(result: DriveMountResult) -> None:
    mode = "read-only" if result.read_only else "writable"
    state = "mounted" if result.mounted else "not mounted"
    typer.echo(f"Session: {result.session}")
    typer.echo(f"Mountpoint: {result.mountpoint}")
    typer.echo(f"Status: {state} ({mode})")
    if result.error:
        typer.echo(f"Error: {result.error}")


@drive_mount_app.command(name="consent-status")
def consent_status_command(
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
) -> None:
    """Inspect non-secret status of local headless DriveFS credentials."""

    _format_operation(
        output_format,
        lambda: _credential_store().status(),
        _render_consent_status,
    )


@drive_mount_app.command(name="clear")
def clear_command(
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
) -> None:
    """Remove local headless DriveFS credentials without touching control-plane auth."""

    def operation() -> DriveFsClearResult:
        store = _credential_store()
        cleared = store.clear()
        return DriveFsClearResult(cleared=cleared, path=str(store.path))

    _format_operation(output_format, operation, _render_clear)


@drive_mount_app.command(name="status")
def status_command(
    session: Annotated[
        str,
        typer.Option("--session", "-s", help="Target durable session name"),
    ],
    mountpoint: Annotated[
        str,
        typer.Option("--mountpoint", help="VM mountpoint to inspect"),
    ] = "/content/drive",
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
) -> None:
    """Check whether DriveFS is mounted on a session without listing Drive files."""

    def operation() -> DriveMountResult:
        source = build_drivefs_status_source(mountpoint)
        with _client_from_cli_state() as client:
            execution = client.start_execution(
                session=session,
                source=source,
                provenance={"kind": "drive_mount_status"},
                detach=False,
            )
        stdout = _extract_stdout(execution)
        parsed = parse_drivefs_output(session, stdout)
        return DriveMountResult(
            session=parsed.session,
            mounted=parsed.mounted,
            mountpoint=parsed.mountpoint,
            read_only=parsed.read_only,
            action="status",
            error=parsed.error,
        )

    _format_operation(output_format, operation, _render_mount_result)


@drive_mount_app.command(name="mount")
def mount_command(
    session: Annotated[
        str,
        typer.Option("--session", "-s", help="Target durable session name"),
    ],
    mountpoint: Annotated[
        str,
        typer.Option("--mountpoint", help="VM mountpoint path"),
    ] = "/content/drive",
    read_only: Annotated[
        bool,
        typer.Option(
            "--read-only/--writable",
            help="Mount read-only (default) or writable (requires --confirm-full-drive)",
        ),
    ] = True,
    confirm_full_drive: Annotated[
        bool,
        typer.Option(
            "--confirm-full-drive",
            help="Explicitly confirm exposing writable Google Drive to all VM code",
        ),
    ] = False,
    port: Annotated[
        int,
        typer.Option("--port", help="VM localhost shim port (0 for ephemeral)"),
    ] = 0,
    timeout: Annotated[
        int,
        typer.Option("--timeout", help="Mount timeout in seconds"),
    ] = 90,
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
) -> None:
    """Mount Google Drive headlessly inside one durable Colab session."""

    def operation() -> DriveMountResult:
        config = DriveMountConfig(
            mountpoint=mountpoint,
            read_only=read_only,
            confirm_full_drive=confirm_full_drive,
            port=port,
            timeout_seconds=timeout,
        )
        validate_drive_mount_config(config)
        credentials = _credential_store().load_for_mount()
        source = build_drivefs_mount_source(config, credentials)
        with _client_from_cli_state() as client:
            execution = client.start_execution(
                session=session,
                source=source,
                provenance={"kind": "drive_mount"},
                execution_timeout=float(timeout) + 30.0,
                detach=False,
            )
        stdout = _extract_stdout(execution)
        parsed = parse_drivefs_output(session, stdout)
        if not parsed.mounted:
            raise api_error(
                "DRIVEFS_MOUNT_FAILED",
                parsed.error or "DriveFS mount failed inside runtime",
                exit_code=ExitCode.UNAVAILABLE,
                retryable=True,
                suggested_action="inspect_session_and_retry_mount",
            )
        return DriveMountResult(
            session=parsed.session,
            mounted=parsed.mounted,
            mountpoint=parsed.mountpoint,
            read_only=parsed.read_only,
            action="mounted",
            error=parsed.error,
        )

    _format_operation(output_format, operation, _render_mount_result)


@drive_mount_app.command(name="umount")
def umount_command(
    session: Annotated[
        str,
        typer.Option("--session", "-s", help="Target durable session name"),
    ],
    mountpoint: Annotated[
        str,
        typer.Option("--mountpoint", help="VM mountpoint path to unmount"),
    ] = "/content/drive",
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
) -> None:
    """Unmount headless DriveFS and stop its localhost token shim."""

    def operation() -> DriveMountResult:
        source = build_drivefs_umount_source(mountpoint)
        with _client_from_cli_state() as client:
            execution = client.start_execution(
                session=session,
                source=source,
                provenance={"kind": "drive_umount"},
                detach=False,
            )
        stdout = _extract_stdout(execution)
        parsed = parse_drivefs_output(session, stdout)
        if parsed.mounted:
            raise api_error(
                "DRIVEFS_UMOUNT_FAILED",
                parsed.error or "DriveFS mountpoint is still mounted",
                exit_code=ExitCode.UNAVAILABLE,
                retryable=True,
                suggested_action="retry_drive_umount",
            )
        return DriveMountResult(
            session=parsed.session,
            mounted=parsed.mounted,
            mountpoint=parsed.mountpoint,
            read_only=parsed.read_only,
            action="unmounted",
            error=parsed.error,
        )

    _format_operation(output_format, operation, _render_mount_result)


def register(app: typer.Typer) -> None:
    app.add_typer(drive_mount_app, name="drive-mount")
