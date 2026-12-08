"""Opt-in headless DriveFS mounting separated strictly from drive-auth and control-plane auth."""

from __future__ import annotations

import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar

from pydantic import Field

from better_colab.accounts import sanitize_error_message
from better_colab.errors import ExitCode, api_error
from better_colab.models import PublicModel
from colab_cli.private_files import (
    PrivatePathError,
    atomic_write_private_text,
    ensure_private_directory,
    read_private_text,
)


DEFAULT_DRIVEFS_CREDENTIALS_PATH = "~/.config/better-colab/drivefs_credentials.json"
DRIVEFS_CREDENTIALS_ENV = "BETTER_COLAB_DRIVEFS_CREDENTIALS"
DRIVEFS_BINARY_PATH = "/opt/google/drive/drive"
GOOGLE_TOKEN_URIS = frozenset(
    {
        "https://oauth2.googleapis.com/token",
        "https://accounts.google.com/o/oauth2/token",
    }
)
_MOUNTPOINT_PATTERN = re.compile(r"^/[A-Za-z0-9._/-]{1,255}$")
_REQUIRED_CREDENTIAL_FIELDS = ("refresh_token", "client_id", "client_secret", "scopes")


class DriveMountConfig(PublicModel):
    """Configuration for headless DriveFS mount on a Colab VM."""

    wire_mandatory: ClassVar[tuple[str, ...]] = (
        "mountpoint",
        "read_only",
        "confirm_full_drive",
        "port",
        "timeout_seconds",
    )

    mountpoint: str = "/content/drive"
    read_only: bool = True
    confirm_full_drive: bool = False
    port: int = 0
    timeout_seconds: int = 90


class DriveFsConsentStatus(PublicModel):
    """Non-secret metadata describing local DriveFS credential status."""

    wire_mandatory: ClassVar[tuple[str, ...]] = ("configured", "scopes", "path")

    configured: bool
    scopes: list[str] = Field(default_factory=list)
    account_hint: str | None = None
    updated_at: str | None = None
    path: str


class DriveMountResult(PublicModel):
    """Non-secret status or operation result for a DriveFS mountpoint."""

    wire_mandatory: ClassVar[tuple[str, ...]] = (
        "session",
        "mounted",
        "mountpoint",
        "read_only",
    )

    session: str
    mounted: bool
    mountpoint: str
    read_only: bool = True
    action: str | None = None
    error: str | None = None


class DriveFsClearResult(PublicModel):
    """Result returned when clearing local DriveFS credentials."""

    wire_mandatory: ClassVar[tuple[str, ...]] = ("cleared", "path")

    cleared: bool
    path: str


def validate_mountpoint(mountpoint: str) -> str:
    """Validate and normalize a VM mountpoint path."""

    if (
        not isinstance(mountpoint, str)
        or not mountpoint
        or "\x00" in mountpoint
        or not _MOUNTPOINT_PATTERN.fullmatch(mountpoint)
    ):
        raise api_error(
            "INVALID_MOUNTPOINT",
            "Mountpoint must be an absolute POSIX path without spaces or metacharacters",
            exit_code=ExitCode.USAGE,
            retryable=False,
            suggested_action="provide_valid_mountpoint",
        )
    normalized = mountpoint.rstrip("/")
    if not normalized or normalized == "/":
        raise api_error(
            "INVALID_MOUNTPOINT",
            "Mountpoint cannot be the root filesystem '/'",
            exit_code=ExitCode.USAGE,
            retryable=False,
            suggested_action="provide_valid_mountpoint",
        )
    parts = [part for part in normalized.split("/") if part]
    if not parts or any(part in {".", ".."} for part in parts):
        raise api_error(
            "INVALID_MOUNTPOINT",
            "Mountpoint cannot contain '.' or '..' path segments",
            exit_code=ExitCode.USAGE,
            retryable=False,
            suggested_action="provide_valid_mountpoint",
        )
    if "//" in normalized:
        raise api_error(
            "INVALID_MOUNTPOINT",
            "Mountpoint cannot contain empty path segments",
            exit_code=ExitCode.USAGE,
            retryable=False,
            suggested_action="provide_valid_mountpoint",
        )
    return normalized


def validate_drive_mount_config(config: DriveMountConfig) -> str:
    """Validate mountpoint, port, timeout, and writable confirmation gate."""

    normalized_mountpoint = validate_mountpoint(config.mountpoint)
    if not config.read_only and not config.confirm_full_drive:
        raise api_error(
            "DRIVE_MOUNT_CONFIRMATION_REQUIRED",
            "Writable DriveFS mount exposes full Google Drive to all code on the VM; "
            "pass --confirm-full-drive explicitly",
            exit_code=ExitCode.USAGE,
            retryable=False,
            suggested_action="use_read_only_or_pass_confirm_full_drive",
        )
    if config.port != 0 and not (1024 <= config.port <= 65535):
        raise api_error(
            "INVALID_DRIVE_MOUNT_PORT",
            "Local DriveFS shim port must be 0 (ephemeral) or between 1024 and 65535",
            exit_code=ExitCode.USAGE,
            retryable=False,
            suggested_action="choose_valid_port",
        )
    if not (1 <= config.timeout_seconds <= 600):
        raise api_error(
            "INVALID_DRIVE_MOUNT_TIMEOUT",
            "DriveFS mount timeout must be between 1 and 600 seconds",
            exit_code=ExitCode.USAGE,
            retryable=False,
            suggested_action="choose_valid_timeout",
        )
    return normalized_mountpoint


def _normalize_scopes(raw_scopes: Any) -> list[str]:
    if isinstance(raw_scopes, str):
        scopes = [item for item in raw_scopes.split() if item]
    elif isinstance(raw_scopes, list) and all(
        isinstance(item, str) and item.strip() for item in raw_scopes
    ):
        scopes = [item.strip() for item in raw_scopes]
    else:
        scopes = []
    if not scopes:
        raise api_error(
            "INVALID_DRIVEFS_CREDENTIALS",
            "DriveFS credentials must include at least one non-empty scope",
            exit_code=ExitCode.USAGE,
            retryable=False,
            suggested_action="provide_valid_drivefs_credentials",
        )
    return scopes


def _validate_credentials_payload(payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise api_error(
            "INVALID_DRIVEFS_CREDENTIALS",
            "DriveFS credentials payload must be a JSON object",
            exit_code=ExitCode.USAGE,
            retryable=False,
            suggested_action="provide_valid_drivefs_credentials",
        )
    missing = [field for field in _REQUIRED_CREDENTIAL_FIELDS if field not in payload]
    if missing:
        raise api_error(
            "INVALID_DRIVEFS_CREDENTIALS",
            "DriveFS credentials are missing required fields: "
            + ", ".join(sorted(missing)),
            exit_code=ExitCode.USAGE,
            retryable=False,
            suggested_action="provide_valid_drivefs_credentials",
        )
    refresh_token = payload.get("refresh_token")
    client_id = payload.get("client_id")
    client_secret = payload.get("client_secret")
    if (
        not isinstance(refresh_token, str)
        or not refresh_token.strip()
        or not isinstance(client_id, str)
        or not client_id.strip()
        or not isinstance(client_secret, str)
        or not client_secret.strip()
    ):
        raise api_error(
            "INVALID_DRIVEFS_CREDENTIALS",
            "DriveFS credential fields must be non-empty strings",
            exit_code=ExitCode.USAGE,
            retryable=False,
            suggested_action="provide_valid_drivefs_credentials",
        )
    scopes = _normalize_scopes(payload.get("scopes"))
    token_uri = payload.get("token_uri") or "https://oauth2.googleapis.com/token"
    if not isinstance(token_uri, str) or token_uri not in GOOGLE_TOKEN_URIS:
        raise api_error(
            "INVALID_DRIVEFS_CREDENTIALS",
            "DriveFS credentials token_uri must be an approved Google token endpoint",
            exit_code=ExitCode.USAGE,
            retryable=False,
            suggested_action="provide_valid_drivefs_credentials",
        )
    account_hint_raw = payload.get("account_hint")
    account_hint = (
        account_hint_raw.strip()
        if isinstance(account_hint_raw, str) and account_hint_raw.strip()
        else None
    )
    return {
        "refresh_token": refresh_token,
        "client_id": client_id,
        "client_secret": client_secret,
        "scopes": scopes,
        "token_uri": token_uri,
        "account_hint": account_hint,
    }


class DriveFsCredentialStore:
    """Private 0o600 store dedicated exclusively to opt-in headless DriveFS mounts.

    Strictly separate from ``~/.config/colab-cli/token.json`` (control-plane auth)
    and from ``drive-auth`` (exact-scope read-only ADC inside a runtime).
    """

    def __init__(self, path: Path | None = None) -> None:
        if path is not None:
            resolved = Path(path).expanduser()
        else:
            env_path = os.environ.get(DRIVEFS_CREDENTIALS_ENV)
            if env_path:
                resolved = Path(env_path).expanduser()
            else:
                resolved = (
                    Path.home()
                    / ".config"
                    / "better-colab"
                    / "drivefs_credentials.json"
                )
        self.path: Path = resolved

    def save_credentials(self, payload: dict[str, Any]) -> DriveFsConsentStatus:
        """Validate and atomically store DriveFS credentials with 0o600 perms."""

        validated = _validate_credentials_payload(payload)
        updated_at = datetime.now(UTC).isoformat()
        stored = {
            **validated,
            "updated_at": updated_at,
        }
        try:
            ensure_private_directory(self.path.parent, harden_existing=True)
            atomic_write_private_text(
                self.path,
                json.dumps(stored, indent=2, sort_keys=True) + "\n",
            )
        except (OSError, PrivatePathError) as error:
            raise api_error(
                "DRIVEFS_CREDENTIAL_UNSAFE",
                "DriveFS credentials could not be persisted as a private 0o600 file",
                exit_code=ExitCode.UNAVAILABLE,
                retryable=False,
                suggested_action="repair_drivefs_credential_permissions",
            ) from error
        return DriveFsConsentStatus(
            configured=True,
            scopes=list(validated["scopes"]),
            account_hint=validated["account_hint"],
            updated_at=updated_at,
            path=str(self.path),
        )

    def _read_raw(self) -> dict[str, Any] | None:
        if self.path.is_symlink():
            raise api_error(
                "DRIVEFS_CREDENTIAL_UNSAFE",
                "DriveFS credential path must not be a symbolic link",
                exit_code=ExitCode.UNAVAILABLE,
                retryable=False,
                suggested_action="remove_symlinked_drivefs_credentials",
            )
        if not self.path.exists():
            return None
        try:
            raw = read_private_text(self.path)
        except (OSError, PrivatePathError) as error:
            raise api_error(
                "DRIVEFS_CREDENTIAL_UNSAFE",
                "DriveFS credentials could not be read safely as a private file",
                exit_code=ExitCode.UNAVAILABLE,
                retryable=False,
                suggested_action="repair_drivefs_credential_permissions",
            ) from error
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as error:
            raise api_error(
                "INVALID_DRIVEFS_CREDENTIALS",
                "Stored DriveFS credentials are not valid JSON",
                exit_code=ExitCode.AUTH,
                retryable=False,
                suggested_action="reconfigure_drivefs_credentials",
            ) from error
        validated = _validate_credentials_payload(parsed)
        validated["updated_at"] = (
            str(parsed["updated_at"])
            if isinstance(parsed.get("updated_at"), str)
            else None
        )
        return validated

    def status(self) -> DriveFsConsentStatus:
        """Return ONLY non-secret metadata about local DriveFS credentials."""

        stored = self._read_raw()
        if stored is None:
            return DriveFsConsentStatus(
                configured=False,
                scopes=[],
                account_hint=None,
                updated_at=None,
                path=str(self.path),
            )
        return DriveFsConsentStatus(
            configured=True,
            scopes=list(stored["scopes"]),
            account_hint=stored.get("account_hint"),
            updated_at=stored.get("updated_at"),
            path=str(self.path),
        )

    def clear(self) -> bool:
        """Delete the local DriveFS credential file if present."""

        if self.path.is_symlink():
            raise api_error(
                "DRIVEFS_CREDENTIAL_UNSAFE",
                "Refusing to delete a symlinked DriveFS credential path",
                exit_code=ExitCode.UNAVAILABLE,
                retryable=False,
                suggested_action="inspect_drivefs_credential_path",
            )
        if not self.path.exists():
            return False
        self.path.unlink()
        return True

    def load_for_mount(self) -> dict[str, Any]:
        """Load validated DriveFS credentials for mount execution."""

        stored = self._read_raw()
        if stored is None:
            raise api_error(
                "DRIVEFS_NOT_CONFIGURED",
                "Headless DriveFS credentials are not configured",
                exit_code=ExitCode.AUTH,
                retryable=False,
                suggested_action="configure_drivefs_credentials",
            )
        return stored


_SHIM_SCRIPT = r'''
import http.server
import json
import os
import sys
import time
import urllib.parse
import urllib.request


def _load_creds(path):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _refresh_access_token(creds):
    body = urllib.parse.urlencode(
        {
            "client_id": creds["client_id"],
            "client_secret": creds["client_secret"],
            "refresh_token": creds["refresh_token"],
            "grant_type": "refresh_token",
        }
    ).encode("ascii")
    req = urllib.request.Request(
        creds.get("token_uri", "https://oauth2.googleapis.com/token"),
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        payload = json.loads(resp.read(1048576).decode("utf-8"))
    return {
        "access_token": payload["access_token"],
        "expires_in": int(payload.get("expires_in", 3600)),
        "token_type": payload.get("token_type", "Bearer"),
    }


def main():
    creds_path = sys.argv[1]
    port_file = sys.argv[2]
    requested_port = int(sys.argv[3]) if len(sys.argv) > 3 else 0
    creds = _load_creds(creds_path)
    cache = {"token": None, "expires_at": 0.0}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path in (
                "/token",
                "/computeMetadata/v1/instance/service-accounts/default/token",
            ):
                now = time.monotonic()
                if cache["token"] is None or now >= cache["expires_at"]:
                    token = _refresh_access_token(creds)
                    cache["token"] = token
                    cache["expires_at"] = now + max(60, token["expires_in"] - 60)
                data = json.dumps(cache["token"]).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            self.send_error(404)

        def log_message(self, _fmt, *_args):
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", requested_port), Handler)
    bound_port = int(server.server_address[1])
    tmp_port = port_file + ".tmp"
    fd = os.open(tmp_port, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, str(bound_port).encode("ascii"))
    finally:
        os.close(fd)
    os.replace(tmp_port, port_file)
    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
'''


def build_drivefs_mount_source(
    config: DriveMountConfig, credentials: dict[str, Any]
) -> str:
    """Build VM-side Python payload for opt-in headless DriveFS mount.

    Enforces Rule 33: deletes all transient credential/token variables and
    helper symbols from notebook globals on both success and failure.
    """

    mountpoint = validate_drive_mount_config(config)
    validated_creds = _validate_credentials_payload(credentials)
    drive_features = f"read_only_mode:{'true' if config.read_only else 'false'}"
    creds_payload = {
        "refresh_token": validated_creds["refresh_token"],
        "client_id": validated_creds["client_id"],
        "client_secret": validated_creds["client_secret"],
        "token_uri": validated_creds["token_uri"],
    }

    return f"""
try:
    def _bc_drivefs_mount():
        import hashlib as _hashlib
        import json as _json
        import os as _os
        import subprocess as _subprocess
        import sys as _sys
        import tempfile as _tempfile
        import time as _time

        _mountpoint = {mountpoint!r}
        _read_only = {config.read_only!r}
        _drive_features = {drive_features!r}
        _port = {int(config.port)!r}
        _timeout = {int(config.timeout_seconds)!r}
        _binary = {DRIVEFS_BINARY_PATH!r}
        _shim_source = {_SHIM_SCRIPT!r}
        _creds = {creds_payload!r}

        def _emit(mounted, error=None):
            print(
                _json.dumps(
                    {{
                        "mounted": bool(mounted),
                        "mountpoint": _mountpoint,
                        "read_only": bool(_read_only),
                        "error": error,
                    }},
                    sort_keys=True,
                    separators=(",", ":"),
                )
            )

        def _is_mounted(target):
            try:
                with open("/proc/mounts", "r", encoding="utf-8") as _mf:
                    for _line in _mf:
                        _parts = _line.split()
                        if len(_parts) >= 2 and _parts[1] == target:
                            return True
            except OSError:
                return False
            return False

        def _write_private(path, text):
            _flags = (
                _os.O_WRONLY
                | _os.O_CREAT
                | _os.O_TRUNC
                | getattr(_os, "O_NOFOLLOW", 0)
            )
            _fd = _os.open(path, _flags, 0o600)
            try:
                _os.fchmod(_fd, 0o600)
                _encoded = text.encode("utf-8")
                _view = memoryview(_encoded)
                while _view:
                    _view = _view[_os.write(_fd, _view):]
            finally:
                _os.close(_fd)

        _shim_proc = None
        _drive_proc = None
        _creds_file = None
        _work_dir = None

        def _cleanup_on_failure():
            if _drive_proc is not None:
                try:
                    _drive_proc.terminate()
                except Exception:
                    pass
            if _shim_proc is not None:
                try:
                    _shim_proc.terminate()
                except Exception:
                    pass
            if _creds_file is not None and _os.path.exists(_creds_file):
                try:
                    _os.unlink(_creds_file)
                except OSError:
                    pass

        try:
            if not _os.path.exists(_binary):
                _emit(False, "drivefs_binary_not_found")
                return

            if _is_mounted(_mountpoint) and _os.path.isdir(_mountpoint):
                _emit(True, None)
                return

            _base_root = (
                "/dev/shm"
                if _os.path.isdir("/dev/shm") and _os.access("/dev/shm", _os.W_OK)
                else _tempfile.gettempdir()
            )
            _tag = _hashlib.sha256(_mountpoint.encode("utf-8")).hexdigest()[:16]
            _work_dir = _os.path.join(
                _base_root, f"better-colab-drivefs-{{_os.getuid()}}-{{_tag}}"
            )
            _os.makedirs(_work_dir, mode=0o700, exist_ok=True)
            _os.chmod(_work_dir, 0o700)
            _os.makedirs(_mountpoint, exist_ok=True)

            _shim_path = _os.path.join(_work_dir, "shim.py")
            _creds_file = _os.path.join(_work_dir, "creds.json")
            _port_file = _os.path.join(_work_dir, "port")
            _pid_file = _os.path.join(_work_dir, "shim.pid")
            if _os.path.exists(_port_file):
                _os.unlink(_port_file)

            _write_private(_shim_path, _shim_source)
            _write_private(
                _creds_file,
                _json.dumps(_creds, sort_keys=True, separators=(",", ":")),
            )
            _creds = None

            _shim_proc = _subprocess.Popen(
                [_sys.executable, _shim_path, _creds_file, _port_file, str(_port)],
                stdin=_subprocess.DEVNULL,
                stdout=_subprocess.DEVNULL,
                stderr=_subprocess.DEVNULL,
                start_new_session=True,
            )
            _write_private(_pid_file, str(_shim_proc.pid))

            _shim_deadline = _time.monotonic() + min(10.0, float(_timeout))
            _bound_port = None
            while _time.monotonic() < _shim_deadline:
                if _shim_proc.poll() is not None:
                    _cleanup_on_failure()
                    _emit(False, "shim_exited_early")
                    return
                if _os.path.exists(_port_file):
                    try:
                        with open(_port_file, "r", encoding="utf-8") as _pf:
                            _raw_port = _pf.read().strip()
                        if _raw_port.isdigit():
                            _bound_port = int(_raw_port)
                            break
                    except OSError:
                        pass
                _time.sleep(0.05)

            if _bound_port is None:
                _cleanup_on_failure()
                _emit(False, "shim_start_timeout")
                return

            _env = dict(_os.environ)
            _env["DRIVE_FEATURES"] = _drive_features
            _env["DRIVE_PREFS"] = _json.dumps(
                {{
                    "mount_point": _mountpoint,
                    "metadata_server_url": f"http://127.0.0.1:{{_bound_port}}",
                    "read_only_mode": bool(_read_only),
                }},
                sort_keys=True,
                separators=(",", ":"),
            )
            _drive_proc = _subprocess.Popen(
                [
                    _binary,
                    f"--mount_point={{_mountpoint}}",
                    f"--metadata_server_url=http://127.0.0.1:{{_bound_port}}",
                ],
                env=_env,
                stdin=_subprocess.DEVNULL,
                stdout=_subprocess.DEVNULL,
                stderr=_subprocess.DEVNULL,
                start_new_session=True,
            )

            _mount_deadline = _time.monotonic() + float(_timeout)
            while _time.monotonic() < _mount_deadline:
                if _is_mounted(_mountpoint) and _os.path.isdir(_mountpoint):
                    _emit(True, None)
                    return
                if _drive_proc.poll() is not None:
                    _cleanup_on_failure()
                    _emit(False, "drivefs_exited_early")
                    return
                _time.sleep(0.1)

            _cleanup_on_failure()
            _emit(False, "mount_timeout")
        except Exception:
            _cleanup_on_failure()
            _emit(False, "drivefs_mount_error")
        finally:
            _creds = None

    _bc_drivefs_mount()
finally:
    for _bc_drivefs_k in [
        _k for _k in list(globals()) if _k.startswith("_bc_drivefs_")
    ]:
        globals().pop(_bc_drivefs_k, None)
    globals().pop("_bc_drivefs_k", None)
"""


def build_drivefs_status_source(mountpoint: str) -> str:
    """Build VM-side Python payload that checks /proc/mounts without listing Drive files."""

    normalized = validate_mountpoint(mountpoint)
    return f"""
try:
    def _bc_drivefs_status():
        import json as _json

        _mountpoint = {normalized!r}
        _mounted = False
        _read_only = True
        try:
            with open("/proc/mounts", "r", encoding="utf-8") as _mf:
                for _line in _mf:
                    _parts = _line.split()
                    if len(_parts) >= 4 and _parts[1] == _mountpoint:
                        _mounted = True
                        _opts = _parts[3].split(",")
                        _read_only = "ro" in _opts
                        break
        except OSError:
            print(
                _json.dumps(
                    {{
                        "mounted": False,
                        "mountpoint": _mountpoint,
                        "read_only": True,
                        "error": "proc_mounts_unreadable",
                    }},
                    sort_keys=True,
                    separators=(",", ":"),
                )
            )
            return
        print(
            _json.dumps(
                {{
                    "mounted": _mounted,
                    "mountpoint": _mountpoint,
                    "read_only": _read_only,
                    "error": None,
                }},
                sort_keys=True,
                separators=(",", ":"),
            )
        )

    _bc_drivefs_status()
finally:
    for _bc_drivefs_k in [
        _k for _k in list(globals()) if _k.startswith("_bc_drivefs_")
    ]:
        globals().pop(_bc_drivefs_k, None)
    globals().pop("_bc_drivefs_k", None)
"""


def build_drivefs_umount_source(mountpoint: str) -> str:
    """Build VM-side Python payload to cleanly unmount DriveFS and stop its local shim."""

    normalized = validate_mountpoint(mountpoint)
    return f"""
try:
    def _bc_drivefs_umount():
        import hashlib as _hashlib
        import json as _json
        import os as _os
        import shutil as _shutil
        import signal as _signal
        import subprocess as _subprocess
        import tempfile as _tempfile

        _mountpoint = {normalized!r}

        def _is_mounted(target):
            try:
                with open("/proc/mounts", "r", encoding="utf-8") as _mf:
                    for _line in _mf:
                        _parts = _line.split()
                        if len(_parts) >= 2 and _parts[1] == target:
                            return True
            except OSError:
                return False
            return False

        _error = None
        if _is_mounted(_mountpoint):
            _res = None
            for _cmd in (["fusermount", "-u", _mountpoint], ["umount", _mountpoint]):
                try:
                    _res = _subprocess.run(
                        _cmd,
                        stdin=_subprocess.DEVNULL,
                        stdout=_subprocess.DEVNULL,
                        stderr=_subprocess.DEVNULL,
                        timeout=30,
                        check=False,
                    )
                    if _res.returncode == 0:
                        break
                except (FileNotFoundError, _subprocess.TimeoutExpired, OSError):
                    continue

        _base_root = (
            "/dev/shm"
            if _os.path.isdir("/dev/shm") and _os.access("/dev/shm", _os.W_OK)
            else _tempfile.gettempdir()
        )
        _tag = _hashlib.sha256(_mountpoint.encode("utf-8")).hexdigest()[:16]
        _work_dir = _os.path.join(
            _base_root, f"better-colab-drivefs-{{_os.getuid()}}-{{_tag}}"
        )
        _pid_file = _os.path.join(_work_dir, "shim.pid")
        if _os.path.exists(_pid_file):
            try:
                with open(_pid_file, "r", encoding="utf-8") as _pf:
                    _raw_pid = _pf.read().strip()
                if _raw_pid.isdigit():
                    _os.kill(int(_raw_pid), _signal.SIGTERM)
            except (OSError, ValueError):
                pass
        if _os.path.isdir(_work_dir) and not _os.path.islink(_work_dir):
            try:
                _shutil.rmtree(_work_dir)
            except OSError:
                pass

        _still_mounted = _is_mounted(_mountpoint)
        if _still_mounted:
            _error = "umount_failed"

        print(
            _json.dumps(
                {{
                    "mounted": _still_mounted,
                    "mountpoint": _mountpoint,
                    "read_only": True,
                    "error": _error,
                }},
                sort_keys=True,
                separators=(",", ":"),
            )
        )

    _bc_drivefs_umount()
finally:
    for _bc_drivefs_k in [
        _k for _k in list(globals()) if _k.startswith("_bc_drivefs_")
    ]:
        globals().pop(_bc_drivefs_k, None)
    globals().pop("_bc_drivefs_k", None)
"""


def parse_drivefs_output(session: str, stdout: str) -> DriveMountResult:
    """Parse the single non-secret JSON line emitted by DriveFS VM payloads."""

    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    parsed_obj: dict[str, Any] | None = None
    for line in reversed(lines):
        if not (line.startswith("{") and line.endswith("}")):
            continue
        try:
            candidate = json.loads(line)
        except json.JSONDecodeError:
            continue
        if (
            isinstance(candidate, dict)
            and isinstance(candidate.get("mounted"), bool)
            and isinstance(candidate.get("mountpoint"), str)
            and isinstance(candidate.get("read_only"), bool)
        ):
            parsed_obj = candidate
            break

    if parsed_obj is None:
        raise api_error(
            "DRIVEFS_OUTPUT_INVALID",
            "Could not parse DriveFS status output from runtime",
            exit_code=ExitCode.UNAVAILABLE,
            retryable=True,
            suggested_action="retry_drive_mount_command",
        )

    raw_error = parsed_obj.get("error")
    error_text = (
        sanitize_error_message(str(raw_error)) if raw_error is not None else None
    )
    return DriveMountResult(
        session=session,
        mounted=bool(parsed_obj["mounted"]),
        mountpoint=str(parsed_obj["mountpoint"]),
        read_only=bool(parsed_obj["read_only"]),
        error=error_text,
    )
