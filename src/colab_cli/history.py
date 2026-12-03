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

from colab_cli.state import make_private, private_opener

SESSION_CREATED = "session_created"
SESSION_TERMINATED = "session_terminated"
PRUNED = "pruned"
USER_REQUESTED = "user_requested"
SSH_AUTO_CREATE = "ssh_auto_create"
SSH_UPGRADED = "ssh_upgraded"
_LIFECYCLE = (SESSION_CREATED, SESSION_TERMINATED)


def _event_time(event: Dict[str, Any]) -> Optional[datetime.datetime]:
    """Returns an event's timestamp in UTC, or None if it is missing or bad."""
    try:
        when = datetime.datetime.fromisoformat(event["timestamp"])
    except (KeyError, TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.timezone.utc)
    return when


class HistoryLogger:
    def __init__(self, log_dir: str = "~/.config/colab-cli/history"):
        self.log_dir = os.path.expanduser(log_dir)
        os.makedirs(self.log_dir, mode=0o700, exist_ok=True)
        for session_name in self.list_sessions():
            make_private(self._get_log_path(session_name))

    def _get_log_path(self, session_name: str) -> str:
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
        event = {
            "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "event_type": event_type,
            **data,
        }
        with open(log_path, "a", encoding="utf-8", opener=private_opener) as f:
            f.write(json.dumps(event) + "\n")

    def list_sessions(self) -> List[str]:
        if not os.path.exists(self.log_dir):
            return []
        return [f[:-6] for f in os.listdir(self.log_dir) if f.endswith(".jsonl")]

    def get_history(self, session_name: str) -> List[Dict[str, Any]]:
        log_path = self._get_log_path(session_name)
        if not os.path.exists(log_path):
            return []

        history = []
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(event, dict):
                    history.append(event)
        return history

    def last_termination_reason(self, session_name: str) -> Optional[str]:
        """Returns why the session ended, if its last lifecycle event ended it.

        Returns None when the last ``session_created`` or ``session_terminated``
        event is a creation, or when there is none.
        """
        lifecycle = [
            e
            for e in self.get_history(session_name)
            if e.get("event_type") in _LIFECYCLE
        ]
        if lifecycle and lifecycle[-1]["event_type"] == SESSION_TERMINATED:
            return lifecycle[-1].get("reason")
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
            when = _event_time(event) if kind == SSH_AUTO_CREATE else None
            if when is not None:
                times.append(when)
                upgraded = False
            elif kind == SSH_UPGRADED:
                upgraded = True
            elif kind == SESSION_TERMINATED and upgraded:
                if event.get("reason") == USER_REQUESTED:
                    times = []
        return times
