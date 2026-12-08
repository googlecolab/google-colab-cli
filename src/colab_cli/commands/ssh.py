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

"""SSH over Colab WebSocket tunnel (`/colab/ssh`).

Modeled on upstream ``googlecolab/google-colab-cli``:
- ``colab ssh`` (interactive shell)
- ``colab ssh -- CMD ...`` (one-shot command executed in ``/content``)
- ``colab ssh --proxy-mode`` (OpenSSH ``ProxyCommand`` binary WebSocket bridge)
"""

from __future__ import annotations

import contextlib
import io
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
from typing import Any, BinaryIO
from collections.abc import Sequence
from urllib.parse import urlparse

import typer
import websocket
from typing import Annotated

from colab_cli.client import (
    COLAB_CLIENT_AGENT_HEADER,
    COLAB_TUNNEL_HEADER,
    RuntimeProxyInfo,
)
from colab_cli.state import SessionState

_SSH_PATH = "/colab/ssh"
SSH_PROXY_TOKEN_HEADER = "X-Colab-Runtime-Proxy-Token"  # noqa: S105
SSH_PUBKEY_HEADER = "X-Colab-Ssh-Pubkey"

ALLOWED_SSH_KEY_TYPES: frozenset[str] = frozenset(
    {
        "ssh-ed25519",
        "ecdsa-sha2-nistp256",
        "ecdsa-sha2-nistp384",
        "ecdsa-sha2-nistp521",
        "sk-ssh-ed25519@openssh.com",
        "sk-ecdsa-sha2-nistp256@openssh.com",
    }
)
DEFAULT_PUBKEY_CANDIDATES: tuple[str, ...] = (
    "~/.ssh/id_ed25519.pub",
    "~/.ssh/id_ecdsa.pub",
)
_BASE64_KEY_RE = re.compile(r"[A-Za-z0-9+/=]+")
_PROXY_READ_CHUNK = 65536


class SshKeyError(ValueError):
    """Raised when no valid, supported SSH public key can be resolved."""


def _redact_token(message: str, token: str) -> str:
    if token:
        return message.replace(token, "<redacted>")
    return message


def validate_ssh_public_key(pubkey_text: str) -> str:
    """Validate an OpenSSH public key line and return ``"<type> <base64>"``.

    Rejects RSA keys (``ssh-rsa``), empty inputs, multiline/header-injection
    payloads, and unsupported key algorithms.
    """
    stripped = pubkey_text.strip()
    if not stripped:
        raise SshKeyError("SSH public key is empty.")
    if "\n" in stripped or "\r" in stripped:
        raise SshKeyError("SSH public key must be a single line.")

    parts = stripped.split()
    if len(parts) < 2:
        raise SshKeyError("Malformed SSH public key (expected '<type> <key>').")

    key_type, key_blob = parts[0], parts[1]
    if key_type == "ssh-rsa" or key_type.startswith("rsa-"):
        raise SshKeyError(
            "RSA SSH keys (ssh-rsa) are not supported by Colab SSH. "
            "Use an ed25519 or ecdsa key (e.g. `ssh-keygen -t ed25519`)."
        )
    if key_type not in ALLOWED_SSH_KEY_TYPES:
        raise SshKeyError(
            f"Unsupported SSH public key type '{key_type}'. "
            "Supported types: ssh-ed25519, ecdsa-sha2-nistp256/384/521."
        )
    if not _BASE64_KEY_RE.fullmatch(key_blob):
        raise SshKeyError("SSH public key data contains invalid characters.")

    return f"{key_type} {key_blob}"


def resolve_ssh_key(
    identity_file: str | None = None,
) -> tuple[str, str | None]:
    """Discover or derive a validated SSH public key and optional private key path.

    Returns ``(public_key, private_key_path)``.
    """
    if identity_file is not None:
        expanded = os.path.expanduser(identity_file)
        if not os.path.isfile(expanded):
            raise SshKeyError(f"SSH key file not found: {identity_file}")
        if expanded.endswith(".pub"):
            with open(expanded, encoding="utf-8") as handle:
                pubkey = validate_ssh_public_key(handle.read())
            candidate_priv = expanded[:-4]
            priv_path = candidate_priv if os.path.isfile(candidate_priv) else None
            return pubkey, priv_path

        try:
            proc = subprocess.run(  # noqa: S603
                ["ssh-keygen", "-y", "-f", expanded],  # noqa: S607
                capture_output=True,
                text=True,
                check=False,
            )
        except FileNotFoundError as exc:
            raise SshKeyError(
                "ssh-keygen is required to derive a public key from a private key."
            ) from exc
        if proc.returncode != 0:
            detail = proc.stderr.strip() or "ssh-keygen exited with an error"
            raise SshKeyError(
                f"Failed to derive public key from '{identity_file}': {detail}"
            )
        pubkey = validate_ssh_public_key(proc.stdout)
        return pubkey, expanded

    for candidate in DEFAULT_PUBKEY_CANDIDATES:
        expanded = os.path.expanduser(candidate)
        if os.path.isfile(expanded):
            with open(expanded, encoding="utf-8") as handle:
                pubkey = validate_ssh_public_key(handle.read())
            candidate_priv = expanded[:-4]
            priv_path = candidate_priv if os.path.isfile(candidate_priv) else None
            return pubkey, priv_path

    raise SshKeyError(
        "No supported SSH public key found (~/.ssh/id_ed25519.pub or "
        "~/.ssh/id_ecdsa.pub). Generate one with `ssh-keygen -t ed25519` "
        "or pass `-i <key_path>`."
    )


def build_ssh_ws_url(proxy_url: str) -> str:
    """Build the ``ws(s)://<host>/colab/ssh`` URL without any credentials."""
    parsed = urlparse(proxy_url)
    if parsed.scheme in {"https", "wss"}:
        ws_scheme = "wss"
    elif parsed.scheme in {"http", "ws"}:
        ws_scheme = "ws"
    else:
        raise ValueError(f"Unsupported runtime proxy URL scheme: {parsed.scheme!r}")
    if not parsed.netloc:
        raise ValueError("Runtime proxy URL is missing a host.")
    base_path = parsed.path.rstrip("/")
    return f"{ws_scheme}://{parsed.netloc}{base_path}{_SSH_PATH}"


def build_ssh_ws_headers(proxy_token: str, public_key: str) -> dict[str, str]:
    """Build the authenticated headers required by Colab's ``/colab/ssh`` endpoint."""
    return {
        COLAB_TUNNEL_HEADER["key"]: COLAB_TUNNEL_HEADER["value"],
        SSH_PROXY_TOKEN_HEADER: proxy_token,
        COLAB_CLIENT_AGENT_HEADER["key"]: COLAB_CLIENT_AGENT_HEADER["value"],
        SSH_PUBKEY_HEADER: public_key.strip(),
    }


def _stream_fileno(stream: BinaryIO) -> int | None:
    try:
        return stream.fileno()
    except (AttributeError, OSError, io.UnsupportedOperation):
        return None


def _read_chunk(stream: BinaryIO, fd: int | None) -> bytes:
    if fd is not None:
        return os.read(fd, _PROXY_READ_CHUNK)
    data = stream.read(_PROXY_READ_CHUNK)
    return data if isinstance(data, bytes) else bytes(data)


def run_ssh_proxy(
    proxy_url: str,
    proxy_token: str,
    public_key: str,
    *,
    stdin: BinaryIO | None = None,
    stdout: BinaryIO | None = None,
    connect_timeout: float = 15.0,
) -> int:
    """Bridge raw SSH bytes between stdio and the ``/colab/ssh`` WebSocket.

    Never writes diagnostics to stdout and never exposes ``proxy_token`` in
    stderr messages.
    """
    in_stream: BinaryIO = stdin if stdin is not None else sys.stdin.buffer
    out_stream: BinaryIO = stdout if stdout is not None else sys.stdout.buffer

    try:
        ws_url = build_ssh_ws_url(proxy_url)
        headers = build_ssh_ws_headers(proxy_token, public_key)
        ws = websocket.create_connection(
            ws_url,
            header=headers,
            suppress_origin=True,
            timeout=connect_timeout,
        )
    except Exception as exc:
        safe_msg = _redact_token(str(exc), proxy_token)
        typer.echo(
            f"[colab] Failed to connect to Colab SSH endpoint: {safe_msg}",
            err=True,
        )
        return 1

    stop_event = threading.Event()
    stdin_eof = threading.Event()
    stdin_fd = _stream_fileno(in_stream)

    def _stdin_to_ws() -> None:
        try:
            while not stop_event.is_set():
                chunk = _read_chunk(in_stream, stdin_fd)
                if not chunk:
                    stdin_eof.set()
                    break
                ws.send_binary(chunk)
        except Exception:
            stdin_eof.set()

    stdin_thread = threading.Thread(target=_stdin_to_ws, daemon=True)
    stdin_thread.start()

    exit_code = 0
    try:
        if hasattr(ws, "settimeout"):
            ws.settimeout(0.5)
        while not stop_event.is_set():
            try:
                frame = ws.recv()
            except (websocket.WebSocketTimeoutException, TimeoutError):
                if stdin_eof.is_set():
                    break
                continue
            except websocket.WebSocketConnectionClosedException:
                break
            except Exception as exc:
                if not stop_event.is_set():
                    safe_msg = _redact_token(str(exc), proxy_token)
                    typer.echo(
                        f"[colab] SSH WebSocket error: {safe_msg}",
                        err=True,
                    )
                    exit_code = 1
                break

            if not frame:
                break
            payload = frame.encode("utf-8") if isinstance(frame, str) else bytes(frame)
            try:
                out_stream.write(payload)
                out_stream.flush()
            except BrokenPipeError:
                break
    finally:
        # For in-memory test streams (no OS fd), let the stdin pump finish
        # sending buffered bytes before closing the socket.
        if stdin_fd is None:
            stdin_thread.join(timeout=1.0)
        stop_event.set()
        with contextlib.suppress(Exception):
            ws.close()

    return exit_code


def build_proxy_command(
    *,
    session_name: str | None,
    identity_file: str | None,
    auth_provider: str | None = None,
    config_path: str | None = None,
    client_oauth_config: str | None = None,
) -> str:
    """Build the OpenSSH ``ProxyCommand`` string for ``colab ssh``."""
    parts = [sys.executable, "-m", "colab_cli.cli"]
    if auth_provider:
        parts.append(f"--auth={auth_provider}")
    if config_path:
        parts.extend(["--config", config_path])
    if client_oauth_config:
        parts.extend(["-c", client_oauth_config])
    parts.extend(["ssh", "--proxy-mode"])
    if session_name:
        parts.extend(["-s", session_name])
    if identity_file:
        parts.extend(["-i", identity_file])
    return shlex.join(parts)


def build_ssh_command(
    *,
    proxy_command: str,
    identity_file: str | None = None,
    remote_command: Sequence[str] | None = None,
    extra_ssh_args: Sequence[str] = (),
    remote_user: str = "root",
    host_alias: str = "colab",
    workdir: str = "/content",
) -> list[str]:
    """Build the local OpenSSH invocation for interactive, one-shot, or tunnel modes."""
    cmd: list[str] = [
        "ssh",
        "-o",
        "ControlMaster=no",
        "-o",
        "ControlPath=none",
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "UserKnownHostsFile=/dev/null",
        "-o",
        "LogLevel=ERROR",
        "-o",
        f"ProxyCommand={proxy_command}",
    ]
    if identity_file:
        cmd.extend(["-i", identity_file, "-o", "IdentitiesOnly=yes"])
    cmd.extend(extra_ssh_args)
    cmd.append(f"{remote_user}@{host_alias}")
    if remote_command:
        quoted_dir = shlex.quote(workdir)
        command_expr = (
            remote_command[0]
            if len(remote_command) == 1
            else shlex.join(remote_command)
        )
        cmd.append(f"cd {quoted_dir} 2>/dev/null || true; {command_expr}")
    return cmd


def _resolve_proxy_session(state: Any, requested: str | None) -> SessionState:
    """Quietly resolve a session for ``--proxy-mode`` without writing to stdout."""
    store = state.store
    if requested:
        sess = store.get(requested)
        if sess is None:
            typer.echo(f"[colab] Session '{requested}' not found.", err=True)
            raise typer.Exit(code=1)
        return sess

    sessions = store.list()
    if len(sessions) == 1:
        return next(iter(sessions.values()))
    if not sessions:
        typer.echo("[colab] Error: No active sessions found.", err=True)
        raise typer.Exit(code=1)
    typer.echo(
        "[colab] Error: Multiple active sessions found; specify -s <session>.",
        err=True,
    )
    raise typer.Exit(code=1)


def _session_proxy_credentials(
    state: Any, sess: SessionState
) -> tuple[str, str]:
    proxy_url = sess.url
    proxy_token = sess.token
    if not proxy_url or not proxy_token:
        client = state.client
        refreshed = client.refresh_runtime_proxy_info(sess.endpoint)
        if isinstance(refreshed, RuntimeProxyInfo):
            proxy_url = refreshed.url
            proxy_token = refreshed.token
    if not proxy_url or not proxy_token:
        typer.echo(
            f"[colab] Session '{sess.name}' is missing runtime proxy credentials.",
            err=True,
        )
        raise typer.Exit(code=1)
    return proxy_url, proxy_token


def ssh_command(
    ctx: typer.Context,
    command: Annotated[
        list[str] | None,
        typer.Argument(
            help="Optional remote command to execute in /content (omit for interactive shell).",
        ),
    ] = None,
    session: Annotated[
        str | None,
        typer.Option("-s", "--session", help="Session name"),
    ] = None,
    identity_file: Annotated[
        str | None,
        typer.Option(
            "-i",
            "--identity-file",
            help="Path to SSH private or public key (ed25519 or ecdsa).",
        ),
    ] = None,
    proxy_mode: Annotated[
        bool,
        typer.Option(
            "--proxy-mode",
            help="Internal OpenSSH ProxyCommand mode bridging stdio to /colab/ssh.",
        ),
    ] = False,
) -> None:
    """Connect to a Colab session over SSH."""
    from colab_cli.common import state

    try:
        pubkey, priv_key = resolve_ssh_key(identity_file)
    except SshKeyError as exc:
        typer.echo(f"[colab] {exc}", err=True)
        raise typer.Exit(code=2) from exc

    if proxy_mode:
        sess = _resolve_proxy_session(state, session)
        proxy_url, proxy_token = _session_proxy_credentials(state, sess)
        rc = run_ssh_proxy(proxy_url, proxy_token, pubkey)
        if rc != 0:
            raise typer.Exit(code=rc)
        return

    if shutil.which("ssh") is None:
        typer.echo(
            "[colab] OpenSSH client (`ssh`) was not found on PATH.",
            err=True,
        )
        raise typer.Exit(code=1)

    resolved_name = state.resolve_session(session)
    sess = state.store.get(resolved_name)
    if sess is None:
        typer.echo(f"[colab] Session '{resolved_name}' not found.", err=True)
        raise typer.Exit(code=1)

    auth_value = getattr(state.auth_provider, "value", None)
    proxy_cmd = build_proxy_command(
        session_name=resolved_name,
        identity_file=identity_file,
        auth_provider=str(auth_value) if auth_value else None,
        config_path=state.config_path,
        client_oauth_config=state.client_oauth_config,
    )

    remote_args: list[str] = list(command or []) + list(ctx.args or [])
    ssh_cmd = build_ssh_command(
        proxy_command=proxy_cmd,
        identity_file=priv_key,
        remote_command=remote_args if remote_args else None,
    )
    proc = subprocess.run(ssh_cmd, check=False)  # noqa: S603
    if proc.returncode != 0:
        raise typer.Exit(code=proc.returncode)


def register(app: typer.Typer) -> None:
    app.command(
        name="ssh",
        context_settings={
            "allow_extra_args": True,
            "ignore_unknown_options": True,
        },
    )(ssh_command)
