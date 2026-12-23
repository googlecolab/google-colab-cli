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

import datetime
import json
import os
from typing import Any, Dict, List, Optional

from colab_cli.state import DEFAULT_SESSIONS_PATH, make_private, private_opener

DEFAULT_HISTORY_DIR = os.path.join(os.path.dirname(DEFAULT_SESSIONS_PATH), "history")

SESSION_CREATED = "session_created"
SESSION_TERMINATED = "session_terminated"
PRUNED = "pruned"
USER_REQUESTED = "user_requested"
SSH_AUTO_CREATE = "ssh_auto_create"
SSH_UPGRADED = "ssh_upgraded"
_LIFECYCLE = frozenset({SESSION_CREATED, SESSION_TERMINATED})


def _event_time(event: Dict[str, Any]) -> Optional[datetime.datetime]:
    """Returns an event's timestamp in UTC, or None if it is missing or bad."""
    try:
        when = datetime.datetime.fromisoformat(event["timestamp"])
    except (KeyError, TypeError, ValueError):
        return None
    if when.tzinfo is None:
        return when.replace(tzinfo=datetime.timezone.utc)
    return when.astimezone(datetime.timezone.utc)


class HistoryLogger:
    def __init__(
        self,
        log_dir: str = DEFAULT_HISTORY_DIR,
        *,
        tighten_existing: bool = True,
    ):
        self.log_dir = os.path.expanduser(log_dir)
        if tighten_existing:
            os.makedirs(self.log_dir, mode=0o700, exist_ok=True)
            for entry in os.listdir(self.log_dir):
                if entry.endswith(".jsonl"):
                    make_private(os.path.join(self.log_dir, entry))

    def _get_log_path(self, session_name: str) -> str:
        if (
            not session_name
            or session_name in (".", "..")
            or "/" in session_name
            or "\\" in session_name
            or "\x00" in session_name
            or os.path.dirname(session_name)
            or os.path.splitdrive(session_name)[0]
        ):
            raise ValueError(f"invalid session name for history log: {session_name!r}")
        return os.path.join(self.log_dir, f"{session_name}.jsonl")

    def log_event(self, session_name: str, event_type: str, data: Dict[str, Any]):
        """
        Appends a structured event to the session's history file.

        event_types:
          - session_created
          - session_terminated
          - execution (code + outputs)
          - input_requested (stdin prompts/replies)
          - file_operation (ls, rm, upload, download)
          - automation (auth, install, drivemount)
          - ssh_auto_create (logged before `colab ssh --proxy-mode` creates)
          - ssh_upgraded (a `colab ssh --proxy-mode` connection stayed open
            at least a minute)
        """
        log_path = self._get_log_path(session_name)
        os.makedirs(self.log_dir, mode=0o700, exist_ok=True)
        event = {
            "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "event_type": event_type,
            **data,
        }
        with open(log_path, "a+b", opener=private_opener) as f:
            f.seek(0, os.SEEK_END)
            if f.tell() > 0:
                f.seek(-1, os.SEEK_END)
                if f.read(1) != b"\n":
                    f.seek(0, os.SEEK_END)
                    f.write(b"\n")
            f.write((json.dumps(event) + "\n").encode("utf-8"))
        make_private(log_path)

    def list_sessions(self) -> List[str]:
        if not os.path.exists(self.log_dir):
            return []
        return [f[:-6] for f in os.listdir(self.log_dir) if f.endswith(".jsonl")]

    def get_history(self, session_name: str) -> List[Dict[str, Any]]:
        """Returns parsed JSON-object events for ``session_name``.

        Lines that are not valid UTF-8, not valid JSON, or not JSON objects are
        skipped.
        """
        log_path = self._get_log_path(session_name)
        if not os.path.exists(log_path):
            return []

        history = []
        with open(log_path, "rb") as f:
            for line in f:
                try:
                    event = json.loads(line)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if isinstance(event, dict):
                    history.append(event)
        return history

    def last_termination_reason(self, session_name: str) -> Optional[str]:
        """Returns why the session ended, if its last lifecycle event ended it.

        Returns None when the last ``session_created`` or ``session_terminated``
        event is a creation, when there is none, or when it has no string
        ``reason``.
        """
        for event in reversed(self.get_history(session_name)):
            kind = event.get("event_type")
            if kind in _LIFECYCLE:
                if kind != SESSION_TERMINATED:
                    return None
                reason = event.get("reason")
                return reason if isinstance(reason, str) else None
        return None

    def uncleared_auto_creates(self, session_name: str) -> List[datetime.datetime]:
        """Returns the times of ``ssh_auto_create`` events not yet cleared.

        A ``session_terminated`` with reason ``user_requested`` (``colab stop``
        or a ``--rm`` disconnect) clears them only after an ``ssh_upgraded``
        logged since the last auto-create, so a host whose connections never
        last cannot re-create a runtime on every retry. Unreadable
        timestamps are skipped.
        """
        times: List[datetime.datetime] = []
        upgraded = False
        for event in self.get_history(session_name):
            kind = event.get("event_type")
            if kind == SSH_AUTO_CREATE:
                upgraded = False
                when = _event_time(event)
                if when is not None:
                    times.append(when)
            elif kind == SSH_UPGRADED:
                upgraded = True
            elif (
                kind == SESSION_TERMINATED
                and upgraded
                and event.get("reason") == USER_REQUESTED
            ):
                times = []
                upgraded = False
        return times
