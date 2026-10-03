"""Bridges retained interactive commands to controller-owned session safety."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator

from better_colab.durable_commands import _client_from_cli_state


@contextlib.contextmanager
def compatibility_session_lease(
    name: str,
    *,
    endpoint: str | None = None,
    reconnect: bool = True,
) -> Iterator[None]:
    """Temporarily hand a controller-owned kernel to legacy code when known."""
    with _client_from_cli_state() as client:
        if endpoint is None:
            try:
                lease_name = client._session_connection(name).name
            except Exception as error:
                from better_colab.errors import BetterColabError

                if (
                    not isinstance(error, BetterColabError)
                    or error.error.code != "SESSION_NOT_FOUND"
                ):
                    raise
                lease_name = None
        else:
            lease_name = client._lookup_endpoint(endpoint)
        if lease_name is None:
            yield
            return
        with client.session_lease(lease_name, reconnect=reconnect):
            yield
