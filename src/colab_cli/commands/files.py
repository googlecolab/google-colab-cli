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
import re
import shlex
import shutil
import sys
import tempfile
import typer
from typing import Optional
from typing_extensions import Annotated

from colab_cli.contents import ContentsClient

_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)
_WINDOWS_INVALID_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _safe_local_basename(remote_path: str) -> str:
    normalized = remote_path.replace("\\", "/").rstrip("/")
    name = normalized.rsplit("/", 1)[-1] if normalized else ""
    name = _WINDOWS_INVALID_CHARS.sub("_", name).rstrip(" .")
    if not name or name in {".", ".."}:
        return "colab_edit"
    if name.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES:
        return f"_{name}"
    return name


def _strip_quotes(token: str) -> str:
    if len(token) >= 2 and token[0] == token[-1] and token[0] in ("'", '"'):
        return token[1:-1]
    return token


def _resolve_editor_for_click() -> Optional[str]:
    """Resolve VISUAL/EDITOR on Windows into a POSIX-quoted string for click.edit.

    Click splits the editor command with POSIX shlex.split, which strips
    unquoted Windows backslashes and does not resolve .cmd/.bat shims.
    """
    if sys.platform != "win32":
        return None

    raw = next(
        (
            val.strip()
            for key in ("VISUAL", "EDITOR")
            if (val := os.environ.get(key)) and val.strip()
        ),
        None,
    )
    if not raw:
        return None

    if os.path.isfile(raw):
        return shlex.join([raw.replace("\\", "/")])

    try:
        tokens = [_strip_quotes(t) for t in shlex.split(raw, posix=False)]
    except ValueError:
        return raw

    if not tokens:
        return None

    resolved = shutil.which(tokens[0])
    if resolved is None and len(tokens) > 1 and not os.path.isfile(tokens[0]):
        direct = shutil.which(raw)
        if direct:
            return shlex.join([direct.replace("\\", "/")])
    exe = resolved if resolved else tokens[0]
    tokens[0] = exe.replace("\\", "/")
    return shlex.join(tokens)


def ls(
    session: Annotated[
        Optional[str], typer.Option("-s", "--session", help="Session name")
    ] = None,
    path: Annotated[str, typer.Argument(help="Remote path to list")] = "content",
):
    """List files in a session"""
    from colab_cli.common import state

    name = state.resolve_session(session)
    s = state.get_session(name)
    contents = ContentsClient(s)
    try:
        data = contents.list_dir(path)
        state.history.log_event(name, "file_operation", {"op": "ls", "path": path})
        if data.get("type") == "directory":
            items = data.get("content", [])
            for item in sorted(
                items, key=lambda x: (x.get("type") != "directory", x.get("name"))
            ):
                suffix = "/" if item.get("type") == "directory" else ""
                typer.echo(f"{item.get('name')}{suffix}")
        else:
            typer.echo(data.get("name"))
    except Exception as e:
        typer.echo(f"[colab] Error: {e}")
        raise typer.Exit(1)


def rm(
    session: Annotated[
        Optional[str], typer.Option("-s", "--session", help="Session name")
    ] = None,
    path: Annotated[str, typer.Argument(help="Remote path to remove")] = ...,
):
    """Remove a remote file"""
    from colab_cli.common import state

    name = state.resolve_session(session)
    s = state.get_session(name)
    contents = ContentsClient(s)
    try:
        contents.rm(path)
        state.history.log_event(name, "file_operation", {"op": "rm", "path": path})
        typer.echo(f"[colab] Deleted {path}")
    except Exception as e:
        typer.echo(f"[colab] Error: {e}")
        raise typer.Exit(1)


def upload(
    session: Annotated[
        Optional[str], typer.Option("-s", "--session", help="Session name")
    ] = None,
    local_path: Annotated[str, typer.Argument(help="Local file to upload")] = ...,
    remote_path: Annotated[str, typer.Argument(help="Remote path to upload to")] = ...,
):
    """Upload a file to a session"""
    from colab_cli.common import state

    name = state.resolve_session(session)
    s = state.get_session(name)
    if not os.path.isfile(local_path):
        typer.echo(f"[colab] Local file '{local_path}' not found.")
        raise typer.Exit(1)
    contents = ContentsClient(s)
    try:
        contents.upload(local_path, remote_path)
        state.history.log_event(
            name,
            "file_operation",
            {"op": "upload", "local": local_path, "remote": remote_path},
        )
        typer.echo(f"[colab] Uploaded '{local_path}' to '{remote_path}'")
    except Exception as e:
        typer.echo(f"[colab] Upload failed: {e}")
        raise typer.Exit(1)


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
):
    """Download a file from a session"""
    from colab_cli.common import state

    name = state.resolve_session(session)
    s = state.get_session(name)
    contents = ContentsClient(s)
    try:
        contents.download(remote_path, local_path)
        state.history.log_event(
            name,
            "file_operation",
            {"op": "download", "remote": remote_path, "local": local_path},
        )
        typer.echo(f"[colab] Downloaded '{remote_path}' to '{local_path}'")
    except Exception as e:
        typer.echo(f"[colab] Download failed: {e}")
        raise typer.Exit(1)


def edit(
    session: Annotated[
        Optional[str], typer.Option("-s", "--session", help="Session name")
    ] = None,
    remote_path: Annotated[str, typer.Argument(help="Remote path to edit")] = ...,
):
    """Edit a file on a running Colab session"""
    from colab_cli.common import state

    name = state.resolve_session(session)
    s = state.get_session(name)

    contents = ContentsClient(s)

    def get_file_hash(path):
        if not os.path.exists(path):
            return None
        with open(path, "rb") as f:
            return hashlib.file_digest(f, "sha256").hexdigest()

    basename = _safe_local_basename(remote_path)

    with tempfile.TemporaryDirectory() as tmpdir:
        local_path = os.path.join(tmpdir, basename)

        try:
            contents.download(remote_path, local_path)
        except Exception:
            pass

        if not os.path.exists(local_path):
            with open(local_path, "wb"):
                pass

        hash_before = get_file_hash(local_path)

        editor = _resolve_editor_for_click()
        if editor is not None:
            click.edit(filename=local_path, editor=editor)
        else:
            click.edit(filename=local_path)

        hash_after = get_file_hash(local_path)

        if hash_after is not None and hash_after != hash_before:
            contents.upload(local_path, remote_path)
            state.history.log_event(
                name,
                "file_operation",
                {"op": "edit", "remote": remote_path},
            )
            typer.echo(f"[colab] Edited and uploaded '{remote_path}'")
        else:
            typer.echo(f"[colab] No changes made to '{remote_path}'")


def register(app: typer.Typer):
    app.command()(ls)
    app.command()(rm)
    app.command()(upload)
    app.command()(download)
    app.command()(edit)
