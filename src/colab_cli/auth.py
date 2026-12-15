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
import sys
import threading
import warnings
from typing import Optional

import google.auth
import keyring
from keyring.backends import chainer
from keyring.backends.null import Keyring as _NullKeyring
from keyring.errors import NoKeyringError, PasswordDeleteError
import typer
from google.auth.transport import requests
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

logger = logging.getLogger(__name__)


class AuthProvider(str, enum.Enum):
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

ADC_SCOPES = (
    "openid",
    "https://www.googleapis.com/auth/cloud-platform",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/colaboratory",
)


KEYRING_SERVICE_NAME = "google-colab-cli"
KEYRING_USERNAME = "oauth_token"
KEYRING_TIMEOUT_SECONDS = 30.0

# Plaintext token location used before tokens moved to the keyring. Read once
# to migrate existing users, then deleted after a successful keyring write.
LEGACY_TOKEN_PATH = os.path.expanduser("~/.config/colab-cli/token.json")


def _run_with_timeout(
    func,
    *args,
    timeout: float,
    cancel_event: Optional[threading.Event] = None,
):
    """Run a blocking callable in a daemon thread and raise TimeoutError if it hangs."""
    result = None
    error: Optional[BaseException] = None

    def target() -> None:
        nonlocal result, error
        try:
            result = func(*args)
        except BaseException as exc:
            error = exc

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(timeout=timeout)
    if thread.is_alive():
        if cancel_event is not None:
            cancel_event.set()
        # Python's threading.Thread has no API to terminate a thread blocked in
        # an OS/D-Bus call; daemon=True ensures it won't block interpreter exit
        # and is reaped by the OS when the CLI process finishes.
        op_name = getattr(func, "__name__", None) or repr(func)
        raise TimeoutError(f"Operation '{op_name}' timed out after {timeout:.1f}s")
    if error is not None:
        raise error
    return result


def _check_linux_keyring_locked(
    cancel_event: Optional[threading.Event] = None,
) -> None:
    """Warn if the active Linux SecretService keyring collection is locked."""
    if sys.platform != "linux":
        return
    try:
        from contextlib import closing
        from keyring.backends import SecretService, chainer
        import secretstorage

        kr = keyring.get_keyring()
        if isinstance(kr, chainer.ChainerBackend):
            primary = kr.backends[0] if kr.backends else None
        else:
            primary = kr
        if not isinstance(primary, SecretService.Keyring):
            return

        with closing(secretstorage.dbus_init()) as bus:
            if cancel_event is not None and cancel_event.is_set():
                return
            collection_path = getattr(primary, "preferred_collection", None)
            collection = (
                secretstorage.Collection(bus, collection_path)
                if collection_path
                else secretstorage.Collection(bus)
            )
            if collection.is_locked():
                if cancel_event is not None and cancel_event.is_set():
                    return
                label = collection.get_label() or collection.collection_path
                msg = (
                    f"Keyring '{label}' is locked; waiting on unlock prompt for "
                    f"{KEYRING_TIMEOUT_SECONDS:g}s (use --auth=adc if keyring can't be unlocked)."
                )
                logger.warning(msg)
                typer.echo(f"Warning: {msg}", err=True)
    except Exception as e:
        logger.debug(f"Could not check Linux keyring lock status: {e}")


def _get_token_from_keyring() -> Optional[str]:
    cancelled = threading.Event()

    def get_password() -> Optional[str]:
        _check_linux_keyring_locked(cancelled)
        if cancelled.is_set():
            return None
        return keyring.get_password(KEYRING_SERVICE_NAME, KEYRING_USERNAME)

    return _run_with_timeout(
        get_password, timeout=KEYRING_TIMEOUT_SECONDS, cancel_event=cancelled
    )


def _save_token_to_keyring(token_json: str) -> None:
    cancelled = threading.Event()

    def set_password() -> None:
        _check_linux_keyring_locked(cancelled)
        if cancelled.is_set():
            return
        keyring.set_password(KEYRING_SERVICE_NAME, KEYRING_USERNAME, token_json)

    _run_with_timeout(
        set_password, timeout=KEYRING_TIMEOUT_SECONDS, cancel_event=cancelled
    )


def _is_not_found_delete_error(backend, exc: PasswordDeleteError) -> bool:
    cause = exc.__cause__
    if cause is not None:
        if type(cause).__name__ == "NotFound":
            return True
        if type(cause).__module__.startswith("keyring.backends.macOS"):
            return False
    return backend.get_password(KEYRING_SERVICE_NAME, KEYRING_USERNAME) is None


def _delete_token_from_keyring() -> bool:
    cancelled = threading.Event()

    def delete_password() -> bool:
        _check_linux_keyring_locked(cancelled)
        if cancelled.is_set():
            return False
        kr = keyring.get_keyring()
        backends = list(kr.backends) if isinstance(kr, chainer.ChainerBackend) else [kr]
        removed = False
        errors: list[Exception] = []
        no_keyring_warned = False
        for backend in backends:
            if cancelled.is_set():
                return removed
            if isinstance(backend, _NullKeyring):
                continue
            try:
                backend.delete_password(KEYRING_SERVICE_NAME, KEYRING_USERNAME)
                removed = True
            except NotImplementedError:
                continue
            except NoKeyringError:
                if not no_keyring_warned:
                    typer.echo(
                        "[colab] Warning: No OS keyring available; could not "
                        "check or clear keyring credentials.",
                        err=True,
                    )
                    no_keyring_warned = True
            except PasswordDeleteError as exc:
                try:
                    if not _is_not_found_delete_error(backend, exc):
                        errors.append(exc)
                except Exception as check_exc:
                    errors.append(check_exc)
            except Exception as exc:
                errors.append(exc)
        if errors:
            raise errors[0]
        return removed

    return _run_with_timeout(
        delete_password, timeout=KEYRING_TIMEOUT_SECONDS, cancel_event=cancelled
    )


def clear_oauth_token() -> bool:
    """Remove any stored OAuth2 token from legacy disk storage and the OS keyring."""
    errors: list[Exception] = []
    removed_legacy = False
    removed_keyring = False
    try:
        removed_legacy = _remove_legacy_token(raise_on_error=True)
    except Exception as exc:
        errors.append(exc)
    try:
        removed_keyring = _delete_token_from_keyring()
    except Exception as exc:
        errors.append(exc)
    if errors:
        raise errors[0]
    return removed_legacy or removed_keyring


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
BUNDLED_OAUTH_CLIENT_ID = (
    "764086051850-6qr4p6gpi6hn506pt8ejuq83di341hur.apps.googleusercontent.com"
)
REMOTE_REDIRECT_URI = "https://sdk.cloud.google.com/applicationdefaultauthcode.html"


def _custom_client_id(client_config) -> Optional[str]:
    """Returns the config's OAuth client ID unless it is absent or the bundled one."""
    if isinstance(client_config, dict):
        for key in ("installed", "web"):
            section = client_config.get(key)
            if isinstance(section, dict) and isinstance(section.get("client_id"), str):
                client_id = section["client_id"]
                return None if client_id == BUNDLED_OAUTH_CLIENT_ID else client_id
    return None


def _run_remote_flow(client_config: dict) -> Credentials:
    """Run the remote copy-paste OAuth2 flow.

    Prints an authorization URL, waits for the user to sign in and paste back
    the authorization code shown on Google's landing page, then exchanges the
    code for credentials. See ``REMOTE_REDIRECT_URI`` for why this is preferred
    over a localhost server or the blocked OOB flow.
    """
    client_id = _custom_client_id(client_config)
    if client_id:
        logger.warning(
            "Starting remote OAuth flow with non-bundled client_id %r; %s is "
            "registered only to the bundled Google Cloud SDK client, so Google "
            "will reject authorization with redirect_uri_mismatch.",
            client_id,
            REMOTE_REDIRECT_URI,
        )
    flow = InstalledAppFlow.from_client_config(client_config, PUBLIC_SCOPES)
    flow.redirect_uri = REMOTE_REDIRECT_URI
    auth_url, _ = flow.authorization_url(prompt="consent", token_usage="remote")

    typer.echo("\nTo authorize colab-cli, visit this URL in any browser:\n", err=True)
    typer.echo("  " + auth_url + "\n", err=True)
    typer.echo("After approving, Google will display an authorization code.", err=True)
    code = input("Enter the authorization code: ").strip()

    # Clear the requested scopes before exchanging the code so oauthlib does not
    # raise a scope-changed Warning on partial consent, then set the granted
    # scopes so flow.credentials persists only what the user approved.
    flow.oauth2session.scope = None
    token = flow.fetch_token(code=code)
    flow.oauth2session.scope = token.get("scope")
    return flow.credentials


def _get_google_auth_credentials(config_path: str) -> Credentials:
    """
    Retrieves credentials using standard public OAuth2 flow.
    """
    client_config = None
    if os.path.exists(config_path):
        with open(config_path, "r") as f:
            client_config = json.load(f)
        client_id = _custom_client_id(client_config)
        if client_id:
            logger.warning(
                "Loaded non-bundled OAuth client config from %s (client_id=%r). "
                "Against colaboratory.googleapis.com, ensure the API is enabled on "
                "this client's GCP project (or set Settings.quota_project to a "
                "project where you hold serviceusage.services.use); note that "
                "PUBLIC_SCOPES also requests scopes beyond colaboratory "
                "(cloud-platform, drive.file), and interactive re-authorization "
                "uses %s which requires the bundled Cloud SDK client.",
                config_path,
                client_id,
                REMOTE_REDIRECT_URI,
            )
    else:
        # Last resort: try inlined config
        try:
            config_resource = resources.files("colab_cli").joinpath("oauth_config.json")
            if config_resource.is_file():
                client_config = json.loads(config_resource.read_text())
        except Exception as e:
            logger.debug(f"Failed to load inlined config: {e}")

    if not client_config:
        raise FileNotFoundError(
            f"Client OAuth config not found at {config_path} and no inlined config available. "
            "Please provide a valid path via -c/--client-oauth-config."
        )

    creds = None
    needs_save = False

    try:
        token_json = _get_token_from_keyring()
        if token_json:
            creds = Credentials.from_authorized_user_info(json.loads(token_json))
            _remove_legacy_token()
    except Exception as e:
        logger.warning(f"Failed to load token from keyring: {e}")
        # Each command is a separate process, so without this the user would be
        # re-prompted on every run with no visible reason.
        typer.echo(
            f"Warning: Could not read the OAuth token from the OS keyring ({e}).",
            err=True,
        )

    if not creds and os.path.exists(LEGACY_TOKEN_PATH):
        try:
            creds = Credentials.from_authorized_user_file(LEGACY_TOKEN_PATH)
            needs_save = True
        except Exception as e:
            logger.warning(f"Failed to load legacy token from {LEGACY_TOKEN_PATH}: {e}")
            _remove_legacy_token()

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
            except Exception as e:
                logger.warning(f"Failed to refresh token: {e}")
                creds = None

        if not creds:
            creds = _run_remote_flow(client_config)
        needs_save = True

    if needs_save:
        try:
            _save_token_to_keyring(creds.to_json())
        except Exception as e:
            logger.warning(f"Failed to save token to keyring: {e}")
            # Each command is a separate process, so without this the user would be
            # re-prompted on every run with no visible reason.
            typer.echo(
                f"Warning: Could not save the OAuth token to the OS keyring ({e}). "
                "You will be asked to sign in again on the next command. "
                "Unlock or configure your keyring, or use --auth=adc.",
                err=True,
            )
        else:
            _remove_legacy_token()

    return creds


def _remove_legacy_token(raise_on_error: bool = False) -> bool:
    """Removes the legacy token file if it exists and reports whether it was removed."""
    if not os.path.exists(LEGACY_TOKEN_PATH):
        return False
    try:
        os.remove(LEGACY_TOKEN_PATH)
        return True
    except FileNotFoundError:
        return False
    except OSError as e:
        if raise_on_error:
            raise
        logger.warning(f"Failed to remove legacy token {LEGACY_TOKEN_PATH}: {e}")
        return False


def _get_adc_credentials() -> Credentials:
    """Retrieves credentials using Google Application Default Credentials.

    Honors the standard ADC discovery chain (``GOOGLE_APPLICATION_CREDENTIALS``,
    ``gcloud auth application-default login``, GCE/GKE metadata server, etc.).

    The RuntimeService at colab.pa.googleapis.com requires the `colaboratory`
    scope. Most ADC credential types (service accounts, GCE/GKE, impersonated)
    support `with_scopes`; user credentials minted by
    `gcloud auth application-default login` do not. For the latter, the user
    must run `gcloud auth application-default login` with
    `--scopes=openid,https://www.googleapis.com/auth/cloud-platform,https://www.googleapis.com/auth/userinfo.email,https://www.googleapis.com/auth/colaboratory`
    (`openid` and `cloud-platform` are required by `gcloud` itself; `userinfo.email`
    is required by the session backend; `colaboratory` is retained for Colab APIs).
    """
    # `google.auth._default` emits a UserWarning when ADC user credentials
    # don't have a quota project pinned ("Your application has authenticated
    # using end user credentials from Google Cloud SDK without a quota
    # project. You might receive a 'quota exceeded' or 'API not enabled'
    # error.").
    #
    # That warning shows up on every single `colab` invocation under ADC,
    # which is pure noise. Filter it, but keep the scope as tight as possible:
    # only this exact message, only during this one call.
    #
    # Additionally, when ADC user credentials lack a `quota_project_id`,
    # `google.auth._default._get_gcloud_sdk_credentials` calls
    # `google.auth._cloud_sdk.get_project_id()`, which spawns a
    # `gcloud config get-value project` subprocess (adding 2-13s of latency on
    # every CLI invocation) solely to compute the second tuple element
    # (`project_id`) that we immediately discard (`_`). Stubbing
    # `get_project_id` during `google.auth.default()` avoids spawning `gcloud`
    # while preserving the full ADC discovery chain.
    from unittest.mock import patch as _patch
    from google.auth import _cloud_sdk
    from google.auth.exceptions import DefaultCredentialsError

    creds = None
    try:
        with (
            warnings.catch_warnings(),
            _patch.object(_cloud_sdk, "get_project_id", return_value="colab-cli"),
        ):
            warnings.filterwarnings(
                "ignore",
                message=r"Your application has authenticated using end user credentials.*",
                category=UserWarning,
            )
            creds, _ = google.auth.default(scopes=list(PUBLIC_SCOPES))
    except DefaultCredentialsError as e:
        logger.warning(f"Failed to obtain default credentials: {e}")

    if creds and not creds.valid:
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
            f"      --scopes={','.join(ADC_SCOPES)}\n",
            err=True,
        )
        sys.exit(1)

    # Some credential subclasses ignore the `scopes=` kwarg in `default()`
    # (e.g. user creds), so re-apply via `with_scopes` when supported.
    if getattr(creds, "requires_scopes", False):
        try:
            creds = creds.with_scopes(list(PUBLIC_SCOPES))
        except Exception as e:  # NotImplementedError for non-scopable creds.
            logger.debug(f"Could not augment ADC scopes via with_scopes: {e}")
    return creds


def get_credentials(
    config_path: Optional[str] = None,
    provider: AuthProvider = AuthProvider.OAUTH2,
) -> requests.AuthorizedSession:
    """Unified entry point for retrieving an authorized session.

    Args:
      config_path: Path to the OAuth2 client config JSON. Only consulted when
        ``provider`` is ``OAUTH2``.
      provider: Which authentication strategy to use.
    """
    if provider == AuthProvider.OAUTH2:
        if not config_path:
            config_path = os.path.expanduser("~/.colab-cli-oauth-config.json")
        creds = _get_google_auth_credentials(config_path)
    elif provider == AuthProvider.ADC:
        creds = _get_adc_credentials()
    else:
        raise ValueError(f"Unknown auth provider: {provider!r}")

    return requests.AuthorizedSession(creds)
