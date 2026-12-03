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


def _config_argv(session: str, identity: Optional[str]) -> list[str]:
    """Builds the ProxyCommand argv that ``--config`` writes into a Host block.

    Passes no ``--colab-internal-mode``, so the child reports the default
    ``proxy`` mode. Global ``--auth`` and ``--config`` come from
    ``ssh.cli_argv_prefix()`` because the ProxyCommand starts a fresh CLI.
    """
    from colab_cli.commands import ssh as ssh_cmd

    argv = ssh_cmd.cli_argv_prefix()
    argv.extend(["ssh", "--proxy-mode", "--no-create", "-s", session])
    if identity:
        argv.extend(["--identity", ssh_cmd.ssh_path_arg(identity)])
    return argv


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
    except (OSError, ValueError):
        return False
    return isinstance(sessions, dict) and name in sessions


def _resolve_explicit_host_key(identity: str) -> str:
    if not identity:
        raise ValueError("--identity : file not found.")
    expanded = os.path.abspath(os.path.expanduser(identity))
    priv_path = expanded.removesuffix(".pub")
    if os.path.isfile(expanded):
        if expanded.endswith(".pub") and os.path.isfile(priv_path):
            return priv_path
        return expanded
    pub_path = f"{expanded}.pub"
    if not expanded.endswith(".pub") and os.path.isfile(pub_path):
        return pub_path
    raise ValueError(f"--identity {expanded}: file not found.")


def _resolve_host_key_file(
    identity: Optional[str],
) -> tuple[Optional[str], Optional[str]]:
    """Resolves the ``--identity`` option and ``IdentityFile`` for ``--config``.

    Args:
      identity: The ``--identity`` value passed to ``colab ssh --config``, or
        None to use the default key resolution.

    Returns:
      An ``(identity, key_file)`` pair where ``identity`` is forwarded to the
      ProxyCommand argv and ``key_file`` is pinned as ``IdentityFile``.

    Raises:
      ValueError: If an explicit ``identity`` file cannot be found.
    """
    key_file = None
    if identity is None:
        from colab_cli.commands import ssh as ssh_cmd

        default = ssh_cmd.resolve_default_identity()
        colab_key = os.path.expanduser(ssh_cmd.COLAB_KEY)
        if default == colab_key:
            identity = default
        elif default is None:
            key_file = os.path.abspath(colab_key)
    if identity is not None:
        key_file = _resolve_explicit_host_key(identity)
        identity = os.path.abspath(os.path.expanduser(identity))
    return identity, key_file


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
    cmd: Optional[list[str]],
) -> int:
    """Writes the ``--config`` Host block and returns the exit code.

    Never creates, resolves or connects to a runtime, and never generates a
    key. Without ``identity`` it pins ``~/.ssh/colab_cli_ed25519`` when that
    is the key ``colab ssh`` would pick, and names it as the IdentityFile when
    there is no key yet, since the first connect's ProxyCommand creates it and
    ssh reads a config IdentityFile only at authentication. An agent-backed
    default key is left to ssh.

    Args:
      host: The Host alias to write.
      session: The session the host connects to; defaults to ``host``.
      identity: A private key to pin, or None for the default described above.
      gpu: Refused, since the host never creates a runtime.
      tpu: Refused, like ``gpu``.
      high_mem: Refused, like ``gpu``.
      proxy_mode: Refused.
      rm: Refused.
      cmd: The ``-- CMD`` words, if any; refused.

    Returns:
      0 if the block was written or was already current, 1 if the file could
      not be written and the block was printed instead, 2 for invalid
      arguments or a conflict with user content.
    """
    session = session or host
    for flag, value in (("--config", host), ("-s", session)):
        if not ssh_config.is_valid_host(value):
            typer.echo(
                f"[colab] {flag} takes a plain alias such as colab, not {value!r}.",
                err=True,
            )
            return 2
    for flag, given in (
        ("--proxy-mode", proxy_mode),
        ("--rm", rm),
        ("-- CMD", bool(cmd)),
    ):
        if given:
            typer.echo(f"[colab] --config cannot be used with {flag}.", err=True)
            return 2
    if gpu or tpu or high_mem:
        typer.echo(
            "[colab] --gpu/--tpu/--high-mem apply when creating a runtime: "
            f"create it with `colab new -s {session} --gpu ...`, then run "
            "--config.",
            err=True,
        )
        return 2
    try:
        identity, key_file = _resolve_host_key_file(identity)
        argv = _config_argv(session, identity)
        block = ssh_config.render_block(host, argv, key_file)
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
            f"[colab] could not write {path}: {e}. Add this block at the top "
            f"of {path} yourself:",
            err=True,
        )
        typer.echo("\n".join(block), err=True)
        return 1
    if not wrote:
        typer.echo(f"[colab] Host {host} in {path} is already up to date.")
        return 0
    if _stored_session_exists(session):
        status = f"It connects to the existing session {session}."
    else:
        status = (
            f"It connects to session {session}; create it with "
            f"`colab new -s {session}` (uses compute units)."
        )
    typer.echo(
        f"[colab] Wrote Host {host} to {path}. {status} "
        "The host never creates a runtime."
    )
    return 0
