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

"""Connect to a Colab runtime through ssh.

Modes:

* ``colab ssh``                    use your only active session (or auto-create
                                   one) and open an interactive shell in
                                   ``/content``.
* ``colab ssh -s SESSION``         same, targeting SESSION explicitly.
* ``colab ssh --proxy-mode -s S``  act as an OpenSSH ProxyCommand-compatible
                                   WebSocket-stdio bridge for ``~/.ssh/config``.
* ``colab ssh [-s S] -- CMD``      run CMD in ``/content`` on an existing
                                   session and exit with its status.

Every ``colab ssh`` flag also works in ``--proxy-mode``: with ``-s NAME`` the
session is created if it does not exist (so a config host works on first
connect), ``--gpu/--tpu`` pick the accelerator for that auto-created runtime,
and ``--rm`` stops the runtime when you disconnect.

``--identity/-i`` accepts either a public key (``.pub``) or a private key path.
Without it, the key is the first of ``~/.ssh/colab_cli_ecdsa``, ``id_ecdsa`` and
``id_ed25519`` that has a ``.pub`` file. If none does, ``colab ssh`` generates a
384-bit ECDSA key at ``~/.ssh/colab_cli_ecdsa``. The ``X-Colab-Ssh-Pubkey``
header carries the ``.pub`` file or, if that is not usable, what
``ssh-keygen -y -f`` derives from the private key. RSA keys may be rejected by
Colab runtimes, so ``id_rsa`` is not auto-selected.
"""

from collections.abc import Sequence
import contextlib
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Callable, NoReturn, Optional
from urllib.parse import urlparse
import uuid

from colab_cli.auth import AuthProvider
from colab_cli.client import COLAB_CLIENT_AGENT_HEADER
from colab_cli.commands import execution
from colab_cli.state import SessionState
import typer
from typing_extensions import Annotated
import websocket

_SSH_PATH = "/colab/ssh"
# ssh-rsa keys may be rejected by runtimes, so they are not auto-selected.
_KEY_TYPES = ["id_ecdsa.pub", "id_ed25519.pub"]
_COLAB_KEY = "~/.ssh/colab_cli_ecdsa"
_KEY_WAIT_POLLS = 30
_KEY_POLL_S = 0.1
_KEYGEN_TIMEOUT_S = 30
_PUBKEY_HEADER = "X-Colab-Ssh-Pubkey"
_SSH_HOST = "root@colab-runtime"
# Colab's standard working directory; land here instead of root's home.
_DEFAULT_REMOTE_DIR = "/content"
_DEFAULT_SSH_MODE = "proxy"
_CMD_SSH_MODE = "cmd"
_SSH_MODES = ("interactive", _DEFAULT_SSH_MODE, _CMD_SSH_MODE)
_MAX_SSH_SESSIONS = 5


def _identity_paths(identity: str) -> tuple[Path, Path]:
    """Returns ``(priv_path, pub_path)`` for a public or private key path.

    Args:
      identity: Path to a public (``.pub``) or private key (``~`` is expanded).

    Returns:
      A ``(priv_path, pub_path)`` tuple.
    """
    expanded = Path(os.path.expanduser(identity))
    if expanded.suffix == ".pub":
        return expanded.parent / expanded.stem, expanded
    return expanded, expanded.parent / f"{expanded.stem}.pub"


def _exit_bad_identity(source: str, path: str | Path, problem: str) -> NoReturn:
    """Exits 2 because the key at ``path``, named by ``source``, is unusable."""
    typer.echo(f"[colab] {source} {path}: {problem}.", err=True)
    raise typer.Exit(code=2)


def _require_usable_pub_file(pub_path: Path, priv_path: Path, source: str) -> None:
    """Exits 2 unless ``pub_path`` holds non-blank UTF-8."""
    try:
        if pub_path.read_text(encoding="utf-8").strip():
            return
    except OSError as e:
        _exit_bad_identity(source, pub_path, e.strerror or str(e))
    except UnicodeDecodeError:
        _exit_bad_identity(source, pub_path, "not valid UTF-8")
    problem = "the public key is blank and there is no private key at"
    _exit_bad_identity(source, pub_path, f"{problem} {priv_path}")


def _exit_if_stat_fails(paths: Sequence[Path], source: str) -> None:
    """Exits 2 on the first path in ``paths`` whose ``os.stat`` fails unexpectedly."""
    for path in paths:
        try:
            os.stat(path)
        except (FileNotFoundError, NotADirectoryError):
            pass
        except OSError as e:
            _exit_bad_identity(source, path, e.strerror or str(e))


def _require_identity_file(identity: str, source: str = "--identity") -> None:
    """Exits 2 unless ``identity`` has a private key or a usable ``.pub``.

    A usable ``.pub`` is non-blank UTF-8. A FIFO or device is accepted unread,
    because it may only be readable once.

    Args:
      identity: Path to a public or private key (``~`` is expanded).
      source: What the error message calls the key.

    Raises:
      typer.Exit: If neither a private key file nor a usable ``.pub`` exists,
        or checking or reading them fails (exit code 2).
    """
    if not identity:
        typer.echo("[colab] --identity: the path is empty.", err=True)
        raise typer.Exit(code=2)
    given = os.path.expanduser(identity)
    if source == "--identity" and os.path.isdir(given):
        _exit_bad_identity(source, given, "is a directory")
    priv_path, pub_path = _identity_paths(identity)
    if os.path.exists(priv_path) and not os.path.isdir(priv_path):
        return
    if os.path.isfile(pub_path):
        _require_usable_pub_file(pub_path, priv_path, source)
        return
    if os.path.exists(pub_path) and not os.path.isdir(pub_path):
        return
    paths = (pub_path, priv_path) if Path(given) == pub_path else (priv_path, pub_path)
    _exit_if_stat_fails(paths, source)
    _exit_bad_identity(source, given, "file not found")


def _pubkey_from_identity(identity: str) -> str:
    """Derives the public key from a private key via ``ssh-keygen -y -f``.

    Args:
      identity: Path to the private key (``~`` is expanded).

    Returns:
      The public key text.

    Raises:
      typer.Exit: If the file is missing, ssh-keygen cannot be started or fails,
        or it yields no key (exit code 2).
    """
    identity = os.path.expanduser(identity)
    if not os.path.exists(identity):
        typer.echo(f"[colab] --identity {identity}: file not found.", err=True)
        raise typer.Exit(code=2)
    try:
        res = subprocess.run(
            ["ssh-keygen", "-y", "-f", identity],
            check=True,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
        )
    except (OSError, subprocess.CalledProcessError) as e:
        typer.echo(
            f"[colab] failed to derive public key from {identity}: {e}",
            err=True,
        )
        raise typer.Exit(code=2)
    pubkey = res.stdout.strip()
    if not pubkey:
        typer.echo(f"[colab] ssh-keygen produced no key for {identity}.", err=True)
        raise typer.Exit(code=2)
    return pubkey


def resolve_default_identity() -> str | None:
    """Returns the key ``colab ssh`` uses without ``--identity``.

    Checks existing files only and creates nothing. First
    ``~/.ssh/colab_cli_ecdsa``, when both it and its non-empty ``.pub`` are
    regular files; then ``~/.ssh/id_ecdsa`` if ``id_ecdsa.pub`` exists and is
    not a directory, else ``~/.ssh/id_ed25519`` likewise. For those two the
    private key itself is not required, since it may live only in an ssh-agent.

    Returns:
      The absolute private key path, or None if there is no such key.
    """
    colab_key = os.path.expanduser(_COLAB_KEY)
    colab_pub = f"{colab_key}.pub"
    with contextlib.suppress(OSError):
        if (
            os.path.isfile(colab_key)
            and os.path.isfile(colab_pub)
            and os.path.getsize(colab_pub) > 0
        ):
            return colab_key
    ssh_dir = os.path.expanduser("~/.ssh")
    for name in _KEY_TYPES:
        pub = os.path.join(ssh_dir, name)
        if os.path.exists(pub) and not os.path.isdir(pub):
            return pub.removesuffix(".pub")
    return None


def _wait_for_colab_key(key: str) -> None:
    """Returns once ``key`` is a usable key pair, else exits 2.

    A private key without its ``.pub`` may be a parallel run's key mid-write,
    so it gets ``_KEY_WAIT_POLLS`` polls to finish; anything else at ``key``
    is refused at once.

    Args:
      key: The expanded private key path.

    Raises:
      typer.Exit: If ``key`` is still not a usable key pair (exit code 2).
    """
    polls = _KEY_WAIT_POLLS if os.path.isfile(key) else 0
    for _ in range(polls):
        if resolve_default_identity() == key:
            return
        time.sleep(_KEY_POLL_S)
    if resolve_default_identity() == key:
        return
    if os.path.isfile(key):
        problem = f"{_COLAB_KEY} is incomplete"
        fix = "remove it and any .pub"
    elif os.path.lexists(key):
        problem = f"{_COLAB_KEY} exists but is not a usable key"
        fix = "remove it and any .pub"
    elif os.path.lexists(f"{key}.pub"):
        problem = f"{_COLAB_KEY}.pub exists without a private key"
        fix = "remove it"
    else:
        problem = f"{_COLAB_KEY} was removed while waiting"
        fix = "retry"
    typer.echo(f"[colab] {problem}; {fix} or pass --identity.", err=True)
    raise typer.Exit(code=2)


def _exit_write_failed(error: OSError) -> NoReturn:
    """Exits 2 because writing under ``~/.ssh`` failed with ``error``.

    Args:
      error: The OS error raised while creating or writing the key files.

    Raises:
      typer.Exit: Always (exit code 2).
    """
    typer.echo(
        f"[colab] could not write to ~/.ssh ({error.strerror or error}); pass "
        "--identity to use another key.",
        err=True,
    )
    raise typer.Exit(code=2)


def _publish(src: str, dst: str, mode: int) -> None:
    """Creates ``dst`` from ``src``, failing if ``dst`` already exists.

    On Windows this hard-links ``src`` and ignores ``mode``.

    Args:
      src: Source file path.
      dst: Destination file path to create exclusively.
      mode: File permission mode for ``dst`` on POSIX, before the umask.

    Raises:
      FileExistsError: If ``dst`` already exists.
      OSError: If linking, opening, or writing fails. An error from removing a
        partly written ``dst`` is ignored.
    """
    if sys.platform == "win32":
        os.link(src, dst)
        return
    fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(Path(src).read_bytes())
    except OSError:
        with contextlib.suppress(OSError):
            os.remove(dst)
        raise


def _run_ssh_keygen(key: str) -> None:
    """Writes a 384-bit ECDSA key pair at ``key`` with ssh-keygen, or exits 2.

    Args:
      key: Temporary private key file path passed to ``ssh-keygen -f``.

    Raises:
      typer.Exit: If ``ssh-keygen`` cannot be started, times out, or exits
        non-zero (exit code 2).
    """
    try:
        subprocess.run(
            [
                "ssh-keygen",
                "-t",
                "ecdsa",
                "-b",
                "384",
                "-N",
                "",
                "-C",
                "colab-cli",
                "-f",
                key,
            ],
            check=True,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=_KEYGEN_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError) as e:
        stderr = (
            e.stderr.strip()
            if isinstance(e, subprocess.CalledProcessError) and e.stderr
            else ""
        )
        reason = stderr or str(e)
        typer.echo(
            f"[colab] ssh-keygen failed for {_COLAB_KEY}; pass --identity.\n"
            f"[colab] ssh-keygen: {reason}",
            err=True,
        )
        raise typer.Exit(code=2)


def _generate_colab_key(key: str) -> bool:
    """Generates ``key`` (384-bit ECDSA), or waits for a parallel run's key.

    Runs ``ssh-keygen`` in a temporary directory inside ``~/.ssh``, then
    publishes the pair with exclusive creates, private key first, so it never
    overwrites a file. Checks for a file in the way and for ``ssh-keygen``
    first. A run that loses to a parallel one waits for that key and uses it.

    Args:
      key: The expanded private key path.

    Returns:
      True if this run created the key, False if a parallel run did.

    Raises:
      typer.Exit: If a file is in the way, ``~/.ssh`` cannot be created or
        written, or ``ssh-keygen`` is missing or fails (exit code 2).
    """
    pub = f"{key}.pub"
    if os.path.lexists(key) or os.path.lexists(pub):
        _wait_for_colab_key(key)
        return False
    if not shutil.which("ssh-keygen"):
        msg = "[colab] ssh-keygen not found; install OpenSSH or pass --identity."
        typer.echo(msg, err=True)
        raise typer.Exit(code=2)
    try:
        os.makedirs(os.path.dirname(key), mode=0o700, exist_ok=True)
        tmp_dir = tempfile.mkdtemp(dir=os.path.dirname(key))
    except OSError as e:
        _exit_write_failed(e)
    try:
        tmp_key = os.path.join(tmp_dir, "key")
        _run_ssh_keygen(tmp_key)
        try:
            _publish(tmp_key, key, 0o600)
        except FileExistsError:
            _wait_for_colab_key(key)
            return False
        except OSError as e:
            _exit_write_failed(e)
        try:
            _publish(f"{tmp_key}.pub", pub, 0o644)
        except OSError as e:
            with contextlib.suppress(OSError):
                os.remove(key)
            _exit_write_failed(e)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    rsa = os.path.join(os.path.dirname(key), "id_rsa")
    if os.path.exists(rsa) or os.path.exists(f"{rsa}.pub"):
        typer.echo(
            "[colab] `colab ssh` does not pick RSA keys automatically because "
            "Colab runtimes may reject them, so it created a dedicated 384-bit "
            "ECDSA key.",
            err=True,
        )
    typer.echo(
        f"[colab] created {_COLAB_KEY} for Colab SSH; to use it from "
        f"~/.ssh/config, add `IdentityFile {_COLAB_KEY}` to the host.",
        err=True,
    )
    return True


def _resolve_identity(identity: str | None, *, proxy_mode: bool = False) -> str | None:
    """Returns the key ``ssh()`` passes to ssh and the pubkey header.

    An explicit ``identity`` (public ``.pub`` or private key path) must be
    usable and wins. An ``id_ecdsa`` or ``id_ed25519`` default must be usable
    too, and returns None, which keeps ssh's own key choice. Otherwise returns
    ``~/.ssh/colab_cli_ecdsa``, generating it if needed.

    Args:
      identity: The ``--identity`` value, or None.
      proxy_mode: Whether to print the ``IdentityFile`` hint a ProxyCommand
        user needs when the dedicated key is picked but not created now.

    Returns:
      The key path to pass through, or None to keep ssh's defaults.

    Raises:
      typer.Exit: If the ``--identity`` or default key is unusable, or no usable
        key exists or can be generated (exit code 2).
    """
    if identity is not None:
        _require_identity_file(identity)
        return identity
    key = os.path.expanduser(_COLAB_KEY)
    default = resolve_default_identity()
    if default is None:
        generated = _generate_colab_key(key)
    elif default == key:
        generated = False
    else:
        _require_identity_file(default, "default key")
        return None
    if proxy_mode and not generated:
        typer.echo(
            f"[colab] using {_COLAB_KEY}; if ssh reports Permission denied, "
            f"add `IdentityFile {_COLAB_KEY}` for this host in ~/.ssh/config. "
            f"Pass --identity {_COLAB_KEY} to silence this.",
            err=True,
        )
    return key


def _resolve_pubkey(identity: Optional[str]) -> str:
    """Returns the public key for the ``X-Colab-Ssh-Pubkey`` header.

    Reads the ``.pub`` file that goes with ``identity`` (passed with or without
    ``.pub``), and derives the key from the private key via
    ``_pubkey_from_identity`` if that file is not usable.

    Args:
      identity: Path to a public or private key, or None to use
        ``resolve_default_identity()``.

    Returns:
      The public key text to send verbatim in the header.

    Raises:
      typer.Exit: If no usable key is found (exit code 2).
    """
    key = resolve_default_identity() if identity is None else identity
    if key is None:
        typer.echo(
            "[colab] no SSH public key found in ~/.ssh/. Run "
            "`ssh-keygen -t ecdsa -b 384` to generate one, or pass --identity.",
            err=True,
        )
        raise typer.Exit(code=2)
    priv_path, pub_path = _identity_paths(key)
    with contextlib.suppress(OSError, UnicodeDecodeError):
        if pubkey := pub_path.read_text(encoding="utf-8").strip():
            return pubkey
    target = str(priv_path) if os.path.exists(priv_path) else key
    return _pubkey_from_identity(target)


def _resolve_session(name: Optional[str]) -> SessionState:
    """Resolves the named session, or exits with an actionable message.

    Args:
      name: The session name, or None to use the single active session.

    Returns:
      The resolved ``SessionState``.

    Raises:
      typer.Exit: If the session cannot be resolved (exit code 2).
    """
    from colab_cli.common import state

    resolved = state.resolve_session(name)
    s = state.get_session(resolved, ignore_missing_session=True)
    if not s:
        typer.echo(
            f"[colab] session '{resolved}' not found. "
            "Run `colab sessions` to list active sessions.",
            err=True,
        )
        raise typer.Exit(code=2)
    return s


def _session_exists(name: str) -> bool:
    """True if a session with this exact name is in the local store."""
    from colab_cli.common import state

    return state.store.get(name) is not None


def _has_local_sessions() -> bool:
    """True if the local store has any session.

    Gates bare ``colab ssh`` auto-create: we create only when there are zero
    sessions, matching ``state.resolve_session`` (which errors on an empty
    store).
    """
    from colab_cli.common import state

    return bool(state.store.list())


def _auto_create_session(
    gpu: Optional[str],
    tpu: Optional[str],
    name: Optional[str] = None,
    *,
    high_mem: bool = False,
) -> SessionState:
    """Creates a runtime via ``colab new`` and returns its session.

    Reuses ``colab new``'s creation path verbatim so the two commands cannot drift.

    Args:
      gpu: GPU accelerator to request, or None for CPU.
      tpu: TPU accelerator to request, or None for CPU.
      name: Session name to pin; a random one is generated when omitted.

    Returns:
      The newly created ``SessionState``.
    """
    from colab_cli.commands import session as session_cmd

    name = name or uuid.uuid4().hex[:6]
    typer.echo(f"[colab] Creating runtime '{name}'...")
    session_cmd.new(session=name, gpu=gpu, tpu=tpu, high_mem=high_mem)
    return _resolve_session(name)


def _stop_session(name: str) -> None:
    """Best-effort ``colab stop`` for a session (used by ``--rm``)."""
    from colab_cli.commands import session as session_cmd

    try:
        session_cmd.stop(session=name)
    except typer.Exit:
        raise
    except Exception as e:  # Cleanup must not mask the shell's own exit.
        typer.echo(f"[colab] --rm: failed to stop '{name}': {e}", err=True)


def _build_ws_url(session: SessionState, mode: str = _DEFAULT_SSH_MODE) -> str:
    """Builds the WebSocket URL for the session's SSH endpoint."""
    if mode not in _SSH_MODES:
        mode = _DEFAULT_SSH_MODE
    parsed = urlparse(session.url)
    scheme = "wss" if parsed.scheme == "https" else "ws"
    return (
        f"{scheme}://{parsed.netloc}{_SSH_PATH}"
        f"?colab-runtime-proxy-token={session.token}"
        f"&colab-client-agent={COLAB_CLIENT_AGENT_HEADER['value']}"
        f"&colab-client-agent=ssh-mode-{mode}"
    )


def _session_limit(body: bytes) -> Optional[int]:
    """Returns the session limit from a 429 body, or None if there is none.

    Args:
      body: The raw HTTP 429 response body.

    Returns:
      The limit when the body is the server's ``already-active-session``
      error with an integer limit from 1 to ``_MAX_SSH_SESSIONS``; otherwise
      None.
    """
    try:
        data = json.loads(body.decode("utf-8", errors="replace"))
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("error") != "already-active-session":
        return None
    limit = data.get("limit")
    if isinstance(limit, bool) or not isinstance(limit, int):
        return None
    if not 1 <= limit <= _MAX_SSH_SESSIONS:
        return None
    return limit


def _explain_handshake_failure(status: Optional[int], body: bytes) -> str:
    """Maps an upgrade-handshake status/body to an actionable message.

    Args:
      status: The HTTP status of the failed upgrade, or None if there was no
        HTTP status (e.g. a network error).
      body: The raw response body, used to refine the 400 and 429 messages.

    Returns:
      A human-readable, actionable error message.
    """
    snippet = body.decode("utf-8", errors="replace").strip()[:200]
    match status:
        case 400 if "missing pubkey" in snippet:
            message = (
                "Server rejected request: missing pubkey header. This is "
                "likely a CLI bug; please file a colab-cli issue."
            )
        case 400 if "unsupported key type" in snippet:
            message = (
                "Server rejected pubkey: unsupported key type. Accepted "
                "key types: ecdsa-sha2-nistp{256,384,521}, ssh-ed25519. RSA "
                "keys (ssh-rsa) are NOT accepted. Generate an ECDSA P-384 key "
                "with `ssh-keygen -t ecdsa -b 384` and re-run (optionally "
                "with --identity)."
            )
        case 400:
            message = (
                f"Server rejected pubkey (HTTP 400): {snippet}. "
                "Re-check your key with `ssh-keygen -y -f <key>`."
            )
        case 401:
            message = (
                "Authentication failed (HTTP 401): the runtime-proxy token "
                "is invalid. The session may have expired - try `colab new`."
            )
        case 403:
            message = (
                "Forbidden (HTTP 403): the server refused this request; the "
                "runtime-proxy token may lack permission for this action. (A "
                "runtime without SSH enabled returns 404, not 403.)"
            )
        case 404:
            message = (
                "Endpoint not found (HTTP 404): this runtime does not expose "
                "the /colab/ssh endpoint. SSH is enabled at runtime creation, "
                "so an older or non-SSH runtime will not have it - run "
                "`colab new` for a fresh runtime with SSH."
            )
        case 429 if (limit := _session_limit(body)) is not None:
            message = (
                f"SSH session limit reached (HTTP 429): {limit} of {limit} "
                "SSH sessions in use on this runtime. Close another "
                "`colab ssh` or IDE connection to it and retry. If the "
                "previous client died, retry with `--force`. The limit "
                "depends on your Colab plan."
            )
        case 429:
            message = (
                "Already-active SSH session (HTTP 429): another `colab ssh` "
                "is connected to this runtime. Disconnect it and retry. "
                "If the previous client died, retry with `--force`."
            )
        case 502:
            message = (
                "Bad gateway (HTTP 502): the runtime's local sshd is "
                "unreachable. The runtime may be unhealthy; try `colab "
                "status`, then `colab stop` + `colab new`."
            )
        case None:
            message = (
                "WebSocket upgrade failed without an HTTP status: "
                f"{snippet}. Check your network."
            )
        case _:
            message = f"WebSocket upgrade rejected (HTTP {status}): {snippet}"
    return message


def _connect_websocket(url: str, pubkey: str) -> websocket.WebSocket:
    """Opens the WebSocket, mapping handshake failures to messages.

    Args:
      url: The ``wss://.../colab/ssh`` URL to connect to.
      pubkey: Public key to send in the ``X-Colab-Ssh-Pubkey`` header.

    Returns:
      A connected ``websocket.WebSocket``.

    Raises:
      typer.Exit: On any handshake or connection failure (exit code 1), after
        printing an actionable message.
    """
    ws = websocket.WebSocket()
    agent = COLAB_CLIENT_AGENT_HEADER
    header = [f"{_PUBKEY_HEADER}: {pubkey}", f"{agent['key']}: {agent['value']}"]
    try:
        # The runtime rejects an upgrade that carries an Origin header with 403,
        # treating it as a cross-origin browser request. A CLI is not a browser,
        # so the header must not be sent at all.
        ws.connect(url, header=header, suppress_origin=True)
        return ws
    except websocket.WebSocketBadStatusException as e:
        status = getattr(e, "status_code", None)
        body = getattr(e, "resp_body", b"") or b""
        if isinstance(body, str):
            body = body.encode("utf-8", errors="replace")
        msg = _explain_handshake_failure(status, body)
        typer.echo(f"[colab] {msg}", err=True)
        raise typer.Exit(code=1)
    except (
        websocket.WebSocketAddressException,
        websocket.WebSocketTimeoutException,
        ConnectionRefusedError,
        OSError,
    ) as e:
        typer.echo(
            f"[colab] WebSocket connection failed: {e}. Check your network "
            "and that the runtime is healthy (`colab status`).",
            err=True,
        )
        raise typer.Exit(code=1)


def _close_quietly(ws: websocket.WebSocket) -> None:
    """Closes a WebSocket, ignoring any error (best-effort teardown)."""
    try:
        ws.close()
    except Exception:  # Best-effort close.
        pass


def _killStaleSshd(session: SessionState) -> None:
    """Kills existing SSH sessions on the runtime via the kernel."""
    from colab_cli.runtime import ColabRuntime

    typer.echo("[colab] --force: killing stale SSH sessions...", err=True)
    rt = ColabRuntime(session.url, session.token, kernel_id=session.kernel_id)
    try:
        rt.execute_code(
            "import os; os.system('pkill -P $(pgrep -o -x sshd)')",
            timeout=10.0,
        )
    except Exception as e:
        typer.echo(f"[colab] --force: failed to kill sshd: {e}", err=True)
    finally:
        rt.stop()


_DATA_OPCODES = (websocket.ABNF.OPCODE_BINARY, websocket.ABNF.OPCODE_TEXT)


def _bridge_proxy_mode(ws: websocket.WebSocket) -> int:
    """Bridges the WebSocket <-> stdin/stdout as an OpenSSH ProxyCommand.

    Args:
      ws: The connected WebSocket to bridge.

    Returns:
      0 when either side closes.
    """
    stdin_fd = sys.stdin.buffer.fileno()

    def stdin_to_ws():
        try:
            while True:
                data = os.read(stdin_fd, 8192)
                if not data:
                    break
                ws.send_binary(data)
        except (OSError, websocket.WebSocketException):
            pass
        finally:
            _close_quietly(ws)

    threading.Thread(target=stdin_to_ws, daemon=True).start()

    try:
        while True:
            opcode, frame = ws.recv_data(control_frame=True)
            if opcode == websocket.ABNF.OPCODE_CLOSE:
                break
            if opcode not in _DATA_OPCODES:
                continue
            if isinstance(frame, str):
                frame = frame.encode("utf-8")
            sys.stdout.buffer.write(frame)
            sys.stdout.buffer.flush()
    except (websocket.WebSocketException, OSError):
        pass
    finally:
        _close_quietly(ws)
    return 0


def _proxy_command(session: SessionState, identity: Optional[str], mode: str) -> str:
    """Builds the OpenSSH ProxyCommand that bridges this session's WebSocket.

    Re-invoked by the interactive shell in ``--proxy-mode``. The session
    already exists by then, so it passes ``-s NAME`` and the identity, and
    keeps a non-default global ``--auth`` or ``--config`` because the child is
    a fresh CLI.
    """
    from colab_cli.common import state

    win = sys.platform == "win32"

    def path_arg(p: str) -> str:
        """Forward slashes on Windows: Git for Windows' ssh runs ProxyCommand
        through bash, which eats unquoted backslashes as escapes, while
        CreateProcessW and Python accept `D:/...` paths just the same."""
        return p.replace("\\", "/") if win else p

    argv = [path_arg(sys.executable), "-m", "colab_cli.cli"]
    if state.auth_provider is not AuthProvider.OAUTH2:
        argv += ["--auth", state.auth_provider.value]
    if state.config_path:
        argv += ["--config", path_arg(os.path.abspath(state.config_path))]
    argv += ["ssh", "--proxy-mode", "-s", session.name]
    if identity:
        argv += ["--identity", path_arg(identity)]
    argv += ["--colab-internal-mode", mode]
    if win:
        return subprocess.list2cmdline(argv)
    return shlex.join(argv)


def _ssh_null_device() -> str:
    """Null device path understood by the ``ssh`` on PATH.

    Native Windows OpenSSH wants ``nul``, but MSYS/Cygwin builds (Git for
    Windows' ``/usr/bin/ssh``) treat ``nul`` as a regular file and write the
    host key into ``./nul``. Those builds ship ``msys-2.0.dll`` or
    ``cygwin1.dll`` next to ``ssh.exe`` and understand ``/dev/null``.
    """
    if sys.platform != "win32":
        return os.devnull
    ssh_path = shutil.which("ssh")
    if ssh_path:
        bin_dir = os.path.dirname(ssh_path)
        if any(
            os.path.exists(os.path.join(bin_dir, dll))
            for dll in ("msys-2.0.dll", "cygwin1.dll")
        ):
            return "/dev/null"
    return os.devnull


def _ssh_base_args(proxy_command: str, identity: Optional[str]) -> list[str]:
    """Builds the shared ``ssh`` invocation (ProxyCommand + hardening)."""
    args = [
        "ssh",
        "-o",
        f"ProxyCommand={proxy_command}",
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        f"UserKnownHostsFile={_ssh_null_device()}",
        "-o",
        "ControlMaster=no",
        "-o",
        "ControlPath=none",
        "-o",
        "LogLevel=ERROR",
    ]
    if identity:
        ssh_identity = os.path.expanduser(identity)
        if ssh_identity.endswith(".pub"):
            priv_path = ssh_identity.removesuffix(".pub")
            if os.path.exists(priv_path):
                ssh_identity = priv_path
        args.extend(["-i", ssh_identity])
    return args


def _run_interactive_ssh(session: SessionState, identity: Optional[str]) -> int:
    """Spawns an interactive ``ssh`` that uses this CLI as its ProxyCommand.

    The subprocess connects to the abstract host ``colab-runtime``; its
    ProxyCommand re-invokes ``colab ssh --proxy-mode`` to bridge the WebSocket.

    A remote command ``cd``s into ``/content`` (Colab's working dir) and then
    execs the login shell, so the user lands where their notebooks/uploads live
    rather than in root's home. ``-t`` forces a PTY (required once a remote
    command is present) so the exec'd shell is interactive; a missing
    ``/content`` is tolerated (stderr suppressed, the shell still starts).

    Args:
      session: The session to connect to.
      identity: Optional private key path forwarded to ``ssh``.

    Returns:
      The exit code of the ``ssh`` subprocess.
    """
    ssh_args = _ssh_base_args(
        _proxy_command(session, identity, "interactive"), identity
    )
    ssh_args.append("-t")
    ssh_args.append(_SSH_HOST)
    ssh_args.append(
        f"cd {_DEFAULT_REMOTE_DIR} 2>/dev/null; exec ${{SHELL:-/bin/bash}} -l"
    )
    return subprocess.call(ssh_args)


def _run_remote_command(
    session: SessionState, identity: Optional[str], cmd: list[str]
) -> int:
    """Runs CMD in ``/content`` over ``ssh`` and returns ssh's exit code.

    One argument is a shell command line, as with OpenSSH; several are an exact
    argv. ``-t`` only when stdin and stdout are terminals, else ``-T``.

    Args:
      session: The session to connect to.
      identity: Optional private key path forwarded to ``ssh``.
      cmd: The command and its arguments.

    Returns:
      The exit code of the ``ssh`` subprocess.
    """
    proxy = _proxy_command(session, identity, _CMD_SSH_MODE)
    ssh_args = _ssh_base_args(proxy, identity)
    tty = execution.is_stdin_tty() and execution.is_stdout_tty()
    ssh_args.append("-t" if tty else "-T")
    ssh_args.append(_SSH_HOST)
    line = cmd[0] if len(cmd) == 1 else shlex.join(cmd)
    ssh_args.append(f"cd {_DEFAULT_REMOTE_DIR} 2>/dev/null; {line}")
    return subprocess.call(ssh_args)


def _select_proxy_session(
    session: Optional[str],
    gpu: Optional[str],
    tpu: Optional[str],
    *,
    high_mem: bool = False,
) -> tuple[SessionState, bool]:
    """Resolves (or creates) the session for ``--proxy-mode``.

    With ``-s NAME`` and no such session, creates it -- routing creation
    output to stderr so stdout stays the clean ssh byte stream -- so a
    ``~/.ssh/config`` host works on first connect. Otherwise resolves the
    named (or single active) session.

    Args:
      session: The requested session name, or None.
      gpu: GPU accelerator for an auto-created runtime.
      tpu: TPU accelerator for an auto-created runtime.

    Returns:
      A ``(session_state, created)`` pair.
    """
    if session and not _session_exists(session):
        with contextlib.redirect_stdout(sys.stderr):
            return _auto_create_session(gpu, tpu, name=session, high_mem=high_mem), True
    return _resolve_session(session), False


def _select_interactive_session(
    session: Optional[str],
    gpu: Optional[str],
    tpu: Optional[str],
    *,
    high_mem: bool = False,
) -> tuple[SessionState, bool]:
    """Resolves (or auto-creates) the session for an interactive shell.

    Bare ``colab ssh`` with an empty store auto-creates a runtime (like
    ``colab new``); otherwise the named or single active session is resolved.

    Args:
      session: The requested session name, or None.
      gpu: GPU accelerator for an auto-created runtime.
      tpu: TPU accelerator for an auto-created runtime.

    Returns:
      A ``(session_state, created)`` pair.
    """
    if not session and not _has_local_sessions():
        return _auto_create_session(gpu, tpu, high_mem=high_mem), True
    return _resolve_session(session), False


def _warn_accelerator_ignored(
    gpu: Optional[str],
    tpu: Optional[str],
    created: bool,
    *,
    high_mem: bool = False,
) -> None:
    """Warns that ``--gpu/--tpu/--high-mem`` are no-ops when no runtime was created."""
    if (gpu or tpu or high_mem) and not created:
        typer.echo(
            "[colab] --gpu/--tpu/--high-mem ignored: only applies to a "
            "created runtime.",
            err=True,
        )


def _install_rm_signal_handlers(do_rm: Callable[[], None]) -> None:
    """Routes terminating signals to ``do_rm`` then a clean exit.

    OpenSSH ends a ProxyCommand on disconnect by sending SIGHUP (not just
    stdin EOF); Python's default SIGHUP action would terminate us WITHOUT
    running teardown, leaking the runtime. Convert
    SIGHUP/SIGTERM/SIGINT into ``do_rm`` + ``os._exit`` so ``--rm`` teardown
    always runs.

    Args:
      do_rm: Idempotent teardown callback to run before exiting.
    """

    def _on_signal(signum, frame):
        do_rm()
        os._exit(0)

    for name in ("SIGHUP", "SIGTERM", "SIGINT"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, _on_signal)
        except (ValueError, OSError):
            pass  # e.g. not running in the main thread


def _run_proxy_bridge(
    s: SessionState, identity: Optional[str], rm: bool, mode: str = _DEFAULT_SSH_MODE
) -> int:
    """Runs the ``--proxy-mode`` WebSocket-stdio bridge, honoring ``--rm``.

    Args:
      s: The session to bridge.
      identity: Optional private key path for the pubkey header.
      rm: If True, stop the session when the bridge closes or a terminating
        signal arrives.
      mode: The ssh mode to tag the WebSocket with.

    Returns:
      The bridge exit code.
    """
    # --rm teardown must be idempotent: it can fire from either a terminating
    # signal (how OpenSSH ends a ProxyCommand) or the `finally` clean-close
    # path. Output goes to stderr because our stdout is the ssh byte stream.
    done = {"stopped": False}

    def _do_rm() -> None:
        if rm and not done["stopped"]:
            done["stopped"] = True
            with contextlib.redirect_stdout(sys.stderr):
                _stop_session(s.name)

    if rm:
        _install_rm_signal_handlers(_do_rm)

    pubkey = _resolve_pubkey(identity)
    ws = _connect_websocket(_build_ws_url(s, mode), pubkey)
    try:
        return _bridge_proxy_mode(ws)
    finally:
        _do_rm()


def _run_interactive_shell(
    s: SessionState, identity: Optional[str], created: bool, rm: bool
) -> int:
    """Runs the interactive ssh shell, honoring ``--rm`` on exit.

    Args:
      s: The session to connect to.
      identity: Optional private key path forwarded to ssh.
      created: Whether this command auto-created the runtime.
      rm: If True, stop an auto-created runtime on exit.

    Returns:
      The exit code of the ssh subprocess.
    """
    if rm and not created:
        typer.echo(
            "[colab] --rm ignored: only a runtime auto-created by `colab ssh` "
            "is removed on exit.",
            err=True,
        )
    try:
        return _run_interactive_ssh(s, identity)
    finally:
        if created and rm:
            _stop_session(s.name)


def ssh(
    session: Annotated[
        Optional[str], typer.Option("-s", "--session", help="Session name")
    ] = None,
    proxy_mode: Annotated[
        bool,
        typer.Option(
            "--proxy-mode",
            help=(
                "Act as an OpenSSH ProxyCommand-compatible WebSocket-stdio "
                "bridge (reads stdin, writes stdout). Use in ~/.ssh/config "
                "as `ProxyCommand colab ssh --proxy-mode -s SESS`. All flags "
                "below also apply here."
            ),
        ),
    ] = False,
    identity: Annotated[
        Optional[str],
        typer.Option(
            "--identity",
            "-i",
            help=(
                "SSH key (public `.pub` or private key path) whose public key "
                "is sent in the X-Colab-Ssh-Pubkey header (default: first of "
                "~/.ssh/colab_cli_ecdsa, id_ecdsa, id_ed25519 with a .pub "
                "file; else a 384-bit ECDSA key is generated at "
                "~/.ssh/colab_cli_ecdsa)."
            ),
        ),
    ] = None,
    gpu: Annotated[
        Optional[str],
        typer.Option(
            "--gpu",
            help=(
                "GPU accelerator for a runtime created by this command "
                "(T4, L4, G4, H100, A100). Used when the session is "
                "auto-created."
            ),
        ),
    ] = None,
    tpu: Annotated[
        Optional[str],
        typer.Option(
            "--tpu",
            help=(
                "TPU accelerator for a runtime created by this command "
                "(v5e1, v6e1). Used when the session is auto-created."
            ),
        ),
    ] = None,
    high_mem: Annotated[
        bool,
        typer.Option(
            "--high-mem",
            help=(
                "Request a high-RAM machine shape when this command "
                "auto-creates a runtime."
            ),
        ),
    ] = False,
    rm: Annotated[
        bool,
        typer.Option(
            "--rm",
            help=(
                "Stop the runtime when the session ends. In interactive "
                "mode this applies only to a runtime `colab ssh` "
                "auto-created; in --proxy-mode it stops the bridged session "
                "on disconnect (ephemeral ~/.ssh/config host)."
            ),
        ),
    ] = False,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help=(
                "Kill all existing SSH sessions on the runtime before "
                "connecting. Use when a dead client causes HTTP 429 on "
                "reconnect."
            ),
        ),
    ] = False,
    ssh_mode: Annotated[
        str, typer.Option("--colab-internal-mode", hidden=True)
    ] = _DEFAULT_SSH_MODE,
    cmd: Annotated[
        Optional[list[str]],
        typer.Argument(
            metavar="[-- CMD [ARGS]...]",
            help="Command to run on an existing session instead of a shell.",
        ),
    ] = None,
):
    """Connect to a Colab runtime via SSH.

    Bare ``colab ssh`` uses your only active session, or auto-creates one (like
    ``colab new``) if you have none, and opens a shell in ``/content``. With
    --proxy-mode it is a ProxyCommand-compatible WebSocket-stdio bridge; every
    flag above still applies (``-s NAME`` creates the session if missing,
    ``--gpu/--tpu`` set its accelerator, ``--rm`` stops it on disconnect).
    With ``-- CMD`` it runs CMD in ``/content`` on an existing session and
    exits with its status, using a PTY only when stdin and stdout are terminals.
    """
    if proxy_mode and cmd:
        typer.echo("[colab] --proxy-mode takes no command.", err=True)
        raise typer.Exit(code=2)
    identity = _resolve_identity(identity, proxy_mode=proxy_mode)
    if cmd:
        with contextlib.redirect_stdout(sys.stderr):
            s = _resolve_session(session)
        if force:
            _killStaleSshd(s)
        _warn_accelerator_ignored(gpu, tpu, False, high_mem=high_mem)
        if rm:
            typer.echo("[colab] --rm ignored with -- CMD.", err=True)
        raise typer.Exit(code=_run_remote_command(s, identity, cmd))
    if proxy_mode and ssh_mode == _CMD_SSH_MODE:
        with contextlib.redirect_stdout(sys.stderr):
            s = _resolve_session(session)
        raise typer.Exit(code=_run_proxy_bridge(s, identity, rm, ssh_mode))
    if proxy_mode:
        s, created = _select_proxy_session(session, gpu, tpu, high_mem=high_mem)
        if force:
            _killStaleSshd(s)
        _warn_accelerator_ignored(gpu, tpu, created, high_mem=high_mem)
        raise typer.Exit(code=_run_proxy_bridge(s, identity, rm, ssh_mode))

    s, created = _select_interactive_session(session, gpu, tpu, high_mem=high_mem)
    if force:
        _killStaleSshd(s)
    _warn_accelerator_ignored(gpu, tpu, created, high_mem=high_mem)
    raise typer.Exit(code=_run_interactive_shell(s, identity, created, rm))


def register(app: typer.Typer):
    # Options after the first CMD word belong to CMD, not to `colab ssh`.
    app.command(context_settings={"allow_interspersed_args": False})(ssh)
