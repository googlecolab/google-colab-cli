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

"""Maps a failed ``/colab/ssh`` WebSocket upgrade to an actionable message."""

import json
from typing import Optional

_MAX_SSH_SESSIONS = 5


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


def explain_handshake_failure(status: Optional[int], body: bytes) -> str:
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
