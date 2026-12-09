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

import subprocess
from unittest.mock import MagicMock, call

import pytest
from typer.testing import CliRunner

from colab_cli.auth import AuthProvider
from colab_cli.cli import app
from colab_cli.common import State
from colab_cli.state import Settings, SettingsStore

runner = CliRunner()

EXPECTED_PROJECT = "colab-cli-public-api-project"
EXPECTED_SCOPES_FLAG = (
    "--scopes=openid,"
    "https://www.googleapis.com/auth/cloud-platform,"
    "https://www.googleapis.com/auth/userinfo.email,"
    "https://www.googleapis.com/auth/colaboratory"
)


def _completed(returncode: int = 0) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=returncode)


def test_init_gcp_project_visible_in_help():
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "init-gcp-project-for-public-api" in result.output


def test_init_gcp_project_creates_project_saves_settings_and_verifies(tmp_path, mocker):
    store = SettingsStore(str(tmp_path / "settings.json"))
    store.save(Settings(enable_update_check=False))
    real_state = State()
    real_state._settings_store = store
    stale_client = MagicMock()
    real_state._client = stale_client
    mocker.patch("colab_cli.common.state", real_state)
    mocker.patch("colab_cli.cli.state", real_state)
    mock_update = mocker.patch("colab_cli.auto_update.run_background_check")
    mocker.patch("shutil.which", return_value="/usr/bin/gcloud")
    mock_run = mocker.patch(
        "subprocess.run",
        side_effect=[
            _completed(1),
            _completed(0),
            _completed(1),
            _completed(0),
            _completed(0),
            _completed(0),
            _completed(0),
        ],
    )
    events = []
    mocker.patch(
        "colab_cli.commands.utility.whoami",
        side_effect=lambda: events.append(
            ("whoami", real_state.auth_provider, store.load().quota_project)
        ),
    )
    mocker.patch(
        "colab_cli.commands.utility.test_public_api",
        side_effect=lambda: events.append(
            ("test_public_api", real_state.auth_provider, real_state._client)
        ),
    )

    result = runner.invoke(app, ["init-gcp-project-for-public-api"])

    assert result.exit_code == 0, result.output
    mock_update.assert_not_called()
    assert mock_run.call_args_list == [
        call(
            [
                "/usr/bin/gcloud",
                "auth",
                "application-default",
                "print-access-token",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ),
        call(
            [
                "/usr/bin/gcloud",
                "auth",
                "application-default",
                "login",
                EXPECTED_SCOPES_FLAG,
            ]
        ),
        call(
            ["/usr/bin/gcloud", "projects", "describe", EXPECTED_PROJECT],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ),
        call(["/usr/bin/gcloud", "projects", "create", EXPECTED_PROJECT]),
        call(
            [
                "/usr/bin/gcloud",
                "services",
                "enable",
                "colaboratory.googleapis.com",
                f"--project={EXPECTED_PROJECT}",
            ]
        ),
        call(
            [
                "/usr/bin/gcloud",
                "auth",
                "application-default",
                "set-quota-project",
                EXPECTED_PROJECT,
            ]
        ),
        call(
            [
                "/usr/bin/gcloud",
                "auth",
                "application-default",
                "login",
                EXPECTED_SCOPES_FLAG,
                f"--billing-project={EXPECTED_PROJECT}",
            ]
        ),
    ]
    saved = store.load()
    assert saved.quota_project == EXPECTED_PROJECT
    assert saved.enable_update_check is False
    assert events == [
        ("whoami", AuthProvider.OAUTH2, EXPECTED_PROJECT),
        ("test_public_api", AuthProvider.OAUTH2, None),
    ]


def test_init_gcp_project_skips_initial_login_and_create_when_ready(tmp_path, mocker):
    store = SettingsStore(str(tmp_path / "settings.json"))
    real_state = State()
    real_state._settings_store = store
    mocker.patch("colab_cli.common.state", real_state)
    mocker.patch("colab_cli.cli.state", real_state)
    mocker.patch("colab_cli.auto_update.run_background_check")
    mocker.patch("shutil.which", return_value="gcloud")
    mock_run = mocker.patch("subprocess.run", return_value=_completed(0))
    mocker.patch("colab_cli.commands.utility.whoami")
    mocker.patch("colab_cli.commands.utility.test_public_api")

    result = runner.invoke(app, ["--auth=adc", "init-gcp-project-for-public-api"])

    assert result.exit_code == 0, result.output
    commands = [c.args[0] for c in mock_run.call_args_list]
    assert commands == [
        ["gcloud", "auth", "application-default", "print-access-token"],
        ["gcloud", "projects", "describe", EXPECTED_PROJECT],
        [
            "gcloud",
            "services",
            "enable",
            "colaboratory.googleapis.com",
            f"--project={EXPECTED_PROJECT}",
        ],
        [
            "gcloud",
            "auth",
            "application-default",
            "set-quota-project",
            EXPECTED_PROJECT,
        ],
        [
            "gcloud",
            "auth",
            "application-default",
            "login",
            EXPECTED_SCOPES_FLAG,
            f"--billing-project={EXPECTED_PROJECT}",
        ],
    ]
    assert real_state.auth_provider == AuthProvider.ADC
    assert store.load().quota_project == EXPECTED_PROJECT
    assert "skipping initial login" in result.output
    assert "already exists" in result.output


def test_init_gcp_project_skips_initial_login_when_authed_and_creates_project(
    tmp_path, mocker
):
    store = SettingsStore(str(tmp_path / "settings.json"))
    real_state = State()
    real_state._settings_store = store
    mocker.patch("colab_cli.common.state", real_state)
    mocker.patch("colab_cli.cli.state", real_state)
    mocker.patch("colab_cli.auto_update.run_background_check")
    mocker.patch("shutil.which", return_value="gcloud")
    mock_run = mocker.patch(
        "subprocess.run",
        side_effect=[
            _completed(0),
            _completed(1),
            _completed(0),
            _completed(0),
            _completed(0),
            _completed(0),
        ],
    )
    mocker.patch("colab_cli.commands.utility.whoami")
    mocker.patch("colab_cli.commands.utility.test_public_api")

    result = runner.invoke(app, ["init-gcp-project-for-public-api"])

    assert result.exit_code == 0, result.output
    commands = [c.args[0] for c in mock_run.call_args_list]
    assert commands == [
        ["gcloud", "auth", "application-default", "print-access-token"],
        ["gcloud", "projects", "describe", EXPECTED_PROJECT],
        ["gcloud", "projects", "create", EXPECTED_PROJECT],
        [
            "gcloud",
            "services",
            "enable",
            "colaboratory.googleapis.com",
            f"--project={EXPECTED_PROJECT}",
        ],
        [
            "gcloud",
            "auth",
            "application-default",
            "set-quota-project",
            EXPECTED_PROJECT,
        ],
        [
            "gcloud",
            "auth",
            "application-default",
            "login",
            EXPECTED_SCOPES_FLAG,
            f"--billing-project={EXPECTED_PROJECT}",
        ],
    ]
    assert "skipping initial login" in result.output
    assert store.load().quota_project == EXPECTED_PROJECT


def test_init_gcp_project_custom_project_option(tmp_path, mocker):
    store = SettingsStore(str(tmp_path / "settings.json"))
    real_state = State()
    real_state._settings_store = store
    mocker.patch("colab_cli.common.state", real_state)
    mocker.patch("colab_cli.cli.state", real_state)
    mocker.patch("colab_cli.auto_update.run_background_check")
    mocker.patch("shutil.which", return_value="gcloud")
    mock_run = mocker.patch("subprocess.run", return_value=_completed(0))
    mocker.patch("colab_cli.commands.utility.whoami")
    mocker.patch("colab_cli.commands.utility.test_public_api")

    result = runner.invoke(
        app, ["init-gcp-project-for-public-api", "--project", "custom-proj"]
    )

    assert result.exit_code == 0, result.output
    commands = [c.args[0] for c in mock_run.call_args_list]
    assert ["gcloud", "projects", "describe", "custom-proj"] in commands
    assert [
        "gcloud",
        "auth",
        "application-default",
        "login",
        EXPECTED_SCOPES_FLAG,
        "--billing-project=custom-proj",
    ] in commands
    assert store.load().quota_project == "custom-proj"


def test_init_gcp_project_positional_argument_with_gcloud(tmp_path, mocker):
    store = SettingsStore(str(tmp_path / "settings.json"))
    real_state = State()
    real_state._settings_store = store
    mocker.patch("colab_cli.common.state", real_state)
    mocker.patch("colab_cli.cli.state", real_state)
    mocker.patch("colab_cli.auto_update.run_background_check")
    mocker.patch("shutil.which", return_value="gcloud")
    mock_run = mocker.patch("subprocess.run", return_value=_completed(0))
    mocker.patch("colab_cli.commands.utility.whoami")
    mocker.patch("colab_cli.commands.utility.test_public_api")

    result = runner.invoke(app, ["init-gcp-project-for-public-api", "positional-proj"])

    assert result.exit_code == 0, result.output
    commands = [c.args[0] for c in mock_run.call_args_list]
    assert ["gcloud", "projects", "describe", "positional-proj"] in commands
    assert [
        "gcloud",
        "services",
        "enable",
        "colaboratory.googleapis.com",
        "--project=positional-proj",
    ] in commands
    assert store.load().quota_project == "positional-proj"


def test_init_gcp_project_conflicting_positional_and_option(tmp_path, mocker):
    store = SettingsStore(str(tmp_path / "settings.json"))
    real_state = State()
    real_state._settings_store = store
    mocker.patch("colab_cli.common.state", real_state)
    mocker.patch("colab_cli.cli.state", real_state)
    mock_run = mocker.patch("subprocess.run")

    result = runner.invoke(
        app, ["init-gcp-project-for-public-api", "proj-a", "--project", "proj-b"]
    )

    assert result.exit_code == 2
    assert "Conflicting project names" in result.output
    mock_run.assert_not_called()
    assert store.load().quota_project is None


def test_init_gcp_project_empty_project_rejected(tmp_path, mocker):
    store = SettingsStore(str(tmp_path / "settings.json"))
    real_state = State()
    real_state._settings_store = store
    mocker.patch("colab_cli.common.state", real_state)
    mocker.patch("colab_cli.cli.state", real_state)
    mock_run = mocker.patch("subprocess.run")

    result = runner.invoke(app, ["init-gcp-project-for-public-api", "   "])

    assert result.exit_code == 2
    assert "must not be empty" in result.output
    mock_run.assert_not_called()
    assert store.load().quota_project is None


def test_init_gcp_project_missing_gcloud_exits_with_manual_instructions(
    tmp_path, mocker
):
    store = SettingsStore(str(tmp_path / "settings.json"))
    real_state = State()
    real_state._settings_store = store
    mocker.patch("colab_cli.common.state", real_state)
    mocker.patch("colab_cli.cli.state", real_state)
    mocker.patch("shutil.which", return_value=None)
    mock_whoami = mocker.patch("colab_cli.commands.utility.whoami")
    mock_test = mocker.patch("colab_cli.commands.utility.test_public_api")

    result = runner.invoke(app, ["init-gcp-project-for-public-api"])

    assert result.exit_code == 1
    assert "gcloud" in result.output
    assert "https://console.cloud.google.com/projectcreate" in result.output
    assert (
        "https://console.cloud.google.com/apis/library/colaboratory.googleapis.com"
        in result.output
    )
    assert "colab init-gcp-project-for-public-api <PROJECT_NAME>" in result.output
    assert store.load().quota_project is None
    mock_whoami.assert_not_called()
    mock_test.assert_not_called()


def test_init_gcp_project_missing_gcloud_with_project_saves_and_verifies(
    tmp_path, mocker
):
    store = SettingsStore(str(tmp_path / "settings.json"))
    store.save(Settings(enable_update_check=False))
    real_state = State()
    real_state._settings_store = store
    real_state._client = MagicMock()
    mocker.patch("colab_cli.common.state", real_state)
    mocker.patch("colab_cli.cli.state", real_state)
    mocker.patch("colab_cli.auto_update.run_background_check")
    mocker.patch("shutil.which", return_value=None)
    mock_run = mocker.patch("subprocess.run")
    events = []
    mocker.patch(
        "colab_cli.commands.utility.whoami",
        side_effect=lambda: events.append(("whoami", store.load().quota_project)),
    )
    mocker.patch(
        "colab_cli.commands.utility.test_public_api",
        side_effect=lambda: events.append(("test_public_api", real_state._client)),
    )

    result = runner.invoke(app, ["init-gcp-project-for-public-api", "manual-proj"])

    assert result.exit_code == 0, result.output
    mock_run.assert_not_called()
    saved = store.load()
    assert saved.quota_project == "manual-proj"
    assert saved.enable_update_check is False
    assert events == [("whoami", "manual-proj"), ("test_public_api", None)]


@pytest.mark.parametrize(
    "side_effects,expected_code",
    [
        ([_completed(1), _completed(2)], 2),
        ([_completed(0), _completed(1), _completed(3)], 3),
        ([_completed(0), _completed(0), _completed(4)], 4),
        ([_completed(0), _completed(0), _completed(0), _completed(5)], 5),
        (
            [_completed(0), _completed(0), _completed(0), _completed(0), _completed(6)],
            6,
        ),
    ],
    ids=["login1", "create", "enable", "set_quota_project", "login2"],
)
def test_init_gcp_project_aborts_on_gcloud_failure(
    tmp_path, mocker, side_effects, expected_code
):
    store = SettingsStore(str(tmp_path / "settings.json"))
    real_state = State()
    real_state._settings_store = store
    mocker.patch("colab_cli.common.state", real_state)
    mocker.patch("colab_cli.cli.state", real_state)
    mocker.patch("shutil.which", return_value="gcloud")
    mock_run = mocker.patch("subprocess.run", side_effect=side_effects)
    mock_whoami = mocker.patch("colab_cli.commands.utility.whoami")
    mock_test = mocker.patch("colab_cli.commands.utility.test_public_api")

    result = runner.invoke(app, ["init-gcp-project-for-public-api"])

    assert result.exit_code == expected_code
    assert mock_run.call_count == len(side_effects)
    assert store.load().quota_project is None
    mock_whoami.assert_not_called()
    mock_test.assert_not_called()
