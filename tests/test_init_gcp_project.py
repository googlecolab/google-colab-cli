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

import re
import subprocess
from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

from colab_cli.auth import AuthProvider
from colab_cli.cli import app
from colab_cli.common import State
from colab_cli.state import Settings, SettingsStore

runner = CliRunner()

COMMAND = "init-gcp-project-for-public-api"
PROJECT = "my-proj"
GCLOUD = "/usr/bin/gcloud"
ADC_PROBE = [GCLOUD, "auth", "application-default", "print-access-token"]
LOGIN = [
    GCLOUD,
    "auth",
    "application-default",
    "login",
    "--scopes=openid,"
    "https://www.googleapis.com/auth/cloud-platform,"
    "https://www.googleapis.com/auth/userinfo.email,"
    "https://www.googleapis.com/auth/colaboratory",
]
DESCRIBE = [GCLOUD, "projects", "describe", PROJECT]
CREATE = [GCLOUD, "projects", "create", PROJECT]
CONFIGURE = [
    [
        GCLOUD,
        "services",
        "enable",
        "colaboratory.googleapis.com",
        f"--project={PROJECT}",
    ],
    [GCLOUD, "auth", "application-default", "set-quota-project", PROJECT],
    [*LOGIN, f"--billing-project={PROJECT}"],
]


@pytest.fixture
def cli_state(tmp_path, mocker):
    state = State()
    state._settings_store = SettingsStore(str(tmp_path / "settings.json"))
    state._settings_store.save(Settings(use_public_api=True))
    state._client = MagicMock()
    mocker.patch("colab_cli.common.state", state)
    mocker.patch("colab_cli.cli.state", state)
    mocker.patch("colab_cli.auto_update.run_background_check")
    return state


@pytest.fixture
def verify_calls(cli_state, mocker):
    """Records each verification step with the quota project and client it saw."""
    calls = []
    for name in ("whoami", "test_public_api"):
        mocker.patch(
            f"colab_cli.commands.utility.{name}",
            side_effect=lambda name=name: calls.append(
                (name, cli_state.settings_store.load().quota_project, cli_state._client)
            ),
        )
    return calls


def _mock_gcloud(mocker, returncodes):
    mocker.patch("shutil.which", return_value=GCLOUD)
    return mocker.patch(
        "subprocess.run",
        side_effect=[
            subprocess.CompletedProcess(args=[], returncode=rc) for rc in returncodes
        ],
    )


def _commands(mock_run):
    return [c.args[0] for c in mock_run.call_args_list]


def test_new_project_is_created_configured_saved_and_verified(
    cli_state, verify_calls, mocker
):
    mock_update = mocker.patch("colab_cli.auto_update.run_background_check")
    mock_run = _mock_gcloud(mocker, [1, 0, 1, 0, 0, 0, 0])

    result = runner.invoke(app, [COMMAND, "--new-project-name", PROJECT])

    assert result.exit_code == 0, result.output
    assert _commands(mock_run) == [ADC_PROBE, LOGIN, DESCRIBE, CREATE, *CONFIGURE]
    quiet = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    assert mock_run.call_args_list[0].kwargs == quiet
    assert mock_run.call_args_list[2].kwargs == quiet
    saved = cli_state.settings_store.load()
    assert saved.quota_project == PROJECT
    assert saved.use_public_api is True
    assert verify_calls == [
        ("whoami", PROJECT, None),
        ("test_public_api", PROJECT, None),
    ]
    mock_update.assert_not_called()


def test_existing_project_skips_login_and_create(cli_state, verify_calls, mocker):
    mock_run = _mock_gcloud(mocker, [0, 0, 0, 0, 0])

    result = runner.invoke(app, ["--auth=adc", COMMAND, "--existing-project", PROJECT])

    assert result.exit_code == 0, result.output
    assert _commands(mock_run) == [ADC_PROBE, DESCRIBE, *CONFIGURE]
    assert "skipping initial login" in result.output
    assert cli_state.auth_provider == AuthProvider.ADC
    assert cli_state.settings_store.load().quota_project == PROJECT
    assert [name for name, _, _ in verify_calls] == ["whoami", "test_public_api"]


@pytest.mark.parametrize(
    "args",
    [[], ["--existing-project", "", "--new-project-name", " "]],
    ids=["no_flags", "blank_flags"],
)
def test_unset_or_blank_flags_create_project_with_random_default_name(
    cli_state, verify_calls, mocker, args
):
    mock_run = _mock_gcloud(mocker, [0, 1, 0, 0, 0, 0] * 2)

    names = []
    for _ in range(2):
        result = runner.invoke(app, [COMMAND, *args])
        assert result.exit_code == 0, result.output
        names.append(cli_state.settings_store.load().quota_project)

    assert all(re.fullmatch(r"colab-cli-public-api-[0-9a-f]{8}", n) for n in names)
    assert names[0] != names[1]
    assert _commands(mock_run)[1:3] == [
        [GCLOUD, "projects", "describe", names[0]],
        [GCLOUD, "projects", "create", names[0]],
    ]


@pytest.mark.parametrize(
    "args",
    [
        ["--existing-project", "a", "--new-project-name", "b"],
        [PROJECT],
        ["--project", PROJECT],
    ],
    ids=["both", "positional", "old_project_flag"],
)
def test_invalid_arguments_exit_2_before_running_gcloud(
    cli_state, verify_calls, mocker, args
):
    mock_run = _mock_gcloud(mocker, [])

    result = runner.invoke(app, [COMMAND, *args])

    assert result.exit_code == 2
    mock_run.assert_not_called()
    assert cli_state.settings_store.load().quota_project is None
    assert verify_calls == []


@pytest.mark.parametrize(
    "flag,describe_returncode,hint",
    [
        ("--existing-project", 1, "--new-project-name"),
        ("--new-project-name", 0, "--existing-project"),
    ],
    ids=["existing_not_found", "new_already_exists"],
)
def test_project_existence_mismatch_exits_1_without_changes(
    cli_state, verify_calls, mocker, flag, describe_returncode, hint
):
    mock_run = _mock_gcloud(mocker, [0, describe_returncode])

    result = runner.invoke(app, [COMMAND, flag, PROJECT])

    assert result.exit_code == 1
    assert _commands(mock_run) == [ADC_PROBE, DESCRIBE]
    assert PROJECT in result.output
    assert hint in result.output
    assert cli_state.settings_store.load().quota_project is None
    assert verify_calls == []


def test_missing_gcloud_cannot_create_project_and_prints_manual_steps(
    cli_state, verify_calls, mocker
):
    mocker.patch("shutil.which", return_value=None)

    result = runner.invoke(app, [COMMAND, "--new-project-name", PROJECT])

    assert result.exit_code == 1
    assert "https://console.cloud.google.com/projectcreate" in result.output
    assert (
        "https://console.cloud.google.com/apis/library/colaboratory.googleapis.com"
        in result.output
    )
    assert f"colab {COMMAND} --existing-project <PROJECT_ID>" in result.output
    assert cli_state.settings_store.load().quota_project is None
    assert verify_calls == []


def test_missing_gcloud_saves_and_verifies_existing_project(
    cli_state, verify_calls, mocker
):
    mocker.patch("shutil.which", return_value=None)
    mock_run = mocker.patch("subprocess.run")

    result = runner.invoke(app, [COMMAND, "--existing-project", PROJECT])

    assert result.exit_code == 0, result.output
    mock_run.assert_not_called()
    assert cli_state.settings_store.load().quota_project == PROJECT
    assert verify_calls == [
        ("whoami", PROJECT, None),
        ("test_public_api", PROJECT, None),
    ]


@pytest.mark.parametrize(
    "returncodes",
    [
        [1, 2],
        [0, 1, 3],
        [0, 1, 0, 4],
        [0, 1, 0, 0, 5],
        [0, 1, 0, 0, 0, 6],
    ],
    ids=["login", "create", "enable", "set_quota_project", "relogin"],
)
def test_gcloud_failure_aborts_with_its_exit_code(
    cli_state, verify_calls, mocker, returncodes
):
    mock_run = _mock_gcloud(mocker, returncodes)

    result = runner.invoke(app, [COMMAND, "--new-project-name", PROJECT])

    assert result.exit_code == returncodes[-1]
    assert mock_run.call_count == len(returncodes)
    assert cli_state.settings_store.load().quota_project is None
    assert verify_calls == []
