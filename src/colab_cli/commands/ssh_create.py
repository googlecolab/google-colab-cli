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

"""Decides whether ``colab ssh --proxy-mode`` may create a missing session."""

from collections.abc import Callable
import datetime
import enum
import os
from typing import Optional

from colab_cli.history import PRUNED, SSH_AUTO_CREATE
import filelock
import typer

AUTO_CREATE_WINDOW_HOURS = 6
_AUTO_CREATE_WINDOW = datetime.timedelta(hours=AUTO_CREATE_WINDOW_HOURS)
_MAX_CLOCK_SKEW = datetime.timedelta(minutes=5)


class CreatePolicy(enum.Enum):
    """What ``--proxy-mode`` does when the ``-s`` session is missing locally.

    ``NEVER`` (``--no-create``) exits instead; ``GUARDED`` (the default)
    creates it unless ``auto_create_refusal`` declines; ``ALWAYS``
    (``--recreate``) creates it.
    """

    NEVER = "never"
    GUARDED = "guarded"
    ALWAYS = "always"


def from_flags(*, proxy_mode: bool, no_create: bool, recreate: bool) -> CreatePolicy:
    """Validates ``--no-create`` and ``--recreate`` and returns the policy.

    Args:
      proxy_mode: Whether ``--proxy-mode`` was given.
      no_create: Whether ``--no-create`` was given.
      recreate: Whether ``--recreate`` was given.

    Returns:
      ``NEVER`` with ``--no-create``, ``ALWAYS`` with ``--recreate``, else
      ``GUARDED``.

    Raises:
      typer.Exit: If either flag is given without ``--proxy-mode``, or both
        are given (exit code 2).
    """
    for flag, given in (("--no-create", no_create), ("--recreate", recreate)):
        if given and not proxy_mode:
            typer.echo(f"[colab] {flag} only applies with --proxy-mode.", err=True)
            raise typer.Exit(code=2)
    if no_create and recreate:
        typer.echo(
            "[colab] --no-create and --recreate cannot be used together.", err=True
        )
        raise typer.Exit(code=2)
    if no_create:
        return CreatePolicy.NEVER
    return CreatePolicy.ALWAYS if recreate else CreatePolicy.GUARDED


def auto_create_refusal(
    name: str, *, now: Optional[datetime.datetime] = None
) -> Optional[str]:
    """Returns why ``--proxy-mode`` should not create ``name``, or None.

    A retrying ssh client would otherwise create a new runtime each time Colab
    ends the session or a create is cut short. Creation is declined when Colab
    pruned the session, or when an auto-create attempt for it started in the
    last 6 hours (ignoring timestamps more than 5 minutes in the future) and
    was not stopped after a connection that stayed open at least a minute.

    Args:
      name: The missing ``-s`` session.
      now: Current UTC time for testing; defaults to ``datetime.now(UTC)``.

    Returns:
      ``"ended on Colab"``, ``"already had an auto-create attempt in the last 6
      hours"``, or None if creating it is allowed.
    """
    from colab_cli.common import state

    if state.history.last_termination_reason(name) == PRUNED:
        return "ended on Colab"
    current = datetime.datetime.now(datetime.timezone.utc) if now is None else now
    cutoff = current - _AUTO_CREATE_WINDOW
    latest = current + _MAX_CLOCK_SKEW
    if any(
        cutoff < when <= latest for when in state.history.uncleared_auto_creates(name)
    ):
        return (
            "already had an auto-create attempt in the last "
            f"{AUTO_CREATE_WINDOW_HOURS} hours"
        )
    return None


def check_creatable(
    name: str,
    policy: CreatePolicy,
    *,
    gpu: Optional[str] = None,
    tpu: Optional[str] = None,
    high_mem: bool = False,
) -> None:
    """Exits 2 unless ``policy`` lets ``--proxy-mode`` create session ``name``.

    Checks the policy and history without logging ``ssh_auto_create`` or
    acquiring the auto-create lock.

    Args:
      name: The missing ``-s`` session.
      policy: The policy from ``from_flags``.
      gpu: Optional GPU flag to include in the suggested ``colab new`` command.
      tpu: Optional TPU flag to include in the suggested ``colab new`` command.
      high_mem: Whether to include ``--high-mem`` in the suggested command.

    Raises:
      typer.Exit: If the policy forbids creating ``name``, history cannot be
        read, or ``name`` is not a valid history key (exit code 2).
    """
    from colab_cli.commands import ssh as ssh_cmd

    cmd = ssh_cmd.new_command(name, gpu=gpu, tpu=tpu, high_mem=high_mem)
    if policy is CreatePolicy.NEVER:
        typer.echo(
            f"[colab] session '{name}' not found; create it with `{cmd}`.",
            err=True,
        )
        raise typer.Exit(code=2)
    if policy is not CreatePolicy.GUARDED:
        return
    try:
        reason = auto_create_refusal(name)
    except (OSError, ValueError) as e:
        detail = e.strerror if isinstance(e, OSError) and e.strerror else str(e)
        typer.echo(
            f"[colab] could not read auto-create history for session {name!r} "
            f"({detail}); not creating a runtime.",
            err=True,
        )
        raise typer.Exit(code=2)
    if reason is not None:
        typer.echo(
            f"[colab] session '{name}' {reason}; not creating a new runtime. "
            f"Create it with `{cmd}` (uses compute units), then "
            "reconnect; --recreate overrides this for one hand-run command.",
            err=True,
        )
        raise typer.Exit(code=2)


def ensure_creatable(
    name: str,
    policy: CreatePolicy,
    *,
    gpu: Optional[str] = None,
    tpu: Optional[str] = None,
    high_mem: bool = False,
    session_exists: Optional[Callable[[str], bool]] = None,
) -> bool:
    """Checks ``policy`` under a lock and logs ``ssh_auto_create`` if allowed.

    When ``policy`` is ``NEVER``, exits 2 without touching the history
    directory or creating a lock file. Otherwise serializes concurrent
    processes through a lock file inside the history directory, re-checks
    ``session_exists`` if provided, verifies ``check_creatable``, and logs
    ``ssh_auto_create`` before releasing the lock.

    Args:
      name: The missing ``-s`` session.
      policy: The policy from ``from_flags``.
      gpu: Optional GPU flag to include in the suggested ``colab new`` command.
      tpu: Optional TPU flag to include in the suggested ``colab new`` command.
      high_mem: Whether to include ``--high-mem`` in the suggested command.
      session_exists: Optional callback re-checked under the lock; if it
        returns True, returns False without logging or creating.

    Returns:
      True if the caller should proceed to create ``name``, False if
      ``session_exists`` reported that another process already created it.

    Raises:
      typer.Exit: If the policy forbids creating ``name`` or history/locking
        fails with ``OSError`` or ``ValueError`` (exit code 2).
    """
    if policy is CreatePolicy.NEVER:
        check_creatable(name, policy, gpu=gpu, tpu=tpu, high_mem=high_mem)
        return False

    from colab_cli.common import state

    try:
        log_dir = state.history.log_dir
        os.makedirs(log_dir, mode=0o700, exist_ok=True)
        with filelock.FileLock(
            os.path.join(log_dir, ".auto-create.lock"),
            mode=0o600,
            is_singleton=False,
        ):
            if session_exists is not None and session_exists(name):
                return False
            check_creatable(name, policy, gpu=gpu, tpu=tpu, high_mem=high_mem)
            state.history.log_event(name, SSH_AUTO_CREATE, {})
    except (OSError, ValueError) as e:
        detail = e.strerror if isinstance(e, OSError) and e.strerror else str(e)
        typer.echo(
            f"[colab] could not record auto-create history for session {name!r} "
            f"({detail}); not creating a runtime.",
            err=True,
        )
        raise typer.Exit(code=2)
    return True
