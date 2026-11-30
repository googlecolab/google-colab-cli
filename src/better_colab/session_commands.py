"""Agent-facing durable session health and lifecycle commands."""

from __future__ import annotations

from typing import Any, Optional

import typer
from typing_extensions import Annotated

from better_colab.commands import _emit_json_operation
from better_colab.durable_commands import _client_from_cli_state
from better_colab.errors import BetterColabError, ExitCode
from better_colab.models import (
    AllocationIntentListResult,
    AllocationIntentReconcileResult,
    SessionHealthResult,
    SessionListResult,
    SessionStopResult,
    SessionSummary,
)


session_app = typer.Typer(
    help="Ensure, inspect, probe, and stop durable sessions",
    no_args_is_help=True,
)
intents_app = typer.Typer(
    help="Inspect and reconcile unresolved allocation intents",
    no_args_is_help=True,
)
session_app.add_typer(intents_app, name="intents")


def _parse_gpu_fallback(raw: list[str] | None) -> list[str] | None:
    if raw is None:
        return None
    items: list[str] = []
    for entry in raw:
        for part in entry.split(","):
            trimmed = part.strip()
            if trimmed:
                items.append(trimmed)
    return items


def _render_health(result: SessionHealthResult) -> None:
    typer.echo(f"Session: {result.name}")
    typer.echo(f"Backend: {'alive' if result.backend_alive else 'unavailable'}")
    typer.echo(f"Kernel: {'connected' if result.kernel_connected else 'disconnected'}")
    typer.echo(
        f"Execution: {'ready' if result.kernel_execution_ready else 'not ready'}"
    )
    if result.kernel_probe_error:
        typer.echo(f"Probe error: {result.kernel_probe_error}")
    if result.keep_alive_active is not None:
        state_label = "active" if result.keep_alive_active else "inactive"
        details: list[str] = []
        if result.keep_alive_interval_seconds is not None:
            details.append(f"every {result.keep_alive_interval_seconds:g}s")
        if result.keep_alive_last_at:
            details.append(f"last {result.keep_alive_last_at}")
        suffix = f" ({', '.join(details)})" if details else ""
        typer.echo(f"Keep-alive: {state_label}{suffix}")
    if result.keep_alive_error:
        typer.echo(f"Keep-alive error: {result.keep_alive_error}")
    if result.runtime_token_expires_at:
        typer.echo(f"Token expires: {result.runtime_token_expires_at}")


def _render_summary(result: SessionSummary) -> None:
    typer.echo(f"{result.name} {result.endpoint} {result.hardware} {result.variant}")


def _render_list(result: SessionListResult) -> None:
    if hasattr(result, "assignments"):
        for assignment in result.assignments:
            tracked = f"tracked={assignment.tracked_session_name or '-'}"
            shape = (
                f"shape={assignment.machine_shape}"
                if assignment.machine_shape is not None
                else "shape=?"
            )
            typer.echo(
                f"{assignment.endpoint} {assignment.hardware} "
                f"{assignment.variant} {shape} {tracked}"
            )
        return
    for session in result.sessions:
        _render_summary(session)


def _render_stop(result: SessionStopResult) -> None:
    if hasattr(result, "endpoint"):
        typer.echo(f"Stopped {result.endpoint}; local bookkeeping was not updated.")
    else:
        typer.echo(f"Stopped {result.name}")


def _render_intents(result: AllocationIntentListResult) -> None:
    if not result.intents:
        typer.echo("No allocation intents recorded.")
        return
    for intent in result.intents:
        ep = intent.endpoint or "-"
        typer.echo(
            f"{intent.name} {intent.state} {intent.variant}/{intent.hardware} "
            f"endpoint={ep}"
        )


def _render_reconcile(result: AllocationIntentReconcileResult) -> None:
    prefix = "[dry-run] " if result.dry_run else ""
    typer.echo(
        f"{prefix}Cleared {len(result.cleared)} intent(s), "
        f"kept {len(result.kept)} intent(s)"
    )


def _format_operation(output_format: str, operation, render=_render_health) -> None:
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
        message = error.error.message
        details = error.error.details
        if isinstance(details, dict) and details:
            parts = [
                f"{key}={value}" for key, value in details.items() if value is not None
            ]
            if parts:
                message = f"{message} ({', '.join(parts)})"
        typer.echo(message, err=True)
        raise typer.Exit(code=int(error.exit_code))
    render(result)


@session_app.command(name="ensure")
def ensure_command(
    name: Annotated[str, typer.Argument(help="Session name")],
    gpu: Annotated[
        Optional[str],
        typer.Option("--gpu", help="GPU accelerator"),
    ] = None,
    tpu: Annotated[
        Optional[str],
        typer.Option("--tpu", help="TPU accelerator"),
    ] = None,
    gpu_fallback: Annotated[
        Optional[list[str]],
        typer.Option(
            "--gpu-fallback",
            help="Comma-separated or repeated fallback GPUs if primary has no capacity",
        ),
    ] = None,
    retries: Annotated[
        int,
        typer.Option(
            "--retries",
            help="Retry cycles on transient capacity/network rejections",
        ),
    ] = 0,
    backoff: Annotated[
        float,
        typer.Option("--backoff", help="Initial retry backoff delay in seconds"),
    ] = 5.0,
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
) -> None:
    """Return an existing named session or explicitly allocate it."""

    def operation() -> SessionSummary:
        with _client_from_cli_state() as client:
            kwargs: dict[str, Any] = {"gpu": gpu, "tpu": tpu}
            parsed_fallback = _parse_gpu_fallback(gpu_fallback)
            if parsed_fallback is not None:
                kwargs["gpu_fallback"] = parsed_fallback
            if retries:
                kwargs["retries"] = retries
            if backoff != 5.0:
                kwargs["backoff"] = backoff
            return client.ensure_session(name, **kwargs)

    _format_operation(output_format, operation, _render_summary)


@session_app.command(name="list")
def list_command(
    remote: Annotated[
        bool,
        typer.Option("--remote", help="List remote assignments without local state"),
    ] = False,
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
) -> None:
    """List durable sessions in the active profile."""

    def operation() -> SessionListResult:
        with _client_from_cli_state() as client:
            return client.list_remote_sessions() if remote else client.list_sessions()

    _format_operation(output_format, operation, _render_list)


@session_app.command(name="status")
def status_command(
    name: Annotated[str, typer.Argument(help="Session name")],
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
) -> None:
    """Observe cached connection health without executing code."""

    def operation() -> SessionHealthResult:
        with _client_from_cli_state() as client:
            return client.session_status(name)

    _format_operation(output_format, operation)


@session_app.command(name="probe")
def probe_command(
    name: Annotated[str, typer.Argument(help="Session name")],
    timeout: Annotated[
        float,
        typer.Option("--timeout", help="Probe deadline in seconds"),
    ] = 10,
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
) -> None:
    """Execute and validate a no-history nonce readiness probe."""

    def operation() -> SessionHealthResult:
        with _client_from_cli_state() as client:
            return client.session_probe(name, timeout=timeout)

    _format_operation(output_format, operation)


@session_app.command(name="stop")
def stop_command(
    name: Annotated[Optional[str], typer.Argument(help="Session name")] = None,
    endpoint: Annotated[Optional[str], typer.Option("--endpoint")] = None,
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
) -> None:
    """Unassign one named session."""

    def operation() -> SessionStopResult:
        with _client_from_cli_state() as client:
            if bool(name) == bool(endpoint):
                from better_colab.errors import api_error

                raise api_error(
                    "ONE_TARGET_REQUIRED",
                    "Choose exactly one name or endpoint",
                    exit_code=ExitCode.USAGE,
                    retryable=False,
                    suggested_action="specify_one_target",
                )
            return (
                client.stop_remote_endpoint(endpoint)
                if endpoint
                else client.stop_session(name)
            )

    _format_operation(output_format, operation, _render_stop)


@intents_app.command(name="list")
def intents_list_command(
    state: Annotated[
        Optional[str],
        typer.Option("--state", help="Filter intents by state"),
    ] = None,
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
) -> None:
    """List durable allocation intents in the active profile."""

    def operation() -> AllocationIntentListResult:
        with _client_from_cli_state() as client:
            return client.list_allocation_intents(state=state)

    _format_operation(output_format, operation, _render_intents)


@intents_app.command(name="reconcile")
def intents_reconcile_command(
    name: Annotated[
        Optional[str], typer.Argument(help="Optional session intent name")
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Preview intents that would be cleared"),
    ] = False,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help="Clear even if an untracked matching remote assignment exists",
        ),
    ] = False,
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
) -> None:
    """Reconcile and clear stale ambiguous allocation intents."""

    def operation() -> AllocationIntentReconcileResult:
        with _client_from_cli_state() as client:
            return client.reconcile_allocation_intents(
                name=name, force=force, dry_run=dry_run
            )

    _format_operation(output_format, operation, _render_reconcile)


def register(app: typer.Typer) -> None:
    app.add_typer(session_app, name="session")
