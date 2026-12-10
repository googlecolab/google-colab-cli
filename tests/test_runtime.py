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

from unittest.mock import MagicMock, patch

import jupyter_kernel_client
import pytest
from mock_kernel import (
    MockKernelClient,
    connect_runtime,
    reply_message,
    status_message,
    stdout_message,
)

from colab_cli.runtime import ColabRuntime


def test_colab_runtime_kernel_client():
    if hasattr(jupyter_kernel_client, "ColabKernelClient"):
        target_attr = "ColabKernelClient"
        token_param_name = "proxy_token"
    elif hasattr(jupyter_kernel_client, "KernelClient"):
        target_attr = "KernelClient"
        token_param_name = "token"
    else:
        target_attr = "JupyterKernelClient"
        token_param_name = "token"

    with patch.object(jupyter_kernel_client, target_attr) as mock_kc_cls:
        mock_kc = mock_kc_cls.return_value
        runtime = ColabRuntime("http://url", "token123")

        assert runtime._kernel_client is None

        kc = runtime.kernel_client

        expected_kwargs = {
            "server_url": "http://url",
            token_param_name: "token123",
            "kernel_id": None,
            "client_kwargs": {
                "subprotocol": jupyter_kernel_client.JupyterSubprotocol.DEFAULT,
                "extra_params": {"colab-runtime-proxy-token": "token123"},
            },
            "headers": {
                "X-Colab-Client-Agent": "colab-cli",
                "X-Colab-Runtime-Proxy-Token": "token123",
            },
        }
        mock_kc_cls.assert_called_once_with(**expected_kwargs)
        mock_kc.start.assert_called_once()
        assert kc == mock_kc


def test_colab_runtime_kernel_client_jupyterclient_fallback():
    """PyPI jupyter-kernel-client>=1.0 renamed KernelClient to
    JupyterKernelClient. Runtime must fall back to it instead of raising
    AttributeError (breaks `colab exec` on `uv tool install google-colab-cli`)."""
    import colab_cli.runtime as runtime_mod

    real_colab = getattr(jupyter_kernel_client, "ColabKernelClient", None)
    real_legacy = getattr(jupyter_kernel_client, "KernelClient", None)
    had_colab = hasattr(jupyter_kernel_client, "ColabKernelClient")
    had_legacy = hasattr(jupyter_kernel_client, "KernelClient")

    if had_colab:
        delattr(jupyter_kernel_client, "ColabKernelClient")
    if had_legacy:
        delattr(jupyter_kernel_client, "KernelClient")
    try:
        with patch.object(
            jupyter_kernel_client, "JupyterKernelClient", create=True
        ) as mock_kc_cls:
            mock_kc = mock_kc_cls.return_value
            runtime = ColabRuntime("http://url", "token123")
            kc = runtime.kernel_client
            mock_kc_cls.assert_called_once_with(
                server_url="http://url",
                token="token123",
                kernel_id=None,
                client_kwargs={
                    "subprotocol": jupyter_kernel_client.JupyterSubprotocol.DEFAULT,
                    "extra_params": {"colab-runtime-proxy-token": "token123"},
                },
                headers={
                    "X-Colab-Client-Agent": "colab-cli",
                    "X-Colab-Runtime-Proxy-Token": "token123",
                },
            )
            mock_kc.start.assert_called_once()
            assert kc == mock_kc
    finally:
        if had_colab:
            jupyter_kernel_client.ColabKernelClient = real_colab
        if had_legacy:
            jupyter_kernel_client.KernelClient = real_legacy
        assert runtime_mod  # keep import used for clarity


def test_colab_runtime_execute_code(monkeypatch):
    runtime = ColabRuntime("http://url", "token123")

    # Test empty output without output_hook
    mock_kc = MockKernelClient([(0.1, status_message("idle"))])
    connect_runtime(runtime, mock_kc, monkeypatch)
    assert runtime.execute_code("pass") == []

    # Test normal output without output_hook
    mock_kc = MockKernelClient(
        [(0.1, stdout_message("1\n")), (0.2, status_message("idle"))]
    )
    connect_runtime(runtime, mock_kc, monkeypatch)
    assert runtime.execute_code("print(1)") == [
        {"output_type": "stream", "name": "stdout", "text": "1\n"}
    ]

    # Test error status without error output
    reply = reply_message("error", ename="ValueError", evalue="bad", traceback=[])
    mock_kc = MockKernelClient(
        [(0.1, stdout_message("partial")), (0.2, status_message("idle"))],
        shell=[(0.2, reply)],
    )
    connect_runtime(runtime, mock_kc, monkeypatch)
    outputs = runtime.execute_code("raise ValueError")
    assert len(outputs) == 2
    assert outputs[0] == {"output_type": "stream", "name": "stdout", "text": "partial"}
    assert outputs[1] == {
        "output_type": "error",
        "ename": "ValueError",
        "evalue": "bad",
        "traceback": [],
    }


def test_colab_runtime_execute_code_allow_stdin_default_no_timeout():
    """By default with allow_stdin=True, execute_code should NOT pass a timeout
    (relies on jupyter kernel client default)."""
    runtime = ColabRuntime("http://url", "token123")
    mock_kc = MagicMock()
    runtime._kernel_client = mock_kc

    mock_kc.execute.return_value = {"outputs": []}
    runtime.execute_code("print(1)", allow_stdin=True)

    _, kwargs = mock_kc.execute.call_args
    assert "timeout" not in kwargs


def test_colab_runtime_execute_code_allow_stdin_with_timeout():
    """When a timeout is supplied with allow_stdin=True, it must be forwarded
    to kernel_client.execute."""
    runtime = ColabRuntime("http://url", "token123")
    mock_kc = MagicMock()
    runtime._kernel_client = mock_kc

    mock_kc.execute.return_value = {"outputs": []}
    runtime.execute_code("print(1)", allow_stdin=True, timeout=600)

    _, kwargs = mock_kc.execute.call_args
    assert kwargs.get("timeout") == 600


def test_colab_runtime_execute_code_allow_stdin_with_output_hook_not_implemented():
    """Combining allow_stdin=True and output_hook raises NotImplementedError."""
    runtime = ColabRuntime("http://url", "token123")
    with pytest.raises(NotImplementedError):
        runtime.execute_code(
            "print(1)", output_hook=lambda o: None, allow_stdin=True, timeout=600
        )


@pytest.mark.parametrize("output_hook", [None, lambda o: None])
def test_colab_runtime_streaming_timeout_is_an_idle_limit(monkeypatch, output_hook):
    """Without stdin, execute_code streams through _execute_streaming (with or
    without output_hook), where timeout is the longest silence allowed between
    messages."""
    for silence, finishes in ((599, True), (601, False)):
        runtime = ColabRuntime("http://url", "token123")
        mock_kc = MockKernelClient(
            [(silence, stdout_message("1\n")), (silence + 0.5, status_message("idle"))]
        )
        connect_runtime(runtime, mock_kc, monkeypatch)
        if finishes:
            outputs = runtime.execute_code(
                "print(1)", output_hook=output_hook, timeout=600
            )
            assert outputs[0]["text"] == "1\n"
        else:
            with pytest.raises(TimeoutError):
                runtime.execute_code("print(1)", output_hook=output_hook, timeout=600)


def test_colab_runtime_stop():
    runtime = ColabRuntime("http://url", "token123")
    mock_kc = MagicMock()
    runtime._kernel_client = mock_kc

    runtime.stop()
    mock_kc._manager.client.stop_channels.assert_called_once()


def test_colab_runtime_stop_exception(caplog):
    runtime = ColabRuntime("http://url", "token123")
    mock_kc = MagicMock()
    mock_kc._manager.client.stop_channels.side_effect = Exception("Stop failed")
    runtime._kernel_client = mock_kc

    runtime.stop()  # Should not raise
    assert "Error stopping kernel client" in caplog.text


def test_colab_runtime_stdin_logging():
    mock_history = MagicMock()
    runtime = ColabRuntime(
        "http://url", "token", session_name="test-s", history=mock_history
    )
    mock_kc = MagicMock()
    runtime._kernel_client = mock_kc

    mock_kc.execute.side_effect = lambda code, allow_stdin=False, stdin_hook=None: {
        "outputs": [{"text": stdin_hook("Enter something: ")}]
    }

    with patch("colab_cli.runtime.input", return_value="user input"):
        outputs = runtime.execute_code("code", allow_stdin=True)

    assert outputs == [{"text": "user input"}]
    mock_history.log_event.assert_any_call(
        "test-s", "stdin_request", {"prompt": "Enter something: "}
    )
    mock_history.log_event.assert_any_call(
        "test-s", "input_reply", {"value": "user input"}
    )


def test_colab_runtime_waits_for_slow_cold_ws_handshake(monkeypatch):
    """If start() returns before the cold WebSocket upgrade completes,
    kernel_client waits for connection_ready instead of failing immediately."""
    import threading

    target_attr = (
        "ColabKernelClient"
        if hasattr(jupyter_kernel_client, "ColabKernelClient")
        else (
            "KernelClient"
            if hasattr(jupyter_kernel_client, "KernelClient")
            else "JupyterKernelClient"
        )
    )
    ready_event = threading.Event()

    def delayed_wait(timeout=None):
        ready_event.set()
        return True

    with patch.object(jupyter_kernel_client, target_attr) as mock_kc_cls:
        mock_kc = mock_kc_cls.return_value
        mock_kc._manager.client.connection_ready = MagicMock()
        mock_kc._manager.client.connection_ready.is_set.side_effect = ready_event.is_set
        mock_kc._manager.client.connection_ready.wait.side_effect = delayed_wait

        monkeypatch.setenv("COLAB_CLI_KERNEL_CONNECT_TIMEOUT", "45")
        runtime = ColabRuntime("http://url", "token123")
        kc = runtime.kernel_client

        assert kc == mock_kc
        mock_kc._manager.client.connection_ready.wait.assert_called_once_with(
            timeout=45.0
        )


def test_colab_runtime_ws_handshake_timeout_retries_and_cleans_up(monkeypatch):
    """When the kernel WebSocket never becomes ready, runtime stops the client,
    retries, and raises a retryable ConnectTimeout instead of 'Connection was lost.'"""
    import requests

    target_attr = (
        "ColabKernelClient"
        if hasattr(jupyter_kernel_client, "ColabKernelClient")
        else (
            "KernelClient"
            if hasattr(jupyter_kernel_client, "KernelClient")
            else "JupyterKernelClient"
        )
    )

    with (
        patch.object(jupyter_kernel_client, target_attr) as mock_kc_cls,
        patch("colab_cli.runtime.time.sleep") as mock_sleep,
    ):
        mock_kc = mock_kc_cls.return_value
        mock_kc._manager.client.connection_ready = MagicMock()
        mock_kc._manager.client.connection_ready.is_set.return_value = False
        mock_kc._manager.client.connection_ready.wait.return_value = False

        monkeypatch.setenv("COLAB_CLI_KERNEL_CONNECT_TIMEOUT", "12")
        runtime = ColabRuntime("http://url", "token123")

        with pytest.raises(
            requests.exceptions.ConnectTimeout,
            match=r"Timed out after 12s waiting for kernel WebSocket handshake",
        ):
            _ = runtime.kernel_client

        assert mock_kc_cls.call_count == 3
        assert mock_kc._manager.client.stop_channels.call_count == 3
        assert runtime._kernel_client is None
        assert mock_sleep.call_count == 2


def test_exec_stops_runtime_when_prelude_fails():
    """If the /content prelude fails in exec_command, runtime.stop() must still
    be called so background WebSocket threads do not hang the process on exit."""
    import requests
    from typer.testing import CliRunner

    from colab_cli.cli import app

    runner = CliRunner()
    mock_session = MagicMock()
    mock_session.url = "http://url"
    mock_session.token = "tok"
    mock_session.kernel_id = None
    mock_session.session_id = None

    with (
        patch("colab_cli.common.state.resolve_session", return_value="llm"),
        patch("colab_cli.common.state.get_session", return_value=mock_session),
        patch("colab_cli.commands.execution.ColabRuntime") as mock_rt_cls,
    ):
        mock_rt = mock_rt_cls.return_value
        mock_rt.execute_code.side_effect = requests.exceptions.ConnectTimeout(
            "Timed out waiting for kernel WebSocket handshake"
        )

        result = runner.invoke(app, ["exec", "-s", "llm"], input="print(1)\n")
        assert result.exit_code != 0
        mock_rt.stop.assert_called_once()
