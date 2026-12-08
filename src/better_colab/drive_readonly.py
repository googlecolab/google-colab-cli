"""Exact-scope Google Drive user credentials held only inside one runtime."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import http.server
import json
import os
import secrets
import sys
import time
import webbrowser
from collections.abc import Callable
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from better_colab.errors import BetterColabError, ExitCode, api_error
from better_colab.models import DriveAuthOperationResult, DriveAuthStatusResult
from colab_cli.private_files import PrivatePathError, read_private_bytes
from colab_cli.runtime import ColabRuntime


DRIVE_READONLY_SCOPE = "https://www.googleapis.com/auth/drive.readonly"
GOOGLE_AUTH_URIS = frozenset(
    {
        "https://accounts.google.com/o/oauth2/auth",
        "https://accounts.google.com/o/oauth2/v2/auth",
    }
)
GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"  # noqa: S105
GOOGLE_REVOKE_URI = "https://oauth2.googleapis.com/revoke"
# Remote Colab VM tmpfs path for volatile credentials (never local host).
REMOTE_CREDENTIAL_PATH = (
    "/dev/shm/better-colab/credentials/google-drive-readonly.json"  # noqa: S108
)
REMOTE_SECRET_PROMPT = "BETTER_COLAB_DRIVE_READONLY_PAYLOAD"  # noqa: S105
REMOTE_RESULT_PREFIX = "BETTER_COLAB_DRIVE_READONLY_RESULT:"
MAX_OAUTH_CONFIG_BYTES = 64 * 1024
MAX_REMOTE_RESULT_BYTES = 64 * 1024

# Set only after Google's restricted-scope verification and security assessment
# have completed for the exact bundled desktop client bytes.
PRODUCTION_OAUTH_CONFIG_SHA256: str | None = None
PRODUCTION_OAUTH_CONFIG_RESOURCE = "drive_readonly_oauth_config.json"


@dataclass(frozen=True)
class OAuthClientConfig:
    client_id: str
    client_secret: str
    auth_uri: str
    token_uri: str
    sha256: str


@dataclass(frozen=True)
class AuthorizationGrant:
    code: str
    code_verifier: str
    redirect_uri: str


@dataclass(frozen=True)
class PreparedDriveAuthorization:
    config: OAuthClientConfig
    provider_mode: str


@dataclass(frozen=True)
class RuntimeTarget:
    name: str
    url: str
    token: str
    kernel_id: str | None = None
    session_id: str | None = None
    persist_identity: Callable[[str, str], None] | None = None


def _drive_error(
    code: str,
    message: str,
    *,
    exit_code: ExitCode = ExitCode.AUTH,
    retryable: bool = False,
    suggested_action: str = "retry_drive_authorization",
) -> BetterColabError:
    return api_error(
        code,
        message,
        exit_code=exit_code,
        retryable=retryable,
        suggested_action=suggested_action,
    )


def _load_json_object(raw: str, *, code: str, message: str) -> dict[str, Any]:
    def unique_pairs(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON member")
            result[key] = value
        return result

    try:
        value = json.loads(raw, object_pairs_hook=unique_pairs)
    except (TypeError, ValueError, json.JSONDecodeError) as error:
        raise _drive_error(
            code,
            message,
            exit_code=ExitCode.USAGE,
            suggested_action="provide_valid_oauth_config",
        ) from error
    if not isinstance(value, dict):
        raise _drive_error(
            code,
            message,
            exit_code=ExitCode.USAGE,
            suggested_action="provide_valid_oauth_config",
        )
    return value


def _parse_oauth_client_config(encoded: bytes) -> OAuthClientConfig:
    if not encoded or len(encoded) > MAX_OAUTH_CONFIG_BYTES:
        raise _drive_error(
            "INVALID_OAUTH_CONFIG",
            "OAuth configuration is empty or exceeds the size limit",
            exit_code=ExitCode.USAGE,
            suggested_action="provide_valid_oauth_config",
        )
    try:
        raw = encoded.decode("utf-8", errors="strict")
    except UnicodeDecodeError as error:
        raise _drive_error(
            "INVALID_OAUTH_CONFIG",
            "OAuth configuration must be strict UTF-8 JSON",
            exit_code=ExitCode.USAGE,
            suggested_action="provide_valid_oauth_config",
        ) from error
    root = _load_json_object(
        raw,
        code="INVALID_OAUTH_CONFIG",
        message="OAuth configuration must be a Google installed-app JSON object",
    )
    installed = root.get("installed")
    if set(root) != {"installed"} or not isinstance(installed, dict):
        raise _drive_error(
            "INVALID_OAUTH_CONFIG",
            "OAuth configuration must contain only an installed client",
            exit_code=ExitCode.USAGE,
            suggested_action="create_desktop_oauth_client",
        )
    required = {
        "client_id",
        "client_secret",
        "auth_uri",
        "token_uri",
        "redirect_uris",
    }
    if not required.issubset(installed):
        raise _drive_error(
            "INVALID_OAUTH_CONFIG",
            "OAuth installed client is missing required fields",
            exit_code=ExitCode.USAGE,
            suggested_action="provide_valid_oauth_config",
        )
    client_id = installed.get("client_id")
    client_secret = installed.get("client_secret")
    auth_uri = installed.get("auth_uri")
    token_uri = installed.get("token_uri")
    redirect_uris = installed.get("redirect_uris")
    if not (
        isinstance(client_id, str)
        and client_id.endswith(".apps.googleusercontent.com")
        and isinstance(client_secret, str)
        and bool(client_secret)
        and auth_uri in GOOGLE_AUTH_URIS
        and token_uri == GOOGLE_TOKEN_URI
        and isinstance(redirect_uris, list)
        and any(
            isinstance(uri, str)
            and urlsplit(uri).scheme == "http"
            and urlsplit(uri).hostname in {"localhost", "127.0.0.1", "::1"}
            for uri in redirect_uris
        )
    ):
        raise _drive_error(
            "INVALID_OAUTH_CONFIG",
            "OAuth configuration is not an approved Google desktop client shape",
            exit_code=ExitCode.USAGE,
            suggested_action="create_desktop_oauth_client",
        )
    return OAuthClientConfig(
        client_id=client_id,
        client_secret=client_secret,
        auth_uri=auth_uri,
        token_uri=token_uri,
        sha256="sha256:" + hashlib.sha256(encoded).hexdigest(),
    )


def load_oauth_client_config(path: str | os.PathLike[str]) -> OAuthClientConfig:
    """Read one protected Google desktop OAuth client configuration."""

    try:
        encoded = read_private_bytes(path)
    except (OSError, PrivatePathError) as error:
        raise _drive_error(
            "UNSAFE_OAUTH_CONFIG",
            "OAuth configuration could not be read as a private regular file",
            exit_code=ExitCode.USAGE,
            suggested_action="protect_oauth_config",
        ) from error
    return _parse_oauth_client_config(encoded)


def _load_production_oauth_client_config() -> OAuthClientConfig:
    expected = PRODUCTION_OAUTH_CONFIG_SHA256
    if expected is None:
        raise _drive_error(
            "PRODUCTION_OAUTH_UNAVAILABLE",
            "No verified production Drive read-only OAuth client is bundled",
            suggested_action="complete_google_oauth_verification",
        )
    try:
        encoded = (
            resources.files("better_colab")
            .joinpath(PRODUCTION_OAUTH_CONFIG_RESOURCE)
            .read_bytes()
        )
        config = _parse_oauth_client_config(encoded)
    except (OSError, BetterColabError) as error:
        raise _drive_error(
            "PRODUCTION_OAUTH_CONFIG_INVALID",
            "Bundled production OAuth configuration is missing or invalid",
            suggested_action="replace_and_reverify_production_bundle",
        ) from error
    if config.sha256 != expected:
        raise _drive_error(
            "PRODUCTION_OAUTH_CONFIG_INVALID",
            "Bundled production OAuth configuration does not match its approved digest",
            suggested_action="replace_and_reverify_production_bundle",
        )
    return config


def _pkce_challenge(code_verifier: str) -> str:
    return base64.urlsafe_b64encode(
        hashlib.sha256(code_verifier.encode("ascii")).digest()
    ).rstrip(b"=").decode("ascii")


def build_authorization_url(
    config: OAuthClientConfig,
    *,
    redirect_uri: str,
    state: str,
    code_verifier: str,
) -> str:
    """Construct the one exact-scope Google authorization request."""

    query = urlencode(
        {
            "client_id": config.client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": DRIVE_READONLY_SCOPE,
            "state": state,
            "code_challenge": _pkce_challenge(code_verifier),
            "code_challenge_method": "S256",
            "access_type": "offline",
            "prompt": "consent",
            "include_granted_scopes": "false",
        }
    )
    return f"{config.auth_uri}?{query}"


def _validate_authorization_timeout(timeout: float) -> None:
    if timeout <= 0 or timeout > 3600:
        raise _drive_error(
            "INVALID_AUTH_TIMEOUT",
            "Authorization timeout must be greater than zero and at most 3600 seconds",
            exit_code=ExitCode.USAGE,
            suggested_action="choose_supported_timeout",
        )


class _LoopbackServer(http.server.HTTPServer):
    allow_reuse_address = False


def capture_authorization_code(
    config: OAuthClientConfig,
    *,
    open_browser: bool,
    timeout: float,
    emit_url: Callable[[str], None],
) -> AuthorizationGrant:
    """Capture one state-bound loopback code without exchanging it on host."""

    _validate_authorization_timeout(timeout)
    state = secrets.token_urlsafe(32)
    code_verifier = secrets.token_urlsafe(64)
    callback_path = f"/oauth2/callback/{secrets.token_urlsafe(16)}"
    captured: dict[str, str] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urlsplit(self.path)
            values = parse_qs(parsed.query, keep_blank_values=True)
            if parsed.path != callback_path or values.get("state") != [state]:
                self.send_error(400)
                return
            if len(values.get("error", [])) == 1:
                captured["error"] = "authorization_rejected"
            elif len(values.get("code", [])) == 1 and values["code"][0]:
                captured["code"] = values["code"][0]
            else:
                self.send_error(400)
                return
            body = (
                b"<!doctype html><meta charset=utf-8>"
                b"<title>Better Colab authorization received</title>"
                b"Authorization response received. Return to Better Colab."
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format, *_args):
            return

    try:
        server = _LoopbackServer(("127.0.0.1", 0), Handler)
    except OSError as error:
        raise _drive_error(
            "OAUTH_LOOPBACK_UNAVAILABLE",
            "Could not bind the local OAuth callback listener",
            exit_code=ExitCode.UNAVAILABLE,
            retryable=True,
            suggested_action="retry_with_loopback_available",
        ) from error
    try:
        port = int(server.server_address[1])
        redirect_uri = f"http://127.0.0.1:{port}{callback_path}"
        authorization_url = build_authorization_url(
            config,
            redirect_uri=redirect_uri,
            state=state,
            code_verifier=code_verifier,
        )
        opened = False
        if open_browser:
            try:
                opened = bool(webbrowser.open(authorization_url))
            except Exception:
                opened = False
        if not opened:
            emit_url(authorization_url)

        deadline = time.monotonic() + timeout
        while not captured:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _drive_error(
                    "OAUTH_CALLBACK_TIMEOUT",
                    "Timed out waiting for the local OAuth callback",
                    exit_code=ExitCode.WAIT_TIMEOUT,
                    retryable=True,
                    suggested_action="retry_drive_authorization",
                )
            server.timeout = min(0.25, remaining)
            server.handle_request()
        if "error" in captured:
            raise _drive_error(
                "OAUTH_CONSENT_REJECTED",
                "Google authorization was not granted",
                suggested_action="review_and_retry_consent",
            )
        return AuthorizationGrant(
            code=captured["code"],
            code_verifier=code_verifier,
            redirect_uri=redirect_uri,
        )
    finally:
        server.server_close()


_REMOTE_COMMON = f'''
import json as _bc_json
import os as _bc_os
import stat as _bc_stat
import urllib.error as _bc_urlerror
import urllib.parse as _bc_urlparse
import urllib.request as _bc_urlrequest

_BC_PATH = {REMOTE_CREDENTIAL_PATH!r}
_BC_SCOPE = {DRIVE_READONLY_SCOPE!r}
_BC_TOKEN_URI = {GOOGLE_TOKEN_URI!r}
_BC_REVOKE_URI = {GOOGLE_REVOKE_URI!r}
_BC_PREFIX = {REMOTE_RESULT_PREFIX!r}
_BC_PRODUCTION_CONFIG_SHA256 = {PRODUCTION_OAUTH_CONFIG_SHA256!r}

def _bc_emit(value):
    print(_BC_PREFIX + _bc_json.dumps(value, sort_keys=True, separators=(",", ":")))

def _bc_pairs(pairs):
    result = {{}}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate")
        result[key] = value
    return result

def _bc_json_object(raw):
    value = _bc_json.loads(raw, object_pairs_hook=_bc_pairs)
    if not isinstance(value, dict):
        raise ValueError("object required")
    return value

def _bc_post_json(url, values):
    request = _bc_urlrequest.Request(
        url,
        data=_bc_urlparse.urlencode(values).encode("ascii"),
        headers={{"Content-Type": "application/x-www-form-urlencoded"}},
        method="POST",
    )
    with _bc_urlrequest.urlopen(request, timeout=30) as response:
        if response.status != 200:
            raise ValueError("http")
        raw = response.read(1048577)
    if len(raw) > 1048576:
        raise ValueError("large")
    return _bc_json_object(raw.decode("utf-8", errors="strict"))

def _bc_safe_directory(path):
    try:
        info = _bc_os.lstat(path)
    except FileNotFoundError:
        _bc_os.mkdir(path, 0o700)
        info = _bc_os.lstat(path)
    if (
        _bc_stat.S_ISLNK(info.st_mode)
        or not _bc_stat.S_ISDIR(info.st_mode)
        or info.st_uid != _bc_os.getuid()
    ):
        raise ValueError("unsafe directory")
    _bc_os.chmod(path, 0o700)

def _bc_read_credential():
    flags = _bc_os.O_RDONLY | getattr(_bc_os, "O_NOFOLLOW", 0)
    descriptor = _bc_os.open(_BC_PATH, flags)
    try:
        info = _bc_os.fstat(descriptor)
        if (
            not _bc_stat.S_ISREG(info.st_mode)
            or info.st_uid != _bc_os.getuid()
            or info.st_nlink != 1
            or (_bc_stat.S_IMODE(info.st_mode) != 0o600)
        ):
            raise ValueError("unsafe credential")
        raw = _bc_os.read(descriptor, 1048577)
    finally:
        _bc_os.close(descriptor)
    if len(raw) > 1048576:
        raise ValueError("large")
    return _bc_json_object(raw.decode("utf-8", errors="strict"))

def _bc_status(credential=None, refresh_valid=False):
    present = credential is not None
    scope = credential.get("better_colab_scope") if present else None
    return {{
        "ok": True,
        "credential_present": present,
        "kernel_bound": _bc_os.environ.get("GOOGLE_APPLICATION_CREDENTIALS") == _BC_PATH,
        "refresh_token_present": bool(credential.get("refresh_token")) if present else False,
        "refresh_valid": bool(refresh_valid),
        "scope": scope if scope == _BC_SCOPE else None,
        "oauth_config_sha256": credential.get("better_colab_oauth_config_sha256") if present else None,
        "provider_mode": credential.get("better_colab_provider_mode") if present else None,
    }}
'''


_REMOTE_AUTHORIZE = (
    _REMOTE_COMMON
    + f'''
import getpass as _bc_getpass
import secrets as _bc_secrets
import time as _bc_time

_bc_payload = None
_bc_temporary = None
_bc_token = None
_bc_refresh_token = None
_bc_access_token = None
_bc_refreshed = None
_bc_credential = None
_bc_bytes = None
_bc_view = None
try:
    _bc_payload = _bc_json_object(_bc_getpass.getpass({REMOTE_SECRET_PROMPT!r}))
    _bc_expected = {{
        "authorization_code", "code_verifier", "redirect_uri", "client_id",
        "client_secret", "token_uri", "scope", "oauth_config_sha256",
        "provider_mode"
    }}
    if set(_bc_payload) != _bc_expected:
        raise ValueError("payload fields")
    if (
        _bc_payload["token_uri"] != _BC_TOKEN_URI
        or _bc_payload["scope"] != _BC_SCOPE
        or _bc_payload["provider_mode"] not in {{"development", "production"}}
        or (
            _bc_payload["provider_mode"] == "production"
            and (
                _BC_PRODUCTION_CONFIG_SHA256 is None
                or _bc_payload["oauth_config_sha256"]
                != _BC_PRODUCTION_CONFIG_SHA256
            )
        )
    ):
        raise ValueError("payload policy")
    _bc_token = _bc_post_json(
        _BC_TOKEN_URI,
        {{
            "code": _bc_payload["authorization_code"],
            "client_id": _bc_payload["client_id"],
            "client_secret": _bc_payload["client_secret"],
            "redirect_uri": _bc_payload["redirect_uri"],
            "grant_type": "authorization_code",
            "code_verifier": _bc_payload["code_verifier"],
        }},
    )
    _bc_refresh_token = _bc_token.get("refresh_token")
    _bc_access_token = _bc_token.get("access_token")
    _bc_granted = _bc_token.get("scope")
    if (
        not isinstance(_bc_refresh_token, str)
        or not _bc_refresh_token
        or not isinstance(_bc_access_token, str)
        or not _bc_access_token
        or _bc_token.get("token_type") != "Bearer"
        or not isinstance(_bc_granted, str)
        or set(_bc_granted.split()) != {{_BC_SCOPE}}
    ):
        raise ValueError("token response")
    _bc_refreshed = _bc_post_json(
        _BC_TOKEN_URI,
        {{
            "client_id": _bc_payload["client_id"],
            "client_secret": _bc_payload["client_secret"],
            "refresh_token": _bc_refresh_token,
            "grant_type": "refresh_token",
        }},
    )
    if (
        not isinstance(_bc_refreshed.get("access_token"), str)
        or not _bc_refreshed["access_token"]
        or _bc_refreshed.get("token_type") != "Bearer"
    ):
        raise ValueError("refresh failed")
    _bc_refresh_scope = _bc_refreshed.get("scope")
    if (
        not isinstance(_bc_refresh_scope, str)
        or set(_bc_refresh_scope.split()) != {{_BC_SCOPE}}
    ):
        raise ValueError("refresh scope")
    _bc_credential = {{
        "type": "authorized_user",
        "client_id": _bc_payload["client_id"],
        "client_secret": _bc_payload["client_secret"],
        "refresh_token": _bc_refresh_token,
        "better_colab_scope": _BC_SCOPE,
        "better_colab_oauth_config_sha256": _bc_payload["oauth_config_sha256"],
        "better_colab_provider_mode": _bc_payload["provider_mode"],
        "better_colab_created_at": str(int(_bc_time.time())),
    }}
    _bc_safe_directory("/dev/shm/better-colab")
    _bc_safe_directory("/dev/shm/better-colab/credentials")
    _bc_temporary = _BC_PATH + "." + _bc_secrets.token_hex(16) + ".tmp"
    _bc_flags = (
        _bc_os.O_WRONLY | _bc_os.O_CREAT | _bc_os.O_EXCL
        | getattr(_bc_os, "O_NOFOLLOW", 0)
    )
    _bc_descriptor = _bc_os.open(_bc_temporary, _bc_flags, 0o600)
    try:
        _bc_bytes = _bc_json.dumps(
            _bc_credential, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        _bc_view = memoryview(_bc_bytes)
        while _bc_view:
            _bc_view = _bc_view[_bc_os.write(_bc_descriptor, _bc_view):]
        _bc_os.fsync(_bc_descriptor)
    finally:
        _bc_os.close(_bc_descriptor)
    _bc_os.replace(_bc_temporary, _BC_PATH)
    _bc_temporary = None
    _bc_os.chmod(_BC_PATH, 0o600)
    _bc_os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = _BC_PATH
    _bc_emit(_bc_status(_bc_credential, refresh_valid=True))
except BaseException:
    _bc_emit({{"ok": False, "error_code": "AUTHORIZATION_FAILED"}})
finally:
    if _bc_temporary is not None:
        try:
            _bc_os.unlink(_bc_temporary)
        except OSError:
            pass
    _bc_payload = None
    _bc_token = None
    _bc_refresh_token = None
    _bc_access_token = None
    _bc_refreshed = None
    _bc_credential = None
    _bc_bytes = None
    _bc_view = None
'''
)


_REMOTE_STATUS = (
    _REMOTE_COMMON
    + '''
_bc_credential = None
_bc_refresh = None
try:
    _bc_credential = _bc_read_credential()
except FileNotFoundError:
    _bc_emit(_bc_status())
except BaseException:
    _bc_emit({"ok": False, "error_code": "CREDENTIAL_UNSAFE"})
else:
    _bc_refresh_valid = False
    try:
        _bc_refresh = _bc_post_json(
            _BC_TOKEN_URI,
            {
                "client_id": _bc_credential["client_id"],
                "client_secret": _bc_credential["client_secret"],
                "refresh_token": _bc_credential["refresh_token"],
                "grant_type": "refresh_token",
            },
        )
        _bc_refresh_valid = bool(
            _bc_refresh.get("access_token")
            and _bc_refresh.get("token_type") == "Bearer"
        )
        _bc_scope = _bc_refresh.get("scope")
        if (
            not isinstance(_bc_scope, str)
            or set(_bc_scope.split()) != {_BC_SCOPE}
        ):
            _bc_refresh_valid = False
    except BaseException:
        _bc_refresh_valid = False
    _bc_emit(_bc_status(_bc_credential, refresh_valid=_bc_refresh_valid))
_bc_credential = None
_bc_refresh = None
'''
)


_REMOTE_REVOKE = (
    _REMOTE_COMMON
    + '''
_bc_credential = None
_bc_request = None
_bc_response = None
try:
    _bc_credential = _bc_read_credential()
except FileNotFoundError:
    _bc_os.environ.pop("GOOGLE_APPLICATION_CREDENTIALS", None)
    _bc_emit(_bc_status())
except BaseException:
    _bc_emit({"ok": False, "error_code": "CREDENTIAL_UNSAFE"})
else:
    try:
        _bc_request = _bc_urlrequest.Request(
            _BC_REVOKE_URI,
            data=_bc_urlparse.urlencode(
                {"token": _bc_credential["refresh_token"]}
            ).encode("ascii"),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with _bc_urlrequest.urlopen(_bc_request, timeout=30) as _bc_response:
            if _bc_response.status != 200:
                raise ValueError("revocation rejected")
            _bc_response.read(1048577)
    except BaseException:
        _bc_emit({"ok": False, "error_code": "REVOCATION_FAILED"})
    else:
        _bc_os.unlink(_BC_PATH)
        _bc_os.environ.pop("GOOGLE_APPLICATION_CREDENTIALS", None)
        _bc_emit(_bc_status())
_bc_credential = None
_bc_request = None
_bc_response = None
'''
)


_REMOTE_CLEAR = (
    _REMOTE_COMMON
    + '''
try:
    _bc_read_credential()
except FileNotFoundError:
    pass
except BaseException:
    _bc_emit({"ok": False, "error_code": "CREDENTIAL_UNSAFE"})
else:
    _bc_os.unlink(_BC_PATH)
if not _bc_os.path.exists(_BC_PATH):
    _bc_os.environ.pop("GOOGLE_APPLICATION_CREDENTIALS", None)
    _bc_emit(_bc_status())
'''
)


class DriveRuntimeExecutor:
    """Run secret-safe provider operations in one already assigned kernel."""

    def __init__(self, *, runtime_factory=ColabRuntime):
        self.runtime_factory = runtime_factory

    @staticmethod
    def _public_runtime_error(
        code: str = "DRIVE_AUTH_RUNTIME_FAILED",
        message: str = "Drive credential operation failed inside the runtime",
    ) -> BetterColabError:
        return _drive_error(
            code,
            message,
            exit_code=ExitCode.UNAVAILABLE,
            retryable=True,
            suggested_action="probe_session_and_retry",
        )

    def _runtime(self, target: RuntimeTarget):
        current = {
            "kernel": target.kernel_id,
            "session": target.session_id,
        }

        def persist():
            if (
                target.persist_identity is not None
                and current["kernel"]
                and current["session"]
            ):
                target.persist_identity(
                    str(current["kernel"]),
                    str(current["session"]),
                )

        def on_kernel_started(value):
            if value != current["kernel"]:
                current["session"] = None
            current["kernel"] = value
            persist()

        def on_session_started(value):
            current["session"] = value
            persist()

        return self.runtime_factory(
            target.url,
            target.token,
            session_name=target.name,
            kernel_id=target.kernel_id,
            session_id=target.session_id,
            on_kernel_started=on_kernel_started,
            on_session_started=on_session_started,
        )

    def _parse_result(self, outputs: list[dict[str, Any]]) -> dict[str, Any]:
        for output in outputs:
            if output.get("output_type") == "error":
                raise self._public_runtime_error()
        rendered = "".join(
            str(output.get("text", ""))
            for output in outputs
            if isinstance(output, dict)
        )
        encoded = rendered.encode("utf-8", errors="replace")
        if len(encoded) > MAX_REMOTE_RESULT_BYTES:
            raise self._public_runtime_error()
        payloads = [
            line[len(REMOTE_RESULT_PREFIX) :]
            for line in rendered.splitlines()
            if line.startswith(REMOTE_RESULT_PREFIX)
        ]
        if len(payloads) != 1:
            raise self._public_runtime_error()
        try:
            result = json.loads(payloads[0])
        except (TypeError, ValueError, json.JSONDecodeError) as error:
            raise self._public_runtime_error() from error
        if not isinstance(result, dict):
            raise self._public_runtime_error()
        if result.get("ok") is not True:
            error_code = result.get("error_code")
            public_codes = {
                "AUTHORIZATION_FAILED": "DRIVE_AUTHORIZATION_FAILED",
                "CREDENTIAL_UNSAFE": "DRIVE_CREDENTIAL_UNSAFE",
                "REVOCATION_FAILED": "DRIVE_REVOCATION_FAILED",
            }
            raise self._public_runtime_error(
                public_codes.get(str(error_code), "DRIVE_AUTH_RUNTIME_FAILED")
            )
        return {key: value for key, value in result.items() if key != "ok"}

    def _execute(
        self,
        target: RuntimeTarget,
        source: str,
        *,
        timeout: float,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        runtime = None
        payload_text = None
        sent = False

        def stdin_hook(message):
            nonlocal sent
            content = message.get("content", {})
            message_type = message.get("msg_type") or message.get("header", {}).get(
                "msg_type"
            )
            if (
                sent
                or message_type not in {None, "input_request"}
                or content.get("prompt") != REMOTE_SECRET_PROMPT
                or content.get("password") is not True
                or payload_text is None
            ):
                raise _drive_error(
                    "DRIVE_AUTH_SECRET_HANDOFF_FAILED",
                    "Runtime requested an invalid or duplicate credential payload",
                    exit_code=ExitCode.UNAVAILABLE,
                    retryable=False,
                    suggested_action="stop_and_replace_session",
                )
            runtime._raw_client.input(payload_text)
            sent = True

        try:
            payload_text = (
                json.dumps(payload, sort_keys=True, separators=(",", ":"))
                if payload is not None
                else None
            )
            runtime = self._runtime(target)
            outputs = runtime.execute_code(
                source,
                allow_stdin=payload is not None,
                stdin_hook=stdin_hook if payload is not None else None,
                timeout=timeout,
            )
            if payload is not None and not sent:
                raise _drive_error(
                    "DRIVE_AUTH_SECRET_HANDOFF_FAILED",
                    "Runtime did not request the credential payload",
                    exit_code=ExitCode.UNAVAILABLE,
                    retryable=False,
                    suggested_action="stop_and_replace_session",
                )
            return self._parse_result(outputs)
        except BetterColabError:
            raise
        except BaseException as error:
            raise self._public_runtime_error() from error
        finally:
            payload_text = None
            if runtime is not None:
                with contextlib.suppress(Exception):
                    runtime.stop()

    def authorize(
        self,
        target: RuntimeTarget,
        payload: dict[str, Any],
        *,
        timeout: float,
    ) -> dict[str, Any]:
        return self._execute(
            target,
            _REMOTE_AUTHORIZE,
            timeout=timeout,
            payload=payload,
        )

    def status(self, target: RuntimeTarget, *, timeout: float) -> dict[str, Any]:
        return self._execute(target, _REMOTE_STATUS, timeout=timeout)

    def revoke(self, target: RuntimeTarget, *, timeout: float) -> dict[str, Any]:
        return self._execute(target, _REMOTE_REVOKE, timeout=timeout)

    def clear(self, target: RuntimeTarget, *, timeout: float) -> dict[str, Any]:
        return self._execute(target, _REMOTE_CLEAR, timeout=timeout)


def _default_url_emitter(url: str) -> None:
    print(
        "Open this Google authorization URL in a browser:\n" + url,
        file=sys.stderr,
    )


class DriveReadonlyProvider:
    """Host-side PKCE orchestration with VM-only token exchange and custody."""

    def __init__(
        self,
        *,
        runtime_executor: DriveRuntimeExecutor | Any | None = None,
        authorization_capture: Callable[..., AuthorizationGrant] = (
            capture_authorization_code
        ),
        url_emitter: Callable[[str], None] = _default_url_emitter,
    ):
        self.runtime_executor = runtime_executor or DriveRuntimeExecutor()
        self.authorization_capture = authorization_capture
        self.url_emitter = url_emitter

    @staticmethod
    def prepare_authorization(
        oauth_config_path: str | os.PathLike[str] | None,
        *,
        timeout: float,
    ) -> PreparedDriveAuthorization:
        """Validate host-only inputs before probing or leasing a runtime."""

        _validate_authorization_timeout(timeout)
        if oauth_config_path is None:
            return PreparedDriveAuthorization(
                config=_load_production_oauth_client_config(),
                provider_mode="production",
            )
        return PreparedDriveAuthorization(
            config=load_oauth_client_config(oauth_config_path),
            provider_mode="development",
        )

    @staticmethod
    def _normalize_status(
        session: str,
        remote: dict[str, Any],
        *,
        expected_fingerprint: str | None = None,
        expected_mode: str | None = None,
    ) -> DriveAuthStatusResult:
        observed_fingerprint = remote.get("oauth_config_sha256")
        fingerprint = observed_fingerprint
        if (
            expected_fingerprint is not None
            and observed_fingerprint != expected_fingerprint
        ):
            fingerprint = None
        observed_mode = remote.get("provider_mode")
        mode = observed_mode
        if expected_mode is not None and observed_mode != expected_mode:
            mode = "unverified"
        production = bool(
            PRODUCTION_OAUTH_CONFIG_SHA256
            and fingerprint == PRODUCTION_OAUTH_CONFIG_SHA256
            and mode == "production"
        )
        if not production and mode == "production":
            mode = "unverified"
        scope = remote.get("scope")
        if scope != DRIVE_READONLY_SCOPE:
            scope = None
        return DriveAuthStatusResult(
            session=session,
            credential_present=remote.get("credential_present") is True,
            kernel_bound=remote.get("kernel_bound") is True,
            refresh_token_present=remote.get("refresh_token_present") is True,
            refresh_valid=remote.get("refresh_valid") is True,
            scope=scope,
            oauth_config_sha256=(
                fingerprint
                if isinstance(fingerprint, str)
                and fingerprint.startswith("sha256:")
                and len(fingerprint) == 71
                else None
            ),
            provider_mode=(
                mode
                if mode in {"development", "production", "unverified"}
                else None
            ),
            production_authorized=production,
        )

    def authorize(
        self,
        target: RuntimeTarget,
        *,
        oauth_config_path: str | os.PathLike[str] | None,
        open_browser: bool = True,
        timeout: float = 600,
        _prepared_authorization: PreparedDriveAuthorization | None = None,
    ) -> DriveAuthOperationResult:
        prepared = _prepared_authorization or self.prepare_authorization(
            oauth_config_path, timeout=timeout
        )
        config = prepared.config
        provider_mode = prepared.provider_mode
        grant = self.authorization_capture(
            config,
            open_browser=open_browser,
            timeout=timeout,
            emit_url=self.url_emitter,
        )
        payload = {
            "authorization_code": grant.code,
            "code_verifier": grant.code_verifier,
            "redirect_uri": grant.redirect_uri,
            "client_id": config.client_id,
            "client_secret": config.client_secret,
            "token_uri": config.token_uri,
            "scope": DRIVE_READONLY_SCOPE,
            "oauth_config_sha256": config.sha256,
            "provider_mode": provider_mode,
        }
        try:
            remote = self.runtime_executor.authorize(
                target,
                payload,
                timeout=timeout,
            )
        finally:
            payload = {}
            grant = AuthorizationGrant(code="", code_verifier="", redirect_uri="")
        status = self._normalize_status(
            target.name,
            remote,
            expected_fingerprint=config.sha256,
            expected_mode=provider_mode,
        )
        if not (
            status.credential_present
            and status.kernel_bound
            and status.refresh_token_present
            and status.refresh_valid
            and status.scope == DRIVE_READONLY_SCOPE
            and status.oauth_config_sha256 == config.sha256
            and status.provider_mode == provider_mode
        ):
            raise _drive_error(
                "DRIVE_AUTH_INCOMPLETE",
                "Runtime did not prove a complete exact-scope credential binding",
                exit_code=ExitCode.UNAVAILABLE,
                retryable=True,
                suggested_action="inspect_status_and_retry",
            )
        return DriveAuthOperationResult(
            **status.model_dump(),
            action="authorized",
        )

    def status(
        self,
        target: RuntimeTarget,
        *,
        timeout: float = 60,
    ) -> DriveAuthStatusResult:
        remote = self.runtime_executor.status(target, timeout=timeout)
        return self._normalize_status(target.name, remote)

    def revoke(
        self,
        target: RuntimeTarget,
        *,
        timeout: float = 60,
    ) -> DriveAuthOperationResult:
        remote = self.runtime_executor.revoke(target, timeout=timeout)
        status = self._normalize_status(target.name, remote)
        if status.credential_present:
            raise _drive_error(
                "DRIVE_REVOCATION_UNPROVEN",
                "Credential was retained because revocation was not proven",
                exit_code=ExitCode.UNAVAILABLE,
                retryable=True,
                suggested_action="retry_revocation_or_clear_explicitly",
            )
        return DriveAuthOperationResult(**status.model_dump(), action="revoked")

    def clear(
        self,
        target: RuntimeTarget,
        *,
        timeout: float = 60,
    ) -> DriveAuthOperationResult:
        remote = self.runtime_executor.clear(target, timeout=timeout)
        status = self._normalize_status(target.name, remote)
        if status.credential_present:
            raise _drive_error(
                "DRIVE_CLEAR_UNPROVEN",
                "Runtime credential still exists after clear",
                exit_code=ExitCode.UNAVAILABLE,
                retryable=True,
                suggested_action="stop_and_replace_session",
            )
        return DriveAuthOperationResult(**status.model_dump(), action="cleared")


def _legacy_target(legacy_session, persist) -> RuntimeTarget:
    current = {
        "kernel": legacy_session.kernel_id,
        "session": legacy_session.session_id,
    }

    def persist_identity(kernel_id: str, session_id: str) -> None:
        current["kernel"] = kernel_id
        current["session"] = session_id
        legacy_session.kernel_id = kernel_id
        legacy_session.session_id = session_id
        persist(legacy_session)

    return RuntimeTarget(
        name=legacy_session.name,
        url=legacy_session.url,
        token=legacy_session.token,
        kernel_id=current["kernel"],
        session_id=current["session"],
        persist_identity=persist_identity,
    )


def authorize_drive_readonly_compatibility(
    name: str,
    *,
    legacy_session,
    oauth_config_path: str | os.PathLike[str] | None,
    open_browser: bool,
    timeout: float,
) -> DriveAuthOperationResult:
    """Delegate compatibility auth to the same provider and durable lease."""

    if legacy_session is None:
        from better_colab.durable_commands import _client_from_cli_state

        with _client_from_cli_state() as client:
            return client.drive_auth_authorize(
                name,
                oauth_config_path=Path(oauth_config_path)
                if oauth_config_path is not None
                else None,
                open_browser=open_browser,
                timeout=timeout,
            )

    from better_colab.compatibility import compatibility_session_lease
    from colab_cli.common import state

    provider = DriveReadonlyProvider()
    prepared_authorization = provider.prepare_authorization(
        oauth_config_path,
        timeout=timeout,
    )
    target = _legacy_target(legacy_session, state.store.add)
    with compatibility_session_lease(
        name,
        endpoint=getattr(legacy_session, "endpoint", None),
    ):
        return provider.authorize(
            target,
            oauth_config_path=oauth_config_path,
            open_browser=open_browser,
            timeout=timeout,
            _prepared_authorization=prepared_authorization,
        )


__all__ = [
    "AuthorizationGrant",
    "DRIVE_READONLY_SCOPE",
    "DriveReadonlyProvider",
    "DriveRuntimeExecutor",
    "REMOTE_RESULT_PREFIX",
    "REMOTE_SECRET_PROMPT",
    "RuntimeTarget",
    "authorize_drive_readonly_compatibility",
    "build_authorization_url",
    "capture_authorization_code",
    "load_oauth_client_config",
]
