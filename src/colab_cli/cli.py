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

import os

import typer
from typer.core import TyperGroup
from typing import Annotated, Any

from colab_cli.auth import AuthProvider
from colab_cli.common import setup_logging
from colab_cli.commands import (
    automation,
    execution,
    files,
    run,
    session,
    ssh,
    usage,
    utility,
)


class AlphabeticalGroup(TyperGroup):
    """A `TyperGroup` that lists subcommands alphabetically in `--help` output.

    Subcommands are registered in functional groups (session, execution, files,
    automation, utility), but users discovering the CLI via `colab --help` /
    `colab help` benefit from a deterministic, alphabetical listing.
    """

    def list_commands(self, ctx: Any) -> list[str]:
        return sorted(super().list_commands(ctx))


def create_app(
    *,
    help_text: str,
    include_drive: bool,
    durable_wrappers: bool = False,
) -> typer.Typer:
    """Build a CLI surface over the retained upstream command modules.

    The core distribution uses this factory to expose ``better-colab`` without
    Drive. The optional compatibility distribution points at the module-level
    ``app`` below, which retains the historical ``colab`` command set.
    """

    cli = typer.Typer(
        help=help_text,
        no_args_is_help=True,
        context_settings={"help_option_names": ["-h", "--help"]},
        cls=AlphabeticalGroup,
    )

    @cli.callback()
    def callback(
        ctx: typer.Context,
        client_oauth_config: Annotated[
            str,
            typer.Option(
                "-c",
                "--client-oauth-config",
                help="Path to client OAuth config JSON file",
            ),
        ] = os.path.expanduser("~/.colab-cli-oauth-config.json"),
        config: Annotated[
            str | None,
            typer.Option(
                "--config",
                help="Path to session state file (~/.config/colab-cli/sessions.json)",
            ),
        ] = None,
        logtostderr: Annotated[
            bool, typer.Option("--logtostderr", help="Log all output to stderr")
        ] = False,
        auth: Annotated[
            AuthProvider,
            typer.Option(
                "--auth",
                help=(
                    "Authentication strategy to use: 'oauth2' "
                    "(public InstalledAppFlow), or 'adc' "
                    "(Application Default Credentials)."
                ),
                case_sensitive=False,
            ),
        ] = AuthProvider.OAUTH2,
        account: Annotated[
            str | None,
            typer.Option(
                "-a",
                "--account",
                help="Named account profile to target (overrides active account)",
            ),
        ] = None,
    ):
        """Configure authentication and local state for this invocation."""
        from colab_cli.common import state

        state.client_oauth_config = client_oauth_config
        state.config_path = config
        state.account_name = account
        state.token_path = None
        state.logtostderr = logtostderr
        state.auth_provider = auth
        state.durable_wrappers = durable_wrappers

        if account is not None or (
            config is None
            and (
                os.environ.get("BETTER_COLAB_ACCOUNT")
                or os.environ.get("COLAB_ACCOUNT")
            )
        ):
            from better_colab.accounts import AccountStore
            from better_colab.errors import BetterColabError

            try:
                resolved_account = AccountStore().resolve(account)
            except BetterColabError as error:
                typer.echo(error.error.message, err=True)
                raise typer.Exit(code=int(error.exit_code)) from None
            if resolved_account is not None:
                state.account_name = resolved_account.name
                if config is None:
                    state.config_path = resolved_account.config_path
                state.token_path = resolved_account.token_path
                if resolved_account.oauth_config_path:
                    state.client_oauth_config = resolved_account.oauth_config_path
                if resolved_account.auth_provider:
                    state.auth_provider = AuthProvider(resolved_account.auth_provider)

        if ctx.invoked_subcommand not in {
            "account",
            "capabilities",
            "controller",
            "doctor",
            "drive-auth",
            "drive-mount",
            "execution",
            "file",
            "notebook",
            "session",
            "sessions",
            "ssh",
            "stop",
            "usage",
        }:
            setup_logging(logtostderr)

        # Update checks are intentionally explicit. Agent-facing stdout must
        # never be changed by a background network request or cached banner.

    @cli.command(name="help")
    def help_command(
        ctx: typer.Context,
        command: Annotated[
            str | None, typer.Argument(help="Command to show help for")
        ] = None,
    ):
        """Show help for a command."""
        parent = ctx.parent
        if parent is None:
            typer.echo(ctx.get_help())
            return
        if not command:
            typer.echo(parent.get_help())
            return

        group = parent.command
        get_command = getattr(group, "get_command", None)
        cmd = get_command(ctx, command) if callable(get_command) else None
        if cmd is None:
            typer.echo(f"No such command '{command}'.", err=True)
            raise typer.Exit(code=2)

        with typer.Context(cmd, info_name=command, parent=parent) as cmd_ctx:
            typer.echo(cmd.get_help(cmd_ctx))

    session.register(cli)
    execution.register(cli)
    files.register(cli)
    automation.register(cli, include_drive=include_drive)
    run.register(cli)
    if not durable_wrappers:
        ssh.register(cli)
        usage.register(cli)
    utility.register(cli)
    return cli


app = create_app(
    help_text="Colab CLI compatibility surface",
    include_drive=True,
)


def main():
    app()


if __name__ == "__main__":
    main()
