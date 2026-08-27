"""Typed CLI surface for exact Drive read-only runtime credentials."""

from __future__ import annotations

from pathlib import Path

import typer
from typing_extensions import Annotated

from better_colab.commands import _emit_json_operation
from better_colab.durable_commands import _client_from_cli_state
from better_colab.errors import BetterColabError, ExitCode, api_error
from better_colab.models import DriveAuthOperationResult, DriveAuthStatusResult


drive_auth_app = typer.Typer(
    help="Authorize and manage exact Drive read-only runtime credentials",
    no_args_is_help=True,
)


def _format_operation(output_format: str, operation, render) -> None:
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
        raise typer.Exit(code=int(error.exit_code))
    render(result)


def _render_status(result: DriveAuthStatusResult) -> None:
    typer.echo(f"Session: {result.session}")
    typer.echo(
        "Credential: " + ("present" if result.credential_present else "absent")
    )
    typer.echo("Kernel binding: " + ("ready" if result.kernel_bound else "missing"))
    typer.echo("Refresh: " + ("valid" if result.refresh_valid else "not proven"))
    typer.echo(f"Scope: {result.scope or 'not proven'}")
    typer.echo(f"Provider: {result.provider_mode or 'unknown'}")
    typer.echo(
        "Production authority: "
        + ("approved" if result.production_authorized else "not approved")
    )


def _render_operation(result: DriveAuthOperationResult) -> None:
    typer.echo(f"Drive credential {result.action} for {result.session}.")
    _render_status(result)


@drive_auth_app.command(name="authorize")
def authorize_command(
    session: Annotated[str, typer.Argument(help="Durable session name")],
    oauth_config: Annotated[
        Path | None,
        typer.Option(
            "--oauth-config",
            help="Protected development desktop OAuth config (non-authorizing)",
        ),
    ] = None,
    no_open_browser: Annotated[
        bool,
        typer.Option(
            "--no-open-browser",
            help="Print the consent URL to stderr instead of opening it",
        ),
    ] = False,
    timeout: Annotated[
        float,
        typer.Option("--timeout", help="Complete authorization deadline in seconds"),
    ] = 600,
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
) -> None:
    """Create exact Drive read-only ADC inside one assigned runtime."""

    if oauth_config is not None:
        typer.echo(
            "Development OAuth configuration is non-authorizing until the "
            "bundled production client is externally approved.",
            err=True,
        )

    def operation() -> DriveAuthOperationResult:
        with _client_from_cli_state() as client:
            return client.drive_auth_authorize(
                session,
                oauth_config_path=oauth_config,
                open_browser=not no_open_browser,
                timeout=timeout,
            )

    _format_operation(output_format, operation, _render_operation)


@drive_auth_app.command(name="status")
def status_command(
    session: Annotated[str, typer.Argument(help="Durable session name")],
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
) -> None:
    """Refresh-check and report only non-secret credential metadata."""

    def operation() -> DriveAuthStatusResult:
        with _client_from_cli_state() as client:
            return client.drive_auth_status(session)

    _format_operation(output_format, operation, _render_status)


def _confirmation_required(action: str):
    raise api_error(
        "CONFIRMATION_REQUIRED",
        f"Drive credential {action} requires --confirm",
        exit_code=ExitCode.USAGE,
        retryable=False,
        suggested_action="repeat_with_confirm",
    )


@drive_auth_app.command(name="revoke")
def revoke_command(
    session: Annotated[str, typer.Argument(help="Durable session name")],
    confirm: Annotated[
        bool,
        typer.Option("--confirm", help="Confirm remote token revocation"),
    ] = False,
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
) -> None:
    """Revoke remotely and delete locally only after proven success."""

    def operation() -> DriveAuthOperationResult:
        if not confirm:
            return _confirmation_required("revocation")
        with _client_from_cli_state() as client:
            return client.drive_auth_revoke(session, confirm=True)

    _format_operation(output_format, operation, _render_operation)


@drive_auth_app.command(name="clear")
def clear_command(
    session: Annotated[str, typer.Argument(help="Durable session name")],
    confirm: Annotated[
        bool,
        typer.Option("--confirm", help="Confirm VM-local credential deletion"),
    ] = False,
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
) -> None:
    """Delete the VM-local credential without claiming remote revocation."""

    def operation() -> DriveAuthOperationResult:
        if not confirm:
            return _confirmation_required("clear")
        with _client_from_cli_state() as client:
            return client.drive_auth_clear(session, confirm=True)

    _format_operation(output_format, operation, _render_operation)


def register(app: typer.Typer) -> None:
    app.add_typer(drive_auth_app, name="drive-auth")
