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

from types import SimpleNamespace

import jupyter_kernel_client
import pytest
import requests
from typer.testing import CliRunner

from colab_cli.cli import app
from colab_cli.runtime import ColabRuntime

runner = CliRunner()


@pytest.fixture
def account(mock_common_state):
    def assignment(endpoint):
        return SimpleNamespace(
            endpoint=endpoint,
            runtime_proxy_info=SimpleNamespace(
                url=f"https://{endpoint}.example.com/", token=f"private-{endpoint}"
            ),
        )

    mock_common_state.client.list_assignments.return_value = [
        assignment("vm-other"),
        assignment("vm"),
    ]
    yield mock_common_state
    mock_common_state.client.assign.assert_not_called()
    mock_common_state.client.unassign.assert_not_called()
    mock_common_state.resolve_session.assert_not_called()
    mock_common_state.store.add.assert_not_called()
    mock_common_state.history.log_event.assert_not_called()
    mock_common_state.prune_session.assert_not_called()


@pytest.fixture
def kernel(mocker):
    mocker.patch("colab_cli.commands.execution.ColabRuntime", ColabRuntime)
    get = mocker.patch("requests.get")
    get.return_value.status_code = 200
    get.return_value.json.return_value = [{"id": "abc", "execution_state": "idle"}]
    return get


@pytest.fixture
def socket(mocker):
    return mocker.patch("jupyter_kernel_client.wsclient.KernelWebSocketClient")


def invoke(*args):
    return runner.invoke(app, ["exec", "--endpoint", "vm", *args], input="print(42)")


def test_existing_kernel(account, kernel, socket):
    ws = socket.return_value
    ws.execute.return_value = "our-id"

    def message(kind, parent="our-id", **content):
        return {
            "header": {"msg_type": kind},
            "parent_header": {"msg_id": parent},
            "msg_type": kind,
            "content": content,
        }

    ws.get_iopub_msg.side_effect = [
        message("stream", "other", text="unrelated", name="stdout"),
        message("stream", text="42\n", name="stdout"),
        message("status", execution_state="idle"),
    ]
    ws.get_shell_msg.return_value = message("execute_reply", status="ok")
    result = invoke()
    assert result.exit_code == 0, (result.output, result.exception)
    assert "42" in result.output and "unrelated" not in result.output
    assert (
        socket.call_args.kwargs["subprotocol"]
        == jupyter_kernel_client.JupyterSubprotocol.DEFAULT
    )
    assert kernel.call_args.args[0] == "https://vm.example.com/api/kernels"
    assert kernel.call_args.kwargs["allow_redirects"] is False
    assert (
        socket.call_args.kwargs["endpoint"]
        == "wss://vm.example.com/api/kernels/abc/channels"
    )
    assert (
        socket.call_args.kwargs["headers"]["X-Colab-Runtime-Proxy-Token"]
        == "private-vm"
    )
    ws.execute.assert_called_once_with(
        "print(42)", allow_stdin=False, store_history=False, stop_on_error=False
    )
    ws.stop_channels.assert_called_once()


def test_conflicting_flags(account):
    result = invoke("-s", "s1")
    assert result.exit_code != 0
    assert "mutually exclusive" in result.output
    account.client.list_assignments.assert_not_called()


@pytest.mark.parametrize("endpoint", ["", "vm-", "other", "missing"])
def test_exact_match_required(account, kernel, endpoint):
    result = runner.invoke(app, ["ls", "--endpoint", endpoint])
    assert result.exit_code != 0
    assert "colab sessions" in result.output
    kernel.assert_not_called()


@pytest.mark.parametrize(
    "kernels",
    [
        [],
        [{"id": "abc", "execution_state": "busy"}],
        [
            {"id": "a", "execution_state": "idle"},
            {"id": "b", "execution_state": "idle"},
        ],
        [{"id": "../bad", "execution_state": "idle"}],
    ],
)
def test_refuse_unavailable_kernel(account, kernel, socket, kernels):
    kernel.return_value.json.return_value = kernels
    result = invoke()
    assert result.exit_code == 1
    assert "idle kernel" in result.output
    socket.assert_not_called()


def test_transport_error_redacted(account, kernel, socket):
    kernel.side_effect = requests.Timeout("private-vm")
    result = invoke()
    assert result.exit_code == 1
    assert "kernel" in result.output and "private-vm" not in result.output
    socket.assert_not_called()


def test_no_fallback_or_replay(account, kernel, socket):
    ws = socket.return_value
    ws.connection_ready.is_set.return_value = False
    result = invoke()
    assert result.exit_code == 1
    assert "connect" in result.output.lower()
    ws.execute.assert_not_called()
    ws.stop_channels.assert_called_once()


@pytest.mark.parametrize("command", ["ls", "upload", "download"])
def test_file_access(account, mocker, tmp_path, command):
    contents = mocker.patch("colab_cli.commands.files.ContentsClient")
    contents.return_value.list_dir.return_value = {"type": "directory", "content": []}
    path = tmp_path / "sample.txt"
    args = [command, "--endpoint", "vm"]
    if command == "upload":
        path.write_text("test")
        args.extend([str(path), "content/test"])
    if command == "download":
        args.extend(["content/test", str(path)])
    result = runner.invoke(app, args)
    assert result.exit_code == 0, (result.output, result.exception)
    assert contents.call_args.args[0].token == "private-vm"
    op = "list_dir" if command == "ls" else command
    getattr(contents.return_value, op).assert_called_once()


@pytest.mark.parametrize("kernels", [[{"id": 123, "execution_state": "idle"}], None])
def test_invalid_model(account, kernel, socket, kernels):
    kernel.return_value.json.return_value = kernels
    result = invoke()
    assert result.exit_code == 1 and "idle kernel" in result.output
    socket.assert_not_called()


def test_redirect_refused(account, kernel, socket):
    kernel.return_value.status_code = 302
    result = invoke()
    assert result.exit_code == 1 and "302" in result.output
    socket.assert_not_called()


def test_invalid_proxy(account, kernel):
    account.client.list_assignments.return_value[
        1
    ].runtime_proxy_info.url = "http://invalid.example"
    result = invoke()
    assert result.exit_code == 1 and "proxy" in result.output
    kernel.assert_not_called()


def test_disconnect_after_send(account, kernel, socket):
    ws = socket.return_value
    ws.connection_ready.is_set.side_effect = [True, False]
    result = invoke()
    assert result.exit_code == 1 and "check the notebook" in result.output.lower()
    ws.execute.assert_called_once()
    ws.stop_channels.assert_called_once()
