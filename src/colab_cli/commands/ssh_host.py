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

"""Writes the ``colab ssh --config HOST`` block to ``~/.ssh/config``."""

import json
import os
from pathlib import Path
from typing import Optional

from colab_cli import ssh_config
from colab_cli.state import DEFAULT_SESSIONS_PATH
import typer


_ALIAS_RULE = "letters, digits, '.', '_' and '-', starting with a letter or digit"


def _stored_session_exists(name: str) -> bool:
    """True if the sessions file lists ``name``.

    It reads the file directly, without the store's lock, because ``--config``
    must not create a sessions directory or lock file; a missing or unreadable
    file, or one that does not hold a JSON object, counts as no session.
    """
    from colab_cli.common import state

    path = state.config_path or os.path.expanduser(DEFAULT_SESSIONS_PATH)
    try:
        with open(path, encoding="utf-8") as f:
            sessions = json.load(f)
    except (OSError, ValueError, RecursionError):
        return False
    return isinstance(sessions, dict) and name in sessions


def _read_nonempty_pub(pub_path: str) -> None:
    """Raises ValueError unless ``pub_path`` holds readable non-blank UTF-8."""
    try:
        content = Path(pub_path).read_text(encoding="utf-8")
    except OSError as e:
        raise ValueError(f"--identity {pub_path}: {e.strerror or e}.") from e
    except UnicodeDecodeError as e:
        raise ValueError(f"--identity {pub_path}: not valid UTF-8.") from e
    if not content.strip():
        raise ValueError(
            f"--identity {pub_path}: the public key is blank and there is no "
            "private key."
        )


def _resolve_explicit_host_key(identity: str) -> tuple[str, str]:
    """Resolves an explicit ``--identity`` path for ``colab ssh --config``.

    Expands ``~`` and relative paths. When ``identity`` ends with ``.pub`` and
    a sibling private key exists, pins the private key as ``IdentityFile``
    while forwarding the ``.pub`` path. When only a ``.pub`` file exists
    (whether passed with or without ``.pub``), verifies that it is readable and
    non-whitespace and returns it for both ``--identity`` and ``IdentityFile``.

    Args:
      identity: Explicit ``--identity`` value passed to ``colab ssh --config``.

    Returns:
      A ``(forwarded_identity, key_file)`` tuple of absolute paths.

    Raises:
      ValueError: If ``identity`` is empty, a directory, not a regular file,
        missing, or an unreadable or blank public key with no private key.
    """
    if not identity:
        raise ValueError("--identity: the path is empty.")
    expanded = os.path.abspath(os.path.expanduser(identity))
    if os.path.isdir(expanded):
        raise ValueError(f"--identity {expanded}: is a directory.")
    if os.path.exists(expanded) and not os.path.isfile(expanded):
        raise ValueError(f"--identity {expanded}: not a regular file.")
    if expanded.endswith(".pub"):
        priv_path = expanded.removesuffix(".pub")
        if os.path.isfile(priv_path):
            return expanded, priv_path
        if os.path.isfile(expanded):
            _read_nonempty_pub(expanded)
            return expanded, expanded
        raise ValueError(f"--identity {expanded}: file not found.")
    if os.path.isfile(expanded):
        return expanded, expanded
    pub_path = f"{expanded}.pub"
    if os.path.isfile(pub_path):
        _read_nonempty_pub(pub_path)
        return pub_path, pub_path
    raise ValueError(f"--identity {expanded}: file not found.")


def _resolve_host_key_file(
    identity: Optional[str],
) -> tuple[Optional[str], list[str]]:
    """Resolves ``--identity`` and ``IdentityFile`` paths for ``--config``.

    Args:
      identity: The ``--identity`` value passed to ``colab ssh --config``, or
        None to use the default key resolution.

    Returns:
      A ``(forwarded_identity, identities)`` tuple where ``forwarded_identity``
      is forwarded to the ProxyCommand argv (or None when omitted) and
      ``identities`` is the ordered list of ``IdentityFile`` paths to pin.

    Raises:
      ValueError: If an explicit ``identity`` path is invalid or unusable.
    """
    if identity is not None:
        forwarded_identity, key_file = _resolve_explicit_host_key(identity)
        return forwarded_identity, [key_file]
    from colab_cli.commands import ssh as ssh_cmd

    default = ssh_cmd.resolve_default_identity()
    colab_key = os.path.abspath(os.path.expanduser(ssh_cmd.COLAB_KEY))
    if default is not None and os.path.abspath(default) == colab_key:
        return colab_key, [colab_key]
    return None, ssh_cmd.default_identity_candidates()


def configure_host(
    host: str,
    *,
    session: Optional[str],
    identity: Optional[str],
    gpu: Optional[str],
    tpu: Optional[str],
    high_mem: bool,
    proxy_mode: bool,
    rm: bool,
    force: bool,
    cmd: Optional[list[str]],
) -> int:
    """Writes the ``--config`` Host block and returns the exit code.

    Never creates, resolves or connects to a runtime, and never generates a
    key. Without ``identity`` it pins ``~/.ssh/colab_cli_ecdsa`` (and passes
    ``--identity``) when that is the key ``colab ssh`` would pick; otherwise it
    emits ``IdentityFile`` lines for the three default candidates
    (``colab_cli_ecdsa``, ``id_ecdsa``, ``id_ed25519``) in precedence order
    with ``IdentitiesOnly yes`` and omits ``--identity``.

    Args:
      host: The Host alias to write.
      session: The session the host connects to; defaults to ``host``.
      identity: A private key or ``.pub`` path to pin, or None for the default
        described above.
      gpu: Refused, since the host never creates a runtime.
      tpu: Refused, like ``gpu``.
      high_mem: Refused, like ``gpu``.
      proxy_mode: Refused.
      rm: Refused.
      force: Refused.
      cmd: The ``-- CMD`` words, if any; refused.

    Returns:
      0 if the block was written or was already current, 1 if the file could
      not be read or written and the block was printed instead, 2 for invalid
      arguments or a conflict with user content.
    """
    from colab_cli.commands import ssh as ssh_cmd

    target_session = host if session is None else session
    if not ssh_config.is_valid_host(host):
        typer.echo(
            f"[colab] --config takes a plain host alias ({_ALIAS_RULE}), not {host!r}.",
            err=True,
        )
        return 2
    if not ssh_config.is_valid_host(target_session):
        typer.echo(
            f"[colab] with --config, -s takes a plain session name ({_ALIAS_RULE}), "
            f"not {target_session!r}.",
            err=True,
        )
        return 2
    for flag, given in (
        ("--proxy-mode", proxy_mode),
        ("--rm", rm),
        ("--force", force),
        ("-- CMD", bool(cmd)),
    ):
        if given:
            typer.echo(f"[colab] --config cannot be used with {flag}.", err=True)
            return 2
    if gpu or tpu or high_mem:
        typer.echo(
            "[colab] --gpu, --tpu and --high-mem apply when creating a runtime: "
            f"pass them to `{ssh_cmd.new_command(target_session)}`, not to --config.",
            err=True,
        )
        return 2
    try:
        forwarded_identity, identities = _resolve_host_key_file(identity)
        argv = ssh_cmd.proxy_argv(target_session, forwarded_identity, no_create=True)
        block = ssh_config.render_block(host, argv, identities)
    except ValueError as e:
        typer.echo(f"[colab] {e}", err=True)
        return 2
    path = Path(os.path.expanduser("~/.ssh/config"))
    try:
        wrote = ssh_config.update(path, host, block)
    except ssh_config.ConflictError as e:
        typer.echo(f"[colab] {path}: {e}", err=True)
        return 2
    except OSError as e:
        typer.echo(
            f"[colab] could not update {path}: {e.strerror or e}. Add this block "
            "at the top of it yourself:",
            err=True,
        )
        typer.echo("\n".join(block), err=True)
        return 1
    if not wrote:
        typer.echo(f"[colab] Host {host} in {path} is already up to date.")
        return 0
    if _stored_session_exists(target_session):
        status = f"It connects to the existing session {target_session}."
    else:
        status = (
            f"It connects to session {target_session}; create it with "
            f"`{ssh_cmd.new_command(target_session)}` (uses compute units)."
        )
    typer.echo(
        f"[colab] Wrote Host {host} to {path}. {status} "
        "The host never creates a runtime."
    )
    return 0
