"""Agent-facing SSH commands (`better-colab ssh run|proxy|forward`)."""

from __future__ import annotations

import shlex
import shutil
import subprocess
import sys
import time
from typing import ClassVar

import typer
from typing import Annotated

from better_colab.durable_commands import _client_from_cli_state
from better_colab.errors import BetterColabError, ExitCode, api_error
from better_colab.models import PublicModel
from better_colab.protocol import (
    DEFAULT_OUTPUT_PAGE_BYTES,
    MAX_OUTPUT_PAGE_BYTES,
    MIN_OUTPUT_PAGE_BYTES,
    render_error_bytes,
    render_success_bytes,
    write_response,
)
from colab_cli.commands.ssh import (
    SshKeyError,
    build_ssh_command,
    resolve_ssh_key,
    run_ssh_proxy,
)

ssh_app = typer.Typer(
    help="Run commands, proxy SSH, and forward ports",
    no_args_is_help=True,
)


class SshRunResult(PublicModel):
    """Structured result for one-shot ``better-colab ssh run``."""

    wire_mandatory: ClassVar[tuple[str, ...]] = (
        "session",
        "exit_code",
        "stdout",
        "stderr",
        "stdout_truncated",
        "stderr_truncated",
    )

    session: str
    exit_code: int
    stdout: str
    stderr: str
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    duration_ms: int | None = None


def _validate_port(port: int, label: str) -> int:
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        raise api_error(
            "INVALID_PORT",
            f"{label} must be an integer between 1 and 65535",
            exit_code=ExitCode.USAGE,
            retryable=False,
            suggested_action="specify_valid_port",
            details={"port": port},
        )
    return port


def _truncate_utf8(text: str, max_bytes: int) -> tuple[str, bool]:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text, False
    truncated = encoded[:max_bytes].decode("utf-8", errors="ignore")
    return truncated, True


def build_better_colab_proxy_command(
    *,
    session_name: str,
    identity_file: str | None = None,
    auth_provider: str | None = None,
    config_path: str | None = None,
    client_oauth_config: str | None = None,
) -> str:
    """Build the OpenSSH ``ProxyCommand`` invoking ``better-colab ssh proxy``."""
    parts = [sys.executable, "-m", "better_colab.cli"]
    if auth_provider:
        parts.append(f"--auth={auth_provider}")
    if config_path:
        parts.extend(["--config", config_path])
    if client_oauth_config:
        parts.extend(["-c", client_oauth_config])
    parts.extend(["ssh", "proxy", session_name])
    if identity_file:
        parts.extend(["-i", identity_file])
    return shlex.join(parts)


def build_ssh_forward_command(
    *,
    proxy_command: str,
    local_port: int,
    remote_port: int,
    identity_file: str | None = None,
    remote_user: str = "root",
    host_alias: str = "colab",
) -> list[str]:
    """Build the local ``ssh -N -L`` port-forwarding command."""
    _validate_port(local_port, "local_port")
    _validate_port(remote_port, "remote_port")
    return build_ssh_command(
        proxy_command=proxy_command,
        identity_file=identity_file,
        remote_command=None,
        extra_ssh_args=(
            "-N",
            "-L",
            f"127.0.0.1:{local_port}:127.0.0.1:{remote_port}",
        ),
        remote_user=remote_user,
        host_alias=host_alias,
    )


def _proxy_cli_flags() -> tuple[str | None, str | None, str | None]:
    from colab_cli.common import state

    auth_raw = getattr(state, "auth_provider", None)
    auth_value = getattr(auth_raw, "value", auth_raw)
    config_path = getattr(state, "config_path", None)
    oauth_config = getattr(state, "client_oauth_config", None)
    return (
        str(auth_value) if auth_value else None,
        str(config_path) if config_path else None,
        str(oauth_config) if oauth_config else None,
    )


def _require_ssh_binary() -> str:
    binary = shutil.which("ssh")
    if binary is None:
        raise api_error(
            "SSH_NOT_INSTALLED",
            "OpenSSH client (`ssh`) was not found on PATH",
            exit_code=ExitCode.UNAVAILABLE,
            retryable=False,
            suggested_action="install_openssh_client",
        )
    return binary


def _resolve_key_or_api_error(
    identity_file: str | None,
) -> tuple[str, str | None]:
    try:
        return resolve_ssh_key(identity_file)
    except SshKeyError as exc:
        raise api_error(
            "SSH_KEY_INVALID",
            str(exc),
            exit_code=ExitCode.USAGE,
            retryable=False,
            suggested_action="configure_ed25519_or_ecdsa_ssh_key",
        ) from exc


def _emit_error(error: BetterColabError, *, json_output: bool) -> None:
    if json_output:
        data, exit_code = render_error_bytes(error.error, error.exit_code)
        write_response(data)
        raise typer.Exit(code=int(exit_code))
    typer.echo(error.error.message, err=True)
    raise typer.Exit(code=int(error.exit_code))


@ssh_app.command(name="proxy")
def proxy_command(
    session: Annotated[str, typer.Argument(help="Durable session name")],
    identity_file: Annotated[
        str | None,
        typer.Option(
            "-i",
            "--identity-file",
            help="Path to SSH private or public key (ed25519 or ecdsa).",
        ),
    ] = None,
) -> None:
    """OpenSSH ProxyCommand stdio bridge to a durable session's ``/colab/ssh`` endpoint."""
    try:
        pubkey, _priv = resolve_ssh_key(identity_file)
    except SshKeyError as exc:
        typer.echo(f"[better-colab] {exc}", err=True)
        raise typer.Exit(code=int(ExitCode.USAGE)) from exc

    try:
        with _client_from_cli_state() as client:
            conn = client._session_connection(session)
            if not getattr(conn, "runtime_token", None) or not getattr(
                conn, "backend_url", None
            ):
                conn = client._refresh_session_connection(session, force=True)
    except BetterColabError as error:
        typer.echo(error.error.message, err=True)
        raise typer.Exit(code=int(error.exit_code)) from error

    rc = run_ssh_proxy(conn.backend_url, conn.runtime_token, pubkey)
    if rc != 0:
        raise typer.Exit(code=rc)


@ssh_app.command(
    name="run",
    context_settings={
        "allow_extra_args": True,
        "ignore_unknown_options": True,
    },
)
def run_command(
    ctx: typer.Context,
    session: Annotated[str, typer.Argument(help="Durable session name")],
    command: Annotated[
        list[str] | None,
        typer.Argument(help="Remote command to execute in /content"),
    ] = None,
    identity_file: Annotated[
        str | None,
        typer.Option(
            "-i",
            "--identity-file",
            help="Path to SSH private or public key (ed25519 or ecdsa).",
        ),
    ] = None,
    timeout: Annotated[
        float | None,
        typer.Option("--timeout", help="Command timeout in seconds"),
    ] = 60.0,
    max_bytes: Annotated[
        int,
        typer.Option(
            "--max-bytes",
            help="Maximum UTF-8 bytes captured per stream (stdout/stderr)",
        ),
    ] = DEFAULT_OUTPUT_PAGE_BYTES,
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
) -> None:
    """Execute a bounded one-shot shell command over SSH and return its exact exit code."""
    normalized = output_format.lower()
    if normalized not in {"text", "json"}:
        typer.echo("format must be 'text' or 'json'", err=True)
        raise typer.Exit(code=int(ExitCode.USAGE))
    json_output = normalized == "json"

    remote_args: list[str] = list(command or []) + list(ctx.args or [])
    try:
        if not remote_args:
            raise api_error(
                "COMMAND_REQUIRED",
                "Specify a remote command to execute after the session name",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="provide_remote_command",
            )
        if not (MIN_OUTPUT_PAGE_BYTES <= max_bytes <= MAX_OUTPUT_PAGE_BYTES):
            raise api_error(
                "INVALID_MAX_BYTES",
                f"--max-bytes must be between {MIN_OUTPUT_PAGE_BYTES} and {MAX_OUTPUT_PAGE_BYTES}",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="adjust_max_bytes",
            )
        _pubkey, priv_key = _resolve_key_or_api_error(identity_file)
        _require_ssh_binary()

        auth_provider, config_path, oauth_config = _proxy_cli_flags()
        proxy_cmd = build_better_colab_proxy_command(
            session_name=session,
            identity_file=identity_file,
            auth_provider=auth_provider,
            config_path=config_path,
            client_oauth_config=oauth_config,
        )
        ssh_cmd = build_ssh_command(
            proxy_command=proxy_cmd,
            identity_file=priv_key,
            remote_command=remote_args,
        )

        started = time.monotonic()
        try:
            proc = subprocess.run(  # noqa: S603
                ssh_cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise api_error(
                "SSH_TIMEOUT",
                f"SSH command timed out after {timeout}s",
                exit_code=ExitCode.WAIT_TIMEOUT,
                retryable=True,
                suggested_action="increase_timeout_or_use_detached_execution",
            ) from exc
        elapsed_ms = int((time.monotonic() - started) * 1000)

        stream_cap = min(max_bytes, MAX_OUTPUT_PAGE_BYTES // 2)
        stdout_text, stdout_trunc = _truncate_utf8(proc.stdout or "", stream_cap)
        stderr_text, stderr_trunc = _truncate_utf8(proc.stderr or "", stream_cap)

        result = SshRunResult(
            session=session,
            exit_code=int(proc.returncode),
            stdout=stdout_text,
            stderr=stderr_text,
            stdout_truncated=stdout_trunc,
            stderr_truncated=stderr_trunc,
            duration_ms=elapsed_ms,
        )
    except BetterColabError as error:
        _emit_error(error, json_output=json_output)
        return

    if json_output:
        data, render_exit = render_success_bytes(result)
        write_response(data)
        if render_exit:
            raise typer.Exit(code=int(render_exit))
        if result.exit_code != 0:
            raise typer.Exit(code=result.exit_code)
        return

    if result.stdout:
        sys.stdout.write(result.stdout)
    if result.stderr:
        sys.stderr.write(result.stderr)
    if result.exit_code != 0:
        raise typer.Exit(code=result.exit_code)


@ssh_app.command(name="forward")
def forward_command(
    session: Annotated[str, typer.Argument(help="Durable session name")],
    local_port: Annotated[int, typer.Argument(help="Local TCP port (1-65535)")],
    remote_port: Annotated[
        int | None,
        typer.Argument(help="Remote TCP port (1-65535, defaults to local_port)"),
    ] = None,
    identity_file: Annotated[
        str | None,
        typer.Option(
            "-i",
            "--identity-file",
            help="Path to SSH private or public key (ed25519 or ecdsa).",
        ),
    ] = None,
) -> None:
    """Forward a local loopback port to a remote port on the Colab VM over SSH."""
    target_remote = local_port if remote_port is None else remote_port
    try:
        _validate_port(local_port, "local_port")
        _validate_port(target_remote, "remote_port")
        _pubkey, priv_key = _resolve_key_or_api_error(identity_file)
        _require_ssh_binary()
    except BetterColabError as error:
        typer.echo(error.error.message, err=True)
        raise typer.Exit(code=int(error.exit_code)) from error

    auth_provider, config_path, oauth_config = _proxy_cli_flags()
    proxy_cmd = build_better_colab_proxy_command(
        session_name=session,
        identity_file=identity_file,
        auth_provider=auth_provider,
        config_path=config_path,
        client_oauth_config=oauth_config,
    )
    ssh_cmd = build_ssh_forward_command(
        proxy_command=proxy_cmd,
        local_port=local_port,
        remote_port=target_remote,
        identity_file=priv_key,
    )
    proc = subprocess.run(ssh_cmd, check=False)  # noqa: S603
    if proc.returncode != 0:
        raise typer.Exit(code=proc.returncode)


def register(app: typer.Typer) -> None:
    app.add_typer(ssh_app, name="ssh")
