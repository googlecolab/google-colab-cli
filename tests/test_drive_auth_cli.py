import json
from unittest.mock import MagicMock

from typer.testing import CliRunner

from better_colab.capabilities import get_capabilities
from better_colab.cli import app as better_app
from better_colab.drive_readonly import DRIVE_READONLY_SCOPE
from better_colab.models import (
    DriveAuthOperationResult,
    DriveAuthStatusResult,
)
from colab_cli.cli import app as compatibility_app


runner = CliRunner()
FINGERPRINT = "sha256:" + ("a" * 64)


def _status():
    return DriveAuthStatusResult(
        session="reader",
        credential_present=True,
        kernel_bound=True,
        refresh_token_present=True,
        refresh_valid=True,
        scope=DRIVE_READONLY_SCOPE,
        oauth_config_sha256=FINGERPRINT,
        provider_mode="development",
        production_authorized=False,
    )


def _operation(action):
    return DriveAuthOperationResult(
        **_status().model_dump(),
        action=action,
    )


def _client_context(mocker):
    context = MagicMock()
    client = context.__enter__.return_value
    mocker.patch(
        "better_colab.drive_auth_commands._client_from_cli_state",
        return_value=context,
    )
    return client


def test_core_drive_auth_commands_emit_typed_redacted_json(mocker, tmp_path):
    client = _client_context(mocker)
    client.drive_auth_authorize.return_value = _operation("authorized")
    client.drive_auth_status.return_value = _status()
    config = tmp_path / "oauth.json"
    config.write_text("{}", encoding="utf-8")

    authorized = runner.invoke(
        better_app,
        [
            "drive-auth",
            "authorize",
            "reader",
            "--oauth-config",
            str(config),
            "--no-open-browser",
            "--timeout",
            "45",
            "--format=json",
        ],
    )
    status = runner.invoke(
        better_app,
        ["drive-auth", "status", "reader", "--format=json"],
    )

    assert authorized.exit_code == 0, authorized.output
    assert status.exit_code == 0, status.output
    authorized_json = json.loads(authorized.stdout)
    status_json = json.loads(status.stdout)
    assert authorized_json["result"]["action"] == "authorized"
    assert status_json["result"]["scope"] == DRIVE_READONLY_SCOPE
    assert status_json["result"]["production_authorized"] is False
    assert "access_token" not in authorized.stdout.lower()
    assert "refresh_token\"" not in authorized.stdout.lower()
    assert "client_secret" not in authorized.stdout
    assert "client_id" not in authorized.stdout
    client.drive_auth_authorize.assert_called_once_with(
        "reader",
        oauth_config_path=config,
        open_browser=False,
        timeout=45,
    )
    client.drive_auth_status.assert_called_once_with("reader")


def test_revoke_and_clear_require_explicit_confirmation(mocker):
    client = _client_context(mocker)

    revoke = runner.invoke(
        better_app,
        ["drive-auth", "revoke", "reader", "--format=json"],
    )
    clear = runner.invoke(
        better_app,
        ["drive-auth", "clear", "reader", "--format=json"],
    )

    assert revoke.exit_code == 2
    assert clear.exit_code == 2
    client.drive_auth_revoke.assert_not_called()
    client.drive_auth_clear.assert_not_called()


def test_confirmed_revoke_and_clear_delegate_to_client(mocker):
    client = _client_context(mocker)
    client.drive_auth_revoke.return_value = _operation("revoked")
    client.drive_auth_clear.return_value = _operation("cleared")

    revoke = runner.invoke(
        better_app,
        ["drive-auth", "revoke", "reader", "--confirm", "--format=json"],
    )
    clear = runner.invoke(
        better_app,
        ["drive-auth", "clear", "reader", "--confirm", "--format=json"],
    )

    assert revoke.exit_code == 0, revoke.output
    assert clear.exit_code == 0, clear.output
    client.drive_auth_revoke.assert_called_once_with("reader", confirm=True)
    client.drive_auth_clear.assert_called_once_with("reader", confirm=True)


def test_drive_auth_capabilities_are_complete_and_exact():
    expected = {
        "drive-auth authorize",
        "drive-auth status",
        "drive-auth revoke",
        "drive-auth clear",
    }
    observed = {
        command.name
        for command in get_capabilities(limit=100).commands
        if command.name.startswith("drive-auth ")
    }

    assert observed == expected
    authorize = get_capabilities(command="drive-auth.authorize").commands[0]
    assert [argument.name for argument in authorize.arguments] == [
        "session",
        "oauth_config",
        "no_open_browser",
        "timeout",
        "format",
    ]


def test_compatibility_drive_read_only_auth_delegates_provider(
    mocker,
    mock_common_state,
    tmp_path,
):
    mock_common_state.resolve_session.return_value = "reader"
    legacy_session = MagicMock()
    mock_common_state.store.get.return_value = legacy_session
    authorize = mocker.patch(
        "colab_cli.commands.automation.authorize_drive_readonly_compatibility",
        return_value=_operation("authorized"),
    )
    classic = mocker.patch("colab_cli.commands.automation.run_automation")
    config = tmp_path / "oauth.json"
    config.write_text("{}", encoding="utf-8")

    result = runner.invoke(
        compatibility_app,
        [
            "auth",
            "--drive-read-only",
            "--session",
            "reader",
            "--oauth-config",
            str(config),
            "--no-open-browser",
            "--timeout",
            "42",
        ],
    )

    assert result.exit_code == 0, result.output
    assert "development" in result.output.lower()
    authorize.assert_called_once_with(
        "reader",
        legacy_session=legacy_session,
        oauth_config_path=config,
        open_browser=False,
        timeout=42,
    )
    classic.assert_not_called()
