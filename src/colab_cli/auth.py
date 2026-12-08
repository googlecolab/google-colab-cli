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

import enum
import json
import logging
from importlib import resources
import os
from pathlib import Path
import warnings

import filelock
import google.auth
import typer
from google.auth.credentials import Credentials as BaseCredentials
from google.auth.transport import requests
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

from colab_cli.private_files import (
    PrivatePathError,
    atomic_write_private_text,
    ensure_private_directory,
    ensure_private_file,
)

logger = logging.getLogger(__name__)


class AuthProvider(enum.StrEnum):
    """Authentication strategy for talking to the Colab backend.

    Values are the lowercase strings accepted by the global ``--auth`` flag.
    """

    OAUTH2 = "oauth2"
    ADC = "adc"


# Standard Scopes for Colab and Drive (Public Auth)
PUBLIC_SCOPES = [
    "openid",
    "https://www.googleapis.com/auth/userinfo.profile",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/cloud-platform",
    "https://www.googleapis.com/auth/colaboratory",
    "https://www.googleapis.com/auth/drive.file",
]


TOKEN_CONFIG_PATH = os.path.expanduser("~/.config/colab-cli/token.json")

# Remote copy-paste OAuth flow.
#
# We deliberately do NOT use a localhost redirect (`run_local_server`) or the
# out-of-band (OOB) redirect `urn:ietf:wg:oauth:2.0:oob`. OOB was blocked by
# Google in 2022 ("The out-of-band (OOB) flow has been blocked in order to
# keep users secure") and a localhost server is environment-dependent (fails
# on headless/remote/container hosts, requires an auto-openable browser, etc.).
#
# Instead we use the same mechanism `gcloud auth application-default login`
# uses: a real registered HTTPS landing page that displays the authorization
# code for the user to copy & paste, combined with the `token_usage=remote`
# consent parameter. This works identically in local and remote environments.
#
# The landing page below is registered to Google's cloud-SDK OAuth client
# (`764086051850-...`), which is also the client shipped in
# `colab_cli/oauth_config.json`; reusing another client id with this redirect
# yields `redirect_uri_mismatch`.
REMOTE_REDIRECT_URI = "https://sdk.cloud.google.com/applicationdefaultauthcode.html"


def _run_remote_flow(client_config: dict) -> Credentials:
    """Run the remote copy-paste OAuth2 flow.

    Prints an authorization URL, waits for the user to sign in and paste back
    the authorization code shown on Google's landing page, then exchanges the
    code for credentials. See ``REMOTE_REDIRECT_URI`` for why this is preferred
    over a localhost server or the blocked OOB flow.
    """
    flow = InstalledAppFlow.from_client_config(client_config, PUBLIC_SCOPES)
    flow.redirect_uri = REMOTE_REDIRECT_URI
    auth_url, _ = flow.authorization_url(prompt="consent", token_usage="remote")  # noqa: S106

    typer.echo("\nTo authorize colab-cli, visit this URL in any browser:\n", err=True)
    typer.echo("  " + auth_url + "\n", err=True)
    typer.echo("After approving, Google will display an authorization code.", err=True)
    code = input("Enter the authorization code: ").strip()

    flow.fetch_token(code=code)
    return flow.credentials


def _load_client_config(config_path: str) -> dict:
    if os.path.exists(config_path):
        with open(config_path) as f:
            return json.load(f)
    else:
        try:
            config_resource = resources.files("colab_cli").joinpath("oauth_config.json")
            if config_resource.is_file():
                return json.loads(config_resource.read_text())
        except Exception as e:
            logger.debug(f"Failed to load inlined config: {e}")

    raise FileNotFoundError(
        f"Client OAuth config not found at {config_path} and no inlined config available. "
        "Please provide a valid path via -c/--client-oauth-config."
    )


def _prepare_token_storage(token_path_override: str | None = None) -> filelock.ReadWriteLock:
    effective_path = token_path_override or TOKEN_CONFIG_PATH
    token_path = Path(effective_path).expanduser()
    managed_parent = token_path.parent == Path(
        os.path.expanduser("~/.config/colab-cli")
    )
    try:
        ensure_private_directory(token_path.parent, harden_existing=managed_parent)
        ensure_private_file(f"{token_path}.lock")
    except PrivatePathError as error:
        raise RuntimeError(f"unsafe OAuth token cache path: {token_path}") from error
    return filelock.ReadWriteLock(f"{token_path}.lock", is_singleton=False)


def _load_cached_credentials(token_path_override: str | None = None) -> Credentials | None:
    effective_path = token_path_override or TOKEN_CONFIG_PATH
    if os.path.exists(effective_path):
        try:
            ensure_private_file(effective_path, create=False)
            return Credentials.from_authorized_user_file(
                effective_path, PUBLIC_SCOPES
            )
        except PrivatePathError as error:
            raise RuntimeError(
                f"unsafe OAuth token cache path: {effective_path}"
            ) from error
        except Exception as e:
            logger.warning(f"Failed to load token from {effective_path}: {e}")
    return None


def _refresh_credentials(creds: Credentials | None) -> Credentials | None:
    if not creds or creds.valid:
        return creds
    if creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            return creds
        except Exception as e:
            logger.warning(f"Failed to refresh token: {e}")
    return None


def _save_credentials(creds: Credentials, token_path_override: str | None = None) -> None:
    effective_path = token_path_override or TOKEN_CONFIG_PATH
    try:
        atomic_write_private_text(effective_path, creds.to_json())
    except PrivatePathError as error:
        raise RuntimeError(
            f"unsafe OAuth token cache path: {effective_path}"
        ) from error
    except Exception as e:
        logger.error(f"Failed to save token to {effective_path}: {e}")


def _get_google_auth_credentials(
    config_path: str,
    *,
    interactive: bool = True,
    token_path: str | None = None,
) -> Credentials:
    """Retrieve public OAuth credentials with a private, serialized cache."""

    client_config = _load_client_config(config_path)
    lock = _prepare_token_storage(token_path)
    with lock.write_lock():
        creds = _refresh_credentials(_load_cached_credentials(token_path))

        if not creds:
            if not interactive:
                raise RuntimeError(
                    "CLI authorization required in a foreground terminal"
                )
            creds = _run_remote_flow(client_config)
        _save_credentials(creds, token_path)

    return creds


def _get_adc_credentials() -> BaseCredentials:
    """Retrieves credentials using Google Application Default Credentials.

    Honors the standard ADC discovery chain (``GOOGLE_APPLICATION_CREDENTIALS``,
    ``gcloud auth application-default login``, GCE/GKE metadata server, etc.).

    The RuntimeService at colab.pa.googleapis.com requires the
    `colaboratory` scope (otherwise keep-alive returns 403 SCOPE_NOT_PERMITTED).
    Most ADC credential types (service accounts, GCE/GKE, impersonated)
    support `with_scopes`; user credentials minted by
    `gcloud auth application-default login` do not. For the latter, the user
    must re-run `gcloud auth application-default login` with
    `--scopes=openid,https://www.googleapis.com/auth/cloud-platform,https://www.googleapis.com/auth/userinfo.email,https://www.googleapis.com/auth/colaboratory`
    (`openid` and `cloud-platform` are required by `gcloud` itself; `userinfo.email`
    is required by the session backend; `colaboratory` is required by this RPC).
    """
    # `google.auth._default` emits a UserWarning when ADC user credentials
    # don't have a quota project pinned ("Your application has authenticated
    # using end user credentials from Google Cloud SDK without a quota
    # project. You might receive a 'quota exceeded' or 'API not enabled'
    # error.").
    #
    # That heuristic does not apply to this CLI: every call we make to
    # `colab.pa.googleapis.com` carries `X-Goog-User-Project: 1014160490159`
    # (Colab's project id) — see AGENTS.md item 18 — so the user's
    # quota-project setting is irrelevant. The warning shows up on every
    # single `colab` invocation under ADC, which is pure noise. Filter it,
    # but keep the scope as tight as possible: only this exact message,
    # only during this one call.
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore",
            message=r"Your application has authenticated using end user credentials.*",
            category=UserWarning,
        )
        raw_creds, _ = google.auth.default(scopes=list(PUBLIC_SCOPES))
    creds: BaseCredentials | None = raw_creds

    if creds is not None and not creds.valid:
        from google.auth import compute_engine

        if isinstance(creds, compute_engine.Credentials):
            creds = None
        else:
            logger.warning("Failed to obtain valid ADC credentials.")
            try:
                logger.warning("Trying to refresh ADC credentials")
                creds.refresh(Request())
            except Exception as e:
                logger.warning(f"Failed to refresh token: {e}")
                creds = None

    if not creds:
        typer.echo(
            "No valid default credentials found. To authenticate, run:\n\n"
            "  gcloud auth application-default login \\\n"
            "      --scopes=openid,"
            "https://www.googleapis.com/auth/cloud-platform,"
            "https://www.googleapis.com/auth/userinfo.email,"
            "https://www.googleapis.com/auth/colaboratory\n",
            err=True,
        )
        exit(1)

    # Some credential subclasses ignore the `scopes=` kwarg in `default()`
    # (e.g. user creds), so re-apply via `with_scopes` when supported.
    if getattr(creds, "requires_scopes", False):
        with_scopes = getattr(creds, "with_scopes", None)
        if callable(with_scopes):
            try:
                creds = with_scopes(list(PUBLIC_SCOPES))
            except Exception as e:  # NotImplementedError for non-scopable creds.
                logger.debug(f"Could not augment ADC scopes via with_scopes: {e}")
    return creds


def get_credentials(
    config_path: str | None = None,
    provider: AuthProvider = AuthProvider.OAUTH2,
    *,
    interactive: bool = True,
    token_path: str | None = None,
) -> requests.AuthorizedSession:
    """Unified entry point for retrieving an authorized session.

    Args:
      config_path: Path to the OAuth2 client config JSON. Only consulted when
        ``provider`` is ``OAUTH2``.
      provider: Which authentication strategy to use.
      interactive: Whether to allow foreground consent prompts.
      token_path: Optional per-account OAuth2 token cache path.
    """
    creds: BaseCredentials
    if provider == AuthProvider.OAUTH2:
        if not config_path:
            config_path = os.path.expanduser("~/.colab-cli-oauth-config.json")
        if token_path is not None:
            creds = _get_google_auth_credentials(
                config_path, interactive=interactive, token_path=token_path
            )
        else:
            creds = (
                _get_google_auth_credentials(config_path)
                if interactive
                else _get_google_auth_credentials(config_path, interactive=False)
            )
    elif provider == AuthProvider.ADC:
        creds = _get_adc_credentials()
    else:
        raise ValueError(f"Unknown auth provider: {provider!r}")

    return requests.AuthorizedSession(creds)
