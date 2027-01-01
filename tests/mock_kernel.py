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

"""A mock of jupyter-kernel-client's websocket client for streaming tests.

MockKernelClient replays a script of kernel messages on a simulated clock, so
tests can cover long runs and long silences without waiting.
"""

import itertools
import queue
import threading
from unittest.mock import MagicMock

from colab_cli import runtime as runtime_module

REQUEST = "req-1"
_msg_ids = itertools.count()


def kernel_message(msg_type, content, parent=REQUEST):
    """A Jupyter message as the websocket client delivers it."""
    return {
        "msg_type": msg_type,
        "header": {"msg_type": msg_type, "msg_id": f"msg-{next(_msg_ids)}"},
        "parent_header": {"msg_id": parent} if parent else {},
        "content": content,
    }


def stdout_message(text, parent=REQUEST):
    return kernel_message("stream", {"name": "stdout", "text": text}, parent)


def status_message(state, parent=REQUEST):
    return kernel_message("status", {"execution_state": state}, parent)


def reply_message(status="ok", parent=REQUEST, **content):
    return kernel_message("execute_reply", {"status": status, **content}, parent)


def input_request_message(prompt="Enter input: ", password=False, parent=REQUEST):
    return kernel_message(
        "input_request", {"prompt": prompt, "password": password}, parent
    )


class _SimulatedEvent:
    """Simulated threading.Event advancing MockKernelClient's clock on wait()."""

    def __init__(self, mock_kc: "MockKernelClient"):
        self._kc = mock_kc
        self._set = False

    def clear(self) -> None:
        self._set = False

    def set(self) -> None:
        self._set = True

    def wait(self, timeout=None) -> bool:
        self._kc.waits.append(timeout)
        assert timeout is not None and timeout > 0, "waits must be bounded"
        if self._set:
            return True
        next_times = [q[0][0] for q in (self._kc.iopub, self._kc.stdin) if q]
        if next_times and min(next_times) <= self._kc.now + timeout:
            self._kc.now = max(self._kc.now, min(next_times))
            return True
        self._kc.now += timeout
        if (
            self._kc.disconnect_at is not None
            and self._kc.now >= self._kc.disconnect_at
        ):
            self._kc.connection_ready.clear()
        return False


class MockKernelClient:
    """The websocket client's methods that ColabRuntime uses, on a simulated clock.

    ``iopub``, ``shell``, and ``stdin`` are lists of (seconds after the request,
    message). By default the shell channel replies when the last iopub message
    arrives. A blocking get_*_msg or event wait call that would wait past the
    next message advances the clock by ``timeout`` and raises queue.Empty, as a
    quiet kernel would. The connection drops when the clock reaches
    ``disconnect_at``.
    """

    def __init__(self, iopub, shell=None, stdin=None, disconnect_at=None):
        self.now = 0.0
        self.iopub = list(iopub)
        self.stdin = list(stdin) if stdin is not None else []
        last = iopub[-1][0] if iopub else 0.0
        self.shell = list(shell if shell is not None else [(last, reply_message())])
        self.disconnect_at = disconnect_at
        self.waits = []
        self.connection_ready = threading.Event()
        self.connection_ready.set()
        self._message_received = _SimulatedEvent(self)

    def execute(self, code, **kwargs):
        self.code, self.execute_kwargs = code, kwargs
        return REQUEST

    def _poll(self, messages):
        if messages and messages[0][0] <= self.now:
            at, msg = messages.pop(0)
            self.now = max(self.now, at)
            return msg
        raise queue.Empty

    def _get(self, messages, timeout):
        if timeout == 0:
            return self._poll(messages)
        self.waits.append(timeout)
        assert timeout is not None and timeout > 0, "waits must be bounded"
        if messages and messages[0][0] <= self.now + timeout:
            at, msg = messages.pop(0)
            self.now = max(self.now, at)
            return msg
        self.now += timeout
        if self.disconnect_at is not None and self.now >= self.disconnect_at:
            self.connection_ready.clear()
        raise queue.Empty

    def get_iopub_msg(self, timeout=None):
        return self._get(self.iopub, timeout)

    def get_stdin_msg(self, timeout=None):
        return self._get(self.stdin, timeout)

    def get_shell_msg(self, timeout=None):
        return self._get(self.shell, timeout)


def connect_runtime(runtime, mock_kc, monkeypatch):
    """Make ``runtime`` use ``mock_kc``, and read its clock from ``mock_kc``.

    Only ``runtime``'s view of ``time.monotonic`` changes; everything else in
    ``time`` stays real.
    """
    monkeypatch.setattr(runtime_module.time, "monotonic", lambda: mock_kc.now)
    runtime._kernel_client = MagicMock()
    runtime._kernel_client._manager.client = mock_kc
