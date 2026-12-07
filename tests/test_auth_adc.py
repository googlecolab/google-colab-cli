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

"""Tests for the Application Default Credentials (ADC) auth provider."""

from unittest.mock import MagicMock

import pytest

from colab_cli.auth import AuthProvider, get_credentials


def test_get_credentials_adc_success(mocker):
    """`--auth=adc` should delegate to google.auth.default() and wrap the
    resulting credentials in an AuthorizedSession."""
    mock_creds = MagicMock()
    # Default ADC user creds don't need (or support) re-scoping; the scopes
    # are fixed at `gcloud auth application-default login` time.
    mock_creds.requires_scopes = False
    mock_default = mocker.patch(
        "google.auth.default", return_value=(mock_creds, "some-project-id")
    )
    mock_session_cls = mocker.patch("colab_cli.auth.requests.AuthorizedSession")

    res = get_credentials(provider=AuthProvider.ADC)

    mock_default.assert_called_once()
    mock_session_cls.assert_called_once_with(mock_creds)
    assert res == mock_session_cls.return_value


def test_get_credentials_applies_quota_project(mocker):
    mock_creds = MagicMock()
    mock_creds.requires_scopes = False
    scoped_creds = MagicMock()
    mock_creds.with_quota_project.return_value = scoped_creds
    mocker.patch("google.auth.default", return_value=(mock_creds, None))
    mock_session_cls = mocker.patch("colab_cli.auth.requests.AuthorizedSession")

    res = get_credentials(
        provider=AuthProvider.ADC, quota_project="colab-cli-public-api-project"
    )

    mock_creds.with_quota_project.assert_called_once_with(
        "colab-cli-public-api-project"
    )
    mock_session_cls.assert_called_once_with(scoped_creds)
    assert res == mock_session_cls.return_value


def test_get_credentials_tolerates_with_quota_project_error(mocker):
    mock_creds = MagicMock()
    mock_creds.requires_scopes = False
    mock_creds.with_quota_project.side_effect = NotImplementedError()
    mocker.patch("google.auth.default", return_value=(mock_creds, None))
    mock_session_cls = mocker.patch("colab_cli.auth.requests.AuthorizedSession")

    res = get_credentials(
        provider=AuthProvider.ADC, quota_project="colab-cli-public-api-project"
    )

    mock_session_cls.assert_called_once_with(mock_creds)
    assert res == mock_session_cls.return_value


def test_get_credentials_adc_default_error_prints_gcloud_and_exits(mocker, capsys):
    """If google.auth.default() raises DefaultCredentialsError (e.g. no ADC
    configured on a non-GCE host), print the scoped `gcloud auth
    application-default login` command and exit non-zero."""
    from google.auth.exceptions import DefaultCredentialsError

    mocker.patch(
        "google.auth.default",
        side_effect=DefaultCredentialsError("No ADC found"),
    )
    mock_session_cls = mocker.patch("colab_cli.auth.requests.AuthorizedSession")

    with pytest.raises(SystemExit) as exc_info:
        get_credentials(provider=AuthProvider.ADC)

    assert exc_info.value.code == 1
    mock_session_cls.assert_not_called()
    err = capsys.readouterr().err
    assert "No valid default credentials found." in err
    assert "gcloud auth application-default login" in err
    assert "https://www.googleapis.com/auth/cloud-platform" in err
    assert "https://www.googleapis.com/auth/userinfo.email" in err
    assert "https://www.googleapis.com/auth/colaboratory" in err


def test_get_credentials_adc_does_not_invoke_other_providers(mocker):
    """ADC path must not kick off the InstalledAppFlow."""
    mock_creds = MagicMock()
    mock_creds.requires_scopes = False
    mocker.patch("google.auth.default", return_value=(mock_creds, None))
    mocker.patch("colab_cli.auth.requests.AuthorizedSession")

    mock_flow = mocker.patch("colab_cli.auth.InstalledAppFlow")

    get_credentials(provider=AuthProvider.ADC)

    mock_flow.from_client_config.assert_not_called()


def test_get_credentials_adc_requests_required_scopes(mocker):
    """ADC must request required scopes via google.auth.default()."""
    mock_creds = MagicMock()
    # Pretend creds don't need re-scoping (e.g., user creds from gcloud).
    mock_creds.requires_scopes = False
    mock_default = mocker.patch(
        "google.auth.default", return_value=(mock_creds, "proj")
    )
    mocker.patch("colab_cli.auth.requests.AuthorizedSession")

    get_credentials(provider=AuthProvider.ADC)

    scopes = mock_default.call_args.kwargs.get("scopes")
    assert scopes is not None, "google.auth.default() must be called with scopes="
    assert "https://www.googleapis.com/auth/colaboratory" in scopes
    assert "https://www.googleapis.com/auth/cloud-platform" in scopes
    assert "https://www.googleapis.com/auth/userinfo.email" in scopes


def test_get_credentials_adc_reapplies_scopes_for_scopable_creds(mocker):
    """For credential subclasses that support `with_scopes` (service accounts,
    GCE/GKE, etc.), we must call it so the scopes stick even if
    google.auth.default() ignored the kwarg.
    """
    rescoped = MagicMock(name="rescoped_creds")
    mock_creds = MagicMock()
    mock_creds.requires_scopes = True
    mock_creds.with_scopes.return_value = rescoped
    mocker.patch("google.auth.default", return_value=(mock_creds, "proj"))
    mock_session_cls = mocker.patch("colab_cli.auth.requests.AuthorizedSession")

    get_credentials(provider=AuthProvider.ADC)

    mock_creds.with_scopes.assert_called_once()
    applied_scopes = mock_creds.with_scopes.call_args.args[0]
    assert "https://www.googleapis.com/auth/cloud-platform" in applied_scopes
    # The session is built from the *rescoped* creds, not the original.
    mock_session_cls.assert_called_once_with(rescoped)


def test_get_credentials_adc_tolerates_with_scopes_failure(mocker):
    """User creds (from `gcloud auth application-default login`) raise
    NotImplementedError on with_scopes. We must fall back gracefully."""
    mock_creds = MagicMock()
    mock_creds.requires_scopes = True
    mock_creds.with_scopes.side_effect = NotImplementedError("user creds")
    mocker.patch("google.auth.default", return_value=(mock_creds, "proj"))
    mock_session_cls = mocker.patch("colab_cli.auth.requests.AuthorizedSession")

    # Should not raise.
    get_credentials(provider=AuthProvider.ADC)

    # Falls back to using the original (un-rescoped) creds.
    mock_session_cls.assert_called_once_with(mock_creds)


def test_get_credentials_adc_suppresses_quota_project_warning(mocker, recwarn):
    """`google-auth` emits a UserWarning ("Your application has authenticated
    using end user credentials from Google Cloud SDK without a quota project.
    You might receive a 'quota exceeded' or 'API not enabled' error.") whenever
    ADC user credentials lack a quota project.

    For this CLI the warning is not applicable: the quota project setting is
    not required for Colab endpoints. Suppress it locally around the
    `google.auth.default()` call so it never reaches the user's terminal on
    every `colab` invocation.
    """
    import warnings

    mock_creds = MagicMock()
    mock_creds.requires_scopes = False

    # Simulate google-auth emitting the noisy warning during default(), as
    # google.auth._default does for `_CLOUD_SDK_CREDENTIALS_WARNING`.
    def fake_default(*args, **kwargs):
        warnings.warn(
            "Your application has authenticated using end user credentials "
            "from Google Cloud SDK without a quota project. You might receive "
            'a "quota exceeded" or "API not enabled" error. See the following '
            "page for troubleshooting: "
            "https://cloud.google.com/docs/authentication/adc-troubleshooting/user-creds. ",
            UserWarning,
        )
        return mock_creds, "proj"

    mocker.patch("google.auth.default", side_effect=fake_default)
    mocker.patch("colab_cli.auth.requests.AuthorizedSession")

    get_credentials(provider=AuthProvider.ADC)

    # The quota-project warning must be filtered out; nothing else.
    matching = [
        w
        for w in recwarn.list
        if issubclass(w.category, UserWarning)
        and "without a quota project" in str(w.message)
    ]
    assert matching == [], (
        "Expected the quota-project UserWarning to be suppressed, but it "
        f"was visible: {[str(w.message) for w in matching]}"
    )


def test_get_credentials_adc_does_not_suppress_unrelated_warnings(mocker, recwarn):
    """Suppression must be tightly scoped to the quota-project warning text
    so that any future genuinely-relevant `google.auth` warning still
    surfaces to the user."""
    import warnings

    mock_creds = MagicMock()
    mock_creds.requires_scopes = False

    def fake_default(*args, **kwargs):
        warnings.warn("some genuinely concerning new warning", UserWarning)
        return mock_creds, "proj"

    mocker.patch("google.auth.default", side_effect=fake_default)
    mocker.patch("colab_cli.auth.requests.AuthorizedSession")

    get_credentials(provider=AuthProvider.ADC)

    matching = [
        w
        for w in recwarn.list
        if issubclass(w.category, UserWarning)
        and "genuinely concerning" in str(w.message)
    ]
    assert len(matching) == 1, (
        "Unrelated UserWarnings from google.auth must NOT be suppressed."
    )


def test_get_credentials_adc_skips_gcloud_project_subprocess(mocker):
    """When ADC user credentials have no quota_project_id, google.auth.default()
    normally calls google.auth._cloud_sdk.get_project_id(), spawning a slow
    `gcloud config get-value project` subprocess on every CLI invocation for a
    project_id that _get_adc_credentials discards. Verify that subprocess path
    is bypassed during google.auth.default()."""
    from google.auth import _cloud_sdk

    mock_creds = MagicMock()
    mock_creds.requires_scopes = False

    observed_project_id = []

    def fake_default(*args, **kwargs):
        observed_project_id.append(_cloud_sdk.get_project_id())
        return mock_creds, observed_project_id[-1]

    mocker.patch("google.auth.default", side_effect=fake_default)
    m_subproc = mocker.patch("subprocess.check_output")
    mocker.patch("colab_cli.auth.requests.AuthorizedSession")

    get_credentials(provider=AuthProvider.ADC)

    assert observed_project_id == ["colab-cli"]
    m_subproc.assert_not_called()
