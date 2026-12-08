"""Agent-facing first-class remote file commands."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import typer
from typing import Annotated

from better_colab.commands import _emit_json_operation
from better_colab.durable_commands import _client_from_cli_state
from better_colab.errors import BetterColabError, ExitCode
from better_colab.models import (
    FileDeleteResult,
    FileListResult,
    FileStatResult,
    FileTransferResult,
)
from better_colab.protocol import DEFAULT_NOTEBOOK_CELL_LIMIT


file_app = typer.Typer(
    help="List, inspect, transfer, and remove remote session files",
    no_args_is_help=True,
)


def _stderr_progress(event: Any) -> None:
    prefix = (
        f"[{event.file_index}/{event.files_total}] "
        if getattr(event, "files_total", 1) > 1
        else ""
    )
    if getattr(event, "skipped", False):
        size_mb = event.total_bytes / (1024 * 1024)
        typer.echo(
            f"{prefix}{event.remote_path}: skipped existing ({size_mb:.2f} MiB)",
            err=True,
        )
        return
    done_mb = event.bytes_transferred / (1024 * 1024)
    total_mb = event.total_bytes / (1024 * 1024) if event.total_bytes else done_mb
    rate_mbs = (
        done_mb / event.elapsed_s if event.elapsed_s and event.elapsed_s > 0 else 0.0
    )
    chunk_info = (
        f"chunk {event.chunk_index}/{event.chunks_total}, "
        if getattr(event, "chunks_total", 0) > 0
        else ""
    )
    typer.echo(
        f"{prefix}{event.remote_path}: {done_mb:.2f}/{total_mb:.2f} MiB "
        f"({chunk_info}{rate_mbs:.2f} MiB/s)",
        err=True,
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


def _render_ls(result: FileListResult) -> None:
    for item in result.items:
        suffix = "/" if item.type == "directory" else ""
        typer.echo(f"{item.name}{suffix}")
    if result.next_cursor:
        typer.echo(f"Next cursor: {result.next_cursor}")


def _render_stat(result: FileStatResult) -> None:
    size_part = f" {result.size}" if result.size is not None else ""
    typer.echo(f"{result.type} {result.path}{size_part}")


def _render_transfer(result: FileTransferResult) -> None:
    verb = "Uploaded" if result.operation == "upload" else "Downloaded"
    sha_part = f" {result.sha256}" if result.sha256 else ""
    skipped_part = (
        f", skipped {result.files_skipped} ({result.bytes_skipped} bytes)"
        if result.files_skipped
        else ""
    )
    typer.echo(
        f"{verb} {result.files_transferred} file(s) "
        f"({result.byte_size} bytes{sha_part}{skipped_part})"
    )


def _render_rm(result: FileDeleteResult) -> None:
    typer.echo(f"Deleted {result.path} ({result.deleted_count} entry/entries)")


@file_app.command(name="ls")
def ls_command(
    path: Annotated[str, typer.Argument(help="Remote path to list")] = "content",
    session: Annotated[
        str | None,
        typer.Option("--session", "-s", help="Existing durable session name"),
    ] = None,
    cursor: Annotated[
        str | None,
        typer.Option("--cursor", help="Opaque collection cursor"),
    ] = None,
    limit: Annotated[
        int,
        typer.Option("--limit", help="Maximum entries in this page"),
    ] = DEFAULT_NOTEBOOK_CELL_LIMIT,
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
) -> None:
    """List remote files or directory entries."""

    def operation() -> FileListResult:
        with _client_from_cli_state() as client:
            return client.file_ls(session, path, cursor=cursor, limit=limit)

    _format_operation(output_format, operation, _render_ls)


@file_app.command(name="stat")
def stat_command(
    path: Annotated[str, typer.Argument(help="Remote path to inspect")],
    session: Annotated[
        str | None,
        typer.Option("--session", "-s", help="Existing durable session name"),
    ] = None,
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
) -> None:
    """Inspect remote file or directory metadata."""

    def operation() -> FileStatResult:
        with _client_from_cli_state() as client:
            return client.file_stat(session, path)

    _format_operation(output_format, operation, _render_stat)


@file_app.command(name="mkdir")
def mkdir_command(
    path: Annotated[str, typer.Argument(help="Remote directory path to create")],
    session: Annotated[
        str | None,
        typer.Option("--session", "-s", help="Existing durable session name"),
    ] = None,
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
) -> None:
    """Create a remote directory (including missing parents)."""

    def operation() -> FileStatResult:
        with _client_from_cli_state() as client:
            return client.file_mkdir(session, path)

    _format_operation(output_format, operation, _render_stat)


@file_app.command(name="upload")
def upload_command(
    local_path: Annotated[Path, typer.Argument(help="Local file or directory")],
    remote_path: Annotated[str, typer.Argument(help="Remote destination path")],
    session: Annotated[
        str | None,
        typer.Option("--session", "-s", help="Existing durable session name"),
    ] = None,
    recursive: Annotated[
        bool,
        typer.Option("--recursive", help="Recursively upload a local directory"),
    ] = False,
    retries: Annotated[
        int | None,
        typer.Option("--retries", help="Transient retry attempts per chunk/request"),
    ] = None,
    timeout: Annotated[
        float | None,
        typer.Option("--timeout", help="HTTP read timeout in seconds"),
    ] = None,
    chunk_mb: Annotated[
        int | None,
        typer.Option("--chunk-mb", help="Upload chunk size in MiB (1-64)"),
    ] = None,
    skip_existing: Annotated[
        bool,
        typer.Option(
            "--skip-existing", help="Skip uploading files whose remote size matches"
        ),
    ] = False,
    concurrency: Annotated[
        int,
        typer.Option("--concurrency", help="Parallel file workers (1-8)"),
    ] = 1,
    compress: Annotated[
        bool,
        typer.Option(
            "--compress",
            help="Pack tar.gz, upload, and extract on the runtime kernel",
        ),
    ] = False,
    progress: Annotated[
        bool,
        typer.Option("--progress", help="Print transfer progress to stderr"),
    ] = False,
    include_ignored: Annotated[
        bool,
        typer.Option(
            "--include-ignored",
            help="Include default-ignored paths (.git, .env, *.pem, *.key, caches) during recursive upload",
        ),
    ] = False,
    ignore: Annotated[
        list[str] | None,
        typer.Option(
            "--ignore",
            help="Additional glob pattern to skip during recursive upload (repeatable)",
        ),
    ] = None,
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
) -> None:
    """Upload a local file or directory to a durable session."""

    def operation() -> FileTransferResult:
        with _client_from_cli_state() as client:
            kwargs: dict[str, Any] = {"recursive": recursive}
            if retries is not None:
                kwargs["retries"] = retries
            if timeout is not None:
                kwargs["timeout"] = timeout
            if chunk_mb is not None:
                kwargs["chunk_mb"] = chunk_mb
            if skip_existing:
                kwargs["skip_existing"] = True
            if concurrency != 1:
                kwargs["concurrency"] = concurrency
            if compress:
                kwargs["compress"] = True
            if progress:
                kwargs["progress"] = _stderr_progress
            if include_ignored:
                kwargs["include_ignored"] = True
            if ignore:
                kwargs["ignore_patterns"] = ignore
            return client.file_upload(session, local_path, remote_path, **kwargs)

    _format_operation(output_format, operation, _render_transfer)


@file_app.command(name="download")
def download_command(
    remote_path: Annotated[str, typer.Argument(help="Remote file or directory")],
    local_path: Annotated[Path, typer.Argument(help="Local destination path")],
    session: Annotated[
        str | None,
        typer.Option("--session", "-s", help="Existing durable session name"),
    ] = None,
    recursive: Annotated[
        bool,
        typer.Option("--recursive", help="Recursively download a remote directory"),
    ] = False,
    expected_sha256: Annotated[
        str | None,
        typer.Option(
            "--expected-sha256",
            help="Verify single-file SHA-256 before committing",
        ),
    ] = None,
    retries: Annotated[
        int | None,
        typer.Option("--retries", help="Transient retry attempts per request"),
    ] = None,
    timeout: Annotated[
        float | None,
        typer.Option("--timeout", help="HTTP read timeout in seconds"),
    ] = None,
    skip_existing: Annotated[
        bool,
        typer.Option(
            "--skip-existing",
            help="Skip downloading files that already match locally",
        ),
    ] = False,
    progress: Annotated[
        bool,
        typer.Option("--progress", help="Print transfer progress to stderr"),
    ] = False,
    min_free_mb: Annotated[
        int | None,
        typer.Option(
            "--min-free-mb",
            help="Minimum free local disk space in MiB required after download (default 512; 0 disables)",
        ),
    ] = None,
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
) -> None:
    """Stream-download a remote file or directory from a durable session."""

    def operation() -> FileTransferResult:
        with _client_from_cli_state() as client:
            kwargs: dict[str, Any] = {
                "recursive": recursive,
                "expected_sha256": expected_sha256,
            }
            if retries is not None:
                kwargs["retries"] = retries
            if timeout is not None:
                kwargs["timeout"] = timeout
            if skip_existing:
                kwargs["skip_existing"] = True
            if progress:
                kwargs["progress"] = _stderr_progress
            if min_free_mb is not None:
                kwargs["min_free_mb"] = min_free_mb
            return client.file_download(session, remote_path, local_path, **kwargs)

    _format_operation(output_format, operation, _render_transfer)


@file_app.command(name="rm")
def rm_command(
    path: Annotated[str, typer.Argument(help="Remote path to remove")],
    session: Annotated[
        str | None,
        typer.Option("--session", "-s", help="Existing durable session name"),
    ] = None,
    recursive: Annotated[
        bool,
        typer.Option("--recursive", help="Recursively remove a directory"),
    ] = False,
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
) -> None:
    """Remove a remote file or directory."""

    def operation() -> FileDeleteResult:
        with _client_from_cli_state() as client:
            return client.file_rm(session, path, recursive=recursive)

    _format_operation(output_format, operation, _render_rm)


def register(app: typer.Typer) -> None:
    app.add_typer(file_app, name="file")
