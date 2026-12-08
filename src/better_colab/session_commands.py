"""Agent-facing durable session health and lifecycle commands."""

from __future__ import annotations

from typing import Any

import typer
from typing import Annotated

from better_colab.commands import _emit_json_operation
from better_colab.durable_commands import _client_from_cli_state
from better_colab.errors import BetterColabError, ExitCode
from better_colab.models import (
    AllocationIntentListResult,
    AllocationIntentReconcileResult,
    RemoteSessionStopResult,
    SessionHealthResult,
    SessionStopResult,
)


session_app = typer.Typer(
    help="Ensure, inspect, probe, and stop durable sessions",
    no_args_is_help=True,
)
intents_app = typer.Typer(
    help="Inspect and reconcile unresolved allocation intents",
    no_args_is_help=True,
)
watchdog_app = typer.Typer(
    help="Manage VM-side auto-stop and idle-stop watchdogs",
    no_args_is_help=True,
)
session_app.add_typer(intents_app, name="intents")
session_app.add_typer(watchdog_app, name="watchdog")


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


def _render_summary(result: Any) -> None:
    if getattr(result, "dry_run", False):
        action = "reusing" if result.reusing_session else "allocate"
        guard = "passed" if result.cost_guard_passed else f"blocked ({result.cost_guard_reason})"
        rate = (
            f" ~{result.estimated_ccu_per_hour:.2f} CCU/hr"
            if result.estimated_ccu_per_hour is not None
            else ""
        )
        typer.echo(
            f"[dry-run] {result.session}: {action} {result.requested_hardware}{rate} "
            f"(cost_guard={guard})"
        )
        for warning in getattr(result, "warnings", []):
            typer.echo(f"Warning: {warning}", err=True)
        return
    typer.echo(f"{result.name} {result.endpoint} {result.hardware} {result.variant}")


def _render_watchdog(result: Any) -> None:
    state_label = "active" if result.active else "inactive"
    parts = [f"Watchdog {result.session}: {state_label}"]
    if result.pid is not None:
        parts.append(f"pid={result.pid}")
    if result.deadline_at:
        parts.append(f"deadline={result.deadline_at}")
    if result.idle_timeout_seconds is not None:
        parts.append(f"idle_timeout={result.idle_timeout_seconds}s")
    if result.triggered_reason:
        parts.append(f"triggered={result.triggered_reason}")
    typer.echo(" ".join(parts))


def _render_list(result: Any) -> None:
    if hasattr(result, "entries"):
        for entry in result.entries:
            if not entry.ok:
                typer.echo(
                    f"[{entry.account}] ERROR: {entry.error_message or entry.error_code}",
                    err=True,
                )
                continue
            data = entry.data or {}
            items = data.get("assignments") or data.get("sessions") or []
            if not items:
                typer.echo(f"[{entry.account}] (no active sessions)")
            for item in items:
                typer.echo(
                    f"[{entry.account}] {item.get('name') or item.get('endpoint')} "
                    f"{item.get('endpoint', '')} {item.get('hardware', '')}"
                )
        return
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


def _render_stop(result: SessionStopResult | RemoteSessionStopResult) -> None:
    if isinstance(result, RemoteSessionStopResult):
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
        raise typer.Exit(code=int(error.exit_code)) from error
    render(result)


@session_app.command(name="ensure")
def ensure_command(
    name: Annotated[str, typer.Argument(help="Session name")],
    gpu: Annotated[
        str | None,
        typer.Option(
            "--gpu",
            help="GPU accelerator or comma-separated priority list (e.g. H100,G4,A100)",
        ),
    ] = None,
    tpu: Annotated[
        str | None,
        typer.Option("--tpu", help="TPU accelerator"),
    ] = None,
    gpu_fallback: Annotated[
        list[str] | None,
        typer.Option(
            "--gpu-fallback",
            help="Comma-separated or repeated fallback GPUs if primary has no capacity",
        ),
    ] = None,
    high_mem: Annotated[
        bool,
        typer.Option("--high-mem", help="Request high-RAM machine shape"),
    ] = False,
    free_only: Annotated[
        bool,
        typer.Option(
            "--free-only",
            help="Reject paid accelerators and --high-mem (allow CPU/T4 only)",
        ),
    ] = False,
    max_tier: Annotated[
        str | None,
        typer.Option(
            "--max-tier",
            help="Maximum allowed hardware tier (cpu, t4, l4, a100, g4, h100)",
        ),
    ] = None,
    min_balance: Annotated[
        float | None,
        typer.Option(
            "--min-balance",
            help="Require at least this compute-unit balance before allocating (fail-closed)",
        ),
    ] = None,
    min_vram: Annotated[
        float | None,
        typer.Option(
            "--min-vram",
            help="Minimum required GPU VRAM in GB (releases and retries undersized GPUs)",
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
    refusal_backoff: Annotated[
        float,
        typer.Option(
            "--refusal-backoff",
            help="Initial exponential backoff in seconds on 429 rate-limit refusals",
        ),
    ] = 120.0,
    max_duration: Annotated[
        int | None,
        typer.Option(
            "--max-duration",
            help="Install VM-side auto-stop watchdog with max runtime in seconds (>=60)",
        ),
    ] = None,
    idle_timeout: Annotated[
        int | None,
        typer.Option(
            "--idle-timeout",
            help="Install VM-side idle-stop watchdog with idle timeout in seconds (>=60)",
        ),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="Preview allocation plan, cost estimate, and guards without allocating",
        ),
    ] = False,
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
) -> None:
    """Return an existing named session or explicitly allocate it."""

    def operation() -> Any:
        with _client_from_cli_state() as client:
            kwargs: dict[str, Any] = {"gpu": gpu, "tpu": tpu}
            parsed_fallback = _parse_gpu_fallback(gpu_fallback)
            if parsed_fallback is not None:
                kwargs["gpu_fallback"] = parsed_fallback
            if high_mem:
                kwargs["high_mem"] = True
            if free_only:
                kwargs["free_only"] = True
            if max_tier is not None:
                kwargs["max_tier"] = max_tier
            if min_balance is not None:
                kwargs["min_balance"] = min_balance
            if min_vram is not None:
                kwargs["min_vram_gb"] = min_vram
            if retries:
                kwargs["retries"] = retries
            if backoff != 5.0:
                kwargs["backoff"] = backoff
            if refusal_backoff != 120.0:
                kwargs["refusal_backoff"] = refusal_backoff
            if max_duration is not None:
                kwargs["max_duration_seconds"] = max_duration
            if idle_timeout is not None:
                kwargs["idle_timeout_seconds"] = idle_timeout
            if dry_run:
                kwargs["dry_run"] = True
            return client.ensure_session(name, **kwargs)

    _format_operation(output_format, operation, _render_summary)


@session_app.command(name="list")
def list_command(
    remote: Annotated[
        bool,
        typer.Option("--remote", help="List remote assignments without local state"),
    ] = False,
    all_accounts: Annotated[
        bool,
        typer.Option("--all", help="List sessions across all registered accounts"),
    ] = False,
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
) -> None:
    """List durable sessions in the active profile."""

    def operation() -> Any:
        with _client_from_cli_state() as client:
            if all_accounts:
                return client.list_sessions_all(remote=remote)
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
    name: Annotated[str | None, typer.Argument(help="Session name")] = None,
    endpoint: Annotated[str | None, typer.Option("--endpoint")] = None,
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
) -> None:
    """Unassign one named session."""

    def operation() -> SessionStopResult | RemoteSessionStopResult:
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
            if endpoint:
                return client.stop_remote_endpoint(endpoint)
            if name is None:
                raise RuntimeError("Expected session name when endpoint is not provided")
            return client.stop_session(name)

    _format_operation(output_format, operation, _render_stop)


@intents_app.command(name="list")
def intents_list_command(
    state: Annotated[
        str | None,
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
        str | None, typer.Argument(help="Optional session intent name")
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


@watchdog_app.command(name="set")
def watchdog_set_command(
    name: Annotated[str, typer.Argument(help="Session name")],
    max_duration: Annotated[
        int | None,
        typer.Option("--max-duration", help="Max runtime duration in seconds (>=60)"),
    ] = None,
    idle_timeout: Annotated[
        int | None,
        typer.Option("--idle-timeout", help="Idle timeout in seconds (>=60)"),
    ] = None,
    check_interval: Annotated[
        int,
        typer.Option("--check-interval", help="Check interval in seconds (5-300)"),
    ] = 30,
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
) -> None:
    """Install or update the VM-side auto-stop/idle-stop watchdog."""

    def operation() -> Any:
        with _client_from_cli_state() as client:
            return client.session_watchdog_set(
                name,
                max_duration_seconds=max_duration,
                idle_timeout_seconds=idle_timeout,
                check_interval_seconds=check_interval,
            )

    _format_operation(output_format, operation, _render_watchdog)


@watchdog_app.command(name="status")
def watchdog_status_command(
    name: Annotated[str, typer.Argument(help="Session name")],
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
) -> None:
    """Inspect VM-side watchdog state and deadline."""

    def operation() -> Any:
        with _client_from_cli_state() as client:
            return client.session_watchdog_status(name)

    _format_operation(output_format, operation, _render_watchdog)


@watchdog_app.command(name="extend")
def watchdog_extend_command(
    name: Annotated[str, typer.Argument(help="Session name")],
    add_seconds: Annotated[
        int,
        typer.Option("--add-seconds", help="Seconds to add to deadline (>=60)"),
    ],
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
) -> None:
    """Extend a running VM-side watchdog deadline."""

    def operation() -> Any:
        with _client_from_cli_state() as client:
            return client.session_watchdog_extend(name, add_seconds=add_seconds)

    _format_operation(output_format, operation, _render_watchdog)


@watchdog_app.command(name="cancel")
def watchdog_cancel_command(
    name: Annotated[str, typer.Argument(help="Session name")],
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
) -> None:
    """Stop a running VM-side watchdog."""

    def operation() -> Any:
        with _client_from_cli_state() as client:
            return client.session_watchdog_cancel(name)

    _format_operation(output_format, operation, _render_watchdog)


def register(app: typer.Typer) -> None:
    app.add_typer(session_app, name="session")
