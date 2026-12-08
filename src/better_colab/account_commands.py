"""Typed CLI surface for managing isolated Google Colab account profiles."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Annotated

import typer

from better_colab.accounts import (
    AccountCurrentResult,
    AccountListResult,
    AccountOperationResult,
    AccountRecord,
    AccountStore,
)
from better_colab.commands import _emit_json_operation
from better_colab.errors import BetterColabError, ExitCode


account_app = typer.Typer(
    help="Manage isolated Google Colab account profiles",
    no_args_is_help=True,
)


def _store() -> AccountStore:
    return AccountStore()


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


def _render_record_line(account: AccountRecord) -> str:
    marker = "*" if account.active else " "
    email_part = f" <{account.email}>" if account.email else ""
    return f"{marker} {account.name} ({account.auth_provider}){email_part}"


def _render_list(result: AccountListResult) -> None:
    if not result.accounts:
        typer.echo("No accounts registered.")
        return
    for account in result.accounts:
        typer.echo(_render_record_line(account))


def _render_current(result: AccountCurrentResult) -> None:
    if result.account is None:
        typer.echo("No active account.")
        return
    typer.echo(_render_record_line(result.account).lstrip("* "))
    typer.echo(f"Config: {result.account.config_path}")
    typer.echo(f"Token: {result.account.token_path}")


def _render_operation(result: AccountOperationResult) -> None:
    typer.echo(f"Account '{result.account.name}' {result.action}.")
    typer.echo(_render_record_line(result.account))


@account_app.command(name="list")
def list_command(
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
) -> None:
    """List all registered account profiles."""

    _format_operation(output_format, lambda: _store().list_accounts(), _render_list)


@account_app.command(name="current")
def current_command(
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
) -> None:
    """Show the currently resolved account profile."""

    def operation() -> AccountCurrentResult:
        resolved = _store().resolve()
        return AccountCurrentResult(
            active_account=resolved.name if resolved is not None else None,
            account=resolved,
        )

    _format_operation(output_format, operation, _render_current)


@account_app.command(name="add")
def add_command(
    name: Annotated[str, typer.Argument(help="Account profile name")],
    email: Annotated[
        str | None,
        typer.Option("--email", help="Optional account email label"),
    ] = None,
    auth_provider: Annotated[
        str,
        typer.Option(
            "--auth",
            "--auth-provider",
            help="Authentication provider: oauth2 or adc",
        ),
    ] = "oauth2",
    oauth_config: Annotated[
        Path | None,
        typer.Option("--oauth-config", help="Optional OAuth client config path"),
    ] = None,
    activate: Annotated[
        bool,
        typer.Option(
            "--activate",
            "--use",
            help="Immediately set this account as active",
        ),
    ] = False,
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
) -> None:
    """Register a new isolated Google Colab account profile."""

    def operation() -> AccountOperationResult:
        record = _store().add_account(
            name,
            email=email,
            auth_provider=auth_provider,
            oauth_config_path=str(oauth_config) if oauth_config is not None else None,
            activate=activate,
        )
        return AccountOperationResult(account=record, action="added")

    _format_operation(output_format, operation, _render_operation)


@account_app.command(name="use")
def use_command(
    name: Annotated[str, typer.Argument(help="Account profile name to activate")],
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
) -> None:
    """Switch the active account profile."""

    def operation() -> AccountOperationResult:
        record = _store().use_account(name)
        return AccountOperationResult(account=record, action="activated")

    _format_operation(output_format, operation, _render_operation)


@account_app.command(name="rename")
def rename_command(
    old_name: Annotated[str, typer.Argument(help="Existing account profile name")],
    new_name: Annotated[str, typer.Argument(help="New account profile name")],
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
) -> None:
    """Rename an existing account profile and move its isolated storage."""

    def operation() -> AccountOperationResult:
        record = _store().rename_account(old_name, new_name)
        return AccountOperationResult(account=record, action="renamed")

    _format_operation(output_format, operation, _render_operation)


@account_app.command(name="remove")
def remove_command(
    name: Annotated[str, typer.Argument(help="Account profile name to remove")],
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help="Allow removing the currently active account profile",
        ),
    ] = False,
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
) -> None:
    """Remove an account profile and delete its isolated storage directory."""

    def operation() -> AccountOperationResult:
        record = _store().remove_account(name, force=force)
        return AccountOperationResult(account=record, action="removed")

    _format_operation(output_format, operation, _render_operation)


def register(app: typer.Typer) -> None:
    app.add_typer(account_app, name="account")
