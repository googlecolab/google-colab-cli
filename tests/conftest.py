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
import signal
from unittest.mock import MagicMock

import keyring
import keyring.backends.null
import pytest
import typer

from colab_cli.auth import AuthProvider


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
def mock_common_state(mocker, isolated_home):
    # Patch the state singleton in common.py
    mock_state = mocker.patch("colab_cli.common.state")

    # Setup standard mocks for properties
    mock_state.store = MagicMock()
    mock_state.client = MagicMock()
    mock_state.history = MagicMock()
    mock_state.history.log_dir = str(
        isolated_home / ".config" / "colab-cli" / "history"
    )
    mock_state.auth_provider = AuthProvider.OAUTH2
    mock_state.config_path = None

    # Token refresh is covered in test_common.py; elsewhere just read the store.
    def get_session(name, ignore_missing_session=False):
        s = mock_state.store.get(name)
        if not s and not ignore_missing_session:
            typer.echo(f"[colab] Session '{name}' not found.")
            raise typer.Exit(1)
        return s

    mock_state.get_session.side_effect = get_session

    # Default behavior for sync_sessions
    mock_state.sync_sessions.return_value = ({}, [])

    # Global patch for ColabRuntime to prevent network calls
    # We patch it in the modules where it is imported and used
    mocker.patch("colab_cli.commands.session.ColabRuntime")
    mocker.patch("colab_cli.commands.execution.ColabRuntime")
    mocker.patch("colab_cli.commands.automation.ColabRuntime")
    mocker.patch("colab_cli.commands.run.ColabRuntime")

    return mock_state


@pytest.fixture(autouse=True)
def restore_signal_handlers():
    """Undo handlers a ``--proxy-mode`` bridge installs in the test process."""
    saved = {}
    for name in ("SIGHUP", "SIGTERM", "SIGINT"):
        sig = getattr(signal, name, None)
        if sig is not None:
            saved[sig] = signal.getsignal(sig)
    yield
    for sig, handler in saved.items():
        if handler is not None:
            signal.signal(sig, handler)


@pytest.fixture(autouse=True)
def isolated_home(monkeypatch, tmp_path):
    """Keeps tests out of the real ~/.ssh (USERPROFILE is read on Windows).

    The seeded id_ecdsa.pub keeps existing tests on the existing-key path;
    the config dir exists for tests that patch os.path.exists.
    """
    home = tmp_path / "user-home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".config" / "colab-cli").mkdir(parents=True)
    (home / ".ssh" / "id_ecdsa.pub").write_text("ecdsa-sha2-nistp384 AAAAtest t@h\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    assert os.path.expanduser("~").startswith(str(tmp_path))
    return home
