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

import datetime
import enum
from typing import Optional

from colab_cli.history import PRUNED, SSH_AUTO_CREATE
import typer

AUTO_CREATE_WINDOW_HOURS = 6
_AUTO_CREATE_WINDOW = datetime.timedelta(hours=AUTO_CREATE_WINDOW_HOURS)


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


def auto_create_refusal(name: str) -> Optional[str]:
    """Returns why hand-run ``--proxy-mode`` should not create ``name``, or None.

    A retrying ssh client would otherwise create a new runtime each time Colab
    ends the session or a create is cut short. Creation is declined when Colab
    pruned the session, or when an auto-create of it started in the last 6
    hours and was not stopped after a connection that stayed open at least a
    minute.

    Args:
      name: The missing ``-s`` session.

    Returns:
      ``"ended on Colab"``, ``"was auto-created in the last 6 hours"``, or None
      if creating it is allowed.
    """
    from colab_cli.common import state

    if state.history.last_termination_reason(name) == PRUNED:
        return "ended on Colab"
    cutoff = datetime.datetime.now(datetime.timezone.utc) - _AUTO_CREATE_WINDOW
    if any(when > cutoff for when in state.history.uncleared_auto_creates(name)):
        return f"was auto-created in the last {AUTO_CREATE_WINDOW_HOURS} hours"
    return None


def ensure_creatable(name: str, policy: CreatePolicy) -> None:
    """Exits 2 unless ``policy`` lets ``--proxy-mode`` create session ``name``.

    When creation goes ahead, it logs an ``ssh_auto_create`` intent record
    first, so a create that is cut short still counts.

    Args:
      name: The missing ``-s`` session.
      policy: The policy from ``from_flags``.

    Raises:
      typer.Exit: If the policy forbids creating ``name`` (exit code 2).
    """
    if policy is CreatePolicy.NEVER:
        typer.echo(
            f"[colab] session '{name}' not found; create it with "
            f"`colab new -s {name}`.",
            err=True,
        )
        raise typer.Exit(code=2)
    reason = auto_create_refusal(name) if policy is CreatePolicy.GUARDED else None
    if reason:
        typer.echo(
            f"[colab] session '{name}' {reason}; not creating a new runtime. "
            f"Create it with `colab new -s {name}` (uses compute units), then "
            "reconnect; --recreate overrides this for one hand-run command.",
            err=True,
        )
        raise typer.Exit(code=2)
    from colab_cli.common import state

    state.history.log_event(name, SSH_AUTO_CREATE, {})
