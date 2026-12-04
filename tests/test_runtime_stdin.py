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

"""The stdin hook must answer the kernel's ``input_request``.

``jupyter_kernel_client`` calls ``stdin_hook(request)`` and discards the return
value, so the hook itself has to send the ``input_reply``. Before this suite the
hook returned the typed value without sending anything, and ``colab auth`` hung
forever on its first prompt.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from colab_cli.runtime import ColabRuntime


class FakeChannel:
    """A Jupyter channel whose queued-message state the test controls."""

    def __init__(self, ready=False):
        self.ready = ready

    def msg_ready(self):
        return self.ready


class FakeWsClient:
    """Records the replies that the runtime sends on the stdin channel."""

    def __init__(self, stale=False):
        self.replies = []
        self.stdin_channel = FakeChannel(ready=stale)
        self.shell_channel = FakeChannel()

    def input(self, value):
        self.replies.append(value)


class FakeKernelClient:
    """Calls the runtime's stdin hook with a canned ``input_request``."""

    def __init__(self, request, stale=False):
        self.request = request
        self.ws = FakeWsClient(stale=stale)
        self._manager = SimpleNamespace(client=self.ws)

    def execute(self, code, **kwargs):
        kwargs["stdin_hook"](self.request)
        return {"status": "ok", "outputs": []}


def make_runtime(history=None):
    return ColabRuntime(
        "http://url",
        "token",
        session_name="session",
        history=history,
    )


def test_stdin_hook_shows_the_prompt_and_sends_the_reply(monkeypatch):
    runtime = make_runtime()
    runtime._kernel_client = FakeKernelClient(
        {"content": {"prompt": "Enter code: ", "password": False}}
    )
    prompts = []

    def fake_input(prompt):
        prompts.append(prompt)
        return "4/abc"

    monkeypatch.setattr("builtins.input", fake_input)

    runtime.execute_code("code", allow_stdin=True)

    assert prompts == ["Enter code: "]
    assert runtime._kernel_client.ws.replies == ["4/abc"]


def test_stdin_hook_uses_getpass_for_password_and_redacts_the_history(monkeypatch):
    history = MagicMock()
    runtime = make_runtime(history=history)
    runtime._kernel_client = FakeKernelClient(
        {"content": {"prompt": "Password: ", "password": True}}
    )
    prompts = []

    def fake_getpass(prompt):
        prompts.append(prompt)
        return "s3cret"

    monkeypatch.setattr("getpass.getpass", fake_getpass)
    monkeypatch.setattr(
        "builtins.input", lambda prompt: pytest.fail("input() used for a password")
    )

    runtime.execute_code("code", allow_stdin=True)

    assert prompts == ["Password: "]
    assert runtime._kernel_client.ws.replies == ["s3cret"]
    assert "s3cret" not in str(history.log_event.call_args_list)


def test_stdin_hook_sends_eof_to_unblock_the_kernel(monkeypatch):
    runtime = make_runtime()
    runtime._kernel_client = FakeKernelClient({"content": {"prompt": "Enter: "}})

    def raise_eof(prompt):
        raise EOFError

    monkeypatch.setattr("builtins.input", raise_eof)

    runtime.execute_code("code", allow_stdin=True)

    assert runtime._kernel_client.ws.replies == ["\x04"]


def test_stdin_hook_does_not_reply_after_ctrl_c(monkeypatch):
    runtime = make_runtime()
    runtime._kernel_client = FakeKernelClient({"content": {"prompt": "Enter: "}})

    def raise_interrupt(prompt):
        raise KeyboardInterrupt

    monkeypatch.setattr("builtins.input", raise_interrupt)

    runtime.execute_code("code", allow_stdin=True)

    assert runtime._kernel_client.ws.replies == []


def test_stdin_hook_skips_a_stale_reply(monkeypatch):
    runtime = make_runtime()
    runtime._kernel_client = FakeKernelClient(
        {"content": {"prompt": "Enter: "}}, stale=True
    )
    monkeypatch.setattr("builtins.input", lambda prompt: "late")

    runtime.execute_code("code", allow_stdin=True)

    assert runtime._kernel_client.ws.replies == []


def test_stdin_hook_sends_the_value_returned_by_a_custom_hook(monkeypatch):
    runtime = make_runtime()
    runtime._kernel_client = FakeKernelClient({"content": {"prompt": "Enter: "}})

    runtime.execute_code("code", allow_stdin=True, stdin_hook=lambda request: "typed")

    assert runtime._kernel_client.ws.replies == ["typed"]


def test_stdin_hook_assumes_a_custom_hook_replied_when_it_returns_none():
    runtime = make_runtime()
    runtime._kernel_client = FakeKernelClient({"content": {"prompt": "Enter: "}})

    runtime.execute_code("code", allow_stdin=True, stdin_hook=lambda request: None)

    assert runtime._kernel_client.ws.replies == []


def test_stdin_hook_tolerates_a_missing_content(monkeypatch):
    runtime = make_runtime()
    runtime._kernel_client = FakeKernelClient({"content": None})
    prompts = []
    monkeypatch.setattr(
        "builtins.input", lambda prompt: prompts.append(prompt) or "value"
    )

    runtime.execute_code("code", allow_stdin=True)

    assert prompts == [""]
    assert runtime._kernel_client.ws.replies == ["value"]
