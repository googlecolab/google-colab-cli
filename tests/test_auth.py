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

import json
import urllib.parse
from unittest.mock import MagicMock, mock_open, patch

import keyring
import keyring.backends.chainer
import keyring.backends.null
from keyring.errors import KeyringError, NoKeyringError, PasswordDeleteError
import pytest

from colab_cli.auth import (
    KEYRING_SERVICE_NAME,
    KEYRING_USERNAME,
    LEGACY_TOKEN_PATH,
    PUBLIC_SCOPES,
    REMOTE_REDIRECT_URI,
    AuthProvider,
    _check_linux_keyring_locked,
    _run_with_timeout,
    clear_oauth_token,
    get_credentials,
)


@pytest.fixture
def mock_deps(mocker):
    m_exists = mocker.patch("os.path.exists")
    m_keyring = mocker.patch("colab_cli.auth.keyring", create=True)
    m_creds_cls = mocker.patch("colab_cli.auth.Credentials")
    m_flow_cls = mocker.patch("colab_cli.auth.InstalledAppFlow")
    m_request = mocker.patch("colab_cli.auth.Request")
    m_session = mocker.patch("colab_cli.auth.requests.AuthorizedSession")
    m_resources = mocker.patch("colab_cli.auth.resources")

    # By default, pretend oauth config doesn't exist anywhere and keyring is empty
    m_exists.return_value = False
    m_keyring.get_password.return_value = None
    m_resources.files.return_value.joinpath.return_value.is_file.return_value = False

    return {
        "exists": m_exists,
        "keyring": m_keyring,
        "creds_cls": m_creds_cls,
        "flow_cls": m_flow_cls,
        "request": m_request,
        "session": m_session,
        "resources": m_resources,
    }


def test_get_credentials_no_config(mock_deps):
    with pytest.raises(
        FileNotFoundError,
        match="Client OAuth config not found.*and no inlined config available",
    ):
        get_credentials("missing_config.json", provider=AuthProvider.OAUTH2)


def test_get_credentials_valid_token(mock_deps):
    mock_deps["exists"].side_effect = lambda path: path == "dummy_config.json"
    mock_deps["keyring"].get_password.return_value = '{"token": "valid"}'

    mock_creds = MagicMock()
    mock_creds.valid = True
    mock_deps["creds_cls"].from_authorized_user_info.return_value = mock_creds

    m_open = mock_open(read_data='{"web":{"client_id":"id"}}')
    with patch("builtins.open", m_open):
        res = get_credentials("dummy_config.json", provider=AuthProvider.OAUTH2)

    mock_deps["keyring"].get_password.assert_called_once_with(
        KEYRING_SERVICE_NAME, KEYRING_USERNAME
    )
    mock_deps["creds_cls"].from_authorized_user_info.assert_called_once_with(
        {"token": "valid"}
    )
    mock_deps["keyring"].set_password.assert_not_called()
    mock_deps["session"].assert_called_once_with(mock_creds)
    assert res == mock_deps["session"].return_value


def test_get_credentials_expired_token_refresh(mock_deps):
    mock_deps["exists"].side_effect = lambda path: path == "dummy_config.json"
    mock_deps["keyring"].get_password.return_value = '{"token": "expired"}'

    mock_creds = MagicMock()
    mock_creds.valid = False
    mock_creds.expired = True
    mock_creds.refresh_token = "some_token"
    mock_creds.to_json.return_value = '{"token":"refreshed"}'
    mock_deps["creds_cls"].from_authorized_user_info.return_value = mock_creds

    m_open = mock_open(read_data='{"web":{"client_id":"id"}}')
    with patch("builtins.open", m_open):
        res = get_credentials("dummy_config.json", provider=AuthProvider.OAUTH2)

    mock_creds.refresh.assert_called_once()
    mock_deps["keyring"].set_password.assert_called_once_with(
        KEYRING_SERVICE_NAME, KEYRING_USERNAME, '{"token":"refreshed"}'
    )
    assert res == mock_deps["session"].return_value


def test_get_credentials_no_token(mock_deps, mocker):
    """With no cached token, the remote copy-paste flow runs and exchanges code."""
    mock_deps["exists"].side_effect = lambda path: path == "dummy_config.json"
    mock_deps["keyring"].get_password.return_value = None

    mock_flow = MagicMock()
    mock_creds_new = MagicMock()
    mock_creds_new.to_json.return_value = '{"token":"new"}'
    mock_flow.authorization_url.return_value = ("https://auth.example/url", "state")
    mock_flow.credentials = mock_creds_new
    mock_deps["flow_cls"].from_client_config.return_value = mock_flow

    # User pastes the authorization code at the prompt.
    mocker.patch("colab_cli.auth.input", create=True, return_value="pasted-code")

    m_open = mock_open(read_data='{"web":{"client_id":"id"}}')
    with patch("builtins.open", m_open):
        get_credentials("dummy_config.json", provider=AuthProvider.OAUTH2)

    mock_deps["flow_cls"].from_client_config.assert_called_once()
    # No localhost server should ever be started.
    mock_flow.run_local_server.assert_not_called()
    # Remote flow: OOB-free redirect + token_usage=remote consent param.
    assert mock_flow.redirect_uri == REMOTE_REDIRECT_URI
    _, kwargs = mock_flow.authorization_url.call_args
    assert kwargs.get("token_usage") == "remote"
    # The pasted code is exchanged for a token.
    mock_flow.fetch_token.assert_called_once_with(code="pasted-code")
    mock_deps["keyring"].set_password.assert_called_once_with(
        KEYRING_SERVICE_NAME, KEYRING_USERNAME, '{"token":"new"}'
    )


def test_get_credentials_keyring_inaccessible(mock_deps, mocker):
    """When keyring is inaccessible, invoke _run_remote_flow and return credentials."""
    mock_deps["exists"].side_effect = lambda path: path == "dummy_config.json"
    mock_deps["keyring"].get_password.side_effect = KeyringError(
        "No recommended backend was available"
    )
    mock_deps["keyring"].set_password.side_effect = KeyringError(
        "No recommended backend was available"
    )

    mock_flow = MagicMock()
    mock_creds_new = MagicMock()
    mock_creds_new.to_json.return_value = '{"token":"new"}'
    mock_flow.authorization_url.return_value = ("https://auth.example/url", "state")
    mock_flow.credentials = mock_creds_new
    mock_deps["flow_cls"].from_client_config.return_value = mock_flow

    mocker.patch("colab_cli.auth.input", create=True, return_value="pasted-code")

    m_open = mock_open(read_data='{"web":{"client_id":"id"}}')
    with patch("builtins.open", m_open):
        res = get_credentials("dummy_config.json", provider=AuthProvider.OAUTH2)

    mock_deps["keyring"].get_password.assert_called_once_with(
        KEYRING_SERVICE_NAME, KEYRING_USERNAME
    )
    mock_deps["flow_cls"].from_client_config.assert_called_once()
    mock_flow.fetch_token.assert_called_once_with(code="pasted-code")
    mock_deps["keyring"].set_password.assert_called_once_with(
        KEYRING_SERVICE_NAME, KEYRING_USERNAME, '{"token":"new"}'
    )
    mock_deps["session"].assert_called_once_with(mock_creds_new)
    assert res == mock_deps["session"].return_value


def test_get_credentials_corrupt_keyring_data(mock_deps, mocker):
    """When keyring contains corrupt JSON, fall back to _run_remote_flow and overwrite."""
    mock_deps["exists"].side_effect = lambda path: path == "dummy_config.json"
    mock_deps["keyring"].get_password.return_value = "not-valid-json"

    mock_flow = MagicMock()
    mock_creds_new = MagicMock()
    mock_creds_new.to_json.return_value = '{"token":"new"}'
    mock_flow.authorization_url.return_value = ("https://auth.example/url", "state")
    mock_flow.credentials = mock_creds_new
    mock_deps["flow_cls"].from_client_config.return_value = mock_flow

    mocker.patch("colab_cli.auth.input", create=True, return_value="pasted-code")

    m_open = mock_open(read_data='{"web":{"client_id":"id"}}')
    with patch("builtins.open", m_open):
        res = get_credentials("dummy_config.json", provider=AuthProvider.OAUTH2)

    mock_flow.fetch_token.assert_called_once_with(code="pasted-code")
    mock_deps["keyring"].set_password.assert_called_once_with(
        KEYRING_SERVICE_NAME, KEYRING_USERNAME, '{"token":"new"}'
    )
    assert res == mock_deps["session"].return_value


def test_get_credentials_refresh_failure_falls_back_to_remote_flow(mock_deps, mocker):
    """When refreshing an expired token fails, fall back to _run_remote_flow."""
    mock_deps["exists"].side_effect = lambda path: path == "dummy_config.json"
    mock_deps["keyring"].get_password.return_value = '{"token": "expired"}'

    mock_creds_expired = MagicMock()
    mock_creds_expired.valid = False
    mock_creds_expired.expired = True
    mock_creds_expired.refresh_token = "bad_refresh_token"
    mock_creds_expired.refresh.side_effect = Exception("Token revoked")
    mock_deps["creds_cls"].from_authorized_user_info.return_value = mock_creds_expired

    mock_flow = MagicMock()
    mock_creds_new = MagicMock()
    mock_creds_new.to_json.return_value = '{"token":"new"}'
    mock_flow.authorization_url.return_value = ("https://auth.example/url", "state")
    mock_flow.credentials = mock_creds_new
    mock_deps["flow_cls"].from_client_config.return_value = mock_flow

    mocker.patch("colab_cli.auth.input", create=True, return_value="pasted-code")

    m_open = mock_open(read_data='{"web":{"client_id":"id"}}')
    with patch("builtins.open", m_open):
        res = get_credentials("dummy_config.json", provider=AuthProvider.OAUTH2)

    mock_creds_expired.refresh.assert_called_once()
    mock_flow.fetch_token.assert_called_once_with(code="pasted-code")
    mock_deps["keyring"].set_password.assert_called_once_with(
        KEYRING_SERVICE_NAME, KEYRING_USERNAME, '{"token":"new"}'
    )
    mock_deps["session"].assert_called_once_with(mock_creds_new)
    assert res == mock_deps["session"].return_value


def test_get_credentials_keyring_timeout_falls_back_to_remote_flow(mock_deps, mocker):
    """When a keyring call hangs beyond the timeout, fall back to _run_remote_flow."""
    import threading

    mock_deps["exists"].side_effect = lambda path: path == "dummy_config.json"
    mocker.patch("colab_cli.auth.KEYRING_TIMEOUT_SECONDS", 0.05)

    hang_event = threading.Event()
    mock_deps["keyring"].get_password.side_effect = lambda *a: hang_event.wait(1.0)
    mock_deps["keyring"].set_password.side_effect = lambda *a: hang_event.wait(1.0)

    mock_flow = MagicMock()
    mock_creds_new = MagicMock()
    mock_creds_new.to_json.return_value = '{"token":"new"}'
    mock_flow.authorization_url.return_value = ("https://auth.example/url", "state")
    mock_flow.credentials = mock_creds_new
    mock_deps["flow_cls"].from_client_config.return_value = mock_flow

    mocker.patch("colab_cli.auth.input", create=True, return_value="pasted-code")

    m_open = mock_open(read_data='{"web":{"client_id":"id"}}')
    try:
        with patch("builtins.open", m_open):
            res = get_credentials("dummy_config.json", provider=AuthProvider.OAUTH2)
    finally:
        hang_event.set()

    mock_flow.fetch_token.assert_called_once_with(code="pasted-code")
    mock_deps["session"].assert_called_once_with(mock_creds_new)
    assert res == mock_deps["session"].return_value


def _setup_remote_flow(mock_deps, mocker):
    mock_flow = MagicMock()
    mock_creds_new = MagicMock()
    mock_creds_new.to_json.return_value = '{"token":"new"}'
    mock_flow.authorization_url.return_value = ("https://auth.example/url", "state")
    mock_flow.credentials = mock_creds_new
    mock_deps["flow_cls"].from_client_config.return_value = mock_flow
    mocker.patch("colab_cli.auth.input", create=True, return_value="pasted-code")
    return mock_flow, mock_creds_new


def test_keyring_read_failure_warns_on_stderr(mock_deps, mocker, capsys):
    mock_deps["exists"].side_effect = lambda path: path == "dummy_config.json"
    mock_deps["keyring"].get_password.side_effect = KeyringError("locked")
    _setup_remote_flow(mock_deps, mocker)

    with patch("builtins.open", mock_open(read_data='{"web":{"client_id":"id"}}')):
        get_credentials("dummy_config.json", provider=AuthProvider.OAUTH2)

    err = capsys.readouterr().err
    assert "Could not read the OAuth token from the OS keyring" in err
    assert "locked" in err


def test_keyring_save_failure_warns_on_stderr(mock_deps, mocker, capsys):
    mock_deps["exists"].side_effect = lambda path: path == "dummy_config.json"
    mock_deps["keyring"].set_password.side_effect = KeyringError("no backend")
    _setup_remote_flow(mock_deps, mocker)

    with patch("builtins.open", mock_open(read_data='{"web":{"client_id":"id"}}')):
        get_credentials("dummy_config.json", provider=AuthProvider.OAUTH2)

    err = capsys.readouterr().err
    assert "Could not save the OAuth token to the OS keyring" in err
    assert "no backend" in err
    assert "--auth=adc" in err


def test_legacy_token_file_migrated_to_keyring(mock_deps, mocker):
    """A pre-keyring token.json is used, copied into the keyring, then deleted."""
    mock_deps["exists"].side_effect = lambda path: (
        path
        in (
            "dummy_config.json",
            LEGACY_TOKEN_PATH,
        )
    )
    m_remove = mocker.patch("colab_cli.auth.os.remove")

    legacy_creds = MagicMock()
    legacy_creds.valid = True
    legacy_creds.to_json.return_value = '{"token":"legacy"}'
    mock_deps["creds_cls"].from_authorized_user_file.return_value = legacy_creds

    with patch("builtins.open", mock_open(read_data='{"web":{"client_id":"id"}}')):
        res = get_credentials("dummy_config.json", provider=AuthProvider.OAUTH2)

    mock_deps["creds_cls"].from_authorized_user_file.assert_called_once_with(
        LEGACY_TOKEN_PATH
    )
    mock_deps["flow_cls"].from_client_config.assert_not_called()
    mock_deps["keyring"].set_password.assert_called_once_with(
        KEYRING_SERVICE_NAME, KEYRING_USERNAME, '{"token":"legacy"}'
    )
    m_remove.assert_called_once_with(LEGACY_TOKEN_PATH)
    mock_deps["session"].assert_called_once_with(legacy_creds)
    assert res == mock_deps["session"].return_value


def test_legacy_token_file_kept_when_keyring_save_fails(mock_deps, mocker):
    """Never delete the legacy token unless it was persisted to the keyring."""
    mock_deps["exists"].side_effect = lambda path: (
        path
        in (
            "dummy_config.json",
            LEGACY_TOKEN_PATH,
        )
    )
    mock_deps["keyring"].get_password.side_effect = KeyringError("locked")
    mock_deps["keyring"].set_password.side_effect = KeyringError("locked")
    m_remove = mocker.patch("colab_cli.auth.os.remove")

    legacy_creds = MagicMock()
    legacy_creds.valid = True
    legacy_creds.to_json.return_value = '{"token":"legacy"}'
    mock_deps["creds_cls"].from_authorized_user_file.return_value = legacy_creds

    with patch("builtins.open", mock_open(read_data='{"web":{"client_id":"id"}}')):
        get_credentials("dummy_config.json", provider=AuthProvider.OAUTH2)

    mock_deps["flow_cls"].from_client_config.assert_not_called()
    m_remove.assert_not_called()
    mock_deps["session"].assert_called_once_with(legacy_creds)


def test_legacy_token_file_deleted_when_keyring_has_token(mock_deps, mocker):
    mock_deps["exists"].side_effect = lambda path: (
        path
        in (
            "dummy_config.json",
            LEGACY_TOKEN_PATH,
        )
    )
    m_remove = mocker.patch("colab_cli.auth.os.remove")
    mock_deps["keyring"].get_password.return_value = '{"token": "valid"}'
    mock_creds = MagicMock()
    mock_creds.valid = True
    mock_deps["creds_cls"].from_authorized_user_info.return_value = mock_creds

    with patch("builtins.open", mock_open(read_data='{"web":{"client_id":"id"}}')):
        get_credentials("dummy_config.json", provider=AuthProvider.OAUTH2)

    mock_deps["creds_cls"].from_authorized_user_file.assert_not_called()
    mock_deps["keyring"].set_password.assert_not_called()
    m_remove.assert_called_once_with(LEGACY_TOKEN_PATH)
    mock_deps["session"].assert_called_once_with(mock_creds)


def test_corrupt_legacy_token_file_falls_back_to_remote_flow(mock_deps, mocker):
    """A corrupt legacy token is deleted right away, then the remote flow runs."""
    files = {"dummy_config.json", LEGACY_TOKEN_PATH}
    mock_deps["exists"].side_effect = lambda path: path in files
    m_remove = mocker.patch(
        "colab_cli.auth.os.remove", side_effect=lambda path: files.discard(path)
    )
    mock_deps["creds_cls"].from_authorized_user_file.side_effect = ValueError("bad")
    mock_flow, mock_creds_new = _setup_remote_flow(mock_deps, mocker)

    legacy_present_at_prompt = []
    mocker.patch(
        "colab_cli.auth.input",
        create=True,
        side_effect=lambda _: (
            legacy_present_at_prompt.append(LEGACY_TOKEN_PATH in files) or "pasted-code"
        ),
    )

    with patch("builtins.open", mock_open(read_data='{"web":{"client_id":"id"}}')):
        get_credentials("dummy_config.json", provider=AuthProvider.OAUTH2)

    assert legacy_present_at_prompt == [False]
    m_remove.assert_called_once_with(LEGACY_TOKEN_PATH)
    mock_flow.fetch_token.assert_called_once_with(code="pasted-code")
    mock_deps["keyring"].set_password.assert_called_once_with(
        KEYRING_SERVICE_NAME, KEYRING_USERNAME, '{"token":"new"}'
    )


def test_corrupt_legacy_token_file_deleted_even_if_keyring_save_fails(
    mock_deps, mocker
):
    """The corrupt file holds nothing worth keeping, unlike a valid legacy token."""
    mock_deps["exists"].side_effect = lambda path: (
        path
        in (
            "dummy_config.json",
            LEGACY_TOKEN_PATH,
        )
    )
    mock_deps["keyring"].set_password.side_effect = KeyringError("locked")
    m_remove = mocker.patch("colab_cli.auth.os.remove")
    mock_deps["creds_cls"].from_authorized_user_file.side_effect = ValueError("bad")
    _setup_remote_flow(mock_deps, mocker)

    with patch("builtins.open", mock_open(read_data='{"web":{"client_id":"id"}}')):
        get_credentials("dummy_config.json", provider=AuthProvider.OAUTH2)

    m_remove.assert_called_once_with(LEGACY_TOKEN_PATH)


def test_run_with_timeout_infers_operation_name():
    """TimeoutError message should include the inferred callable name."""
    import threading

    hang_event = threading.Event()

    def custom_slow_operation():
        hang_event.wait(1.0)

    try:
        with pytest.raises(
            TimeoutError,
            match="Operation 'custom_slow_operation' timed out after 0.0s",
        ):
            _run_with_timeout(custom_slow_operation, timeout=0.01)
    finally:
        hang_event.set()


def test_remote_redirect_is_not_oob():
    """Guard against regressing to the dead OOB redirect URI."""
    assert REMOTE_REDIRECT_URI.startswith("https://")
    assert "oob" not in REMOTE_REDIRECT_URI


def test_get_credentials_fallback_config(mock_deps):
    # Setup: config_path doesn't exist, but fallback file does
    mock_deps["exists"].return_value = False
    m_file = mock_deps["resources"].files.return_value.joinpath.return_value
    m_file.is_file.return_value = True
    m_file.read_text.return_value = '{"installed":{"client_id":"fallback_id"}}'

    # Valid creds in keyring
    mock_deps["keyring"].get_password.return_value = '{"token": "valid"}'
    mock_creds = MagicMock()
    mock_creds.valid = True
    mock_deps["creds_cls"].from_authorized_user_info.return_value = mock_creds

    res = get_credentials("missing_config.json", provider=AuthProvider.OAUTH2)

    mock_deps["resources"].files.assert_called_once_with("colab_cli")
    m_file.is_file.assert_called_once()
    m_file.read_text.assert_called_once()
    mock_deps["creds_cls"].from_authorized_user_info.assert_called_once()
    assert res == mock_deps["session"].return_value


def test_linux_locked_keyring_warns_and_still_reads_and_saves(
    mock_deps, mocker, capsys
):
    """When the Linux SecretService collection is locked, warn before get/set_password."""
    from keyring.backends import SecretService

    mocker.patch("colab_cli.auth.sys.platform", "linux")
    mock_deps["exists"].side_effect = lambda path: path == "dummy_config.json"
    mock_deps["keyring"].get_keyring.return_value = SecretService.Keyring()
    mock_deps["keyring"].get_password.return_value = None

    m_ss = MagicMock()
    m_collection = MagicMock()
    m_collection.is_locked.return_value = True
    m_collection.get_label.return_value = "Default keyring"
    m_collection.collection_path = "/org/freedesktop/secrets/aliases/default"
    m_ss.Collection.return_value = m_collection
    mocker.patch.dict("sys.modules", {"secretstorage": m_ss})

    _setup_remote_flow(mock_deps, mocker)

    with patch("builtins.open", mock_open(read_data='{"web":{"client_id":"id"}}')):
        get_credentials("dummy_config.json", provider=AuthProvider.OAUTH2)

    err = capsys.readouterr().err
    expected_msg = (
        "Keyring 'Default keyring' is locked; waiting on unlock prompt for 30s "
        "(use --auth=adc if keyring can't be unlocked)."
    )
    assert err.count(expected_msg) == 2
    mock_deps["keyring"].get_password.assert_called_once_with(
        KEYRING_SERVICE_NAME, KEYRING_USERNAME
    )
    mock_deps["keyring"].set_password.assert_called_once_with(
        KEYRING_SERVICE_NAME, KEYRING_USERNAME, '{"token":"new"}'
    )


def test_check_linux_keyring_locked_unlocked_is_silent(mock_deps, mocker, capsys):
    """No warning is emitted when the SecretService collection is unlocked."""
    from keyring.backends import SecretService

    mocker.patch("colab_cli.auth.sys.platform", "linux")
    mock_deps["keyring"].get_keyring.return_value = SecretService.Keyring()

    m_ss = MagicMock()
    m_collection = MagicMock()
    m_collection.is_locked.return_value = False
    m_ss.Collection.return_value = m_collection
    mocker.patch.dict("sys.modules", {"secretstorage": m_ss})

    _check_linux_keyring_locked()

    assert capsys.readouterr().err == ""


def test_check_linux_keyring_locked_uses_preferred_collection(
    mock_deps, mocker, capsys
):
    """If SecretService.Keyring specifies preferred_collection, check that path."""
    from keyring.backends import SecretService

    mocker.patch("colab_cli.auth.sys.platform", "linux")
    kr = SecretService.Keyring()
    kr.preferred_collection = "/org/freedesktop/secrets/collection/login"
    mock_deps["keyring"].get_keyring.return_value = kr

    m_ss = MagicMock()
    m_bus = MagicMock()
    m_ss.dbus_init.return_value = m_bus
    m_collection = MagicMock()
    m_collection.is_locked.return_value = True
    m_collection.get_label.return_value = ""
    m_collection.collection_path = "/org/freedesktop/secrets/collection/login"
    m_ss.Collection.return_value = m_collection
    mocker.patch.dict("sys.modules", {"secretstorage": m_ss})

    _check_linux_keyring_locked()

    m_ss.Collection.assert_called_once_with(
        m_bus, "/org/freedesktop/secrets/collection/login"
    )
    err = capsys.readouterr().err
    assert "Keyring '/org/freedesktop/secrets/collection/login' is locked" in err


def test_check_linux_keyring_locked_ignores_errors_and_other_platforms(
    mock_deps, mocker, capsys
):
    """Non-Linux platforms and D-Bus errors do not raise or print warnings."""
    from keyring.backends import SecretService

    mocker.patch("colab_cli.auth.sys.platform", "darwin")
    _check_linux_keyring_locked()
    assert capsys.readouterr().err == ""

    mocker.patch("colab_cli.auth.sys.platform", "linux")
    mock_deps["keyring"].get_keyring.return_value = SecretService.Keyring()
    m_ss = MagicMock()
    m_ss.dbus_init.side_effect = RuntimeError("D-Bus unavailable")
    mocker.patch.dict("sys.modules", {"secretstorage": m_ss})

    _check_linux_keyring_locked()
    assert capsys.readouterr().err == ""


def test_check_linux_keyring_locked_chainer_only_checks_first_backend(
    mock_deps, mocker, capsys
):
    """Only warn for ChainerBackend when SecretService is the highest-priority backend."""
    from keyring.backends import SecretService, chainer

    mocker.patch("colab_cli.auth.sys.platform", "linux")
    m_ss = MagicMock()
    m_collection = MagicMock()
    m_collection.is_locked.return_value = True
    m_collection.get_label.return_value = "Default keyring"
    m_collection.collection_path = "/org/freedesktop/secrets/aliases/default"
    m_ss.Collection.return_value = m_collection
    mocker.patch.dict("sys.modules", {"secretstorage": m_ss})

    # Case 1: Higher-priority backend (e.g. KWallet) is first, SecretService is second.
    mocker.patch.object(
        chainer.ChainerBackend,
        "backends",
        [MagicMock(), SecretService.Keyring()],
    )
    mock_deps["keyring"].get_keyring.return_value = chainer.ChainerBackend()

    _check_linux_keyring_locked()
    assert capsys.readouterr().err == ""
    m_ss.dbus_init.assert_not_called()

    # Case 2: SecretService is the highest-priority (first) backend in ChainerBackend.
    mocker.patch.object(
        chainer.ChainerBackend,
        "backends",
        [SecretService.Keyring(), MagicMock()],
    )
    _check_linux_keyring_locked()
    assert "Keyring 'Default keyring' is locked" in capsys.readouterr().err
    m_ss.dbus_init.assert_called_once()


def test_linux_keyring_lock_check_runs_under_timeout(mock_deps, mocker, capsys):
    """A wedged D-Bus call inside _check_linux_keyring_locked is bounded by the timeout."""
    import threading
    from keyring.backends import SecretService

    mocker.patch("colab_cli.auth.sys.platform", "linux")
    mocker.patch("colab_cli.auth.KEYRING_TIMEOUT_SECONDS", 0.05)
    mock_deps["exists"].side_effect = lambda path: path == "dummy_config.json"
    mock_deps["keyring"].get_keyring.return_value = SecretService.Keyring()

    hang_event = threading.Event()
    m_ss = MagicMock()
    m_ss.dbus_init.side_effect = lambda: hang_event.wait(1.0)
    mocker.patch.dict("sys.modules", {"secretstorage": m_ss})

    mock_flow, mock_creds_new = _setup_remote_flow(mock_deps, mocker)

    try:
        with patch("builtins.open", mock_open(read_data='{"web":{"client_id":"id"}}')):
            res = get_credentials("dummy_config.json", provider=AuthProvider.OAUTH2)
    finally:
        hang_event.set()

    err = capsys.readouterr().err
    assert "Operation 'get_password' timed out" in err
    assert "Operation 'set_password' timed out" in err
    mock_flow.fetch_token.assert_called_once_with(code="pasted-code")
    assert res == mock_deps["session"].return_value


def test_remote_flow_partial_grant_persists_only_granted_scopes(
    mocker, monkeypatch, capsys, tmp_path
):
    monkeypatch.setattr("colab_cli.auth.LEGACY_TOKEN_PATH", str(tmp_path / "none.json"))
    config_path = tmp_path / "oauth.json"
    config_path.write_text(
        json.dumps(
            {
                "installed": {
                    "client_id": "test-client",
                    "client_secret": "test-secret",
                    "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                    "token_uri": "https://oauth2.googleapis.com/token",
                }
            }
        )
    )
    granted = [
        "openid",
        "https://www.googleapis.com/auth/userinfo.email",
        "https://www.googleapis.com/auth/colaboratory",
    ]

    m_keyring = mocker.patch("colab_cli.auth.keyring", create=True)
    m_keyring.get_password.return_value = None
    mocker.patch("colab_cli.auth.input", create=True, return_value="auth-code")

    token_resp = MagicMock(
        status_code=200,
        headers={"Content-Type": "application/json"},
        text=json.dumps(
            {
                "access_token": "test-access",
                "refresh_token": "test-refresh",
                "expires_in": 3600,
                "scope": " ".join(granted),
                "token_type": "Bearer",
            }
        ),
    )
    mocker.patch("requests_oauthlib.OAuth2Session.request", return_value=token_resp)

    session = get_credentials(str(config_path), provider=AuthProvider.OAUTH2)

    err_lines = [line.strip() for line in capsys.readouterr().err.splitlines()]
    auth_url = next(line for line in err_lines if line.startswith("https://"))
    requested = urllib.parse.parse_qs(urllib.parse.urlparse(auth_url).query)["scope"][
        0
    ].split()
    assert requested == PUBLIC_SCOPES
    assert session.credentials.scopes == granted
    assert session.credentials.granted_scopes == granted
    saved = json.loads(m_keyring.set_password.call_args.args[2])
    assert saved["scopes"] == granted


def test_partial_grant_token_refreshes_with_granted_scopes(
    mocker, monkeypatch, tmp_path
):
    monkeypatch.setattr("colab_cli.auth.LEGACY_TOKEN_PATH", str(tmp_path / "none.json"))
    config_path = tmp_path / "oauth.json"
    config_path.write_text('{"installed":{"client_id":"test-client"}}')
    granted = [
        "openid",
        "https://www.googleapis.com/auth/userinfo.email",
        "https://www.googleapis.com/auth/colaboratory",
    ]

    m_keyring = mocker.patch("colab_cli.auth.keyring", create=True)
    m_keyring.get_password.return_value = json.dumps(
        {
            "token": "expired-access",
            "refresh_token": "test-refresh",
            "client_id": "test-client",
            "client_secret": "test-secret",
            "token_uri": "https://oauth2.googleapis.com/token",
            "scopes": granted,
            "expiry": "2020-01-01T00:00:00Z",
        }
    )

    transport = MagicMock(
        return_value=MagicMock(
            status=200,
            data=json.dumps(
                {
                    "access_token": "refreshed-access",
                    "expires_in": 3600,
                    "scope": " ".join(granted),
                    "token_type": "Bearer",
                }
            ).encode(),
        )
    )
    mocker.patch("colab_cli.auth.Request", return_value=transport)

    session = get_credentials(str(config_path), provider=AuthProvider.OAUTH2)

    body = transport.call_args.kwargs["body"].decode()
    sent_scopes = urllib.parse.parse_qs(body)["scope"][0].split()
    assert sent_scopes == granted
    assert session.credentials.token == "refreshed-access"
    saved = json.loads(m_keyring.set_password.call_args.args[2])
    assert saved["token"] == "refreshed-access"
    assert saved["scopes"] == granted


def _make_macos_cause(name: str):
    exc_cls = type(name, (Exception,), {"__module__": "keyring.backends.macOS.api"})
    return exc_cls(name)


def test_clear_oauth_token_deletes_keyring_entry(mocker, monkeypatch, tmp_path):
    monkeypatch.setattr("colab_cli.auth.LEGACY_TOKEN_PATH", str(tmp_path / "none.json"))
    m_keyring = mocker.patch("colab_cli.auth.keyring")
    backend = m_keyring.get_keyring.return_value

    assert clear_oauth_token() is True
    backend.get_password.assert_not_called()
    backend.delete_password.assert_called_once_with(
        KEYRING_SERVICE_NAME, KEYRING_USERNAME
    )


def test_clear_oauth_token_noop_when_empty(mocker, monkeypatch, tmp_path):
    monkeypatch.setattr("colab_cli.auth.LEGACY_TOKEN_PATH", str(tmp_path / "none.json"))
    m_keyring = mocker.patch("colab_cli.auth.keyring")
    backend = m_keyring.get_keyring.return_value
    backend.delete_password.side_effect = PasswordDeleteError("missing")
    backend.get_password.return_value = None

    assert clear_oauth_token() is False
    backend.delete_password.assert_called_once_with(
        KEYRING_SERVICE_NAME, KEYRING_USERNAME
    )
    backend.get_password.assert_called_once_with(KEYRING_SERVICE_NAME, KEYRING_USERNAME)


def test_clear_oauth_token_macos_not_found_skips_get_password(
    mocker, monkeypatch, tmp_path
):
    monkeypatch.setattr("colab_cli.auth.LEGACY_TOKEN_PATH", str(tmp_path / "none.json"))
    m_keyring = mocker.patch("colab_cli.auth.keyring")
    backend = m_keyring.get_keyring.return_value
    err = PasswordDeleteError("not found")
    err.__cause__ = _make_macos_cause("NotFound")
    backend.delete_password.side_effect = err

    assert clear_oauth_token() is False
    backend.get_password.assert_not_called()


def test_clear_oauth_token_macos_locked_raises(mocker, monkeypatch, tmp_path):
    monkeypatch.setattr("colab_cli.auth.LEGACY_TOKEN_PATH", str(tmp_path / "none.json"))
    m_keyring = mocker.patch("colab_cli.auth.keyring")
    backend = m_keyring.get_keyring.return_value
    err = PasswordDeleteError("errSecInteractionNotAllowed")
    err.__cause__ = _make_macos_cause("Error")
    backend.delete_password.side_effect = err
    backend.get_password.return_value = None

    with pytest.raises(PasswordDeleteError, match="errSecInteractionNotAllowed"):
        clear_oauth_token()

    backend.get_password.assert_not_called()


def test_clear_oauth_token_kwallet_cancel_raises(mocker, monkeypatch, tmp_path):
    monkeypatch.setattr("colab_cli.auth.LEGACY_TOKEN_PATH", str(tmp_path / "none.json"))
    m_keyring = mocker.patch("colab_cli.auth.keyring")
    backend = m_keyring.get_keyring.return_value
    backend.delete_password.side_effect = PasswordDeleteError("Cancelled by user")
    backend.get_password.return_value = '{"token": "still-here"}'

    with pytest.raises(PasswordDeleteError, match="Cancelled by user"):
        clear_oauth_token()


def test_clear_oauth_token_chainer_deletes_all_backends(mocker, monkeypatch, tmp_path):
    monkeypatch.setattr("colab_cli.auth.LEGACY_TOKEN_PATH", str(tmp_path / "none.json"))
    m_keyring = mocker.patch("colab_cli.auth.keyring")
    b1 = MagicMock()
    b1.delete_password.side_effect = PasswordDeleteError("missing")
    b1.get_password.return_value = None
    b2 = MagicMock()
    chainer_kr = MagicMock(spec=keyring.backends.chainer.ChainerBackend)
    chainer_kr.backends = [b1, b2]
    m_keyring.get_keyring.return_value = chainer_kr

    assert clear_oauth_token() is True
    b1.delete_password.assert_called_once_with(KEYRING_SERVICE_NAME, KEYRING_USERNAME)
    b2.delete_password.assert_called_once_with(KEYRING_SERVICE_NAME, KEYRING_USERNAME)


def test_clear_oauth_token_noop_on_null_keyring(monkeypatch, tmp_path):
    monkeypatch.setattr("colab_cli.auth.LEGACY_TOKEN_PATH", str(tmp_path / "none.json"))
    prev = keyring.get_keyring()
    keyring.set_keyring(keyring.backends.null.Keyring())
    try:
        assert clear_oauth_token() is False
    finally:
        keyring.set_keyring(prev)


def test_clear_oauth_token_no_keyring_warns_on_stderr(
    mocker, monkeypatch, tmp_path, capsys
):
    legacy = tmp_path / "token.json"
    legacy.write_text('{"token": "legacy"}')
    monkeypatch.setattr("colab_cli.auth.LEGACY_TOKEN_PATH", str(legacy))
    m_keyring = mocker.patch("colab_cli.auth.keyring")
    backend = m_keyring.get_keyring.return_value
    backend.delete_password.side_effect = NoKeyringError("no backend")

    assert clear_oauth_token() is True
    assert not legacy.exists()
    assert "No OS keyring available" in capsys.readouterr().err

    assert clear_oauth_token() is False
    assert "No OS keyring available" in capsys.readouterr().err


def test_clear_oauth_token_removes_both_legacy_and_keyring(
    mocker, monkeypatch, tmp_path
):
    legacy = tmp_path / "token.json"
    legacy.write_text('{"token": "legacy"}')
    monkeypatch.setattr("colab_cli.auth.LEGACY_TOKEN_PATH", str(legacy))
    m_keyring = mocker.patch("colab_cli.auth.keyring")
    backend = m_keyring.get_keyring.return_value

    assert clear_oauth_token() is True
    assert not legacy.exists()
    backend.delete_password.assert_called_once_with(
        KEYRING_SERVICE_NAME, KEYRING_USERNAME
    )


def test_clear_oauth_token_legacy_race_filenotfound_is_noop(
    mocker, monkeypatch, tmp_path
):
    legacy = tmp_path / "token.json"
    monkeypatch.setattr("colab_cli.auth.LEGACY_TOKEN_PATH", str(legacy))
    mocker.patch("colab_cli.auth.os.path.exists", return_value=True)
    m_remove = mocker.patch("colab_cli.auth.os.remove", side_effect=FileNotFoundError)
    m_keyring = mocker.patch("colab_cli.auth.keyring")
    backend = m_keyring.get_keyring.return_value
    backend.delete_password.side_effect = PasswordDeleteError("missing")
    backend.get_password.return_value = None

    assert clear_oauth_token() is False
    m_remove.assert_called_once_with(str(legacy))


def test_clear_oauth_token_legacy_error_still_deletes_keyring(
    mocker, monkeypatch, tmp_path
):
    legacy = tmp_path / "token.json"
    legacy.write_text('{"token": "legacy"}')
    monkeypatch.setattr("colab_cli.auth.LEGACY_TOKEN_PATH", str(legacy))
    mocker.patch("colab_cli.auth.os.remove", side_effect=PermissionError("read-only"))
    m_keyring = mocker.patch("colab_cli.auth.keyring")
    backend = m_keyring.get_keyring.return_value

    with pytest.raises(PermissionError, match="read-only"):
        clear_oauth_token()

    backend.delete_password.assert_called_once_with(
        KEYRING_SERVICE_NAME, KEYRING_USERNAME
    )


def test_clear_oauth_token_removes_legacy_before_keyring_error(
    mocker, monkeypatch, tmp_path
):
    legacy = tmp_path / "token.json"
    legacy.write_text('{"token": "legacy"}')
    monkeypatch.setattr("colab_cli.auth.LEGACY_TOKEN_PATH", str(legacy))
    m_keyring = mocker.patch("colab_cli.auth.keyring")
    backend = m_keyring.get_keyring.return_value
    backend.delete_password.side_effect = KeyringError("locked")

    with pytest.raises(KeyringError, match="locked"):
        clear_oauth_token()

    assert not legacy.exists()


def test_win32_large_token_compressed_round_trip(mock_deps, mocker):
    mocker.patch("colab_cli.auth.sys.platform", "win32")
    mock_deps["exists"].side_effect = lambda path: path == "dummy_config.json"

    large_payload = {
        "token": "ya29." + "AbCdEf0123456789_-" * 90,
        "refresh_token": "1//0g" + "ZyXwVu9876543210" * 10,
        "token_uri": "https://oauth2.googleapis.com/token",
        "client_id": "764086051850-example.apps.googleusercontent.com",
        "client_secret": "secret-value",
        "scopes": PUBLIC_SCOPES,
    }
    large_json = json.dumps(large_payload)
    assert len(large_json.encode("utf-16-le")) > 2560

    stored = {}

    def fake_set(service, username, value):
        stored[(service, username)] = value

    def fake_get(service, username):
        return stored.get((service, username))

    mock_deps["keyring"].set_password.side_effect = fake_set
    mock_deps["keyring"].get_password.side_effect = fake_get

    mock_flow, mock_creds_new = _setup_remote_flow(mock_deps, mocker)
    mock_creds_new.to_json.return_value = large_json

    with patch("builtins.open", mock_open(read_data='{"web":{"client_id":"id"}}')):
        get_credentials("dummy_config.json", provider=AuthProvider.OAUTH2)

    persisted = stored[(KEYRING_SERVICE_NAME, KEYRING_USERNAME)]
    assert persisted.startswith("zlib:")
    assert len(persisted.encode("utf-16-le")) <= 2560

    mock_creds_loaded = MagicMock()
    mock_creds_loaded.valid = True
    mock_deps["creds_cls"].from_authorized_user_info.return_value = mock_creds_loaded

    with patch("builtins.open", mock_open(read_data='{"web":{"client_id":"id"}}')):
        get_credentials("dummy_config.json", provider=AuthProvider.OAUTH2)

    mock_deps["creds_cls"].from_authorized_user_info.assert_called_once_with(
        large_payload
    )


def test_win32_small_token_not_compressed(mock_deps, mocker):
    mocker.patch("colab_cli.auth.sys.platform", "win32")
    mock_deps["exists"].side_effect = lambda path: path == "dummy_config.json"
    _setup_remote_flow(mock_deps, mocker)

    with patch("builtins.open", mock_open(read_data='{"web":{"client_id":"id"}}')):
        get_credentials("dummy_config.json", provider=AuthProvider.OAUTH2)

    mock_deps["keyring"].set_password.assert_called_once_with(
        KEYRING_SERVICE_NAME, KEYRING_USERNAME, '{"token":"new"}'
    )


def test_non_win32_large_token_not_compressed_but_zlib_readable(mock_deps, mocker):
    import base64
    import zlib

    mocker.patch("colab_cli.auth.sys.platform", "linux")
    mock_deps["exists"].side_effect = lambda path: path == "dummy_config.json"
    large_json = json.dumps({"token": "x" * 2000})

    _, mock_creds_new = _setup_remote_flow(mock_deps, mocker)
    mock_creds_new.to_json.return_value = large_json

    with patch("builtins.open", mock_open(read_data='{"web":{"client_id":"id"}}')):
        get_credentials("dummy_config.json", provider=AuthProvider.OAUTH2)

    mock_deps["keyring"].set_password.assert_called_once_with(
        KEYRING_SERVICE_NAME, KEYRING_USERNAME, large_json
    )

    compressed = "zlib:" + base64.b64encode(
        zlib.compress(b'{"token": "from-win"}')
    ).decode("ascii")
    mock_deps["keyring"].get_password.return_value = compressed
    mock_creds = MagicMock()
    mock_creds.valid = True
    mock_deps["creds_cls"].from_authorized_user_info.return_value = mock_creds

    with patch("builtins.open", mock_open(read_data='{"web":{"client_id":"id"}}')):
        get_credentials("dummy_config.json", provider=AuthProvider.OAUTH2)

    mock_deps["creds_cls"].from_authorized_user_info.assert_called_once_with(
        {"token": "from-win"}
    )


def test_win32_plain_json_passthrough_on_read(mock_deps, mocker):
    mocker.patch("colab_cli.auth.sys.platform", "win32")
    mock_deps["exists"].side_effect = lambda path: path == "dummy_config.json"
    mock_deps["keyring"].get_password.return_value = '{"token": "plain-legacy"}'

    mock_creds = MagicMock()
    mock_creds.valid = True
    mock_deps["creds_cls"].from_authorized_user_info.return_value = mock_creds

    with patch("builtins.open", mock_open(read_data='{"web":{"client_id":"id"}}')):
        get_credentials("dummy_config.json", provider=AuthProvider.OAUTH2)

    mock_deps["creds_cls"].from_authorized_user_info.assert_called_once_with(
        {"token": "plain-legacy"}
    )


def test_win32_keyring_save_failure_mentions_credential_manager(
    mock_deps, mocker, capsys
):
    mocker.patch("colab_cli.auth.sys.platform", "win32")
    mock_deps["exists"].side_effect = lambda path: path == "dummy_config.json"
    mock_deps["keyring"].set_password.side_effect = KeyringError("CredWrite failed")
    _setup_remote_flow(mock_deps, mocker)

    with patch("builtins.open", mock_open(read_data='{"web":{"client_id":"id"}}')):
        get_credentials("dummy_config.json", provider=AuthProvider.OAUTH2)

    err = capsys.readouterr().err
    assert "Windows Credential Manager" in err
    assert "--auth=adc" in err


def test_oauth_config_utf8_file_read(tmp_path, mocker, monkeypatch):
    monkeypatch.setattr("colab_cli.auth.LEGACY_TOKEN_PATH", str(tmp_path / "none.json"))
    config_path = tmp_path / "oauth.json"
    expected_client_id = "id-\u0101-\u2192-日本語"
    config_path.write_text(
        json.dumps(
            {"installed": {"client_id": expected_client_id}}, ensure_ascii=False
        ),
        encoding="utf-8",
    )
    m_keyring = mocker.patch("colab_cli.auth.keyring", create=True)
    m_keyring.get_password.return_value = None
    mock_flow = MagicMock()
    mock_creds = MagicMock()
    mock_creds.to_json.return_value = '{"token": "new"}'
    mock_flow.authorization_url.return_value = ("https://auth.example/url", "state")
    mock_flow.credentials = mock_creds
    m_flow_cls = mocker.patch(
        "colab_cli.auth.InstalledAppFlow",
    )
    m_flow_cls.from_client_config.return_value = mock_flow
    mocker.patch("colab_cli.auth.input", create=True, return_value="code")
    m_session = mocker.patch("colab_cli.auth.requests.AuthorizedSession")

    res = get_credentials(str(config_path), provider=AuthProvider.OAUTH2)
    assert res == m_session.return_value
    loaded_config = m_flow_cls.from_client_config.call_args.args[0]
    assert loaded_config["installed"]["client_id"] == expected_client_id


def test_win32_oversized_incompressible_token_warns_with_size_limit(
    mock_deps, mocker, capsys
):
    import os

    mocker.patch("colab_cli.auth.sys.platform", "win32")
    mock_deps["exists"].side_effect = lambda path: path == "dummy_config.json"
    mock_deps["keyring"].set_password.side_effect = KeyringError("CredWrite failed")
    _, mock_creds_new = _setup_remote_flow(mock_deps, mocker)
    mock_creds_new.to_json.return_value = json.dumps({"token": os.urandom(3000).hex()})

    with patch("builtins.open", mock_open(read_data='{"web":{"client_id":"id"}}')):
        get_credentials("dummy_config.json", provider=AuthProvider.OAUTH2)

    err = capsys.readouterr().err
    assert "Windows Credential Manager" in err
    assert "2560-byte" in err
    assert "--auth=adc" in err


def test_legacy_token_path_normalized():
    import os

    if os.name == "nt":
        assert "/" not in LEGACY_TOKEN_PATH
