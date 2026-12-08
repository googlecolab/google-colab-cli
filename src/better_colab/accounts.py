"""First-class multi-account profile management for Better Colab."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar

import filelock

from better_colab.errors import BetterColabError, ExitCode, api_error
from better_colab.models import PublicModel
from colab_cli.private_files import (
    PRIVATE_DIR_MODE,
    PrivatePathError,
    atomic_write_private_text,
    ensure_private_directory,
    ensure_private_file,
    read_private_text,
)
from colab_cli.utils import get_status_code


ACCOUNT_NAME_PATTERN = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
SUPPORTED_AUTH_PROVIDERS = frozenset({"oauth2", "adc"})
ACCOUNTS_DIR_ENV = "COLAB_CLI_ACCOUNTS_DIR"
ACTIVE_ACCOUNT_ENV_VARS = ("BETTER_COLAB_ACCOUNT", "COLAB_ACCOUNT")

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"(?i)(authorization\s*:\s*bearer\s+)\S+"),
        r"\1<redacted>",
    ),
    (
        re.compile(r"(?i)(authorization\s*:\s*)\S+"),
        r"\1<redacted>",
    ),
    (
        re.compile(r"(?i)((?:set-)?cookie\s*:\s*)[^\r\n;]+"),
        r"\1<redacted>",
    ),
    (
        re.compile(r"(?i)(x-colab-[a-z0-9-]+\s*:\s*)\S+"),
        r"\1<redacted>",
    ),
    (
        re.compile(r"(?i)\b(bearer\s+)\S+"),
        r"\1<redacted>",
    ),
    (
        re.compile(r"\bya29\.[A-Za-z0-9._-]+\b"),
        "<redacted>",
    ),
    (
        re.compile(r"\b1//[A-Za-z0-9._-]+\b"),
        "<redacted>",
    ),
    (
        re.compile(
            r"(?i)(\b(?:access_token|refresh_token|client_secret|id_token|token|"
            r"secret|password|api_key|code)\s*[=:]\s*)(['\"]?)[^\s'\",;&}]+\2"
        ),
        r"\1<redacted>",
    ),
    (
        re.compile(r"(https?://[^\s?'\"<>]+)\?[^\s'\"<>]+"),
        r"\1?<redacted>",
    ),
)


def sanitize_error_message(message: str) -> str:
    """Scrub potential bearer tokens, credentials, headers, and query params."""

    cleaned = message
    for pattern, replacement in _SECRET_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned


def validate_account_name(name: str) -> str:
    """Validate an account profile name against traversal and unsafe chars."""

    if (
        not isinstance(name, str)
        or not ACCOUNT_NAME_PATTERN.fullmatch(name)
        or name in {".", ".."}
    ):
        raise api_error(
            "INVALID_ACCOUNT_NAME",
            "Account name must match ^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$",
            exit_code=ExitCode.USAGE,
            retryable=False,
            suggested_action="choose_valid_account_name",
        )
    return name


def _validate_auth_provider(auth_provider: str) -> str:
    normalized = auth_provider.strip().lower()
    if normalized not in SUPPORTED_AUTH_PROVIDERS:
        raise api_error(
            "INVALID_AUTH_PROVIDER",
            "auth_provider must be 'oauth2' or 'adc'",
            exit_code=ExitCode.USAGE,
            retryable=False,
            suggested_action="choose_supported_auth_provider",
        )
    return normalized


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


class AccountRecord(PublicModel):
    """Non-secret metadata and isolated storage paths for one account profile."""

    wire_mandatory: ClassVar[tuple[str, ...]] = (
        "name",
        "auth_provider",
        "config_path",
        "token_path",
        "active",
        "created_at",
    )

    name: str
    email: str | None = None
    auth_provider: str = "oauth2"
    config_path: str
    token_path: str
    oauth_config_path: str | None = None
    active: bool = False
    created_at: str


class AccountListResult(PublicModel):
    """Registered accounts and the currently active profile name."""

    wire_mandatory: ClassVar[tuple[str, ...]] = ("active_account", "accounts")

    active_account: str | None = None
    accounts: list[AccountRecord]

    def to_wire(self) -> dict[str, Any]:
        return {
            "active_account": self.active_account,
            "accounts": [account.to_wire() for account in self.accounts],
        }


class AccountOperationResult(PublicModel):
    """Result returned by account mutation operations."""

    wire_mandatory: ClassVar[tuple[str, ...]] = ("account", "action")

    account: AccountRecord
    action: str

    def to_wire(self) -> dict[str, Any]:
        return {
            "account": self.account.to_wire(),
            "action": self.action,
        }


class AccountCurrentResult(PublicModel):
    """Result returned by resolving the active/selected account."""

    wire_mandatory: ClassVar[tuple[str, ...]] = ("active_account",)

    active_account: str | None = None
    account: AccountRecord | None = None

    def to_wire(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"active_account": self.active_account}
        if self.account is not None:
            payload["account"] = self.account.to_wire()
        return payload


class AccountFanoutEntry(PublicModel):
    """Per-account result recorded during cross-account parallel execution."""

    wire_mandatory: ClassVar[tuple[str, ...]] = ("account", "ok")

    account: str
    ok: bool
    data: dict[str, Any] | None = None
    error_code: str | None = None
    error_message: str | None = None


class MultiAccountResult(PublicModel):
    """Aggregated result from running an operation across all accounts."""

    wire_mandatory: ClassVar[tuple[str, ...]] = ("entries", "succeeded", "failed")

    entries: list[AccountFanoutEntry]
    succeeded: int
    failed: int

    def to_wire(self) -> dict[str, Any]:
        return {
            "entries": [entry.to_wire() for entry in self.entries],
            "succeeded": self.succeeded,
            "failed": self.failed,
        }


class AccountStore:
    """Atomic, private-permission registry of isolated Colab account profiles."""

    def __init__(self, base_dir: Path | None = None) -> None:
        if base_dir is not None:
            resolved = Path(base_dir).expanduser()
        else:
            env_dir = os.environ.get(ACCOUNTS_DIR_ENV)
            if env_dir:
                resolved = Path(env_dir).expanduser()
            else:
                resolved = Path.home() / ".config" / "colab-cli"
        self.base_dir: Path = resolved
        self.registry_path: Path = self.base_dir / "accounts.json"
        self.accounts_dir: Path = self.base_dir / "accounts"

    def _account_dir(self, name: str) -> Path:
        validated = validate_account_name(name)
        candidate = self.accounts_dir / validated
        if candidate.parent != self.accounts_dir:
            raise api_error(
                "INVALID_ACCOUNT_NAME",
                "Account path escaped the accounts directory",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="choose_valid_account_name",
            )
        return candidate

    def _ensure_storage_dirs(self) -> None:
        try:
            ensure_private_directory(self.base_dir, harden_existing=True)
            ensure_private_directory(self.accounts_dir, harden_existing=True)
        except (OSError, PrivatePathError) as error:
            raise api_error(
                "ACCOUNT_REGISTRY_UNSAFE",
                "Account configuration directory is unsafe or inaccessible",
                exit_code=ExitCode.UNAVAILABLE,
                retryable=False,
                suggested_action="repair_account_directory_permissions",
            ) from error

    def _lock(self) -> filelock.FileLock:
        self._ensure_storage_dirs()
        lock_path = self.base_dir / ".accounts.lock"
        try:
            ensure_private_file(lock_path)
        except PrivatePathError as error:
            raise api_error(
                "ACCOUNT_REGISTRY_UNSAFE",
                "Account registry lock file is unsafe",
                exit_code=ExitCode.UNAVAILABLE,
                retryable=False,
                suggested_action="repair_account_directory_permissions",
            ) from error
        return filelock.FileLock(str(lock_path))

    def _load_registry(self) -> tuple[str | None, dict[str, dict[str, Any]]]:
        if self.registry_path.is_symlink():
            raise api_error(
                "ACCOUNT_REGISTRY_UNSAFE",
                "Account registry must be a private regular file",
                exit_code=ExitCode.UNAVAILABLE,
                retryable=False,
                suggested_action="remove_symlinked_account_registry",
            )
        if not self.registry_path.exists():
            return None, {}
        try:
            raw = read_private_text(self.registry_path)
        except (OSError, PrivatePathError) as error:
            raise api_error(
                "ACCOUNT_REGISTRY_UNSAFE",
                "Account registry could not be read safely",
                exit_code=ExitCode.UNAVAILABLE,
                retryable=False,
                suggested_action="repair_account_registry_permissions",
            ) from error
        try:
            data = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError as error:
            raise api_error(
                "ACCOUNT_REGISTRY_CORRUPT",
                "Account registry contains invalid JSON",
                exit_code=ExitCode.UNAVAILABLE,
                retryable=False,
                suggested_action="repair_or_reset_account_registry",
            ) from error
        if not isinstance(data, dict):
            raise api_error(
                "ACCOUNT_REGISTRY_CORRUPT",
                "Account registry root must be a JSON object",
                exit_code=ExitCode.UNAVAILABLE,
                retryable=False,
                suggested_action="repair_or_reset_account_registry",
            )
        active = data.get("active_account")
        if active is not None and not isinstance(active, str):
            active = None
        accounts_raw = data.get("accounts", {})
        if not isinstance(accounts_raw, dict):
            raise api_error(
                "ACCOUNT_REGISTRY_CORRUPT",
                "Account registry 'accounts' field must be an object",
                exit_code=ExitCode.UNAVAILABLE,
                retryable=False,
                suggested_action="repair_or_reset_account_registry",
            )
        cleaned: dict[str, dict[str, Any]] = {}
        for key, value in accounts_raw.items():
            if isinstance(key, str) and isinstance(value, dict):
                cleaned[key] = dict(value)
        if active is not None and active not in cleaned:
            active = None
        return active, cleaned

    def _save_registry(
        self, active_account: str | None, accounts: dict[str, dict[str, Any]]
    ) -> None:
        self._ensure_storage_dirs()
        payload = {
            "schema_version": 1,
            "active_account": active_account,
            "accounts": {
                name: {
                    "name": name,
                    "email": entry.get("email"),
                    "auth_provider": entry.get("auth_provider", "oauth2"),
                    "config_path": entry["config_path"],
                    "token_path": entry["token_path"],
                    "oauth_config_path": entry.get("oauth_config_path"),
                    "created_at": entry["created_at"],
                }
                for name, entry in sorted(accounts.items())
            },
        }
        serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"
        try:
            atomic_write_private_text(self.registry_path, serialized)
        except (OSError, PrivatePathError) as error:
            raise api_error(
                "ACCOUNT_REGISTRY_WRITE_FAILED",
                "Account registry could not be persisted safely",
                exit_code=ExitCode.UNAVAILABLE,
                retryable=True,
                suggested_action="check_account_directory_permissions",
            ) from error

    @staticmethod
    def _record_from_entry(
        name: str, entry: dict[str, Any], *, active_account: str | None
    ) -> AccountRecord:
        return AccountRecord(
            name=name,
            email=entry.get("email"),
            auth_provider=str(entry.get("auth_provider", "oauth2")),
            config_path=str(entry["config_path"]),
            token_path=str(entry["token_path"]),
            oauth_config_path=entry.get("oauth_config_path"),
            active=(active_account == name),
            created_at=str(entry["created_at"]),
        )

    def list_accounts(self) -> AccountListResult:
        """Return all registered accounts in deterministic name order."""

        active_account, accounts = self._load_registry()
        records = [
            self._record_from_entry(
                name, accounts[name], active_account=active_account
            )
            for name in sorted(accounts)
        ]
        return AccountListResult(active_account=active_account, accounts=records)

    def get_active(self) -> AccountRecord | None:
        """Return the currently active account, or None if none is active."""

        active_account, accounts = self._load_registry()
        if active_account is None or active_account not in accounts:
            return None
        return self._record_from_entry(
            active_account,
            accounts[active_account],
            active_account=active_account,
        )

    def get(self, name: str) -> AccountRecord:
        """Fetch one account by name, raising ACCOUNT_NOT_FOUND if absent."""

        validated = validate_account_name(name)
        active_account, accounts = self._load_registry()
        entry = accounts.get(validated)
        if entry is None:
            raise api_error(
                "ACCOUNT_NOT_FOUND",
                f"Account '{validated}' is not registered",
                exit_code=ExitCode.NOT_FOUND,
                retryable=False,
                suggested_action="list_or_add_account",
            )
        return self._record_from_entry(
            validated, entry, active_account=active_account
        )

    def resolve(self, name: str | None = None) -> AccountRecord | None:
        """Resolve explicit name, then env vars, then active registry account."""

        if name is not None:
            return self.get(name)
        for env_var in ACTIVE_ACCOUNT_ENV_VARS:
            env_name = os.environ.get(env_var)
            if env_name:
                return self.get(env_name)
        return self.get_active()

    def add_account(
        self,
        name: str,
        *,
        email: str | None = None,
        auth_provider: str = "oauth2",
        oauth_config_path: str | None = None,
        activate: bool = False,
    ) -> AccountRecord:
        """Register a new isolated account profile and create its private dir."""

        validated = validate_account_name(name)
        provider = _validate_auth_provider(auth_provider)
        with self._lock():
            active_account, accounts = self._load_registry()
            if validated in accounts:
                raise api_error(
                    "ACCOUNT_ALREADY_EXISTS",
                    f"Account '{validated}' already exists",
                    exit_code=ExitCode.CONFLICT,
                    retryable=False,
                    suggested_action="choose_another_account_name",
                )
            account_dir = self._account_dir(validated)
            try:
                ensure_private_directory(account_dir, harden_existing=True)
            except (OSError, PrivatePathError) as error:
                raise api_error(
                    "ACCOUNT_REGISTRY_UNSAFE",
                    "Could not create private account directory",
                    exit_code=ExitCode.UNAVAILABLE,
                    retryable=False,
                    suggested_action="repair_account_directory_permissions",
                ) from error
            created_at = _utc_now()
            entry: dict[str, Any] = {
                "name": validated,
                "email": email,
                "auth_provider": provider,
                "config_path": str(account_dir / "sessions.json"),
                "token_path": str(account_dir / "token.json"),
                "oauth_config_path": (
                    str(Path(oauth_config_path).expanduser())
                    if oauth_config_path is not None
                    else None
                ),
                "created_at": created_at,
            }
            accounts[validated] = entry
            if activate:
                active_account = validated
            self._save_registry(active_account, accounts)
            return self._record_from_entry(
                validated, entry, active_account=active_account
            )

    def use_account(self, name: str) -> AccountRecord:
        """Set one registered account as the active profile atomically."""

        validated = validate_account_name(name)
        with self._lock():
            _, accounts = self._load_registry()
            entry = accounts.get(validated)
            if entry is None:
                raise api_error(
                    "ACCOUNT_NOT_FOUND",
                    f"Account '{validated}' is not registered",
                    exit_code=ExitCode.NOT_FOUND,
                    retryable=False,
                    suggested_action="list_or_add_account",
                )
            self._save_registry(validated, accounts)
            return self._record_from_entry(
                validated, entry, active_account=validated
            )

    def rename_account(self, old_name: str, new_name: str) -> AccountRecord:
        """Rename an account, moving its isolated directory and updating paths."""

        validated_old = validate_account_name(old_name)
        validated_new = validate_account_name(new_name)
        with self._lock():
            active_account, accounts = self._load_registry()
            existing = accounts.get(validated_old)
            if existing is None:
                raise api_error(
                    "ACCOUNT_NOT_FOUND",
                    f"Account '{validated_old}' is not registered",
                    exit_code=ExitCode.NOT_FOUND,
                    retryable=False,
                    suggested_action="list_accounts",
                )
            if validated_new in accounts:
                raise api_error(
                    "ACCOUNT_ALREADY_EXISTS",
                    f"Account '{validated_new}' already exists",
                    exit_code=ExitCode.CONFLICT,
                    retryable=False,
                    suggested_action="choose_another_account_name",
                )
            old_dir = self._account_dir(validated_old)
            new_dir = self._account_dir(validated_new)
            if new_dir.exists() or new_dir.is_symlink():
                raise api_error(
                    "ACCOUNT_ALREADY_EXISTS",
                    f"Target directory for account '{validated_new}' already exists",
                    exit_code=ExitCode.CONFLICT,
                    retryable=False,
                    suggested_action="remove_conflicting_account_directory",
                )
            moved = False
            try:
                if old_dir.exists() and not old_dir.is_symlink():
                    old_dir.rename(new_dir)
                    new_dir.chmod(PRIVATE_DIR_MODE)
                    moved = True
                else:
                    ensure_private_directory(new_dir, harden_existing=True)

                updated = dict(existing)
                updated["name"] = validated_new
                updated["config_path"] = str(new_dir / "sessions.json")
                updated["token_path"] = str(new_dir / "token.json")
                del accounts[validated_old]
                accounts[validated_new] = updated
                if active_account == validated_old:
                    active_account = validated_new
                self._save_registry(active_account, accounts)
            except BetterColabError:
                if moved and new_dir.exists() and not old_dir.exists():
                    new_dir.rename(old_dir)
                raise
            except (OSError, PrivatePathError) as error:
                if moved and new_dir.exists() and not old_dir.exists():
                    new_dir.rename(old_dir)
                raise api_error(
                    "ACCOUNT_RENAME_FAILED",
                    f"Could not rename account '{validated_old}' to '{validated_new}'",
                    exit_code=ExitCode.UNAVAILABLE,
                    retryable=False,
                    suggested_action="check_account_directory_permissions",
                ) from error
            return self._record_from_entry(
                validated_new, updated, active_account=active_account
            )

    def remove_account(
        self, name: str, *, force: bool = False
    ) -> AccountRecord:
        """Remove an account profile and delete its isolated directory."""

        validated = validate_account_name(name)
        with self._lock():
            active_account, accounts = self._load_registry()
            existing = accounts.get(validated)
            if existing is None:
                raise api_error(
                    "ACCOUNT_NOT_FOUND",
                    f"Account '{validated}' is not registered",
                    exit_code=ExitCode.NOT_FOUND,
                    retryable=False,
                    suggested_action="list_accounts",
                )
            if active_account == validated and not force:
                raise api_error(
                    "ACCOUNT_ACTIVE",
                    f"Cannot remove active account '{validated}' without --force",
                    exit_code=ExitCode.CONFLICT,
                    retryable=False,
                    suggested_action="switch_account_or_pass_force",
                )
            removed_record = self._record_from_entry(
                validated, existing, active_account=active_account
            )
            del accounts[validated]
            if active_account == validated:
                active_account = None
            self._save_registry(active_account, accounts)

            account_dir = self._account_dir(validated)
            if account_dir.is_symlink():
                raise api_error(
                    "ACCOUNT_REGISTRY_UNSAFE",
                    "Refusing to remove symlinked account directory",
                    exit_code=ExitCode.UNAVAILABLE,
                    retryable=False,
                    suggested_action="inspect_account_directory",
                )
            if account_dir.exists():
                info = account_dir.lstat()
                if not stat.S_ISDIR(info.st_mode):
                    raise api_error(
                        "ACCOUNT_REGISTRY_UNSAFE",
                        "Expected account path to be a directory",
                        exit_code=ExitCode.UNAVAILABLE,
                        retryable=False,
                        suggested_action="inspect_account_directory",
                    )
                shutil.rmtree(account_dir)
            return removed_record


def _is_auth_exception(exc: BaseException) -> bool:
    if isinstance(exc, PermissionError):
        return True
    if isinstance(exc, Exception):
        status = get_status_code(exc)
        if status in (401, 403):
            return True
    name = type(exc).__name__.lower()
    return any(
        token in name
        for token in (
            "auth",
            "credential",
            "refresh",
            "unauthorized",
            "forbidden",
            "token",
        )
    )


def run_across_accounts(
    store: AccountStore,
    fn: Callable[[AccountRecord], dict[str, Any]],
    *,
    max_workers: int = 4,
) -> MultiAccountResult:
    """Run ``fn(account)`` in parallel across all registered accounts.

    Never converts auth or runtime failures into empty success (Rule 27) and
    never leaks raw exception secrets into output (Rule 26).
    """

    accounts = store.list_accounts().accounts
    if not accounts:
        return MultiAccountResult(entries=[], succeeded=0, failed=0)

    worker_count = max(1, min(max_workers, len(accounts)))
    results_by_name: dict[str, AccountFanoutEntry] = {}

    def _run_one(account: AccountRecord) -> AccountFanoutEntry:
        try:
            data = fn(account)
            return AccountFanoutEntry(account=account.name, ok=True, data=data)
        except BetterColabError as error:
            return AccountFanoutEntry(
                account=account.name,
                ok=False,
                error_code=error.error.code,
                error_message=sanitize_error_message(error.error.message),
            )
        except Exception as error:
            if _is_auth_exception(error):
                return AccountFanoutEntry(
                    account=account.name,
                    ok=False,
                    error_code="ACCOUNT_AUTH_FAILED",
                    error_message=(
                        f"Authentication failed for account '{account.name}' "
                        f"({type(error).__name__})"
                    ),
                )
            return AccountFanoutEntry(
                account=account.name,
                ok=False,
                error_code="ACCOUNT_OPERATION_FAILED",
                error_message=(
                    f"Operation failed for account '{account.name}' "
                    f"({type(error).__name__})"
                ),
            )
        except SystemExit as error:
            return AccountFanoutEntry(
                account=account.name,
                ok=False,
                error_code="ACCOUNT_AUTH_FAILED"
                if error.code == int(ExitCode.AUTH)
                else "ACCOUNT_OPERATION_FAILED",
                error_message=f"Operation exited early for account '{account.name}'",
            )

    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        futures = {
            executor.submit(_run_one, account): account.name for account in accounts
        }
        for future in as_completed(futures):
            entry = future.result()
            results_by_name[entry.account] = entry

    ordered = [results_by_name[account.name] for account in accounts]
    succeeded = sum(1 for entry in ordered if entry.ok)
    failed = len(ordered) - succeeded
    return MultiAccountResult(entries=ordered, succeeded=succeeded, failed=failed)
