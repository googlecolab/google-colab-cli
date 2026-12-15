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

"""Resolves ``colab ssh --attach`` to a runtime opened elsewhere."""

import re
from types import MappingProxyType
from urllib.parse import urlparse

from google.auth.transport.requests import Request
import typer

from colab_cli.auth import token_info
from colab_cli.client import Client, ListedAssignment, Prod
from colab_cli.state import SessionState, cli_command, hidden_note, shown

_ENDPOINT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_UNNAMED_ACCOUNT = "the account this CLI uses (see `colab whoami`)"
_HANDSHAKE_ADVICE = MappingProxyType(
    {
        401: (
            "Authentication failed (HTTP 401): the runtime refused its proxy "
            "token. Run `colab status` to refresh saved tokens from your runtime "
            "list, then connect again. If it still fails, the runtime may have "
            "restarted or been reassigned; reconnect it in the notebook, then "
            "connect again."
        ),
        404: (
            "Endpoint not found (HTTP 404): this runtime has no /colab/ssh "
            "endpoint, so it cannot be attached. Either it is on a past runtime "
            "version, SSH is not enabled for it, or the runtime disconnected. "
            "Check the notebook's runtime, or use another runtime."
        ),
        429: (
            "Already-active SSH session (HTTP 429): another `colab ssh` is "
            "connected to this runtime. Disconnect it and retry."
        ),
        502: (
            "Bad gateway (HTTP 502): the runtime's SSH server did not answer. "
            "Try again in a moment."
        ),
    }
)


def handshake_advice(
    status: int | None,
    session: SessionState | None,
    *,
    limit: int | None = None,
) -> str | None:
    """Returns handshake failure advice for an attached session, or None.

    Args:
      status: HTTP status code returned by the SSH handshake, or None.
      session: Session record used for the handshake, or None.
      limit: Optional maximum concurrent SSH sessions allowed on the runtime.

    Returns:
      An actionable advice string when ``session`` is attached and ``status``
      has a matching message, or None otherwise.
    """
    if session is None or session.attached is not True or status is None:
        return None
    if status == 429 and limit is not None:
        return (
            f"SSH session limit reached (HTTP 429): {limit} of {limit} SSH "
            "sessions in use on this runtime. Close another `colab ssh` or "
            "IDE connection to it and retry. The limit depends on your Colab "
            "plan."
        )
    return _HANDSHAKE_ADVICE.get(status)


def _fail(message: str, code: int = 1) -> typer.Exit:
    typer.echo(f"[colab] Error: {message}", err=True)
    return typer.Exit(code=code)


def _account(client: Client) -> str:
    """Names the CLI's account for a user-facing message, best effort."""
    try:
        credentials = client.session.credentials
        if not credentials.valid:
            credentials.refresh(Request())
        email = token_info(credentials.token)["email"]
    except Exception:
        return _UNNAMED_ACCOUNT
    if not isinstance(email, str) or not email.strip() or not email.isprintable():
        return _UNNAMED_ACCOUNT
    return f"the account {email}"


def no_runtime_message(client: Client | None, endpoint: str | None = None) -> str:
    """Returns the message for an empty listing, or one without ``endpoint``.

    Args:
      client: Authenticated Colab client used for the listing, or None.
      endpoint: Optional runtime endpoint identifier that was not found.

    Returns:
      A user-facing message describing the account, Colab site, and missing
      runtime or empty listing.
    """
    what = f"runtime '{endpoint}'" if endpoint else "runtimes"
    if client is None:
        account, domain = _UNNAMED_ACCOUNT, Prod().domain
    else:
        account, domain = _account(client), client.colab_domain
    message = (
        f"No {what} found for {account} on {urlparse(domain).hostname}. "
        "Sandbox, local and custom GCE runtimes are not listed."
    )
    if endpoint:
        message += (
            " Open the runtime with that account on that site, or check the "
            "endpoint id."
        )
    return message


def _list_runtimes(client: Client) -> list[ListedAssignment]:
    try:
        return client.list_assignments()
    except Exception as e:  # Its text can carry response bodies; name only.
        kind = type(e).__name__
        raise _fail(f"could not list your runtimes ({kind}).") from None


def refuse_listed_name(name: str) -> None:
    """Exits when `name` is one of this account's runtimes.

    `colab ssh --proxy-mode -s NAME` creates a runtime when no session is
    named NAME. A NAME the listing holds is a runtime opened elsewhere, such
    as a notebook's whose attached record is gone, so it is refused instead
    of creating a second runtime under its name.

    Args:
      name: The -s name that would be created.

    Raises:
      typer.Exit: Code 1 when the listing holds `name` or fails.
    """
    from colab_cli.common import state

    if any(a.endpoint == name for a in _list_runtimes(state.client)):
        attach = cli_command("ssh --proxy-mode", name, option="--attach")
        note = hidden_note(name)
        msg = f"'{shown(name)}' is one of your runtimes; use {attach}.{note}"
        raise _fail(msg)


def check_options(
    *,
    session: str | None,
    gpu: str | None,
    tpu: str | None,
    high_mem: bool,
    rm: bool,
    force: bool = False,
) -> None:
    """Refuses ``colab ssh`` options that ``--attach`` cannot honor.

    Args:
      session: Session name passed via ``-s/--session``.
      gpu: GPU accelerator passed via ``--gpu``.
      tpu: TPU accelerator passed via ``--tpu``.
      high_mem: Whether ``--high-mem`` was passed.
      rm: Whether ``--rm`` was passed; emits a warning without exiting.
      force: Whether ``--force`` was passed.

    Raises:
      typer.Exit: Code 2 when any of ``session``, ``gpu``, or ``tpu`` is not
        None, or either of ``high_mem`` or ``force`` is truthy.
    """
    if session is not None or gpu is not None or tpu is not None or high_mem or force:
        typer.echo(
            "[colab] --attach names the runtime itself; it takes no -s, "
            "--gpu, --tpu, --high-mem or --force.",
            err=True,
        )
        raise typer.Exit(code=2)
    if rm:
        typer.echo(
            "[colab] --rm ignored with --attach: it never stops a runtime.",
            err=True,
        )


def refuse_force_on_attached(session: SessionState) -> None:
    """Exits with code 2 when ``--force`` targets an attached session.

    Args:
      session: Session record targeted by the command.

    Raises:
      typer.Exit: Code 2 when ``session.attached`` is True.
    """
    if session.attached is True:
        typer.echo(
            "[colab] --force cannot be used on an attached session: the CLI "
            "does not run code on its kernel.",
            err=True,
        )
        raise typer.Exit(code=2)


def listed_session(endpoint: str) -> SessionState:
    """Returns an unsaved attached record for a listed runtime.

    Args:
      endpoint: The runtime endpoint identifier from the account's listing.

    Returns:
      An unsaved attached ``SessionState`` carrying the listed proxy URL,
      token, accelerator, variant and machine shape.

    Raises:
      AttachConflictError: If ``endpoint`` clashes with a stored CLI or
        attached session.
      StoreFileError: If the session store file is unsafe, unreadable, or
        damaged.
      typer.Exit: Code 2 for a malformed endpoint; code 1 when listing
        runtimes fails or the listing does not hold ``endpoint``.
    """
    from colab_cli.common import state

    if not _ENDPOINT_RE.fullmatch(endpoint):
        raise _fail(f"invalid endpoint {endpoint!r}.", code=2)
    name = state.store.check_attach(endpoint)
    client = state.client
    listed = _list_runtimes(client)
    match = next((a for a in listed if a.endpoint == endpoint), None)
    if match is None:
        raise _fail(no_runtime_message(client, endpoint))
    info = match.runtime_proxy_info
    return SessionState(
        name=name,
        endpoint=endpoint,
        token=info.token,
        url=info.url,
        token_expires_at=info.expires_at(),
        accelerator=match.accelerator.value,
        variant=match.variant.name,
        machine_shape=match.machine_shape.name,
        attached=True,
    )
