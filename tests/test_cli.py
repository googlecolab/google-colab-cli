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

import time
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, call, patch

import click
from keyring.errors import KeyringError
import pytest
import requests
import typer
from typer.testing import CliRunner

from colab_cli.auth import AuthProvider
from colab_cli.cli import app
from colab_cli.state import SessionState, Settings
from colab_cli.client import (
    Accelerator,
    Assignment,
    AssignmentVariant,
    ColabRequestError,
    ListedAssignment,
    PostAssignmentResponse,
    RuntimeProxyInfo,
    Shape,
    TooManyAssignmentsError,
)
from colab_cli.consumption import ConsumptionUserInfo

runner = CliRunner()


@pytest.fixture
def mock_client(mock_common_state):
    return mock_common_state.client


@pytest.fixture
def mock_store(mock_common_state):
    return mock_common_state.store


@pytest.fixture
def mock_history(mock_common_state):
    return mock_common_state.history


def test_cli_new_tpu(mock_client, mock_store):
    mock_res = MagicMock()
    mock_res.__class__ = PostAssignmentResponse
    mock_res.runtime_proxy_info = RuntimeProxyInfo(
        token="t1", tokenExpiresInSeconds=3600, url="u1"
    )
    mock_res.endpoint = "e1"
    mock_client.assign.return_value = mock_res

    result = runner.invoke(app, ["new", "-s", "my-session", "--tpu", "v5e1"])
    assert result.exit_code == 0

    added_state = mock_store.add.call_args[0][0]
    assert added_state.name == "my-session"
    assert added_state.variant == "TPU"
    assert added_state.accelerator == "V5E1"
    assert added_state.token_expires_at > datetime.now(timezone.utc) + timedelta(
        minutes=55
    )


def test_cli_new_gpu(mock_client, mock_store):
    mock_res = MagicMock()
    mock_res.__class__ = Assignment
    mock_res.runtime_proxy_token = "t2"
    mock_res.endpoint = "e2"
    del mock_res.runtime_proxy_info
    mock_client.assign.return_value = mock_res

    result = runner.invoke(app, ["new", "-s", "gpu-sess", "--gpu", "A100"])
    assert result.exit_code == 0

    added_state = mock_store.add.call_args[0][0]
    assert added_state.name == "gpu-sess"
    assert added_state.variant == "GPU"
    assert added_state.accelerator == "A100"
    assert added_state.token == "t2"


@pytest.mark.parametrize(
    "gpu_flag,expected_acc",
    [
        ("H100", "H100"),
        ("l4", "L4"),
        ("t4", "T4"),
        ("g4", "G4"),
    ],
)
def test_cli_new_gpu_variants(mock_client, mock_store, gpu_flag, expected_acc):
    mock_res = MagicMock()
    mock_res.__class__ = PostAssignmentResponse
    mock_res.runtime_proxy_info.token = "t1"
    mock_res.runtime_proxy_info.url = "u1"
    mock_res.endpoint = "e1"
    mock_client.assign.return_value = mock_res

    result = runner.invoke(app, ["new", "-s", "s", "--gpu", gpu_flag])
    assert result.exit_code == 0

    added_state = mock_store.add.call_args[0][0]
    assert added_state.accelerator == expected_acc


@pytest.mark.parametrize("gpu_flag", ["A10O", "foo", "V100", "t4x"])
def test_cli_new_rejects_unknown_gpu(mock_client, mock_store, gpu_flag):
    """A typo must not silently provision an A100."""
    result = runner.invoke(app, ["new", "-s", "s", "--gpu", gpu_flag])

    assert result.exit_code != 0
    assert f"unsupported value {gpu_flag!r}" in result.output
    # The full list is asserted in tests/test_runtime_options.py; the rich
    # error panel wraps long lines, so only check that --gpu is named here.
    assert "--gpu" in result.output
    mock_client.assign.assert_not_called()
    mock_store.add.assert_not_called()


@pytest.mark.parametrize("tpu_flag", ["v4", "foo", "v5e"])
def test_cli_new_rejects_unknown_tpu(mock_client, mock_store, tpu_flag):
    """Only v5e1 and v6e1 exist; anything else used to become v6e1."""
    result = runner.invoke(app, ["new", "-s", "s", "--tpu", tpu_flag])

    assert result.exit_code != 0
    assert f"unsupported value {tpu_flag!r}" in result.output
    assert "--tpu" in result.output
    mock_client.assign.assert_not_called()
    mock_store.add.assert_not_called()


def test_cli_sessions_unified_format(mock_client, mock_common_state):
    """`sessions` should lead each line with the local name when known:
    `[name] endpoint | Hardware: X | Shape: Y | Variant: Z`.
    """
    mock_assignment = MagicMock()
    mock_assignment.endpoint = "e1"
    mock_assignment.variant.name = "GPU"
    mock_assignment.accelerator.value = "T4"
    mock_assignment.machine_shape.name = "STANDARD"

    mock_session_state = MagicMock()
    mock_session_state.name = "s1"
    mock_session_state.endpoint = "e1"
    mock_session_state.running = None

    mock_common_state.sync_sessions.return_value = (
        {"s1": mock_session_state},
        [mock_assignment],
    )

    result = runner.invoke(app, ["sessions"])
    assert result.exit_code == 0
    assert "[s1] e1 | Hardware: T4 | Shape: Standard | Variant: GPU" in result.output


def test_cli_sessions_orphaned_assignment_marked(mock_client, mock_common_state):
    """Server-side assignments without a local session should be marked `[?]`."""
    mock_assignment = MagicMock()
    mock_assignment.endpoint = "orphan-ep"
    mock_assignment.variant.name = "DEFAULT"
    mock_assignment.accelerator.value = "NONE"
    mock_assignment.machine_shape.name = "HIGH_RAM"

    mock_common_state.sync_sessions.return_value = ({}, [mock_assignment])

    result = runner.invoke(app, ["sessions"])
    assert result.exit_code == 0
    # CPU is the alias for accelerator NONE
    assert (
        "[?] orphan-ep | Hardware: CPU | Shape: High-RAM | Variant: DEFAULT"
        in result.output
    )


def test_cli_sessions_no_assignments(mock_client, mock_common_state):
    mock_common_state.sync_sessions.return_value = ({}, [])
    result = runner.invoke(app, ["sessions"])
    assert result.exit_code == 0
    assert "No active sessions found on server." in result.output


def test_cli_status(mock_store, mock_common_state):
    mock_session_state = MagicMock()
    mock_session_state.name = "s1"
    mock_session_state.endpoint = "e1"
    mock_session_state.accelerator = "NONE"
    mock_session_state.variant = "DEFAULT"
    mock_session_state.machine_shape = "STANDARD"
    mock_session_state.running = None
    mock_session_state.last_execution = (
        "my_notebook.ipynb",
        "cell_1",
        "2023-10-27 12:00:00",
    )
    mock_store.get.return_value = mock_session_state

    mock_common_state.sync_sessions.return_value = ({"s1": mock_session_state}, [])

    # Test with explicit session: uses unified format including endpoint and Status
    result = runner.invoke(app, ["status", "-s", "s1"])
    assert result.exit_code == 0
    assert (
        "[s1] e1 | Hardware: CPU | Shape: Standard | Variant: DEFAULT | Status: IDLE"
        in result.output
    )
    assert (
        "Last Execution: my_notebook.ipynb | Cell: cell_1 at 2023-10-27 12:00:00"
        in result.output
    )
    assert "0.07/hr" not in result.output
    mock_store.get.assert_called_with("s1")

    # Test with missing session
    mock_store.get.return_value = None
    result = runner.invoke(app, ["status", "-s", "missing"])
    assert result.exit_code == 1
    assert "Session 'missing' not found" in result.stderr
    assert result.stdout == ""

    # Test list all sessions: same unified format
    mock_store.get.return_value = mock_session_state
    result = runner.invoke(app, ["status"])
    assert result.exit_code == 0
    assert (
        "[s1] e1 | Hardware: CPU | Shape: Standard | Variant: DEFAULT | Status: IDLE"
        in result.output
    )

    # Test without execution metadata
    mock_session_state.last_execution = None
    mock_store.get.return_value = mock_session_state
    result = runner.invoke(app, ["status", "-s", "s1"])
    assert result.exit_code == 0
    assert "Last Execution" not in result.output


def test_cli_status_running_shows_busy(mock_store, mock_common_state):
    mock_session_state = MagicMock()
    mock_session_state.name = "s1"
    mock_session_state.endpoint = "e1"
    mock_session_state.accelerator = "T4"
    mock_session_state.variant = "GPU"
    mock_session_state.machine_shape = "STANDARD"
    mock_session_state.running = "exec.py"
    mock_session_state.last_execution = None
    mock_store.get.return_value = mock_session_state
    mock_common_state.sync_sessions.return_value = ({"s1": mock_session_state}, [])

    result = runner.invoke(app, ["status", "-s", "s1"])
    assert result.exit_code == 0
    assert (
        "[s1] e1 | Hardware: T4 | Shape: Standard | Variant: GPU | Status: BUSY (exec.py)"
        in result.output
    )


def _mock_consumption_info(mock_common_state):
    mock_common_state.client.get_consumption_user_info.return_value = (
        ConsumptionUserInfo(
            paid_compute_units_balance=123.45,
            consumption_rate_hourly=0.07,
            assignments_count=1,
        )
    )


def test_cli_usage(mock_common_state):
    _mock_consumption_info(mock_common_state)
    result = runner.invoke(app, ["usage"])
    assert result.exit_code == 0
    assert "0.07/hr" in result.output
    assert "Current balance: 123.45 compute units" in result.output


def test_cli_usage_fetch_failure(mock_common_state):
    mock_common_state.client.get_consumption_user_info.side_effect = RuntimeError(
        "network down"
    )
    result = runner.invoke(app, ["usage"])
    assert result.exit_code == 1
    assert "failed to fetch compute-unit info" in result.output


def test_cli_new_high_mem(mock_client, mock_store):
    mock_res = MagicMock()
    mock_res.__class__ = PostAssignmentResponse
    mock_res.runtime_proxy_info.token = "t1"
    mock_res.runtime_proxy_info.url = "u1"
    mock_res.endpoint = "e1"
    mock_client.assign.return_value = mock_res

    result = runner.invoke(app, ["new", "-s", "hm-sess", "--gpu", "A100", "--high-mem"])
    assert result.exit_code == 0

    mock_client.assign.assert_called_once()
    _, kwargs = mock_client.assign.call_args
    from colab_cli.client import Shape

    assert kwargs["shape"] == Shape.HIGH_RAM

    added_state = mock_store.add.call_args[0][0]
    assert added_state.machine_shape == "HIGH_RAM"


def test_cli_session_resolution(mock_store, mock_common_state):
    mock_session_state = MagicMock()
    mock_session_state.name = "unique-session"
    mock_session_state.endpoint = "e1"
    mock_session_state.url = "http://url"
    mock_session_state.token = "token"
    mock_session_state.kernel_id = None

    # Setup for resolve_session
    mock_common_state.resolve_session.return_value = "unique-session"
    mock_store.get.return_value = mock_session_state

    result = runner.invoke(app, ["stop"])
    assert result.exit_code == 0
    mock_store.remove.assert_called_with("unique-session")


def test_cli_stop(mock_client, mock_store, mock_common_state):
    mock_session_state = MagicMock()
    mock_session_state.endpoint = "e1"
    mock_session_state.name = "s1"
    mock_session_state.url = "http://url"
    mock_session_state.token = "token"
    mock_session_state.kernel_id = None
    mock_store.get.return_value = mock_session_state

    mock_common_state.resolve_session.return_value = "s1"
    result = runner.invoke(app, ["stop", "-s", "s1"])
    assert result.exit_code == 0

    mock_client.unassign.assert_called_with("e1")
    mock_store.remove.assert_called_with("s1")


def test_cli_stop_missing_session(mock_client, mock_store, mock_common_state):
    mock_store.get.return_value = None
    mock_common_state.resolve_session.return_value = "no-such-session"

    result = runner.invoke(app, ["stop", "-s", "no-such-session"])

    assert result.exit_code == 1
    assert "[colab] Session 'no-such-session' not found." in result.stderr
    assert result.stdout == ""
    mock_client.unassign.assert_not_called()
    mock_store.remove.assert_not_called()


def test_cli_stop_pruned_session_exits_nonzero(tmp_path, mocker):
    from colab_cli.common import State
    from colab_cli.state import SessionState, StateStore

    config_file = str(tmp_path / "sessions.json")
    real_state = State()
    real_state._client = MagicMock()
    real_state._client.list_assignments.return_value = []
    real_state._history = MagicMock()
    StateStore(config_file).add(
        SessionState(name="stale", token="tok", url="https://url", endpoint="ep1")
    )
    mocker.patch("colab_cli.common.state", real_state)
    mocker.patch("colab_cli.cli.state", real_state)
    mocker.patch("colab_cli.auto_update.run_background_check")

    result = runner.invoke(app, ["--config", config_file, "stop", "-s", "stale"])

    assert result.exit_code == 1
    assert "[colab] Session 'stale' not found." in result.stderr
    assert result.stdout == ""
    assert StateStore(config_file).get("stale") is None
    real_state.client.unassign.assert_not_called()


def test_cli_stop_orphaned_session_by_endpoint(
    mock_client, mock_store, mock_common_state
):
    mock_store.get.return_value = None
    mock_common_state.resolve_session.return_value = "m-s-orphan123"
    mock_client.list_assignments.return_value = [MagicMock(endpoint="m-s-orphan123")]

    result = runner.invoke(app, ["stop", "-s", "m-s-orphan123"])

    assert result.exit_code == 0, result.output
    assert "Session terminated." in result.output
    mock_client.unassign.assert_called_once_with("m-s-orphan123")
    mock_store.remove.assert_not_called()


def test_cli_stop_by_endpoint_removes_matching_local_record(tmp_path, mocker):
    from colab_cli.common import State
    from colab_cli.state import SessionState, StateStore

    config_file = str(tmp_path / "sessions.json")
    real_state = State()
    real_state._client = MagicMock()
    real_state._client.list_assignments.return_value = [MagicMock(endpoint="ep-123")]
    real_state._history = MagicMock()
    StateStore(config_file).add(
        SessionState(name="demo", token="tok", url="https://url", endpoint="ep-123")
    )
    mocker.patch("colab_cli.common.state", real_state)
    mocker.patch("colab_cli.cli.state", real_state)
    mocker.patch("colab_cli.auto_update.run_background_check")

    result = runner.invoke(app, ["--config", config_file, "stop", "-s", "ep-123"])

    assert result.exit_code == 0, result.output
    real_state.client.unassign.assert_called_once_with("ep-123")
    assert StateStore(config_file).get("demo") is None


def test_cli_stop_unknown_endpoint_exits_nonzero(
    mock_client, mock_store, mock_common_state
):
    mock_store.get.return_value = None
    mock_common_state.resolve_session.return_value = "m-s-other"
    mock_client.list_assignments.return_value = [MagicMock(endpoint="m-s-orphan123")]

    result = runner.invoke(app, ["stop", "-s", "m-s-other"])

    assert result.exit_code == 1
    assert "[colab] Session 'm-s-other' not found." in result.stderr
    assert result.stdout == ""
    mock_client.unassign.assert_not_called()


def test_cli_stop_all(mock_client, mock_store, mock_common_state):
    sessions = {"s1": MagicMock(endpoint="e1"), "s2": MagicMock(endpoint="e2")}
    mock_common_state.sync_sessions.return_value = (sessions, [])

    result = runner.invoke(app, ["stop", "--all"])
    assert result.exit_code == 0
    assert "Stopped 2 session(s)" in result.output
    assert mock_client.unassign.call_args_list == [call("e1"), call("e2")]
    assert mock_store.remove.call_args_list == [call("s1"), call("s2")]


def test_cli_stop_all_no_sessions(mock_common_state):
    mock_common_state.sync_sessions.return_value = ({}, [])

    result = runner.invoke(app, ["stop", "--all"])
    assert result.exit_code == 0
    assert "No active sessions" in result.output


@pytest.mark.parametrize(
    "args",
    [
        ["stop", "-s", "s1", "--all"],
        ["stop", "--session", "s1", "--all"],
        ["stop", "-s", "", "--all"],
    ],
)
def test_cli_stop_rejects_session_with_all(
    mock_client, mock_store, mock_common_state, args
):
    result = runner.invoke(app, args)

    assert result.exit_code == 2
    assert "Cannot use --all with -s/--session." in result.stderr
    assert result.stdout == ""
    mock_common_state.sync_sessions.assert_not_called()
    mock_client.unassign.assert_not_called()
    mock_store.remove.assert_not_called()


def test_cli_sessions_prune(mock_common_state):
    mock_assignment = MagicMock()
    mock_session_state1 = MagicMock()

    mock_common_state.sync_sessions.return_value = (
        {"s1": mock_session_state1},
        [mock_assignment],
    )
    result = runner.invoke(app, ["sessions"])
    assert result.exit_code == 0


def test_cli_new_no_name(mock_client, mock_store):
    mock_res = MagicMock()
    mock_res.__class__ = PostAssignmentResponse
    mock_res.runtime_proxy_info.token = "t1"
    mock_res.runtime_proxy_info.url = "u1"
    mock_res.endpoint = "e1"
    mock_client.assign.return_value = mock_res

    result = runner.invoke(app, ["new"])
    assert result.exit_code == 0

    added_state = mock_store.add.call_args[0][0]
    assert len(added_state.name) == 6


def test_cli_new_default_is_cpu(mock_client, mock_store):
    """`colab new` with no flags must request a CPU runtime (no accelerator).
    A GPU/TPU should only be requested when --gpu or --tpu is explicitly set.
    """
    from colab_cli.client import Accelerator, Variant

    mock_res = MagicMock()
    mock_res.__class__ = PostAssignmentResponse
    mock_res.runtime_proxy_info.token = "t1"
    mock_res.runtime_proxy_info.url = "u1"
    mock_res.endpoint = "e1"
    mock_client.assign.return_value = mock_res

    result = runner.invoke(app, ["new"])
    assert result.exit_code == 0

    # The assign call must have used the DEFAULT (CPU) variant + NONE accelerator.
    _, kwargs = mock_client.assign.call_args
    assert kwargs["variant"] is Variant.DEFAULT
    assert kwargs["accelerator"] is Accelerator.NONE

    # The persisted SessionState should reflect the same.
    added_state = mock_store.add.call_args[0][0]
    assert added_state.variant == "DEFAULT"
    assert added_state.accelerator == "NONE"


def _make_post_response(
    endpoint="e1",
    variant=AssignmentVariant.DEFAULT,
    accelerator=Accelerator.NONE,
    machine_shape=Shape.STANDARD,
):
    payload = {
        "endpoint": endpoint,
        "variant": variant,
        "accelerator": accelerator,
        "runtimeProxyInfo": {
            "token": "t1",
            "tokenExpiresInSeconds": 3600,
            "url": "https://u1",
        },
    }
    if machine_shape is not None:
        payload["machineShape"] = machine_shape
    return PostAssignmentResponse.model_validate(payload)


def _make_listed_assignment(
    endpoint="e1",
    variant=AssignmentVariant.DEFAULT,
    accelerator=Accelerator.NONE,
    machine_shape=Shape.STANDARD,
):
    return ListedAssignment(
        endpoint=endpoint,
        variant=variant,
        accelerator=accelerator,
        machineShape=machine_shape,
        runtimeProxyInfo=RuntimeProxyInfo(
            token="t1", tokenExpiresInSeconds=3600, url="https://u1"
        ),
    )


@pytest.mark.parametrize(
    "flags,variant,accelerator,machine_shape",
    [
        (["-v"], AssignmentVariant.DEFAULT, Accelerator.NONE, Shape.STANDARD),
        (
            ["--verify", "--high-mem"],
            AssignmentVariant.DEFAULT,
            Accelerator.NONE,
            Shape.HIGH_RAM,
        ),
        (
            ["-v", "--gpu", "A100", "--high-mem"],
            AssignmentVariant.GPU,
            Accelerator.A100,
            Shape.HIGH_RAM,
        ),
        (
            ["--verify", "--gpu", "L4", "--high-mem"],
            AssignmentVariant.GPU,
            Accelerator.L4,
            Shape.STANDARD,
        ),
        (
            ["-v", "--tpu", "v5e1"],
            AssignmentVariant.TPU,
            Accelerator.V5E1,
            Shape.STANDARD,
        ),
    ],
)
def test_cli_new_verify_succeeds_on_matching_response(
    mock_client, mock_store, flags, variant, accelerator, machine_shape
):
    mock_client.assign.return_value = _make_post_response(
        variant=variant, accelerator=accelerator, machine_shape=machine_shape
    )

    result = runner.invoke(app, ["new", "-s", "verified-sess", *flags])

    assert result.exit_code == 0, result.output
    assert "Verified session 'verified-sess'" in result.output
    assert "Session READY." in result.output
    mock_client.list_assignments.assert_not_called()
    mock_client.unassign.assert_not_called()
    mock_store.remove.assert_not_called()


@pytest.mark.parametrize(
    "flags,actual_variant,actual_acc,actual_shape",
    [
        (
            ["-v", "--gpu", "A100"],
            AssignmentVariant.GPU,
            Accelerator.T4,
            Shape.STANDARD,
        ),
        (
            ["--verify", "--gpu", "T4"],
            AssignmentVariant.DEFAULT,
            Accelerator.NONE,
            Shape.STANDARD,
        ),
        (
            ["-v", "--gpu", "A100", "--high-mem"],
            AssignmentVariant.GPU,
            Accelerator.A100,
            Shape.STANDARD,
        ),
        (
            ["--verify"],
            AssignmentVariant.GPU,
            Accelerator.T4,
            Shape.STANDARD,
        ),
        (
            ["-v", "--tpu", "v5e1"],
            AssignmentVariant.TPU,
            Accelerator.V6E1,
            Shape.STANDARD,
        ),
    ],
)
def test_cli_new_verify_mismatch_stops_session_and_exits_1(
    mock_client,
    mock_store,
    mock_history,
    flags,
    actual_variant,
    actual_acc,
    actual_shape,
):
    mock_client.assign.return_value = _make_post_response(
        endpoint="ep-bad",
        variant=actual_variant,
        accelerator=actual_acc,
        machine_shape=actual_shape,
    )

    result = runner.invoke(app, ["new", "-s", "bad-sess", *flags])

    assert result.exit_code == 1
    assert "verification failed" in result.output.lower()
    assert "Session READY." not in result.output
    mock_client.unassign.assert_called_once_with("ep-bad")
    mock_store.remove.assert_called_once_with("bad-sess")
    mock_history.log_event.assert_any_call(
        "bad-sess", "session_terminated", {"reason": "verification_failed"}
    )


def test_cli_new_verify_falls_back_to_list_assignments_when_shape_missing(
    mock_client, mock_store
):
    mock_client.assign.return_value = _make_post_response(
        endpoint="ep1",
        variant=AssignmentVariant.GPU,
        accelerator=Accelerator.A100,
        machine_shape=None,
    )
    mock_client.list_assignments.return_value = [
        _make_listed_assignment(
            endpoint="ep1",
            variant=AssignmentVariant.GPU,
            accelerator=Accelerator.A100,
            machine_shape=Shape.STANDARD,
        )
    ]

    result = runner.invoke(
        app, ["new", "-s", "hm-sess", "--gpu", "A100", "--high-mem", "-v"]
    )

    assert result.exit_code == 1
    mock_client.list_assignments.assert_called_once_with()
    mock_client.unassign.assert_called_once_with("ep1")
    mock_store.remove.assert_called_once_with("hm-sess")


def test_cli_new_verify_accelerator_mismatch_without_shape_skips_list_assignments(
    mock_client, mock_store
):
    mock_client.assign.return_value = _make_post_response(
        endpoint="ep-nos",
        variant=AssignmentVariant.GPU,
        accelerator=Accelerator.T4,
        machine_shape=None,
    )

    result = runner.invoke(app, ["new", "-s", "acc-sess", "--gpu", "A100", "-v"])

    assert result.exit_code == 1
    assert "Shape: Unknown" in result.output
    mock_client.list_assignments.assert_not_called()
    mock_client.unassign.assert_called_once_with("ep-nos")
    mock_store.remove.assert_called_once_with("acc-sess")


def test_cli_new_verify_falls_back_to_list_assignments_for_recovered_assignment(
    mock_client, mock_store
):
    mock_client.assign.return_value = Assignment(
        endpoint="ep-rec",
        runtimeProxyInfo=RuntimeProxyInfo(
            token="t1", tokenExpiresInSeconds=3600, url="https://u1"
        ),
    )
    mock_client.list_assignments.return_value = [
        _make_listed_assignment(
            endpoint="ep-rec",
            variant=AssignmentVariant.GPU,
            accelerator=Accelerator.T4,
            machine_shape=Shape.STANDARD,
        )
    ]

    result = runner.invoke(app, ["new", "-s", "rec-sess", "--gpu", "T4", "--verify"])

    assert result.exit_code == 0, result.output
    mock_client.list_assignments.assert_called_once_with()
    mock_client.unassign.assert_not_called()


def test_cli_new_verify_missing_in_list_assignments_stops_and_exits_1(
    mock_client, mock_store
):
    mock_client.assign.return_value = Assignment(
        endpoint="ep-ghost",
        runtimeProxyInfo=RuntimeProxyInfo(
            token="t1", tokenExpiresInSeconds=3600, url="https://u1"
        ),
    )
    mock_client.list_assignments.return_value = []

    result = runner.invoke(app, ["new", "-s", "ghost-sess", "-v"])

    assert result.exit_code == 1
    assert "ep-ghost" in result.output
    mock_client.unassign.assert_called_once_with("ep-ghost")
    mock_store.remove.assert_called_once_with("ghost-sess")


def test_cli_new_verify_list_assignments_error_stops_and_exits_1(
    mock_client, mock_store
):
    mock_client.assign.return_value = Assignment(
        endpoint="ep-err",
        runtimeProxyInfo=RuntimeProxyInfo(
            token="t1", tokenExpiresInSeconds=3600, url="https://u1"
        ),
    )
    mock_client.list_assignments.side_effect = RuntimeError("network error")

    result = runner.invoke(app, ["new", "-s", "err-sess", "-v"])

    assert result.exit_code == 1
    assert "network error" in result.output
    mock_client.unassign.assert_called_once_with("ep-err")
    mock_store.remove.assert_called_once_with("err-sess")


def test_cli_new_verify_unassign_failure_still_exits_1_and_keeps_local_state(
    mock_client, mock_store
):
    mock_client.assign.return_value = _make_post_response(
        endpoint="ep-stuck",
        variant=AssignmentVariant.DEFAULT,
        accelerator=Accelerator.NONE,
        machine_shape=Shape.STANDARD,
    )
    mock_client.unassign.side_effect = RuntimeError("unassign failed")

    result = runner.invoke(app, ["new", "-s", "stuck-sess", "--gpu", "T4", "-v"])

    assert result.exit_code == 1
    assert "Failed to stop session 'stuck-sess'" in result.output
    mock_client.unassign.assert_called_once_with("ep-stuck")
    mock_store.remove.assert_not_called()


def test_cli_help():
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "Usage:" in result.output
    assert "Options" in result.output
    assert "Commands" in result.output


def _extract_command_names(help_output: str) -> list[str]:
    """Parse the command list out of a Typer/Click help output rendered
    inside the `╭─ Commands ─...` rich box. Returns names in the order they
    appear.
    """
    lines = click.unstyle(help_output).splitlines()
    in_commands = False
    names = []
    for line in lines:
        if "Commands" in line and ("─" in line or "-" in line):
            in_commands = True
            continue
        if in_commands:
            stripped = line.strip()
            if stripped.startswith("╰") or stripped.startswith("`"):
                break
            # Lines look like:  "│ help        Show help for a command. │"
            # Strip the rich box characters.
            inner = stripped.strip("│").strip()
            if not inner:
                continue
            tok = inner.split()[0]
            names.append(tok)
    return names


def test_cli_help_commands_sorted_alphabetically():
    """`colab --help` should list subcommands in alphabetical order so that
    users (and docs) can find them deterministically."""
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    names = _extract_command_names(result.output)
    assert names, f"Could not parse command names from help output:\n{result.output}"
    assert names == sorted(names), (
        f"Commands are not alphabetically sorted.\nGot:    {names}\n"
        f"Wanted: {sorted(names)}"
    )


def test_cli_help_subcommand_commands_sorted_alphabetically():
    """`colab help` (the help subcommand, no argument) should also list
    subcommands alphabetically — it shares the parent group's renderer."""
    result = runner.invoke(app, ["help"])
    assert result.exit_code == 0
    names = _extract_command_names(result.output)
    assert names, f"Could not parse command names from help output:\n{result.output}"
    assert names == sorted(names), (
        f"`colab help` commands are not alphabetically sorted.\nGot:    {names}\n"
        f"Wanted: {sorted(names)}"
    )


def test_cli_no_args():
    result = runner.invoke(app, [])
    # Typer with no_args_is_help=True might return 0 or 2 depending on version/config
    assert result.exit_code in [0, 2]


def test_cli_console_removed():
    assert "console" not in typer.main.get_command(app).commands

    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0, result.output
    names = _extract_command_names(result.output)
    assert names, result.output
    assert "ssh" in names, result.output
    assert "console" not in names, result.output

    result = runner.invoke(app, ["console"])
    assert result.exit_code == click.UsageError.exit_code, result.output
    assert "No such command" in result.output, result.output


@patch("colab_cli.commands.files.ContentsClient")
def test_cli_ls(mock_contents_class, mock_store, mock_common_state):
    mock_session_state = MagicMock()
    mock_store.get.return_value = mock_session_state

    mock_contents = mock_contents_class.return_value
    mock_contents.list_dir.return_value = {
        "type": "directory",
        "content": [
            {"name": "a_dir", "type": "directory"},
            {"name": "b_file", "type": "file"},
        ],
    }

    mock_common_state.resolve_session.return_value = "s1"
    result = runner.invoke(app, ["ls", "-s", "s1", "content"])
    assert result.exit_code == 0

    assert "a_dir/" in result.output
    assert "b_file" in result.output


@patch("colab_cli.commands.files.ContentsClient")
def test_cli_rm(mock_contents_class, mock_store, mock_common_state):
    mock_session_state = MagicMock()
    mock_store.get.return_value = mock_session_state

    mock_common_state.resolve_session.return_value = "s1"
    result = runner.invoke(app, ["rm", "-s", "s1", "content/file.txt"])
    assert result.exit_code == 0

    mock_contents_class.return_value.rm.assert_called_once_with("content/file.txt")
    assert "Deleted content/file.txt" in result.output


@patch("colab_cli.commands.files.os.path.isfile")
@patch("colab_cli.commands.files.ContentsClient")
def test_cli_upload(mock_contents_class, mock_isfile, mock_store, mock_common_state):
    mock_session_state = MagicMock()
    mock_store.get.return_value = mock_session_state
    mock_isfile.return_value = True

    mock_common_state.resolve_session.return_value = "s1"
    result = runner.invoke(app, ["upload", "-s", "s1", "local.txt", "remote.txt"])
    assert result.exit_code == 0

    mock_contents_class.return_value.upload.assert_called_once_with(
        "local.txt", "remote.txt"
    )
    assert "Uploaded 'local.txt' to 'remote.txt'" in result.output


@patch("colab_cli.commands.files.ContentsClient")
def test_cli_download(mock_contents_class, mock_store, mock_common_state):
    mock_session_state = MagicMock()
    mock_store.get.return_value = mock_session_state

    mock_common_state.resolve_session.return_value = "s1"
    result = runner.invoke(app, ["download", "-s", "s1", "remote.txt", "local.txt"])
    assert result.exit_code == 0

    mock_contents_class.return_value.download.assert_called_once_with(
        "remote.txt", "local.txt"
    )
    assert "Downloaded 'remote.txt' to 'local.txt'" in result.output


@patch("colab_cli.commands.files.ContentsClient")
@patch("click.edit")
def test_cli_edit_no_changes(
    mock_edit, mock_contents_class, mock_store, mock_common_state
):
    mock_session_state = MagicMock()
    mock_store.get.return_value = mock_session_state

    mock_common_state.resolve_session.return_value = "s1"

    # Simulate editor making no changes by not modifying the file
    def mock_edit_side_effect(filename, **kwargs):
        pass

    mock_edit.side_effect = mock_edit_side_effect

    result = runner.invoke(app, ["edit", "-s", "s1", "remote.txt"])

    assert result.exit_code == 0
    mock_contents_class.return_value.download.assert_called_once()
    mock_contents_class.return_value.upload.assert_not_called()
    assert "No changes made to 'remote.txt'" in result.output


@patch("colab_cli.commands.files.ContentsClient")
@patch("click.edit")
def test_cli_edit_with_changes(
    mock_edit, mock_contents_class, mock_store, mock_common_state
):
    mock_session_state = MagicMock()
    mock_store.get.return_value = mock_session_state

    mock_common_state.resolve_session.return_value = "s1"

    # Simulate editor modifying the file
    def mock_edit_side_effect(filename, **kwargs):
        time.sleep(0.01)  # Ensure mtime differs if checking by mtime
        with open(filename, "a") as f:
            f.write("new content")

    mock_edit.side_effect = mock_edit_side_effect

    result = runner.invoke(app, ["edit", "-s", "s1", "remote.txt"])

    assert result.exit_code == 0
    mock_contents_class.return_value.download.assert_called_once()
    mock_contents_class.return_value.upload.assert_called_once()
    assert "Edited and uploaded 'remote.txt'" in result.output


def _make_400_error(message="Bad Request"):
    """Build a ColabRequestError shaped like a 400 from the assign endpoint."""
    response = MagicMock()
    response.status_code = 400
    response.reason = "Bad Request"
    return ColabRequestError(message, request=MagicMock(), response=response)


def test_cli_new_400_with_gpu_shows_friendly_error(mock_client, mock_store):
    """A 400 from `assign` when a GPU was requested should surface a friendly
    message naming the accelerator and exit non-zero, NOT raise a traceback."""
    mock_client.assign.side_effect = _make_400_error()

    result = runner.invoke(app, ["new", "--gpu", "A100"])

    assert result.exit_code != 0
    # Friendly message should mention the accelerator we asked for
    assert "A100" in result.output
    # And give actionable hints
    assert "quota" in result.output.lower() or "entitle" in result.output.lower()
    # No partial state should be saved
    mock_store.add.assert_not_called()


def test_cli_new_400_with_tpu_shows_friendly_error(mock_client, mock_store):
    mock_client.assign.side_effect = _make_400_error()

    result = runner.invoke(app, ["new", "--tpu", "v5e1"])

    assert result.exit_code != 0
    assert "V5E1" in result.output
    mock_store.add.assert_not_called()


def test_cli_new_400_without_accelerator_propagates(mock_client, mock_store):
    """If a 400 happens for a default (CPU) request, we cannot blame an
    accelerator. The error should propagate so the user sees the real cause
    rather than a misleading 'no quota' message.
    """
    mock_client.assign.side_effect = _make_400_error()

    # Default `colab new` requests CPU (no --gpu, no --tpu).
    result = runner.invoke(app, ["new"])

    assert result.exit_code != 0
    # The error message should NOT pretend it was an accelerator quota issue.
    assert "quota" not in result.output.lower()


def test_cli_new_non_400_error_propagates(mock_client, mock_store):
    """Errors with non-400 status should NOT be caught by the friendly
    accelerator handler."""
    response = MagicMock()
    response.status_code = 500
    response.reason = "Internal Server Error"
    mock_client.assign.side_effect = ColabRequestError(
        "boom", request=MagicMock(), response=response
    )

    result = runner.invoke(app, ["new", "--gpu", "A100"])

    assert result.exit_code != 0
    # Should not present the 400-specific friendly text
    assert "quota" not in result.output.lower()
    mock_store.add.assert_not_called()


def test_cli_new_412_with_gpu_shows_friendly_error(mock_client, mock_store):
    """A 412 from `assign` (TooManyAssignmentsError) should surface a
    friendly message and exit non-zero, NOT raise a traceback."""
    mock_client.assign.side_effect = TooManyAssignmentsError("Precondition Failed")

    result = runner.invoke(app, ["new", "--gpu", "T4"])

    assert result.exit_code != 0
    assert "precondition" in result.output.lower()
    mock_store.add.assert_not_called()


def test_cli_new_412_without_accelerator_shows_friendly_error(mock_client, mock_store):
    """The 412 handling also applies to a plain CPU request, since it can
    mean too many active sessions rather than an accelerator problem."""
    mock_client.assign.side_effect = TooManyAssignmentsError("Precondition Failed")

    result = runner.invoke(app, ["new"])

    assert result.exit_code != 0
    assert "precondition" in result.output.lower()
    mock_store.add.assert_not_called()


@pytest.mark.parametrize("status", [502, 503, 504])
def test_cli_new_transient_http_error_shows_friendly_error(
    mock_client, mock_store, status
):
    response = MagicMock()
    response.status_code = status
    response.reason = "Service Unavailable"
    mock_client.assign.side_effect = ColabRequestError(
        "unavailable", request=MagicMock(), response=response
    )

    result = runner.invoke(app, ["new", "--gpu", "G4"])

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert f"HTTP {status}" in result.output
    assert "G4" in result.output
    assert "https://colab.research.google.com/" in result.output
    assert "terms of service" in result.output.lower()
    assert "colab sessions" in result.output
    mock_store.add.assert_not_called()


def test_cli_new_503_high_mem_mentions_high_mem_fallback(mock_client, mock_store):
    response = MagicMock()
    response.status_code = 503
    response.reason = "Service Unavailable"
    mock_client.assign.side_effect = ColabRequestError(
        "unavailable", request=MagicMock(), response=response
    )

    result = runner.invoke(app, ["new", "--gpu", "A100", "--high-mem"])

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "--high-mem" in result.output
    mock_store.add.assert_not_called()


def test_cli_new_read_timeout_shows_friendly_error(mock_client, mock_store):
    mock_client.assign.side_effect = requests.exceptions.ReadTimeout("timed out")

    result = runner.invoke(app, ["new", "--gpu", "A100"])

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "timed out" in result.output.lower()
    assert "A100" in result.output
    assert "colab sessions" in result.output
    assert "COLAB_CLI_REQUEST_TIMEOUT" in result.output
    mock_store.add.assert_not_called()


@pytest.mark.parametrize(
    "args,env,expected",
    [
        (["sessions"], {}, None),
        (["--public-api", "sessions"], {}, True),
        (["--no-public-api", "sessions"], {}, False),
        (["sessions"], {"COLAB_CLI_PUBLIC_API": "1"}, True),
        (["sessions"], {"COLAB_CLI_PUBLIC_API": "0"}, False),
        (["--no-public-api", "sessions"], {"COLAB_CLI_PUBLIC_API": "1"}, False),
    ],
)
def test_cli_public_api_flag_and_env(args, env, expected):
    from colab_cli import cli

    result = runner.invoke(app, args, env=env)
    assert result.exit_code == 0
    assert cli.state.use_public_api is expected


@pytest.mark.parametrize(
    "setting_val,args,env,expected",
    [
        (True, ["sessions"], {}, True),
        (True, ["--no-public-api", "sessions"], {}, False),
        (True, ["sessions"], {"COLAB_CLI_PUBLIC_API": "0"}, False),
        (False, ["sessions"], {}, False),
        (False, ["--public-api", "sessions"], {}, True),
        (False, ["sessions"], {"COLAB_CLI_PUBLIC_API": "1"}, True),
    ],
)
def test_cli_public_api_respects_settings_json(
    tmp_path, mocker, setting_val, args, env, expected
):
    from colab_cli.common import State
    from colab_cli.state import SettingsStore

    real_state = State()
    real_state._settings_store = SettingsStore(str(tmp_path / "settings.json"))
    real_state._settings_store.save(Settings(use_public_api=setting_val))
    mocker.patch("colab_cli.common.state", real_state)
    mocker.patch("colab_cli.cli.state", real_state)
    mocker.patch("colab_cli.common.get_credentials", return_value=MagicMock())
    mocker.patch("colab_cli.client.Client.list_assignments", return_value=[])
    mocker.patch("colab_cli.auto_update.run_background_check")

    config_file = str(tmp_path / "sessions.json")
    result = runner.invoke(app, ["--config", config_file, *args], env=env)

    assert result.exit_code == 0, result.output
    assert real_state.client.use_public_api is expected


def test_cli_test_public_api_hidden_and_reports_status(mock_common_state):
    help_res = runner.invoke(app, ["--help"])
    assert "test-public-api" not in help_res.output

    sub_help = runner.invoke(app, ["test-public-api", "--help"])
    assert sub_help.exit_code == 0

    mock_common_state.client.check_api_access.return_value = (False, True)
    res = runner.invoke(app, ["test-public-api"])
    assert res.exit_code == 0
    assert "Public API" in res.output
    assert "Tunnel API" in res.output


def test_cli_logout_removes_token(mock_common_state, mock_store, mocker):
    mock_store.list.return_value = {}
    mock_common_state.settings_store.load.return_value = Settings()
    m_clear = mocker.patch("colab_cli.auth.clear_oauth_token", return_value=True)
    m_creds = mocker.patch("colab_cli.auth.get_credentials")
    m_update = mocker.patch("colab_cli.auto_update.run_background_check")

    res = runner.invoke(app, ["logout"])

    assert res.exit_code == 0
    m_clear.assert_called_once_with()
    m_creds.assert_not_called()
    m_update.assert_not_called()
    assert "Logged out." in res.stdout


def test_cli_logout_already_logged_out(mock_common_state, mock_store, mocker):
    mock_store.list.return_value = {}
    mock_common_state.settings_store.load.return_value = Settings()
    m_clear = mocker.patch("colab_cli.auth.clear_oauth_token", return_value=False)

    res = runner.invoke(app, ["logout"])

    assert res.exit_code == 0
    m_clear.assert_called_once_with()
    assert "Already logged out." in res.stdout


def test_cli_logout_invalidates_session_tokens_and_warns(
    mock_common_state, mock_store, mocker
):
    sess = SessionState(
        name="s1",
        token="live-proxy-token",
        url="https://u",
        endpoint="e1",
        token_expires_at=datetime.now(timezone.utc) + timedelta(minutes=50),
    )
    mock_store.list.return_value = {"s1": sess}
    mock_common_state.settings_store.load.return_value = Settings()
    mocker.patch("colab_cli.auth.clear_oauth_token", return_value=True)

    res = runner.invoke(app, ["logout"])

    assert res.exit_code == 0
    assert sess.token == ""
    assert sess.token_expires_at is None
    mock_store.add.assert_called_once_with(sess)
    assert "Logged out." in res.stdout
    assert "1 local session(s)" in res.stderr
    assert "previous account" in res.stderr


def test_cli_logout_resets_cached_api_capabilities(
    mock_common_state, mock_store, mocker
):
    mock_store.list.return_value = {}
    settings = Settings(public_api_supported=True, tunnel_api_supported=False)
    mock_common_state.settings_store.load.return_value = settings
    mocker.patch("colab_cli.auth.clear_oauth_token", return_value=True)

    res = runner.invoke(app, ["logout"])

    assert res.exit_code == 0
    assert settings.public_api_supported is None
    assert settings.tunnel_api_supported is None
    mock_common_state.settings_store.save.assert_called_once_with(settings)


def test_cli_logout_store_error_warns_without_crashing(
    mock_common_state, mock_store, mocker
):
    mock_store.list.side_effect = TimeoutError("lock timeout")
    mock_common_state.settings_store.load.return_value = Settings()
    mocker.patch("colab_cli.auth.clear_oauth_token", return_value=True)

    res = runner.invoke(app, ["logout"])

    assert res.exit_code == 0
    assert "Logged out." in res.stdout
    assert "Warning:" in res.stderr


def test_cli_logout_keyring_error_exits_nonzero(mock_common_state, mock_store, mocker):
    mock_store.list.return_value = {}
    mocker.patch("colab_cli.auth.clear_oauth_token", side_effect=KeyringError("denied"))

    res = runner.invoke(app, ["logout"])

    assert res.exit_code == 1
    assert "Failed to clear OAuth token" in res.stderr


def test_cli_logout_adc_prints_gcloud_hint(mock_common_state, mocker):
    mocker.patch("colab_cli.cli.state", mock_common_state)
    m_clear = mocker.patch("colab_cli.auth.clear_oauth_token")

    res = runner.invoke(app, ["--auth", "adc", "logout"])

    assert res.exit_code == 0
    assert mock_common_state.auth_provider == AuthProvider.ADC
    m_clear.assert_not_called()
    assert "gcloud auth application-default revoke" in res.output
