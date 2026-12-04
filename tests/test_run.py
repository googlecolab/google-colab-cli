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

"""Tests for `colab run <script.py> [args...]` — shebang-friendly one-shot
execution that bundles `colab new` + `colab exec` + `colab stop`.
"""

import logging
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest
import requests
from typer.testing import CliRunner

from colab_cli.cli import app
from colab_cli.client import (
    Accelerator,
    AttachedRuntimeError,
    ColabRequestError,
    PostAssignmentResponse,
    RuntimeProxyInfo,
    TooManyAssignmentsError,
    Variant,
)
from colab_cli.state import SessionState, StateStore

runner = CliRunner()


@pytest.fixture
def mock_client(mock_common_state):
    return mock_common_state.client


@pytest.fixture
def mock_store(mock_common_state):
    return mock_common_state.store


@pytest.fixture
def mock_runtime_class(mocker):
    """Patch ColabRuntime in the run module specifically."""
    return mocker.patch("colab_cli.commands.run.ColabRuntime")


@pytest.fixture
def assign_response():
    """A minimal PostAssignmentResponse-shaped mock for client.assign."""
    res = MagicMock()
    res.__class__ = PostAssignmentResponse
    res.runtime_proxy_info = RuntimeProxyInfo(
        token="tok", tokenExpiresInSeconds=3600, url="http://runtime"
    )
    res.endpoint = "ep-123"
    return res


@pytest.fixture
def script_path(tmp_path):
    p = tmp_path / "script.py"
    p.write_text("print('hello from script')\n")
    return p


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


def test_run_basic_flow(
    mock_client,
    mock_store,
    mock_runtime_class,
    assign_response,
    script_path,
):
    """`colab run script.py` should: assign, exec, unassign."""
    mock_client.assign.return_value = assign_response
    mock_runtime = mock_runtime_class.return_value
    mock_runtime.execute_code.return_value = []

    # Simulate the persisted SessionState being readable by the run command.
    persisted = {}

    def store_add(s):
        persisted["s"] = s

    def store_get(name):
        return persisted.get("s")

    mock_store.add.side_effect = store_add
    mock_store.get.side_effect = store_get

    result = runner.invoke(app, ["run", str(script_path)])

    assert result.exit_code == 0, result.output
    # Allocation happened
    mock_client.assign.assert_called_once()
    assert persisted["s"].token_expires_at > datetime.now(timezone.utc)
    # Script body was executed (the prelude + body is one execute_code call)
    code_calls = [c.args[0] for c in mock_runtime.execute_code.call_args_list]
    assert any("hello from script" in code for code in code_calls), (
        f"Script body never sent to runtime. Calls: {code_calls}"
    )
    # Cleanup happened
    mock_client.unassign.assert_called_once_with("ep-123")


def test_run_high_mem_passes_shape_to_assign(
    mock_client,
    mock_store,
    mock_runtime_class,
    assign_response,
    script_path,
):
    mock_client.assign.return_value = assign_response
    mock_runtime_class.return_value.execute_code.return_value = []

    persisted = {}
    mock_store.add.side_effect = lambda s: persisted.setdefault("s", s)
    mock_store.get.side_effect = lambda name: persisted.get("s")

    result = runner.invoke(
        app, ["run", "--gpu", "A100", "--high-mem", str(script_path)]
    )
    assert result.exit_code == 0, result.output

    from colab_cli.client import Shape

    _, kwargs = mock_client.assign.call_args
    assert kwargs["shape"] == Shape.HIGH_RAM
    assert persisted["s"].machine_shape == "HIGH_RAM"


# ---------------------------------------------------------------------------
# Allocation errors
# ---------------------------------------------------------------------------


def test_run_412_shows_friendly_error_and_exits(
    mock_client,
    mock_store,
    mock_runtime_class,
    script_path,
):
    """A 412 from `assign` (TooManyAssignmentsError) should surface a
    friendly message and exit non-zero, NOT raise a traceback."""
    mock_client.assign.side_effect = TooManyAssignmentsError("Precondition Failed")

    result = runner.invoke(app, ["run", "--gpu", "T4", str(script_path)])

    assert result.exit_code != 0
    assert "precondition" in result.output.lower()
    mock_client.unassign.assert_not_called()
    mock_store.add.assert_not_called()


def test_run_503_shows_friendly_error_and_exits(
    mock_client,
    mock_store,
    mock_runtime_class,
    script_path,
):
    response = MagicMock()
    response.status_code = 503
    response.reason = "Service Unavailable"
    mock_client.assign.side_effect = ColabRequestError(
        "unavailable", request=MagicMock(), response=response
    )

    result = runner.invoke(app, ["run", "--gpu", "G4", str(script_path)])

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "HTTP 503" in result.output
    assert "terms of service" in result.output.lower()
    mock_client.unassign.assert_not_called()
    mock_store.add.assert_not_called()


def test_run_read_timeout_shows_friendly_error_and_exits(
    mock_client,
    mock_store,
    mock_runtime_class,
    script_path,
):
    mock_client.assign.side_effect = requests.exceptions.ReadTimeout("timed out")

    result = runner.invoke(app, ["run", "--gpu", "A100", str(script_path)])

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "timed out" in result.output.lower()
    assert "colab sessions" in result.output
    mock_client.unassign.assert_not_called()
    mock_store.add.assert_not_called()


def test_run_teardown_uses_refreshed_token(
    mock_common_state,
    mock_client,
    mock_runtime_class,
    assign_response,
    script_path,
):
    """A script can outlive the proxy token, so teardown must re-fetch it."""
    mock_client.assign.return_value = assign_response
    mock_runtime_class.return_value.execute_code.return_value = []
    mock_common_state.get_session.side_effect = lambda name, **_: SessionState(
        name=name, token="fresh-tok", url="http://fresh", endpoint="ep-123"
    )

    result = runner.invoke(app, ["run", str(script_path)])

    assert result.exit_code == 0, result.output
    teardown_call = mock_runtime_class.call_args_list[-1]
    assert teardown_call.args[:2] == ("http://fresh", "fresh-tok")
    mock_runtime_class.return_value.stop.assert_called_with(shutdown_kernel=True)
    mock_client.unassign.assert_called_once_with("ep-123")


# ---------------------------------------------------------------------------
# --keep flag
# ---------------------------------------------------------------------------


def test_run_keep_skips_unassign(
    mock_client,
    mock_store,
    mock_runtime_class,
    assign_response,
    script_path,
):
    """With `--keep`, the session must NOT be unassigned after the script
    finishes — the user wants to attach to it later."""
    mock_client.assign.return_value = assign_response
    mock_runtime = mock_runtime_class.return_value
    mock_runtime.execute_code.return_value = []

    persisted = {}
    mock_store.add.side_effect = lambda s: persisted.setdefault("s", s)
    mock_store.get.side_effect = lambda name: persisted.get("s")

    result = runner.invoke(app, ["run", "--keep", str(script_path)])

    assert result.exit_code == 0, result.output
    mock_client.assign.assert_called_once()
    mock_client.unassign.assert_not_called()
    mock_store.remove.assert_not_called()


# ---------------------------------------------------------------------------
# argv passthrough
# ---------------------------------------------------------------------------


def test_run_passes_argv(
    mock_client,
    mock_store,
    mock_runtime_class,
    assign_response,
    script_path,
):
    """Args after the script must be exposed as `sys.argv` inside the kernel."""
    mock_client.assign.return_value = assign_response
    mock_runtime = mock_runtime_class.return_value
    mock_runtime.execute_code.return_value = []

    persisted = {}
    mock_store.add.side_effect = lambda s: persisted.setdefault("s", s)
    mock_store.get.side_effect = lambda name: persisted.get("s")

    result = runner.invoke(
        app, ["run", str(script_path), "alpha", "beta", "--flag-for-script"]
    )

    assert result.exit_code == 0, result.output
    code_calls = [c.args[0] for c in mock_runtime.execute_code.call_args_list]
    # The execute_code call that contains the script body must also set
    # sys.argv to mirror native python invocation.
    body_calls = [c for c in code_calls if "hello from script" in c]
    assert body_calls, f"Body never executed. Calls: {code_calls}"
    body = body_calls[0]
    assert "sys.argv" in body
    assert "'script.py'" in body
    assert "'alpha'" in body
    assert "'beta'" in body
    assert "'--flag-for-script'" in body


def test_run_env_flag_after_script_sets_env_and_preserves_argv(
    mock_client,
    mock_store,
    mock_runtime_class,
    assign_response,
    script_path,
):
    """`--env KEY=VALUE` after the script path should configure the remote
    environment, not get forwarded into sys.argv."""
    mock_client.assign.return_value = assign_response
    mock_runtime = mock_runtime_class.return_value
    mock_runtime.execute_code.return_value = []

    persisted = {}
    mock_store.add.side_effect = lambda s: persisted.setdefault("s", s)
    mock_store.get.side_effect = lambda name: persisted.get("s")

    result = runner.invoke(
        app, ["run", str(script_path), "--env", "HF_TOKEN=abc", "alpha"]
    )

    assert result.exit_code == 0, result.output
    code_calls = [c.args[0] for c in mock_runtime.execute_code.call_args_list]
    body = next(c for c in code_calls if "hello from script" in c)
    assert "import os\n" in body
    assert "os.environ['HF_TOKEN'] = 'abc'" in body
    assert body.index("os.environ['HF_TOKEN'] = 'abc'") < body.index(
        "print('hello from script')"
    )
    assert "'alpha'" in body
    assert "'--env'" not in body
    assert "'HF_TOKEN=abc'" not in body


def test_run_env_flags_accumulate_and_split_on_first_equals(
    mock_client,
    mock_store,
    mock_runtime_class,
    assign_response,
    script_path,
):
    """Repeated env flags should all become assignments; values may contain
    additional '=' characters."""
    mock_client.assign.return_value = assign_response
    mock_runtime = mock_runtime_class.return_value
    mock_runtime.execute_code.return_value = []

    persisted = {}
    mock_store.add.side_effect = lambda s: persisted.setdefault("s", s)
    mock_store.get.side_effect = lambda name: persisted.get("s")

    result = runner.invoke(
        app,
        [
            "run",
            "--env",
            "HF_TOKEN=abc",
            "--env",
            "B64=a=b=c",
            str(script_path),
        ],
    )

    assert result.exit_code == 0, result.output
    code_calls = [c.args[0] for c in mock_runtime.execute_code.call_args_list]
    body = next(c for c in code_calls if "hello from script" in c)
    assert "os.environ['HF_TOKEN'] = 'abc'" in body
    assert "os.environ['B64'] = 'a=b=c'" in body


def test_run_env_flag_escapes_tricky_literals(
    mock_client,
    mock_store,
    mock_runtime_class,
    assign_response,
    script_path,
):
    """Quotes, backslashes, '=' and non-ASCII values should round-trip as safe
    Python literals."""
    mock_client.assign.return_value = assign_response
    mock_runtime = mock_runtime_class.return_value
    mock_runtime.execute_code.return_value = []

    persisted = {}
    mock_store.add.side_effect = lambda s: persisted.setdefault("s", s)
    mock_store.get.side_effect = lambda name: persisted.get("s")

    value = "quote'back\\slash=µ"
    result = runner.invoke(app, ["run", "--env", f"TRICKY={value}", str(script_path)])

    assert result.exit_code == 0, result.output
    code_calls = [c.args[0] for c in mock_runtime.execute_code.call_args_list]
    body = next(c for c in code_calls if "hello from script" in c)
    assert f"os.environ['TRICKY'] = {value!r}" in body


def test_run_sets_dunder_main(
    mock_client,
    mock_store,
    mock_runtime_class,
    assign_response,
    script_path,
):
    """The script must run with __name__ == '__main__'."""
    mock_client.assign.return_value = assign_response
    mock_runtime = mock_runtime_class.return_value
    mock_runtime.execute_code.return_value = []

    persisted = {}
    mock_store.add.side_effect = lambda s: persisted.setdefault("s", s)
    mock_store.get.side_effect = lambda name: persisted.get("s")

    result = runner.invoke(app, ["run", str(script_path)])
    assert result.exit_code == 0, result.output
    code_calls = [c.args[0] for c in mock_runtime.execute_code.call_args_list]
    body = next(c for c in code_calls if "hello from script" in c)
    assert "__name__" in body and "'__main__'" in body


# ---------------------------------------------------------------------------
# Error handling
# ---------------------------------------------------------------------------


def test_run_propagates_error_exit_code(
    mock_client,
    mock_store,
    mock_runtime_class,
    assign_response,
    script_path,
):
    """If the kernel reports an error, the CLI must exit non-zero AND still
    unassign the VM (try/finally guarantee — AGENTS.md item 10)."""
    mock_client.assign.return_value = assign_response
    mock_runtime = mock_runtime_class.return_value

    def execute_with_error(code, output_hook=None, **kwargs):
        outputs = [
            {
                "output_type": "error",
                "ename": "ValueError",
                "evalue": "boom",
                "traceback": ["Traceback...\n", "ValueError: boom\n"],
            }
        ]
        if output_hook:
            for o in outputs:
                output_hook(o)
        return outputs

    mock_runtime.execute_code.side_effect = execute_with_error

    persisted = {}
    mock_store.add.side_effect = lambda s: persisted.setdefault("s", s)
    mock_store.get.side_effect = lambda name: persisted.get("s")

    result = runner.invoke(app, ["run", str(script_path)])
    assert result.exit_code != 0
    # Cleanup MUST happen even on script failure.
    mock_client.unassign.assert_called_once_with("ep-123")


def test_run_unassign_called_on_exception_during_execute(
    mock_client,
    mock_store,
    mock_runtime_class,
    assign_response,
    script_path,
):
    """Even if `runtime.execute_code` raises (e.g. websocket dies), the VM
    must be released."""
    mock_client.assign.return_value = assign_response
    mock_runtime = mock_runtime_class.return_value
    mock_runtime.execute_code.side_effect = RuntimeError("websocket closed")

    persisted = {}
    mock_store.add.side_effect = lambda s: persisted.setdefault("s", s)
    mock_store.get.side_effect = lambda name: persisted.get("s")

    result = runner.invoke(app, ["run", str(script_path)])
    assert result.exit_code != 0
    mock_client.unassign.assert_called_once_with("ep-123")


def test_run_teardown_keeps_local_session_when_unassign_fails(
    mock_common_state,
    mock_client,
    mock_store,
    mock_runtime_class,
    assign_response,
    script_path,
    caplog,
):
    mock_client.assign.return_value = assign_response
    mock_runtime_class.return_value.execute_code.return_value = []
    mock_client.unassign.side_effect = RuntimeError("network down")

    persisted = {}
    mock_store.add.side_effect = lambda s: persisted.setdefault("s", s)
    mock_store.get.side_effect = lambda name: persisted.get("s")

    with caplog.at_level(logging.WARNING, logger="colab_cli.commands.run"):
        result = runner.invoke(app, ["run", "-s", "demo", str(script_path)])

    assert result.exit_code == 0, result.output
    mock_runtime_class.return_value.stop.assert_any_call(shutdown_kernel=True)
    mock_client.unassign.assert_called_once_with("ep-123")
    mock_store.remove.assert_not_called()
    terminated_events = [
        c
        for c in mock_common_state.history.log_event.call_args_list
        if len(c.args) >= 2 and c.args[1] == "session_terminated"
    ]
    assert not terminated_events
    assert "Failed to unassign session" in caplog.text
    assert "[colab] Failed to stop session 'demo' (network down)." in result.stderr
    assert "Run `colab stop -s demo` to retry." in result.stderr
    assert "Session terminated." not in result.stderr


def test_run_teardown_empty_exception_falls_back_to_type_name(
    mock_client,
    mock_store,
    mock_runtime_class,
    assign_response,
    script_path,
    caplog,
):
    mock_client.assign.return_value = assign_response
    mock_runtime_class.return_value.execute_code.return_value = []
    mock_client.unassign.side_effect = TimeoutError()

    persisted = {}
    mock_store.add.side_effect = lambda s: persisted.setdefault("s", s)
    mock_store.get.side_effect = lambda name: persisted.get("s")

    with caplog.at_level(logging.WARNING, logger="colab_cli.commands.run"):
        result = runner.invoke(app, ["run", "-s", "demo", str(script_path)])

    assert result.exit_code == 0, result.output
    assert "Failed to unassign session 'demo' (ep-123): TimeoutError" in caplog.text
    assert "[colab] Failed to stop session 'demo' (TimeoutError)." in result.stderr


def test_run_teardown_keeps_local_session_when_execute_and_unassign_fail(
    mock_client,
    mock_store,
    mock_runtime_class,
    assign_response,
    script_path,
):
    mock_client.assign.return_value = assign_response
    mock_runtime_class.return_value.execute_code.side_effect = RuntimeError(
        "websocket closed"
    )
    mock_client.unassign.side_effect = RuntimeError("network down")

    persisted = {}
    mock_store.add.side_effect = lambda s: persisted.setdefault("s", s)
    mock_store.get.side_effect = lambda name: persisted.get("s")

    result = runner.invoke(app, ["run", "-s", "demo", str(script_path)])

    assert result.exit_code != 0
    mock_client.unassign.assert_called_once_with("ep-123")
    mock_store.remove.assert_not_called()
    assert "colab stop -s demo" in result.stderr


# ---------------------------------------------------------------------------
# Accelerator passthrough
# ---------------------------------------------------------------------------


def test_run_with_gpu_flag(
    mock_client,
    mock_store,
    mock_runtime_class,
    assign_response,
    script_path,
):
    """`colab run --gpu T4 script.py` must request a T4 GPU."""
    mock_client.assign.return_value = assign_response
    mock_runtime = mock_runtime_class.return_value
    mock_runtime.execute_code.return_value = []

    persisted = {}
    mock_store.add.side_effect = lambda s: persisted.setdefault("s", s)
    mock_store.get.side_effect = lambda name: persisted.get("s")

    result = runner.invoke(app, ["run", "--gpu", "T4", str(script_path)])
    assert result.exit_code == 0, result.output

    _, kwargs = mock_client.assign.call_args
    assert kwargs["variant"] is Variant.GPU
    assert kwargs["accelerator"] is Accelerator.T4


@pytest.mark.parametrize(
    "flag,value",
    [
        ("--gpu", "A10O"),
        ("--tpu", "v4"),
    ],
)
def test_run_rejects_unknown_accelerator(
    mock_client,
    mock_store,
    mock_runtime_class,
    script_path,
    flag,
    value,
):
    """A typo must fail before allocating a VM, not become A100/v6e1."""
    result = runner.invoke(app, ["run", flag, value, str(script_path)])

    assert result.exit_code != 0
    assert f"unsupported value {value!r}" in result.output
    assert flag in result.output
    mock_client.assign.assert_not_called()


def test_run_with_tpu_flag(
    mock_client,
    mock_store,
    mock_runtime_class,
    assign_response,
    script_path,
):
    """`colab run --tpu v5e1 script.py` must request a TPU."""
    mock_client.assign.return_value = assign_response
    mock_runtime = mock_runtime_class.return_value
    mock_runtime.execute_code.return_value = []

    persisted = {}
    mock_store.add.side_effect = lambda s: persisted.setdefault("s", s)
    mock_store.get.side_effect = lambda name: persisted.get("s")

    result = runner.invoke(app, ["run", "--tpu", "v5e1", str(script_path)])
    assert result.exit_code == 0, result.output

    _, kwargs = mock_client.assign.call_args
    assert kwargs["variant"] is Variant.TPU
    assert kwargs["accelerator"] is Accelerator.V5E1


# ---------------------------------------------------------------------------
# Argument validation — fail FAST, before allocating a VM
# ---------------------------------------------------------------------------


def test_run_missing_script_errors(mock_client):
    """Typer should reject the invocation if no script path is given."""
    result = runner.invoke(app, ["run"])
    assert result.exit_code != 0
    mock_client.assign.assert_not_called()


def test_run_nonexistent_script_errors_before_assign(mock_client):
    """If the script doesn't exist locally, fail BEFORE allocating a VM —
    otherwise a typo would burn billable compute."""
    result = runner.invoke(app, ["run", "/no/such/file.py"])
    assert result.exit_code != 0
    mock_client.assign.assert_not_called()


def test_run_malformed_env_errors_before_assign(mock_client, script_path):
    """Malformed env entries must be rejected locally before any VM allocation."""
    result = runner.invoke(app, ["run", str(script_path), "--env", "HF_TOKEN"])

    assert result.exit_code != 0
    assert "Expected KEY=VALUE" in result.output
    mock_client.assign.assert_not_called()


# ---------------------------------------------------------------------------
# SystemExit handling — the kernel reports `sys.exit(N)` as an error output of
# `ename=='SystemExit'`. We want native-`python`-like semantics: exit 0 for
# `SystemExit(0)` (no traceback printed), and propagate the integer for
# `SystemExit(N)`.
# ---------------------------------------------------------------------------


def _systemexit_output(evalue: str):
    """Shape of the kernel's error output for `raise SystemExit(<evalue>)`."""
    return {
        "output_type": "error",
        "ename": "SystemExit",
        "evalue": evalue,
        "traceback": [
            "An exception has occurred, use %tb to see the full traceback.\n",
            f"\x1b[0;31mSystemExit\x1b[0m\x1b[0;31m:\x1b[0m {evalue}\n",
        ],
    }


def test_run_systemexit_zero_treated_as_success(
    mock_client,
    mock_store,
    mock_runtime_class,
    assign_response,
    script_path,
    capfd,
):
    """`raise SystemExit(0)` from the script body must NOT make the CLI exit
    non-zero, AND the SystemExit traceback must NOT be printed (it's noise
    that doesn't appear when running `python script.py`)."""
    mock_client.assign.return_value = assign_response
    mock_runtime = mock_runtime_class.return_value

    def execute_with_systemexit(code, output_hook=None, **kwargs):
        outputs = [_systemexit_output("0")]
        if output_hook:
            for o in outputs:
                output_hook(o)
        return outputs

    mock_runtime.execute_code.side_effect = execute_with_systemexit

    persisted = {}
    mock_store.add.side_effect = lambda s: persisted.setdefault("s", s)
    mock_store.get.side_effect = lambda name: persisted.get("s")

    result = runner.invoke(app, ["run", str(script_path)])
    captured = capfd.readouterr()

    assert result.exit_code == 0, result.output
    # The IPython "An exception has occurred..." traceback must be suppressed.
    assert "An exception has occurred" not in (
        result.output + result.stderr + captured.out + captured.err
    )
    # Cleanup still happened.
    mock_client.unassign.assert_called_once_with("ep-123")


def test_run_systemexit_nonzero_propagates_code(
    mock_client,
    mock_store,
    mock_runtime_class,
    assign_response,
    script_path,
):
    """`raise SystemExit(7)` from the script must surface as exit code 7
    (matching `python script.py` semantics)."""
    mock_client.assign.return_value = assign_response
    mock_runtime = mock_runtime_class.return_value

    def execute_with_systemexit(code, output_hook=None, **kwargs):
        outputs = [_systemexit_output("7")]
        if output_hook:
            for o in outputs:
                output_hook(o)
        return outputs

    mock_runtime.execute_code.side_effect = execute_with_systemexit

    persisted = {}
    mock_store.add.side_effect = lambda s: persisted.setdefault("s", s)
    mock_store.get.side_effect = lambda name: persisted.get("s")

    result = runner.invoke(app, ["run", str(script_path)])
    assert result.exit_code == 7
    mock_client.unassign.assert_called_once_with("ep-123")


def test_run_systemexit_string_message_exits_one(
    mock_client,
    mock_store,
    mock_runtime_class,
    assign_response,
    script_path,
):
    """`sys.exit('boom')` (string arg, like `python -c "import sys; sys.exit(\"x\")"`)
    must (a) exit non-zero (CPython uses 1) and (b) print the message so the
    user sees what went wrong."""
    mock_client.assign.return_value = assign_response
    mock_runtime = mock_runtime_class.return_value

    def execute_with_systemexit(code, output_hook=None, **kwargs):
        outputs = [_systemexit_output("boom")]
        if output_hook:
            for o in outputs:
                output_hook(o)
        return outputs

    mock_runtime.execute_code.side_effect = execute_with_systemexit

    persisted = {}
    mock_store.add.side_effect = lambda s: persisted.setdefault("s", s)
    mock_store.get.side_effect = lambda name: persisted.get("s")

    result = runner.invoke(app, ["run", str(script_path)])
    assert result.exit_code == 1
    assert "boom\n" in result.stderr
    assert "An exception has occurred" not in result.output + result.stderr
    mock_client.unassign.assert_called_once_with("ep-123")


def test_run_prelude_suppresses_ipython_exit_warning(
    mock_client,
    mock_store,
    mock_runtime_class,
    assign_response,
    script_path,
):
    """The prelude must mute IPython's 'To exit: use exit, quit, or Ctrl-D'
    UserWarning, which fires whenever the user calls `sys.exit(...)` (i.e.
    every well-formed CLI script)."""
    mock_client.assign.return_value = assign_response
    mock_runtime = mock_runtime_class.return_value
    mock_runtime.execute_code.return_value = []

    persisted = {}
    mock_store.add.side_effect = lambda s: persisted.setdefault("s", s)
    mock_store.get.side_effect = lambda name: persisted.get("s")

    result = runner.invoke(app, ["run", str(script_path)])
    assert result.exit_code == 0, result.output

    # Find the body-bearing execute_code call.
    code_calls = [c.args[0] for c in mock_runtime.execute_code.call_args_list]
    body = next(c for c in code_calls if "hello from script" in c)
    # Look for the warnings filter targeting IPython's exit-warning text.
    assert "warnings.filterwarnings" in body
    assert "To exit: use" in body


def test_run_with_timeout_flag(
    mock_client,
    mock_store,
    mock_runtime_class,
    assign_response,
    script_path,
):
    """`colab run --timeout 3600 script.py` must pass timeout down to the runtime."""
    mock_client.assign.return_value = assign_response
    mock_runtime = mock_runtime_class.return_value
    mock_runtime.execute_code.return_value = []

    persisted = {}
    mock_store.add.side_effect = lambda s: persisted.setdefault("s", s)
    mock_store.get.side_effect = lambda name: persisted.get("s")

    result = runner.invoke(app, ["run", "--timeout", "3600", str(script_path)])
    assert result.exit_code == 0, result.output

    code_calls = mock_runtime.execute_code.call_args_list
    body_call = next(c for c in code_calls if "hello from script" in c.args[0])
    assert body_call.kwargs.get("timeout") == 3600.0


def test_teardown_preserves_concurrent_attached_record(
    mock_common_state,
    mock_client,
    mock_runtime_class,
    assign_response,
    script_path,
    tmp_path,
):
    store = StateStore(str(tmp_path / "sessions.json"))
    mock_common_state.store = store
    mock_common_state.get_session.side_effect = lambda name, **_: store.get(name)
    mock_client.assign.return_value = assign_response
    mock_runtime_class.return_value.execute_code.return_value = []

    def attach_same_name_during_unassign(endpoint):
        store.add(
            SessionState(
                name="job1",
                token="t2",
                url="http://u2",
                endpoint="ep-attached",
                attached=True,
            )
        )

    mock_client.unassign.side_effect = attach_same_name_during_unassign

    result = runner.invoke(app, ["run", "-s", "job1", str(script_path)])

    assert result.exit_code == 0, result.output
    mock_client.unassign.assert_called_once_with("ep-123")
    preserved = store.get("job1")
    assert preserved is not None
    assert preserved.attached is True
    assert preserved.endpoint == "ep-attached"


def test_teardown_skips_kernel_and_keeps_attached_record(
    mock_common_state,
    mock_client,
    mock_runtime_class,
    assign_response,
    script_path,
    tmp_path,
):
    store = StateStore(str(tmp_path / "sessions.json"))
    mock_common_state.store = store
    mock_common_state.get_session.side_effect = lambda name, **_: store.get(name)
    mock_client.assign.return_value = assign_response
    mock_client.unassign.side_effect = AttachedRuntimeError("attached")

    def add_attached_mid_run(code, **kwargs):
        if "hello from script" in code:
            store.add(
                SessionState(
                    name="nb1",
                    token="t",
                    url="http://u",
                    endpoint="ep-123",
                    attached=True,
                )
            )
        return []

    mock_runtime_class.return_value.execute_code.side_effect = add_attached_mid_run

    result = runner.invoke(app, ["run", "-s", "job1", str(script_path)])

    assert result.exit_code == 0, result.output
    mock_runtime_class.return_value.stop.assert_called_once_with()
    mock_client.unassign.assert_not_called()
    assert store.get("job1") is None
    assert store.get("nb1") is not None
    assert "Forgot session 'job1'; its runtime is attached" in result.stderr


def test_teardown_skips_kernel_shutdown_when_fresh_record_attached(
    mock_client,
    mock_store,
    mock_runtime_class,
    assign_response,
    script_path,
):
    mock_client.assign.return_value = assign_response
    mock_store.is_attached_endpoint.return_value = False
    mock_store.get.return_value = None

    def mark_attached_during_run(code, **kwargs):
        if "hello from script" in code:
            mock_store.get.return_value = SessionState(
                name="job1",
                token="t",
                url="http://u",
                endpoint="ep-123",
                attached=True,
            )
        return []

    mock_runtime_class.return_value.execute_code.side_effect = mark_attached_during_run

    result = runner.invoke(app, ["run", "-s", "job1", str(script_path)])

    assert result.exit_code == 0, result.output
    mock_runtime_class.return_value.stop.assert_called_once_with()
    mock_client.unassign.assert_called_once_with("ep-123")


def test_teardown_logs_warning_when_store_remove_fails(
    mock_client,
    mock_store,
    mock_runtime_class,
    assign_response,
    script_path,
    caplog,
):
    mock_client.assign.return_value = assign_response
    mock_runtime_class.return_value.execute_code.return_value = []
    mock_store.is_attached_endpoint.return_value = False
    mock_store.remove.side_effect = RuntimeError("disk full")

    with caplog.at_level(logging.WARNING, logger="colab_cli.commands.run"):
        result = runner.invoke(app, ["run", "-s", "job1", str(script_path)])

    assert result.exit_code == 0, result.output
    mock_client.unassign.assert_called_once_with("ep-123")
    assert "Could not remove session state" in caplog.text
