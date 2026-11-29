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

from unittest.mock import MagicMock, patch, ANY

import pytest
from typer.testing import CliRunner

from colab_cli.cli import app

runner = CliRunner()


@pytest.fixture
def mock_store(mock_common_state):
    return mock_common_state.store


@pytest.fixture
def mock_runtime_class(mocker):
    # Patch it in the command module where it's used
    return mocker.patch("colab_cli.commands.execution.ColabRuntime")


def test_cli_exec_file(mock_store, mock_runtime_class, mock_common_state, tmp_path):
    mock_session = MagicMock()
    mock_session.url = "http://url"
    mock_session.token = "token123"
    mock_session.name = "s1"
    mock_session.kernel_id = None
    mock_session.session_id = None
    mock_store.get.return_value = mock_session

    mock_common_state.resolve_session.return_value = "s1"
    mock_runtime = mock_runtime_class.return_value
    mock_runtime.execute_code.return_value = [{"text": "hello\n"}]

    script = tmp_path / "script.py"
    script.write_text("print('hello')")

    result = runner.invoke(app, ["exec", "-s", "s1", "-f", str(script)])
    assert result.exit_code == 0
    assert mock_session.last_execution[0] == str(script)
    assert mock_session.last_execution[1] is None
    assert mock_session.last_execution[2] is not None
    mock_store.add.assert_called_with(mock_session)
    mock_runtime.execute_code.assert_any_call(
        "import os, warnings; "
        "warnings.filterwarnings('ignore', message='To exit: use'); "
        "os.makedirs('/content', exist_ok=True); os.chdir('/content')"
    )
    mock_runtime.execute_code.assert_any_call(
        "print('hello')", output_hook=ANY, timeout=30.0
    )


def test_cli_exec_stdin(mock_store, mock_runtime_class, mock_common_state):
    mock_session = MagicMock()
    mock_session.name = "s1"
    mock_session.url = "http://url"
    mock_session.token = "token"
    mock_session.kernel_id = None
    mock_session.session_id = None
    mock_store.get.return_value = mock_session

    mock_common_state.resolve_session.return_value = "s1"
    mock_runtime = mock_runtime_class.return_value
    mock_runtime.execute_code.return_value = [{"data": {"text/plain": "42"}}]

    result = runner.invoke(app, ["exec", "-s", "s1"], input="print(42)")
    assert result.exit_code == 0
    assert mock_session.last_execution[0] == "stdin"
    assert mock_session.last_execution[1] is None
    assert mock_session.last_execution[2] is not None
    mock_store.add.assert_called_with(mock_session)
    mock_runtime.execute_code.assert_any_call(
        "print(42)", output_hook=ANY, timeout=30.0
    )


def test_cli_exec_stdin_forwards_shell_escape(
    mock_store, mock_runtime_class, mock_common_state
):
    mock_session = MagicMock()
    mock_session.name = "s1"
    mock_session.kernel_id = None
    mock_session.session_id = None
    mock_store.get.return_value = mock_session

    mock_common_state.resolve_session.return_value = "s1"
    mock_runtime = mock_runtime_class.return_value
    mock_runtime.execute_code.return_value = []

    result = runner.invoke(app, ["exec", "-s", "s1"], input="!echo hi")
    assert result.exit_code == 0
    mock_runtime.execute_code.assert_any_call("!echo hi", output_hook=ANY, timeout=30.0)


def test_cli_exec_env_injects_prelude(
    mock_store, mock_runtime_class, mock_common_state
):
    mock_session = MagicMock()
    mock_session.name = "s1"
    mock_session.url = "http://url"
    mock_session.token = "token"
    mock_session.kernel_id = None
    mock_session.session_id = None
    mock_store.get.return_value = mock_session

    mock_common_state.resolve_session.return_value = "s1"
    mock_runtime = mock_runtime_class.return_value
    mock_runtime.execute_code.return_value = []

    code = "import os\nprint(os.environ.get('HF_TOKEN'))"
    result = runner.invoke(
        app, ["exec", "-s", "s1", "--env", "HF_TOKEN=abc"], input=code
    )

    assert result.exit_code == 0, result.output
    expected = "import os\nos.environ['HF_TOKEN'] = 'abc'\n" + code
    mock_runtime.execute_code.assert_any_call(expected, output_hook=ANY, timeout=30.0)


def test_cli_exec_env_flags_accumulate_and_split_on_first_equals(
    mock_store, mock_runtime_class, mock_common_state
):
    mock_session = MagicMock()
    mock_session.name = "s1"
    mock_session.url = "http://url"
    mock_session.token = "token"
    mock_session.kernel_id = None
    mock_session.session_id = None
    mock_store.get.return_value = mock_session

    mock_common_state.resolve_session.return_value = "s1"
    mock_runtime = mock_runtime_class.return_value
    mock_runtime.execute_code.return_value = []

    result = runner.invoke(
        app,
        ["exec", "-s", "s1", "--env", "HF_TOKEN=abc", "--env", "B64=a=b=c"],
        input="print('ok')",
    )

    assert result.exit_code == 0, result.output
    expected = (
        "import os\n"
        "os.environ['HF_TOKEN'] = 'abc'\n"
        "os.environ['B64'] = 'a=b=c'\n"
        "print('ok')"
    )
    mock_runtime.execute_code.assert_any_call(expected, output_hook=ANY, timeout=30.0)


def test_cli_exec_env_escapes_tricky_literals(
    mock_store, mock_runtime_class, mock_common_state
):
    mock_session = MagicMock()
    mock_session.name = "s1"
    mock_session.url = "http://url"
    mock_session.token = "token"
    mock_session.kernel_id = None
    mock_session.session_id = None
    mock_store.get.return_value = mock_session

    mock_common_state.resolve_session.return_value = "s1"
    mock_runtime = mock_runtime_class.return_value
    mock_runtime.execute_code.return_value = []

    value = "quote'back\\slash=µ"
    result = runner.invoke(
        app, ["exec", "-s", "s1", "--env", f"TRICKY={value}"], input="print('ok')"
    )

    assert result.exit_code == 0, result.output
    expected = f"import os\nos.environ['TRICKY'] = {value!r}\nprint('ok')"
    mock_runtime.execute_code.assert_any_call(expected, output_hook=ANY, timeout=30.0)


def test_cli_exec_malformed_env_errors_before_session_resolution(
    mock_runtime_class, mock_common_state
):
    result = runner.invoke(
        app, ["exec", "-s", "s1", "--env", "HF_TOKEN"], input="print('ok')"
    )

    assert result.exit_code != 0
    assert "Expected KEY=VALUE" in result.output
    mock_common_state.resolve_session.assert_not_called()
    mock_runtime_class.assert_not_called()


def test_cli_exec_not_found(mock_common_state):
    # Case where resolve_session fails
    mock_common_state.resolve_session.side_effect = SystemExit(1)
    result = runner.invoke(app, ["exec", "-s", "missing"])
    assert result.exit_code == 1


def test_cli_exec_no_input(mock_store, mock_common_state, mocker):
    mock_session = MagicMock()
    mock_session.name = "s1"
    mock_store.get.return_value = mock_session

    mock_common_state.resolve_session.return_value = "s1"

    # Mock is_stdin_tty to True to trigger the "No input provided" error
    mocker.patch("colab_cli.commands.execution.is_stdin_tty", return_value=True)

    result = runner.invoke(app, ["exec", "-s", "s1"])
    assert result.exit_code == 1
    assert "No input provided" in result.output


@patch("colab_cli.commands.execution.handle_image")
def test_cli_exec_outputs(
    mock_handle_image, mock_store, mock_runtime_class, mock_common_state
):
    mock_session = MagicMock()
    mock_session.name = "s1"
    mock_session.url = "http://url"
    mock_session.token = "token"
    mock_session.kernel_id = None
    mock_session.session_id = None
    mock_store.get.return_value = mock_session

    mock_common_state.resolve_session.return_value = "s1"
    mock_runtime = mock_runtime_class.return_value

    # We need to simulate the output_hook being called because the command now relies on it
    # for immediate output, although it also returns the final list.
    def mock_execute_code(code, output_hook=None, **kwargs):
        outputs = [
            {"data": {"image/png": "png_data"}},
            {"data": {"image/jpeg": "jpeg_data"}},
            {"output_type": "error", "ename": "ValueError", "evalue": "bad"},
            {"output_type": "error", "traceback": ["line1\n", "line2\n"]},
        ]
        if output_hook:
            for o in outputs:
                output_hook(o)
        return outputs

    mock_runtime.execute_code.side_effect = mock_execute_code

    result = runner.invoke(app, ["exec", "-s", "s1"], input="do_stuff()")
    assert result.exit_code == 1

    mock_handle_image.assert_any_call("png_data", "image/png", target_path=None)
    mock_handle_image.assert_any_call("jpeg_data", "image/jpeg", target_path=None)

    assert "ValueError: bad\n" in result.stderr
    assert "line1\nline2\n" in result.stderr


def test_cli_exec_file_error_exits_nonzero(
    mock_store, mock_runtime_class, mock_common_state, tmp_path
):
    mock_session = MagicMock()
    mock_session.name = "s1"
    mock_session.url = "http://url"
    mock_session.token = "token"
    mock_session.kernel_id = None
    mock_session.session_id = None
    mock_store.get.return_value = mock_session
    mock_common_state.resolve_session.return_value = "s1"

    def mock_execute_code(code, output_hook=None, **kwargs):
        if output_hook is None:
            return []
        err = {
            "output_type": "error",
            "ename": "ValueError",
            "evalue": "boom",
            "traceback": ["Traceback (most recent call last):\n", "ValueError: boom"],
        }
        output_hook(err)
        return [err]

    mock_runtime = mock_runtime_class.return_value
    mock_runtime.execute_code.side_effect = mock_execute_code

    script = tmp_path / "raise.py"
    script.write_text('raise ValueError("boom")\n')

    result = runner.invoke(app, ["exec", "-s", "s1", "-f", str(script)])

    assert result.exit_code == 1
    assert "ValueError: boom" in result.stderr
    assert mock_session.running is None
    mock_common_state.history.log_event.assert_called_once()
    mock_runtime.stop.assert_called_once()


def _systemexit_output(evalue: str) -> dict:
    return {
        "output_type": "error",
        "ename": "SystemExit",
        "evalue": evalue,
        "traceback": [
            "An exception has occurred, use %tb to see the full traceback.\n",
            f"\x1b[0;31mSystemExit\x1b[0m\x1b[0;31m:\x1b[0m {evalue}\n",
        ],
    }


@pytest.mark.parametrize("evalue", ["", "None", "0"])
def test_cli_exec_systemexit_zero_exits_zero_silently(
    mock_store, mock_runtime_class, mock_common_state, evalue
):
    mock_session = MagicMock()
    mock_session.name = "s1"
    mock_session.url = "http://url"
    mock_session.token = "token"
    mock_session.kernel_id = None
    mock_session.session_id = None
    mock_store.get.return_value = mock_session
    mock_common_state.resolve_session.return_value = "s1"

    def mock_execute_code(code, output_hook=None, **kwargs):
        if output_hook is None:
            return []
        out = _systemexit_output(evalue)
        output_hook(out)
        return [out]

    mock_runtime_class.return_value.execute_code.side_effect = mock_execute_code

    result = runner.invoke(app, ["exec", "-s", "s1"], input="import sys; sys.exit(0)\n")

    assert result.exit_code == 0
    assert "An exception has occurred" not in result.output + result.stderr


def test_cli_exec_systemexit_nonzero_propagates_code(
    mock_store, mock_runtime_class, mock_common_state
):
    mock_session = MagicMock()
    mock_session.name = "s1"
    mock_session.url = "http://url"
    mock_session.token = "token"
    mock_session.kernel_id = None
    mock_session.session_id = None
    mock_store.get.return_value = mock_session
    mock_common_state.resolve_session.return_value = "s1"

    def mock_execute_code(code, output_hook=None, **kwargs):
        if output_hook is None:
            return []
        out = _systemexit_output("7")
        output_hook(out)
        return [out]

    mock_runtime_class.return_value.execute_code.side_effect = mock_execute_code

    result = runner.invoke(app, ["exec", "-s", "s1"], input="import sys; sys.exit(7)\n")

    assert result.exit_code == 7
    assert "An exception has occurred" not in result.output + result.stderr


def test_cli_exec_systemexit_string_prints_message_and_exits_one(
    mock_store, mock_runtime_class, mock_common_state
):
    mock_session = MagicMock()
    mock_session.name = "s1"
    mock_session.url = "http://url"
    mock_session.token = "token"
    mock_session.kernel_id = None
    mock_session.session_id = None
    mock_store.get.return_value = mock_session
    mock_common_state.resolve_session.return_value = "s1"

    def mock_execute_code(code, output_hook=None, **kwargs):
        if output_hook is None:
            return []
        out = _systemexit_output("fatal config error")
        output_hook(out)
        return [out]

    mock_runtime_class.return_value.execute_code.side_effect = mock_execute_code

    result = runner.invoke(
        app, ["exec", "-s", "s1"], input="import sys; sys.exit('fatal config error')\n"
    )

    assert result.exit_code == 1
    assert "fatal config error\n" in result.stderr
    assert "An exception has occurred" not in result.output + result.stderr


def test_cli_exec_empty_code(mock_runtime_class, mock_store, mock_common_state):
    mock_session = MagicMock()
    mock_session.name = "s1"
    mock_session.url = "http://url"
    mock_session.token = "token"
    mock_session.kernel_id = None
    mock_session.session_id = None
    mock_store.get.return_value = mock_session

    mock_common_state.resolve_session.return_value = "s1"
    result = runner.invoke(app, ["exec", "-s", "s1"], input="   \n  ")
    assert result.exit_code == 0


def test_cli_exec_lost_session_prunes(
    mock_runtime_class, mock_store, mock_common_state
):
    mock_session = MagicMock()
    mock_session.name = "lost-sess"
    mock_store.get.return_value = mock_session
    mock_common_state.resolve_session.return_value = "lost-sess"

    mock_runtime = mock_runtime_class.return_value
    # Simulate 404 during initialization
    mock_runtime.execute_code.side_effect = Exception("404 Not Found")

    result = runner.invoke(app, ["exec", "-s", "lost-sess"], input="print(1)")
    assert result.exit_code == 1
    assert "appears to be lost" in result.output
    mock_common_state.prune_session.assert_called_once_with("lost-sess")


def test_cli_exec_timeout(mock_store, mock_runtime_class, mock_common_state, tmp_path):
    mock_session = MagicMock()
    mock_session.url = "http://url"
    mock_session.token = "token123"
    mock_session.name = "s1"
    mock_session.kernel_id = None
    mock_session.session_id = None
    mock_store.get.return_value = mock_session

    mock_common_state.resolve_session.return_value = "s1"
    mock_runtime = mock_runtime_class.return_value
    mock_runtime.execute_code.return_value = [{"text": "hello\n"}]

    script = tmp_path / "script.py"
    script.write_text("print('hello')")

    result = runner.invoke(
        app, ["exec", "-s", "s1", "-f", str(script), "--timeout", "3600"]
    )
    assert result.exit_code == 0
    mock_runtime.execute_code.assert_any_call(
        "print('hello')", output_hook=ANY, timeout=3600.0
    )


def test_cli_exec_file_utf8_bom_and_crlf(
    mock_store, mock_runtime_class, mock_common_state, tmp_path
):
    mock_session = MagicMock()
    mock_session.url = "http://url"
    mock_session.token = "token123"
    mock_session.name = "s1"
    mock_session.kernel_id = None
    mock_session.session_id = None
    mock_store.get.return_value = mock_session

    mock_common_state.resolve_session.return_value = "s1"
    mock_runtime = mock_runtime_class.return_value
    mock_runtime.execute_code.return_value = []

    script = tmp_path / "bom_utf8.py"
    script.write_bytes(b"\xef\xbb\xbfprint('hello \xe2\x86\x92 world')\r\n")

    result = runner.invoke(
        app, ["exec", "-s", "s1", "-f", str(script), "--env", "FOO=bar"]
    )
    assert result.exit_code == 0, result.output
    expected = "import os\nos.environ['FOO'] = 'bar'\nprint('hello → world')\n"
    mock_runtime.execute_code.assert_any_call(expected, output_hook=ANY, timeout=30.0)


def test_cli_exec_stdin_strips_bom_and_crlf(
    mock_store, mock_runtime_class, mock_common_state
):
    mock_session = MagicMock()
    mock_session.name = "s1"
    mock_session.url = "http://url"
    mock_session.token = "token"
    mock_session.kernel_id = None
    mock_session.session_id = None
    mock_store.get.return_value = mock_session

    mock_common_state.resolve_session.return_value = "s1"
    mock_runtime = mock_runtime_class.return_value
    mock_runtime.execute_code.return_value = []

    result = runner.invoke(
        app,
        ["exec", "-s", "s1", "--env", "FOO=bar"],
        input="\ufeffprint('hello →')\r\nprint(2)\r\n",
    )
    assert result.exit_code == 0, result.output
    expected = "import os\nos.environ['FOO'] = 'bar'\nprint('hello →')\nprint(2)\n"
    mock_runtime.execute_code.assert_any_call(expected, output_hook=ANY, timeout=30.0)
