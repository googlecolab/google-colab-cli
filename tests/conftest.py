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

import os
from unittest.mock import MagicMock, create_autospec

import keyring
import keyring.backends.null
import pytest
import typer

from colab_cli import auto_update
from colab_cli.auth import AuthProvider
from colab_cli.client import Prod
from colab_cli.common import State
from colab_cli.history import HistoryLogger
from colab_cli.state import StateStore


def pytest_configure():
    """Permanently disable the host OS keyring for the pytest process."""
    os.environ["PYTHON_KEYRING_BACKEND"] = "keyring.backends.null.Keyring"
    keyring.set_keyring(keyring.backends.null.Keyring())


@pytest.fixture(autouse=True)
def block_real_browser(monkeypatch):
    """Never launch the host browser during unit tests.

    On Linux CI `webbrowser.open` silently fails, but on Windows/macOS it opens
    real tabs for any test that reaches a browser-opening path unmocked.
    """
    monkeypatch.setattr("webbrowser.open", lambda *a, **k: False)


@pytest.fixture(autouse=True)
def mock_common_state(mocker, tmp_path):
    # Patch the state singleton in common.py
    mock_state = mocker.patch("colab_cli.common.state")

    # Setup standard mocks for properties
    mock_state.store = create_autospec(StateStore, instance=True)
    mock_state.store.get.return_value = None
    mock_state.store.is_attached_endpoint.return_value = False
    mock_state.store.attached_name_for_endpoint.return_value = None
    mock_state.settings_store.path = str(tmp_path / "settings.json")
    mock_state.client = MagicMock(colab_domain=Prod().domain)
    mock_state.existing_client = mock_state.client
    credentials = mock_state.client.session.credentials
    credentials.valid = False
    credentials.refresh.side_effect = OSError("offline")
    mock_state.history = MagicMock()
    mock_state.auth_provider = AuthProvider.OAUTH2
    mock_state.config_path = None

    # Token refresh is covered in test_common.py; elsewhere just read the store.
    def get_session(
        name, *, ignore_missing_session=False, allow_attached=False, record=None
    ):
        s = record if record is not None else mock_state.store.get(name)
        if not s and not ignore_missing_session:
            typer.echo(f"[colab] Session '{name}' not found.")
            raise typer.Exit(1)
        return s

    mock_state.get_session.side_effect = get_session
    mock_state.refuse_attached_name.side_effect = lambda name: (
        State.refuse_attached_name(mock_state, name)
    )
    mock_state.set_config_path.side_effect = lambda config: State.set_config_path(
        mock_state, config
    )

    # Default behavior for sync_sessions
    mock_state.sync_sessions.return_value = ({}, [])

    # Global patch for ColabRuntime to prevent network calls
    # We patch it in the modules where it is imported and used
    mocker.patch("colab_cli.commands.session.ColabRuntime")
    mocker.patch("colab_cli.commands.execution.ColabRuntime")
    mocker.patch("colab_cli.commands.automation.ColabRuntime")
    mocker.patch("colab_cli.commands.run.ColabRuntime")

    return mock_state


@pytest.fixture
def real_state(tmp_path, monkeypatch, mocker):
    from session_fakes import RecordingSession

    from colab_cli.client import Client, Prod
    from colab_cli.state import SettingsStore, StateStore

    monkeypatch.setenv("HOME", str(tmp_path))
    mocker.patch.object(auto_update, "run_background_check", autospec=True)
    local_state = State()
    local_state._settings_store = SettingsStore(str(tmp_path / "settings.json"))
    local_state._store = StateStore(str(tmp_path / "sessions.json"))
    local_state._client = Client(
        Prod(),
        RecordingSession(),
        settings_store=local_state._settings_store,
        is_attached=local_state._store.is_attached_endpoint,
    )
    local_state._history = create_autospec(HistoryLogger, instance=True)
    mocker.patch("colab_cli.common.state", local_state)
    mocker.patch("colab_cli.cli.state", local_state)
    return local_state
