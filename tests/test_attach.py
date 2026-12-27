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

from datetime import datetime, timedelta, timezone

from typer.testing import CliRunner

from colab_cli.cli import app
from colab_cli.client import (
    Accelerator,
    AssignmentVariant,
    ListedAssignment,
    RuntimeProxyInfo,
    Shape,
)
from colab_cli.state import SessionState

runner = CliRunner()


def _assignment(
    endpoint: str = "gpu-a100-1",
    accelerator: Accelerator = Accelerator.A100,
    variant: AssignmentVariant = AssignmentVariant.GPU,
    shape: Shape = Shape.STANDARD,
) -> ListedAssignment:
    return ListedAssignment(
        accelerator=accelerator,
        endpoint=endpoint,
        variant=variant,
        machineShape=shape,
        runtimeProxyInfo=RuntimeProxyInfo(
            token=f"tok-{endpoint}",
            tokenExpiresInSeconds=3600,
            url=f"https://{endpoint}.colab.dev",
        ),
    )


def test_attach_single_untracked_assignment_auto(mock_common_state):
    a = _assignment("gpu-a100-abc", Accelerator.A100, AssignmentVariant.GPU, Shape.HIGH_RAM)
    mock_common_state.sync_sessions.return_value = ({}, [a])
    mock_common_state.store.get.return_value = None

    result = runner.invoke(app, ["attach", "-s", "my-a100"])
    assert result.exit_code == 0, result.output
    assert "Attached session 'my-a100' -> gpu-a100-abc" in result.output

    added = mock_common_state.store.add.call_args[0][0]
    assert added.name == "my-a100"
    assert added.endpoint == "gpu-a100-abc"
    assert added.token == "tok-gpu-a100-abc"
    assert added.url == "https://gpu-a100-abc.colab.dev"
    assert added.variant == "GPU"
    assert added.accelerator == "A100"
    assert added.machine_shape == "HIGH_RAM"
    assert added.token_expires_at > datetime.now(timezone.utc) + timedelta(minutes=55)
    mock_common_state.history.log_event.assert_called_once()


def test_attach_explicit_endpoint_when_multiple_exist(mock_common_state):
    a1 = _assignment("gpu-g4-1", Accelerator.G4)
    a2 = _assignment("gpu-a100-2", Accelerator.A100)
    mock_common_state.sync_sessions.return_value = ({}, [a1, a2])
    mock_common_state.store.get.return_value = None

    result = runner.invoke(app, ["attach", "gpu-g4-1", "-s", "g4"])
    assert result.exit_code == 0, result.output
    added = mock_common_state.store.add.call_args[0][0]
    assert added.name == "g4"
    assert added.endpoint == "gpu-g4-1"
    assert added.accelerator == "G4"


def test_attach_multiple_untracked_without_endpoint_exits_2(mock_common_state):
    a1 = _assignment("gpu-g4-1", Accelerator.G4)
    a2 = _assignment("gpu-a100-2", Accelerator.A100)
    mock_common_state.sync_sessions.return_value = ({}, [a1, a2])

    result = runner.invoke(app, ["attach"])
    assert result.exit_code == 2
    assert "gpu-g4-1" in result.output
    assert "gpu-a100-2" in result.output
    mock_common_state.store.add.assert_not_called()


def test_attach_already_tracked_endpoint_is_idempotent(mock_common_state):
    a = _assignment("gpu-a100-1", Accelerator.A100)
    existing = SessionState(
        name="existing",
        token="tok",
        url="https://gpu-a100-1.colab.dev",
        endpoint="gpu-a100-1",
    )
    mock_common_state.sync_sessions.return_value = ({"existing": existing}, [a])

    result = runner.invoke(app, ["attach", "gpu-a100-1"])
    assert result.exit_code == 0
    assert "already tracked as session 'existing'" in result.output
    mock_common_state.store.add.assert_not_called()


def test_attach_rejects_duplicate_local_session_name(mock_common_state):
    a = _assignment("gpu-a100-new", Accelerator.A100)
    mock_common_state.sync_sessions.return_value = ({}, [a])
    mock_common_state.store.get.return_value = SessionState(
        name="taken", token="t", url="u", endpoint="other"
    )

    result = runner.invoke(app, ["attach", "gpu-a100-new", "-s", "taken"])
    assert result.exit_code == 1
    assert "already exists locally" in result.output
    mock_common_state.store.add.assert_not_called()


def test_attach_no_active_server_assignments_exits_1(mock_common_state):
    mock_common_state.sync_sessions.return_value = ({}, [])

    result = runner.invoke(app, ["attach"])
    assert result.exit_code == 1
    assert "No active sessions found on server" in result.output
