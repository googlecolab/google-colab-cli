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

import click
import hashlib
import os
import tempfile
import typer
from typing import Any, Optional
from typing_extensions import Annotated

from better_colab.errors import BetterColabError, ExitCode
from better_colab.file_commands import _stderr_progress
from better_colab.files import file_error_details
from better_colab.legacy import (
    emit_error as emit_json_error,
    emit_success as emit_json_success,
    resolve_session as resolve_json_session,
    wants_json,
)
from better_colab.protocol import MAX_COLLECTION_LIMIT
from colab_cli.contents import ContentsClient


def _file_failure(error: BaseException) -> str:
    """Expose status/class only; transport exception strings can contain tokens."""
    details = file_error_details(error)
    status = details.get("status_code")
    if isinstance(status, int) and 100 <= status <= 599:
        return f"Remote file operation failed (HTTP {status})"
    error_type = details.get("error_type")
    if isinstance(error_type, str) and error_type:
        return f"Remote file operation failed ({error_type})"
    return "Remote file operation failed"


def _emit_better_error(
    error: BetterColabError,
    json_output: bool,
    *,
    failure_code_override: str | None = None,
    suggested_action_override: str | None = None,
) -> None:
    code = error.error.code
    suggested_action = error.error.suggested_action
    if code == "FILE_OPERATION_FAILED" and failure_code_override is not None:
        code = failure_code_override
        if suggested_action_override is not None:
            suggested_action = suggested_action_override
    if json_output:
        emit_json_error(
            code,
            error.error.message,
            exit_code=error.exit_code,
            retryable=error.error.retryable,
            suggested_action=suggested_action,
            details=error.error.details,
        )
    message = error.error.message
    details = error.error.details
    if isinstance(details, dict) and details:
        parts = [f"{k}={v}" for k, v in details.items() if v is not None]
        if parts:
            message = f"{message} ({', '.join(parts)})"
    prefix = "" if code in {"SESSION_NOT_FOUND"} else "[colab] "
    typer.echo(f"{prefix}{message}", err=True)
    raise typer.Exit(int(error.exit_code))


def _file_session(state, requested, json_output):
    if getattr(state, "durable_wrappers", False):
        from better_colab.durable_commands import _client_from_cli_state

        try:
            with _client_from_cli_state() as client:
                connection = client._session_connection(requested)
                return connection.name, connection
        except BetterColabError as error:
            _emit_better_error(error, json_output)
    name = (
        resolve_json_session(state, requested)
        if json_output
        else state.resolve_session(requested)
    )
    return name, state.store.get(name)


def ls(
    session: Annotated[
        Optional[str], typer.Option("-s", "--session", help="Session name")
    ] = None,
    path: Annotated[str, typer.Argument(help="Remote path to list")] = "content",
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
):
    """List files in a session"""
    from colab_cli.common import state

    json_output = wants_json(output_format)
    if getattr(state, "durable_wrappers", False):
        from better_colab.durable_commands import _client_from_cli_state

        try:
            with _client_from_cli_state() as client:
                listed = client.file_ls(session, path, limit=MAX_COLLECTION_LIMIT)
        except BetterColabError as error:
            _emit_better_error(error, json_output)
        state.history.log_event(
            listed.session, "file_operation", {"op": "ls", "path": path}
        )
        if listed.type == "directory":
            if json_output:
                emit_json_success(
                    {
                        "session": listed.session,
                        "path": path,
                        "type": "directory",
                        "items": [
                            {
                                key: getattr(item, key)
                                for key in ("name", "type", "size")
                                if getattr(item, key) is not None
                            }
                            for item in listed.items
                        ],
                    }
                )
            else:
                for item in listed.items:
                    suffix = "/" if item.type == "directory" else ""
                    typer.echo(f"{item.name}{suffix}")
        else:
            first = listed.items[0] if listed.items else None
            if json_output:
                emit_json_success(
                    {
                        "session": listed.session,
                        "path": path,
                        "type": listed.type,
                        "name": first.name if first else None,
                        "size": first.size if first else None,
                    }
                )
            else:
                typer.echo(first.name if first else path)
        return

    name, s = _file_session(state, session, json_output)
    if not s:
        if json_output:
            emit_json_error(
                "SESSION_NOT_FOUND",
                f"Session '{name}' not found",
                exit_code=ExitCode.NOT_FOUND,
                retryable=False,
                suggested_action="list_sessions",
            )
        typer.echo(f"[colab] Session '{name}' not found.")
        raise typer.Exit(1)
    contents = ContentsClient(s)
    try:
        data = contents.list_dir(path)
        state.history.log_event(name, "file_operation", {"op": "ls", "path": path})
        if data.get("type") == "directory":
            items = data.get("content", [])
            sorted_items = sorted(
                items, key=lambda x: (x.get("type") != "directory", x.get("name"))
            )
            if json_output:
                emit_json_success(
                    {
                        "session": name,
                        "path": path,
                        "type": "directory",
                        "items": [
                            {
                                key: item[key]
                                for key in ("name", "type", "size")
                                if item.get(key) is not None
                            }
                            for item in sorted_items
                        ],
                    }
                )
            else:
                for item in sorted_items:
                    suffix = "/" if item.get("type") == "directory" else ""
                    typer.echo(f"{item.get('name')}{suffix}")
        else:
            if json_output:
                emit_json_success(
                    {
                        "session": name,
                        "path": path,
                        "type": data.get("type", "file"),
                        "name": data.get("name"),
                        "size": data.get("size"),
                    }
                )
            else:
                typer.echo(data.get("name"))
    except Exception as e:
        if isinstance(e, typer.Exit):
            raise
        details = file_error_details(e)
        if json_output:
            emit_json_error(
                "FILE_OPERATION_FAILED",
                _file_failure(e),
                exit_code=ExitCode.UNAVAILABLE,
                retryable=True,
                suggested_action="retry_file_operation",
                details=details,
            )
        typer.echo(f"[colab] {_file_failure(e)}")
        raise typer.Exit(1)
    finally:
        close = getattr(contents, "close", None)
        if callable(close):
            close()


def rm(
    session: Annotated[
        Optional[str], typer.Option("-s", "--session", help="Session name")
    ] = None,
    path: Annotated[str, typer.Argument(help="Remote path to remove")] = ...,
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
):
    """Remove a remote file"""
    from colab_cli.common import state

    json_output = wants_json(output_format)
    if getattr(state, "durable_wrappers", False):
        from better_colab.durable_commands import _client_from_cli_state

        try:
            with _client_from_cli_state() as client:
                deleted = client.file_rm(session, path)
        except BetterColabError as error:
            _emit_better_error(error, json_output)
        state.history.log_event(
            deleted.session, "file_operation", {"op": "rm", "path": path}
        )
        if json_output:
            emit_json_success(
                {"session": deleted.session, "path": path, "deleted": True}
            )
        else:
            typer.echo(f"[colab] Deleted {path}")
        return

    name, s = _file_session(state, session, json_output)
    if not s:
        if json_output:
            emit_json_error(
                "SESSION_NOT_FOUND",
                f"Session '{name}' not found",
                exit_code=ExitCode.NOT_FOUND,
                retryable=False,
                suggested_action="list_sessions",
            )
        typer.echo(f"[colab] Session '{name}' not found.")
        raise typer.Exit(1)
    contents = ContentsClient(s)
    try:
        contents.rm(path)
        state.history.log_event(name, "file_operation", {"op": "rm", "path": path})
        if json_output:
            emit_json_success({"session": name, "path": path, "deleted": True})
        else:
            typer.echo(f"[colab] Deleted {path}")
    except Exception as e:
        if isinstance(e, typer.Exit):
            raise
        details = file_error_details(e)
        if json_output:
            emit_json_error(
                "FILE_OPERATION_FAILED",
                _file_failure(e),
                exit_code=ExitCode.UNAVAILABLE,
                retryable=True,
                suggested_action="retry_file_operation",
                details=details,
            )
        typer.echo(f"[colab] {_file_failure(e)}")
        raise typer.Exit(1)
    finally:
        close = getattr(contents, "close", None)
        if callable(close):
            close()


def upload(
    session: Annotated[
        Optional[str], typer.Option("-s", "--session", help="Session name")
    ] = None,
    local_path: Annotated[str, typer.Argument(help="Local file to upload")] = ...,
    remote_path: Annotated[str, typer.Argument(help="Remote path to upload to")] = ...,
    retries: Annotated[
        Optional[int],
        typer.Option("--retries", help="Transient retry attempts per chunk/request"),
    ] = None,
    timeout: Annotated[
        Optional[float],
        typer.Option("--timeout", help="HTTP read timeout in seconds"),
    ] = None,
    chunk_mb: Annotated[
        Optional[int],
        typer.Option("--chunk-mb", help="Upload chunk size in MiB (1-64)"),
    ] = None,
    skip_existing: Annotated[
        bool,
        typer.Option("--skip-existing", help="Skip if remote size matches"),
    ] = False,
    progress: Annotated[
        bool,
        typer.Option("--progress", help="Print upload progress to stderr"),
    ] = False,
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
):
    """Upload a file to a session"""
    from colab_cli.common import state

    json_output = wants_json(output_format)
    if getattr(state, "durable_wrappers", False):
        from better_colab.durable_commands import _client_from_cli_state

        if not os.path.isfile(local_path):
            if json_output:
                emit_json_error(
                    "LOCAL_FILE_NOT_FOUND",
                    f"Local file '{local_path}' not found",
                    exit_code=ExitCode.NOT_FOUND,
                    retryable=False,
                    suggested_action="check_local_path",
                )
            typer.echo(f"[colab] Local file '{local_path}' not found.")
            raise typer.Exit(1)

        try:
            with _client_from_cli_state() as client:
                kwargs: dict[str, Any] = {}
                if retries is not None:
                    kwargs["retries"] = retries
                if timeout is not None:
                    kwargs["timeout"] = timeout
                if chunk_mb is not None:
                    kwargs["chunk_mb"] = chunk_mb
                if skip_existing:
                    kwargs["skip_existing"] = True
                if progress:
                    kwargs["progress"] = _stderr_progress
                transferred = client.file_upload(session, local_path, remote_path, **kwargs)
        except BetterColabError as error:
            _emit_better_error(
                error,
                json_output,
                failure_code_override="UPLOAD_FAILED",
                suggested_action_override="retry_upload",
            )
        state.history.log_event(
            transferred.session,
            "file_operation",
            {"op": "upload", "local": local_path, "remote": remote_path},
        )
        if json_output:
            emit_json_success(
                {
                    "session": transferred.session,
                    "local_path": local_path,
                    "remote_path": remote_path,
                    "uploaded": True,
                }
            )
        else:
            typer.echo(f"[colab] Uploaded '{local_path}' to '{remote_path}'")
        return

    name, s = _file_session(state, session, json_output)
    if not s:
        if json_output:
            emit_json_error(
                "SESSION_NOT_FOUND",
                f"Session '{name}' not found",
                exit_code=ExitCode.NOT_FOUND,
                retryable=False,
                suggested_action="list_sessions",
            )
        typer.echo(f"[colab] Session '{name}' not found.")
        raise typer.Exit(1)
    if not os.path.isfile(local_path):
        if json_output:
            emit_json_error(
                "LOCAL_FILE_NOT_FOUND",
                f"Local file '{local_path}' not found",
                exit_code=ExitCode.NOT_FOUND,
                retryable=False,
                suggested_action="check_local_path",
            )
        typer.echo(f"[colab] Local file '{local_path}' not found.")
        raise typer.Exit(1)
    client_kwargs: dict[str, Any] = {}
    if retries is not None:
        client_kwargs["retries"] = retries
    if timeout is not None:
        client_kwargs["timeout"] = timeout
    if chunk_mb is not None:
        client_kwargs["chunk_bytes"] = int(chunk_mb) * 1024 * 1024
    contents = ContentsClient(s, **client_kwargs)
    try:
        if progress:
            contents.upload(local_path, remote_path, progress=_stderr_progress)
        else:
            contents.upload(local_path, remote_path)
        state.history.log_event(
            name,
            "file_operation",
            {"op": "upload", "local": local_path, "remote": remote_path},
        )
        if json_output:
            emit_json_success(
                {
                    "session": name,
                    "local_path": local_path,
                    "remote_path": remote_path,
                    "uploaded": True,
                }
            )
        else:
            typer.echo(f"[colab] Uploaded '{local_path}' to '{remote_path}'")
    except Exception as e:
        if isinstance(e, typer.Exit):
            raise
        details = file_error_details(e)
        if json_output:
            emit_json_error(
                "UPLOAD_FAILED",
                _file_failure(e),
                exit_code=ExitCode.UNAVAILABLE,
                retryable=True,
                suggested_action="retry_upload",
                details=details,
            )
        typer.echo(f"[colab] {_file_failure(e)}")
        raise typer.Exit(1)
    finally:
        close = getattr(contents, "close", None)
        if callable(close):
            close()


def download(
    session: Annotated[
        Optional[str], typer.Option("-s", "--session", help="Session name")
    ] = None,
    remote_path: Annotated[
        str, typer.Argument(help="Remote path to download from")
    ] = ...,
    local_path: Annotated[
        str, typer.Argument(help="Local path to save the file")
    ] = ...,
    retries: Annotated[
        Optional[int],
        typer.Option("--retries", help="Transient retry attempts per request"),
    ] = None,
    timeout: Annotated[
        Optional[float],
        typer.Option("--timeout", help="HTTP read timeout in seconds"),
    ] = None,
    skip_existing: Annotated[
        bool,
        typer.Option("--skip-existing", help="Skip if local file matches size"),
    ] = False,
    progress: Annotated[
        bool,
        typer.Option("--progress", help="Print download progress to stderr"),
    ] = False,
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
):
    """Download a file from a session"""
    from colab_cli.common import state

    json_output = wants_json(output_format)
    if getattr(state, "durable_wrappers", False):
        from better_colab.durable_commands import _client_from_cli_state

        try:
            with _client_from_cli_state() as client:
                kwargs: dict[str, Any] = {}
                if retries is not None:
                    kwargs["retries"] = retries
                if timeout is not None:
                    kwargs["timeout"] = timeout
                if skip_existing:
                    kwargs["skip_existing"] = True
                if progress:
                    kwargs["progress"] = _stderr_progress
                transferred = client.file_download(
                    session, remote_path, local_path, **kwargs
                )
        except BetterColabError as error:
            _emit_better_error(
                error,
                json_output,
                failure_code_override="DOWNLOAD_FAILED",
                suggested_action_override="retry_download",
            )
        state.history.log_event(
            transferred.session,
            "file_operation",
            {"op": "download", "remote": remote_path, "local": local_path},
        )
        if json_output:
            emit_json_success(
                {
                    "session": transferred.session,
                    "remote_path": remote_path,
                    "local_path": local_path,
                    "downloaded": True,
                }
            )
        else:
            typer.echo(f"[colab] Downloaded '{remote_path}' to '{local_path}'")
        return

    name, s = _file_session(state, session, json_output)
    if not s:
        if json_output:
            emit_json_error(
                "SESSION_NOT_FOUND",
                f"Session '{name}' not found",
                exit_code=ExitCode.NOT_FOUND,
                retryable=False,
                suggested_action="list_sessions",
            )
        typer.echo(f"[colab] Session '{name}' not found.")
        raise typer.Exit(1)
    client_kwargs: dict[str, Any] = {}
    if retries is not None:
        client_kwargs["retries"] = retries
    if timeout is not None:
        client_kwargs["timeout"] = timeout
    contents = ContentsClient(s, **client_kwargs)
    try:
        if progress:
            contents.download(remote_path, local_path, progress=_stderr_progress)
        else:
            contents.download(remote_path, local_path)
        state.history.log_event(
            name,
            "file_operation",
            {"op": "download", "remote": remote_path, "local": local_path},
        )
        if json_output:
            emit_json_success(
                {
                    "session": name,
                    "remote_path": remote_path,
                    "local_path": local_path,
                    "downloaded": True,
                }
            )
        else:
            typer.echo(f"[colab] Downloaded '{remote_path}' to '{local_path}'")
    except Exception as e:
        if isinstance(e, typer.Exit):
            raise
        details = file_error_details(e)
        if json_output:
            emit_json_error(
                "DOWNLOAD_FAILED",
                _file_failure(e),
                exit_code=ExitCode.UNAVAILABLE,
                retryable=True,
                suggested_action="retry_download",
                details=details,
            )
        typer.echo(f"[colab] {_file_failure(e)}")
        raise typer.Exit(1)
    finally:
        close = getattr(contents, "close", None)
        if callable(close):
            close()


def edit(
    session: Annotated[
        Optional[str], typer.Option("-s", "--session", help="Session name")
    ] = None,
    remote_path: Annotated[str, typer.Argument(help="Remote path to edit")] = ...,
):
    """Edit a file on a running Colab session"""
    from colab_cli.common import state

    def get_file_hash(path):
        if not os.path.exists(path):
            return None
        with open(path, "rb") as f:
            return hashlib.file_digest(f, "sha256").hexdigest()

    _, ext = os.path.splitext(remote_path)

    if getattr(state, "durable_wrappers", False):
        from better_colab.durable_commands import _client_from_cli_state

        with tempfile.NamedTemporaryFile(suffix=ext) as tf:
            local_path = tf.name
            try:
                with _client_from_cli_state() as client:
                    with client._file_service_context(session) as service:
                        try:
                            service.download(remote_path, local_path)
                        except BetterColabError as error:
                            if error.error.code != "REMOTE_FILE_NOT_FOUND":
                                raise
                        hash_before = get_file_hash(local_path)
                        click.edit(filename=local_path)
                        hash_after = get_file_hash(local_path)
                        if hash_after != hash_before:
                            service.upload(local_path, remote_path)
                            state.history.log_event(
                                service.session_name,
                                "file_operation",
                                {"op": "edit", "remote": remote_path},
                            )
                            typer.echo(f"[colab] Edited and uploaded '{remote_path}'")
                        else:
                            typer.echo(f"[colab] No changes made to '{remote_path}'")
            except BetterColabError as error:
                _emit_better_error(error, False)
        return

    name, s = _file_session(state, session, False)
    if not s:
        typer.echo(f"[colab] Session '{name}' not found.")
        raise typer.Exit(1)

    contents = ContentsClient(s)
    try:
        with tempfile.NamedTemporaryFile(suffix=ext) as tf:
            local_path = tf.name

            try:
                contents.download(remote_path, local_path)
            except FileNotFoundError:
                # Only a confirmed 404 permits creating a new file.
                pass
            except Exception as error:
                typer.echo(f"[colab] {_file_failure(error)}", err=True)
                raise typer.Exit(1) from None

            hash_before = get_file_hash(local_path)

            click.edit(filename=local_path)

            hash_after = get_file_hash(local_path)

            if hash_after != hash_before:
                try:
                    contents.upload(local_path, remote_path)
                except Exception as error:
                    typer.echo(f"[colab] {_file_failure(error)}", err=True)
                    raise typer.Exit(1) from None
                state.history.log_event(
                    name,
                    "file_operation",
                    {"op": "edit", "remote": remote_path},
                )
                typer.echo(f"[colab] Edited and uploaded '{remote_path}'")
            else:
                typer.echo(f"[colab] No changes made to '{remote_path}'")
    finally:
        close = getattr(contents, "close", None)
        if callable(close):
            close()


def register(app: typer.Typer):
    app.command()(ls)
    app.command()(rm)
    app.command()(upload)
    app.command()(download)
    app.command()(edit)
