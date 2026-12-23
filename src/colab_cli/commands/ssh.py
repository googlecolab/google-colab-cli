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
* ``colab ssh --config HOST``      write a ``Host HOST`` block to
                                   ``~/.ssh/config`` whose ProxyCommand runs
                                   ``--proxy-mode --no-create``, then exit.

Every ``colab ssh`` flag except ``--config`` also works in ``--proxy-mode``:
``--gpu/--tpu`` and ``--high-mem`` pick the hardware for an auto-created
runtime, and ``--rm`` stops the runtime when you disconnect. ``--no-create``
and ``--recreate`` apply only in ``--proxy-mode``: with ``-s NAME``, a missing
session is created unless ``--no-create`` is given, Colab ended NAME, or an
auto-create attempt started in the last 6 hours and was not stopped after a
connection that stayed open at least a minute (``--recreate`` overrides the
guard for one hand-run command).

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

from colab_cli import ssh_config
from colab_cli.auth import AuthProvider
from colab_cli.client import COLAB_CLIENT_AGENT_HEADER
from colab_cli.commands import execution
from colab_cli.commands import ssh_create
from colab_cli.commands import ssh_errors
from colab_cli.commands import ssh_host
from colab_cli.history import SSH_UPGRADED
from colab_cli.state import SessionState
import typer
from typing_extensions import Annotated
import websocket

_SSH_PATH = "/colab/ssh"
# ssh-rsa keys may be rejected by runtimes, so they are not auto-selected.
_KEY_TYPES = ["id_ecdsa.pub", "id_ed25519.pub"]
COLAB_KEY = "~/.ssh/colab_cli_ecdsa"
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
_LASTING_CONNECTION_S = 60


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


def default_identity_candidates() -> list[str]:
    """Returns the default key paths scanned without ``--identity``, in order.

    Returns:
      Absolute paths for ``~/.ssh/colab_cli_ecdsa``, ``~/.ssh/id_ecdsa``, and
      ``~/.ssh/id_ed25519`` in the exact precedence order used by
      ``resolve_default_identity()``.
    """
    ssh_dir = os.path.expanduser("~/.ssh")
    return [
        os.path.abspath(os.path.expanduser(COLAB_KEY)),
        *(
            os.path.abspath(os.path.join(ssh_dir, name.removesuffix(".pub")))
            for name in _KEY_TYPES
        ),
    ]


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
    colab_key = os.path.expanduser(COLAB_KEY)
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
        problem = f"{COLAB_KEY} is incomplete"
        fix = "remove it and any .pub"
    elif os.path.lexists(key):
        problem = f"{COLAB_KEY} exists but is not a usable key"
        fix = "remove it and any .pub"
    elif os.path.lexists(f"{key}.pub"):
        problem = f"{COLAB_KEY}.pub exists without a private key"
        fix = "remove it"
    else:
        problem = f"{COLAB_KEY} was removed while waiting"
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
            f"[colab] ssh-keygen failed for {COLAB_KEY}; pass --identity.\n"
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
        f"[colab] created {COLAB_KEY} for Colab SSH; to use it from "
        f"~/.ssh/config, add `IdentityFile {COLAB_KEY}` to the host.",
        err=True,
    )
    return True


def _resolve_identity(
    identity: str | None,
    *,
    proxy_mode: bool = False,
    preflight: Optional[Callable[[], None]] = None,
) -> str | None:
    """Returns the key ``ssh()`` passes to ssh and the pubkey header.

    An explicit ``identity`` (public ``.pub`` or private key path) must be
    usable and wins. An ``id_ecdsa`` or ``id_ed25519`` default must be usable
    too, and returns None, which keeps ssh's own key choice. Otherwise runs
    ``preflight`` (when given) before generating or using
    ``~/.ssh/colab_cli_ecdsa``.

    Args:
      identity: The ``--identity`` value, or None.
      proxy_mode: Whether to print the ``IdentityFile`` hint a ProxyCommand
        user needs when the dedicated key is picked but not created now.
      preflight: Optional check run after validating any explicit or existing
        non-Colab default key, and before generating ``~/.ssh/colab_cli_ecdsa``
        or printing its ProxyCommand hint.

    Returns:
      The key path to pass through, or None to keep ssh's defaults.

    Raises:
      typer.Exit: If the ``--identity`` or default key is unusable, ``preflight``
        exits, or no usable key exists or can be generated (exit code 2).
    """
    if identity is not None:
        _require_identity_file(identity)
        return identity
    key = os.path.expanduser(COLAB_KEY)
    default = resolve_default_identity()
    if default is not None and default != key:
        _require_identity_file(default, "default key")
        return None
    if preflight is not None:
        preflight()
    generated = _generate_colab_key(key) if default is None else False
    if proxy_mode and not generated:
        typer.echo(
            f"[colab] using {COLAB_KEY}; if ssh reports Permission denied, "
            f"add `IdentityFile {COLAB_KEY}` for this host in ~/.ssh/config. "
            f"Pass --identity {COLAB_KEY} to silence this.",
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
        msg = ssh_errors.explain_handshake_failure(status, body)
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


def ssh_path_arg(path: str) -> str:
    """Uses forward slashes on Windows so MSYS ssh's bash preserves paths."""
    return path.replace("\\", "/") if sys.platform == "win32" else path


def _global_args() -> list[str]:
    """Returns non-default global ``--auth`` and ``--config`` CLI arguments."""
    from colab_cli.common import state

    args: list[str] = []
    if state.auth_provider is not AuthProvider.OAUTH2:
        args.extend(["--auth", state.auth_provider.value])
    if state.config_path:
        args.extend(["--config", ssh_path_arg(os.path.abspath(state.config_path))])
    return args


def cli_argv_prefix() -> list[str]:
    """Returns the argv prefix that restarts this CLI with its global options.

    ``sys.executable`` is not resolved: a venv's ``python`` is a symlink, and
    its target cannot import the venv's packages. A ProxyCommand runs a fresh
    CLI, so it passes on a non-default ``--auth`` and the ``--config``
    sessions file as an absolute path; other global options are omitted.
    """
    return [ssh_path_arg(sys.executable), "-m", "colab_cli.cli", *_global_args()]


def new_command(
    session: str,
    *,
    gpu: Optional[str] = None,
    tpu: Optional[str] = None,
    high_mem: bool = False,
) -> str:
    """Returns a copyable ``colab new`` command with global and hardware flags.

    Args:
      session: Session name passed to ``-s``.
      gpu: Optional GPU accelerator name passed to ``--gpu``.
      tpu: Optional TPU accelerator name passed to ``--tpu``.
      high_mem: Whether to include ``--high-mem``.

    Returns:
      The shell-quoted ``colab new`` command string.
    """
    argv = ["colab", *_global_args(), "new", "-s", session]
    if gpu:
        argv.extend(["--gpu", gpu])
    if tpu:
        argv.extend(["--tpu", tpu])
    if high_mem:
        argv.append("--high-mem")
    if sys.platform == "win32":
        return subprocess.list2cmdline(argv)
    return shlex.join(argv)


def proxy_argv(
    session: str,
    identity: Optional[str],
    *,
    mode: Optional[str] = None,
    no_create: bool = False,
) -> list[str]:
    """Returns the argv for ``colab ssh --proxy-mode`` targeting ``session``.

    Args:
      session: Session name passed to ``-s``.
      identity: Optional key path forwarded to ``--identity``.
      mode: Optional internal mode for ``--colab-internal-mode``.
      no_create: Whether to include ``--no-create``.

    Returns:
      The full argv list starting with ``cli_argv_prefix()``.
    """
    argv = [*cli_argv_prefix(), "ssh", "--proxy-mode"]
    if no_create:
        argv.append("--no-create")
    argv.extend(["-s", session])
    if identity:
        argv.extend(["--identity", ssh_path_arg(identity)])
    if mode is not None:
        argv.extend(["--colab-internal-mode", mode])
    return argv


def _proxy_command(session: SessionState, identity: Optional[str], mode: str) -> str:
    """Builds the OpenSSH ProxyCommand that bridges this session's WebSocket.

    Re-invoked by the interactive shell in ``--proxy-mode``. The session
    already exists by then, so it passes ``-s NAME`` and the identity, and
    keeps a non-default global ``--auth`` or ``--config`` because the child is
    a fresh CLI.
    """
    argv = proxy_argv(session.name, identity, mode=mode)
    if sys.platform == "win32":
        return subprocess.list2cmdline(argv)
    return shlex.join(argv)


def _ssh_base_args(proxy_command: str, identity: Optional[str]) -> list[str]:
    """Builds the shared ``ssh`` invocation (ProxyCommand + hardening).

    OpenSSH percent-expands ProxyCommand and IdentityFile, so ``%`` is doubled
    in both. The key goes in a quoted ``IdentityFile`` option because ``-i``
    checks the unexpanded path and drops a key whose name contains ``%``.
    """
    args = [
        "ssh",
        "-o",
        f"ProxyCommand={proxy_command.replace('%', '%%')}",
    ]
    for key, value in ssh_config.host_options():
        args.extend(["-o", f"{key}={value}"])
    if identity:
        ssh_identity = os.path.expanduser(identity)
        if ssh_identity.endswith(".pub"):
            priv_path = ssh_identity.removesuffix(".pub")
            if os.path.exists(priv_path):
                ssh_identity = priv_path
        quoted = (
            ssh_identity.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
        )
        args.extend(["-o", f'IdentityFile="{quoted}"'])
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
    policy: ssh_create.CreatePolicy = ssh_create.CreatePolicy.GUARDED,
) -> tuple[SessionState, bool]:
    """Resolves (or creates) the session for ``--proxy-mode``.

    With ``-s NAME`` and no active session (missing locally or pruned after
    expiring), validates hardware options, checks ``policy`` under a lock, and
    creates it -- routing creation output to stderr so stdout stays the clean
    ssh byte stream -- unless ``policy`` forbids it or another process created
    it first. Otherwise resolves the named (or single active) session.

    Args:
      session: The requested session name, or None.
      gpu: GPU accelerator for an auto-created runtime.
      tpu: TPU accelerator for an auto-created runtime.
      high_mem: Whether to request a high-RAM machine shape.
      policy: What to do when the named session is missing.

    Returns:
      A ``(session_state, created)`` pair.

    Raises:
      typer.Exit: If the session is missing and ``policy`` forbids creating it.
    """
    from colab_cli.commands import session as session_cmd
    from colab_cli.common import state

    if session:
        if _session_exists(session):
            existing = state.get_session(session, ignore_missing_session=True)
            if existing is not None:
                return existing, False
        if policy is not ssh_create.CreatePolicy.NEVER:
            session_cmd.resolve_runtime_options(gpu, tpu, high_mem=high_mem)
        should_create = ssh_create.ensure_creatable(
            session,
            policy,
            gpu=gpu,
            tpu=tpu,
            high_mem=high_mem,
            session_exists=_session_exists,
        )
        if not should_create:
            return _resolve_session(session), False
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


def _install_close_handlers(on_close: Callable[[], None], *, sigint: bool) -> None:
    """Routes terminating signals to ``on_close`` then a clean exit.

    OpenSSH ends a ProxyCommand on disconnect by sending SIGHUP (not just
    stdin EOF); Python's default SIGHUP action would terminate us without
    logging ``ssh_upgraded`` or running ``--rm`` teardown. Routes SIGHUP and
    SIGTERM (plus SIGINT when ``sigint`` is True) into ``on_close`` followed by
    ``os._exit(0)``.

    Args:
      on_close: Idempotent close callback to run before exiting.
      sigint: Whether to route SIGINT too; without it Ctrl-C keeps its default
        ``KeyboardInterrupt``.
    """

    def _on_signal(signum, frame):
        on_close()
        os._exit(0)

    names = ("SIGHUP", "SIGTERM", "SIGINT") if sigint else ("SIGHUP", "SIGTERM")
    for name in names:
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, _on_signal)
        except (ValueError, OSError):
            pass


def _run_proxy_bridge(
    s: SessionState,
    identity: Optional[str],
    rm: bool,
    mode: str = _DEFAULT_SSH_MODE,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """Runs the ``--proxy-mode`` WebSocket-stdio bridge, honoring ``--rm``.

    A connection that stayed open at least a minute is logged as
    ``ssh_upgraded`` when it closes, before any ``--rm`` stop, so that stop
    lifts the guard on auto-creating the session again. SIGHUP and SIGTERM
    (plus SIGINT when ``--rm`` is set) run the same close handling with or
    without ``--rm``, because OpenSSH ends a ProxyCommand with SIGHUP before
    the ``finally`` could run. That handling is idempotent and masks
    terminating signals while running, and its output goes to stderr because
    stdout is the ssh byte stream.

    Args:
      s: The session to bridge.
      identity: Optional private key path for the pubkey header.
      rm: If True, stop the session when the bridge closes or a terminating
        signal arrives.
      mode: The ssh mode to tag the WebSocket with.
      clock: Returns monotonic seconds; times how long the connection stays open.

    Returns:
      The bridge exit code.
    """
    from colab_cli.common import state

    try:
        history = state.history
    except OSError:
        history = None

    handled_names = ("SIGHUP", "SIGTERM", "SIGINT") if rm else ("SIGHUP", "SIGTERM")
    handled_sigs = {
        sig
        for name in handled_names
        if (sig := getattr(signal, name, None)) is not None
    }
    done = {"stopped": False, "closing": False}
    opened: dict[str, float] = {}

    def _on_close() -> None:
        if done["closing"]:
            return
        done["closing"] = True
        can_mask = hasattr(signal, "pthread_sigmask") and bool(handled_sigs)
        if can_mask:
            with contextlib.suppress(OSError, ValueError):
                signal.pthread_sigmask(signal.SIG_BLOCK, handled_sigs)
        try:
            started = opened.pop("at", None)
            if (
                started is not None
                and history is not None
                and clock() - started >= _LASTING_CONNECTION_S
            ):
                with contextlib.suppress(OSError, ValueError):
                    history.log_event(s.name, SSH_UPGRADED, {})
            if rm and not done["stopped"]:
                done["stopped"] = True
                with contextlib.redirect_stdout(sys.stderr):
                    _stop_session(s.name)
        finally:
            done["closing"] = False
            if can_mask:
                with contextlib.suppress(OSError, ValueError):
                    signal.pthread_sigmask(signal.SIG_UNBLOCK, handled_sigs)

    _install_close_handlers(_on_close, sigint=rm)

    pubkey = _resolve_pubkey(identity)
    ws = _connect_websocket(_build_ws_url(s, mode), pubkey)
    opened["at"] = clock()
    try:
        return _bridge_proxy_mode(ws)
    finally:
        _on_close()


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
                "bridge (reads stdin, writes stdout). `colab ssh --config "
                "HOST` writes a ~/.ssh/config host that uses it. All flags "
                "below except --config apply here."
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
    no_create: Annotated[
        bool,
        typer.Option(
            "--no-create",
            help="With --proxy-mode, fail instead of creating a missing -s session.",
        ),
    ] = False,
    recreate: Annotated[
        bool,
        typer.Option(
            "--recreate",
            help=(
                "With --proxy-mode, create a missing -s session even if Colab "
                "ended it or an auto-create attempt ran in the last "
                f"{ssh_create.AUTO_CREATE_WINDOW_HOURS} hours. For one hand-run "
                "command; do not put it in a ~/.ssh/config host."
            ),
        ),
    ] = False,
    config_host: Annotated[
        Optional[str],
        typer.Option(
            "--config",
            metavar="HOST",
            help=(
                "Write a Host block for HOST to ~/.ssh/config instead of "
                "connecting, so `ssh HOST`, VS Code, Cursor and JetBrains "
                "Gateway (set user `root` and pick the key manually) connect "
                "through this CLI to session -s (default HOST). The host never "
                "creates a runtime: create it with `colab new -s NAME`. Embeds "
                "-s and -i, and keeps a non-default global --auth or --config."
            ),
        ),
    ] = None,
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
    flag below except --config applies (``--no-create`` and ``--recreate`` apply
    only here; ``-s NAME`` creates a missing session unless ``--no-create`` is
    given or the auto-create guard blocks it, ``--gpu/--tpu`` set its
    accelerator, ``--rm`` stops it on disconnect). With --config HOST it writes a
    ``~/.ssh/config`` block for HOST that connects through --proxy-mode
    --no-create, and exits without connecting.
    With ``-- CMD`` it runs CMD in ``/content`` on an existing session and
    exits with its status, using a PTY only when stdin and stdout are terminals.
    """
    if proxy_mode and cmd:
        typer.echo("[colab] --proxy-mode takes no command.", err=True)
        raise typer.Exit(code=2)
    policy = ssh_create.from_flags(
        proxy_mode=proxy_mode, no_create=no_create, recreate=recreate
    )
    if config_host is not None:
        raise typer.Exit(
            code=ssh_host.configure_host(
                config_host,
                session=session,
                identity=identity,
                gpu=gpu,
                tpu=tpu,
                high_mem=high_mem,
                proxy_mode=proxy_mode,
                rm=rm,
                force=force,
                cmd=cmd,
            )
        )

    def _check_proxy_creatable() -> None:
        if ssh_mode != _CMD_SSH_MODE and session and not _session_exists(session):
            if policy is not ssh_create.CreatePolicy.NEVER:
                from colab_cli.commands import session as session_cmd

                session_cmd.resolve_runtime_options(gpu, tpu, high_mem=high_mem)
            ssh_create.check_creatable(
                session,
                policy,
                gpu=gpu,
                tpu=tpu,
                high_mem=high_mem,
            )

    identity = _resolve_identity(
        identity,
        proxy_mode=proxy_mode,
        preflight=_check_proxy_creatable if proxy_mode else None,
    )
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
        s, created = _select_proxy_session(
            session, gpu, tpu, high_mem=high_mem, policy=policy
        )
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
