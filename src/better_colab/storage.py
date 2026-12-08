"""SQLite-backed durable state and protected local artifact storage."""

from __future__ import annotations

import contextlib
import base64
import hashlib
import json
import math
import os
import sqlite3
import tempfile
import threading
import uuid
import functools
import stat
from dataclasses import dataclass, field
from datetime import datetime, timedelta, UTC
from pathlib import Path
from typing import Any
from collections.abc import Callable, Iterator, Sequence
import filelock
from pydantic import Field


from better_colab.errors import ExitCode, api_error
from better_colab.models import (
    Artifact,
    CompletionSource,
    ExecutionState,
    OutputEvent,
    OutputPage,
    PruneResult,
    PublicModel,
)
from better_colab.protocol import (
    MAX_OUTPUT_PAGE_BYTES,
    MIN_OUTPUT_PAGE_BYTES,
    decode_cursor,
    encode_cursor,
)


DATABASE_SCHEMA_VERSION = 5
OUTPUT_CHUNK_BYTES = 512
LARGE_MIME_ARTIFACT_BYTES = 32 * 1024
OUTPUT_ARTIFACT_THRESHOLD_BYTES = 64 * 1024
TERMINAL_STATES = frozenset(
    {
        ExecutionState.FINISHED,
        ExecutionState.ERROR,
        ExecutionState.INTERRUPTED,
        ExecutionState.TIMED_OUT,
        ExecutionState.UNKNOWN,
    }
)
ALLOWED_TRANSITIONS: dict[ExecutionState, frozenset[ExecutionState]] = {
    ExecutionState.CREATED: frozenset({ExecutionState.QUEUED}),
    ExecutionState.QUEUED: frozenset(
        {ExecutionState.DISPATCHING, ExecutionState.INTERRUPTED}
    ),
    ExecutionState.DISPATCHING: frozenset(
        {ExecutionState.RUNNING, ExecutionState.UNKNOWN}
    ),
    ExecutionState.RUNNING: frozenset(
        {
            ExecutionState.FINISHED,
            ExecutionState.ERROR,
            ExecutionState.INTERRUPTED,
            ExecutionState.TIMED_OUT,
            ExecutionState.DISCONNECTED,
        }
    ),
    ExecutionState.DISCONNECTED: frozenset(
        {
            ExecutionState.RUNNING,
            ExecutionState.FINISHED,
            ExecutionState.ERROR,
            ExecutionState.INTERRUPTED,
            ExecutionState.TIMED_OUT,
            ExecutionState.UNKNOWN,
        }
    ),
}


def _now() -> datetime:
    return datetime.now(UTC)


def _timestamp(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise api_error(
            "INVALID_TIMESTAMP",
            "Timestamp must include a timezone",
            exit_code=ExitCode.USAGE,
            retryable=False,
            suggested_action="use_an_rfc3339_timestamp",
        )
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def parse_timestamp(value: str | datetime) -> datetime:
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            _timestamp(value)
        return value
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = f"{normalized[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as error:
        raise api_error(
            "INVALID_TIMESTAMP",
            f"Invalid timestamp: {value}",
            exit_code=ExitCode.USAGE,
            retryable=False,
            suggested_action="use_an_rfc3339_timestamp",
        ) from error
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        _timestamp(parsed)
    return parsed


@dataclass(frozen=True)
class StatePaths:
    state_dir: Path
    runtime_dir: Path

    @classmethod
    def discover(cls) -> StatePaths:
        state_root = Path(
            os.environ.get(
                "XDG_STATE_HOME",
                Path.home() / ".local" / "state",
            )
        ).expanduser()
        configured_runtime = os.environ.get("XDG_RUNTIME_DIR")
        if configured_runtime:
            runtime_dir = Path(configured_runtime).expanduser() / "better-colab"
        else:
            temp_root = Path(
                os.environ.get("TMPDIR", tempfile.gettempdir())
            ).expanduser()
            runtime_dir = temp_root / f"better-colab-{os.getuid()}"
        return cls(
            state_dir=state_root / "better-colab",
            runtime_dir=runtime_dir,
        )

    @property
    def database(self) -> Path:
        return self.state_dir / "controller.sqlite3"

    @property
    def artifacts_dir(self) -> Path:
        return self.state_dir / "artifacts"

    @property
    def sources_dir(self) -> Path:
        return self.artifacts_dir / "sources"

    @property
    def outputs_dir(self) -> Path:
        return self.artifacts_dir / "output"

    @property
    def socket(self) -> Path:
        return self.runtime_dir / "controller.sock"

    @property
    def pid_file(self) -> Path:
        return self.runtime_dir / "controller.pid"

    @property
    def log_file(self) -> Path:
        return self.runtime_dir / "controller.log"

    @property
    def lifetime_lock(self) -> Path:
        return self.runtime_dir / "controller.lock"

    @property
    def startup_lock(self) -> Path:
        return self.runtime_dir / "startup.lock"

    @property
    def ownership_lock(self) -> Path:
        return self.state_dir / "database.owner.lock"

    @property
    def failure_marker(self) -> Path:
        return self.state_dir / "storage-failure.json"

    def ensure(self) -> None:
        for directory in (
            self.state_dir,
            self.artifacts_dir,
            self.sources_dir,
            self.outputs_dir,
            self.runtime_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            directory.chmod(0o700)

    def validate_external_path(self, path: Path) -> None:
        for protected in (
            self.database,
            Path(f"{self.database}-wal"),
            Path(f"{self.database}-shm"),
        ):
            if path.resolve() == protected.resolve() or (
                path.exists() and protected.exists() and path.samefile(protected)
            ):
                raise api_error(
                    "DATABASE_PATH_ALIAS",
                    "Configuration path aliases controller storage",
                    exit_code=ExitCode.CONFLICT,
                    retryable=False,
                    suggested_action="choose_a_separate_configuration_path",
                )


@dataclass(frozen=True)
class ProfileSpec:
    profile_id: str
    config_path: Path
    auth_provider: str
    oauth_config_path: Path
    token_path: Path | None = field(default=None, repr=False)

    @classmethod
    def from_values(
        cls,
        *,
        config_path: str | os.PathLike[str] | None,
        auth_provider: str,
        oauth_config_path: str | os.PathLike[str] | None,
        token_path: str | os.PathLike[str] | None = None,
    ) -> ProfileSpec:
        resolved_config = (
            Path(config_path or Path.home() / ".config" / "colab-cli" / "sessions.json")
            .expanduser()
            .resolve(strict=False)
        )
        resolved_oauth = (
            Path(oauth_config_path or Path.home() / ".colab-cli-oauth-config.json")
            .expanduser()
            .resolve(strict=False)
        )
        resolved_token = (
            Path(token_path).expanduser().resolve(strict=False)
            if token_path is not None
            else None
        )
        normalized_provider = str(auth_provider).lower()
        canonical_payload: dict[str, str] = {
            "config_path": str(resolved_config),
            "auth_provider": normalized_provider,
            "oauth_config_path": str(resolved_oauth),
        }
        if resolved_token is not None:
            canonical_payload["token_path"] = str(resolved_token)
        canonical = json.dumps(
            canonical_payload,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return cls(
            profile_id=hashlib.sha256(canonical).hexdigest(),
            config_path=resolved_config,
            auth_provider=normalized_provider,
            oauth_config_path=resolved_oauth,
            token_path=resolved_token,
        )


class StorageDiagnostic(PublicModel):
    code: str
    message: str
    details: dict[str, Any] | None = None


class StoredSession(PublicModel):
    profile_id: str
    name: str
    endpoint: str
    backend_url: str = Field(repr=False)
    runtime_token: str = Field(repr=False)
    variant: str
    hardware: str
    kernel_id: str | None = None
    jupyter_session_id: str | None = None
    keep_alive_pid: int | None = None
    created_at: str
    updated_at: str
    stopped_at: str | None = None
    generation: str = "legacy"
    runtime_token_expires_at: str | None = None

    @property
    def url(self) -> str:
        return self.backend_url

    @property
    def token(self) -> str:
        return self.runtime_token


class ExecutionRecord(PublicModel):
    execution_id: str
    profile_id: str
    session_name: str
    session_endpoint: str | None = None
    kernel_id_snapshot: str | None = None
    jupyter_session_id_snapshot: str | None = None
    idempotency_key: str | None = None
    request_hash: str
    source_kind: str
    source_path: str | None = None
    notebook_id: str | None = None
    cell_id: str | None = None
    cell_index: int | None = None
    source_sha256: str
    source_spool_path: str | None = None
    state: ExecutionState
    kernel_message_id: str | None = None
    dispatch_confirmed: bool
    reply_received: bool
    idle_received: bool
    completion_source: CompletionSource | None = None
    output_complete: bool
    output_spool_path: str | None = None
    output_byte_size: int = 0
    output_sha256: str | None = None
    output_finalized_at: str | None = None
    execution_timeout_seconds: float | None = None
    execution_deadline: str | None = None
    cancel_requested: bool
    interrupt_requested_state: str | None = None
    reply_status: str | None = None
    reconnect_count: int
    error_name: str | None = None
    error_value: str | None = None
    traceback_json: str | None = None
    created_at: str
    queued_at: str
    started_at: str | None = None
    completed_at: str | None = None
    updated_at: str


class ExecutionTransition(PublicModel):
    transition_id: int
    execution_id: str
    from_state: ExecutionState | None
    to_state: ExecutionState
    reason: str | None = None
    evidence: dict[str, Any] | None = None
    created_at: str


class BatchRecord(PublicModel):
    batch_id: str
    profile_id: str
    session_name: str
    state: str
    continue_on_error: bool
    created_at: str
    updated_at: str
    completed_at: str | None = None


class KernelConnectionRecord(PublicModel):
    profile_id: str
    session_name: str
    kernel_id: str
    jupyter_session_id: str
    connection_id: str
    connected_at: str
    disconnected_at: str | None = None
    readiness_nonce: str | None = None
    readiness_checked_at: str | None = None
    readiness_latency_ms: float | None = None
    readiness_error: str | None = None


SCHEMA_V1 = """
CREATE TABLE profiles (
    profile_id TEXT PRIMARY KEY,
    config_path TEXT NOT NULL,
    auth_provider TEXT NOT NULL,
    oauth_config_path TEXT NOT NULL,
    legacy_import_hash TEXT,
    legacy_imported_at TEXT,
    legacy_observed_mtime_ns INTEGER,
    legacy_change_reported_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(config_path, auth_provider, oauth_config_path)
);

CREATE TABLE sessions (
    profile_id TEXT NOT NULL REFERENCES profiles(profile_id),
    name TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    backend_url TEXT NOT NULL,
    runtime_token TEXT NOT NULL,
    variant TEXT NOT NULL,
    hardware TEXT NOT NULL,
    kernel_id TEXT,
    jupyter_session_id TEXT,
    keep_alive_pid INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    stopped_at TEXT,
    PRIMARY KEY(profile_id, name)
);
CREATE INDEX sessions_endpoint_idx ON sessions(profile_id, endpoint);

CREATE TABLE executions (
    execution_id TEXT PRIMARY KEY,
    profile_id TEXT NOT NULL REFERENCES profiles(profile_id),
    session_name TEXT NOT NULL,
    session_endpoint TEXT,
    kernel_id_snapshot TEXT,
    jupyter_session_id_snapshot TEXT,
    idempotency_key TEXT,
    request_hash TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    source_path TEXT,
    notebook_id TEXT,
    cell_id TEXT,
    cell_index INTEGER,
    source_sha256 TEXT NOT NULL,
    source_spool_path TEXT,
    state TEXT NOT NULL,
    kernel_message_id TEXT,
    dispatch_confirmed INTEGER NOT NULL DEFAULT 0,
    reply_received INTEGER NOT NULL DEFAULT 0,
    idle_received INTEGER NOT NULL DEFAULT 0,
    completion_source TEXT,
    output_complete INTEGER NOT NULL DEFAULT 1,
    execution_deadline TEXT,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    reconnect_count INTEGER NOT NULL DEFAULT 0,
    error_name TEXT,
    error_value TEXT,
    traceback_json TEXT,
    created_at TEXT NOT NULL,
    queued_at TEXT NOT NULL,
    started_at TEXT,
    completed_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX executions_idempotency_idx
    ON executions(profile_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;
CREATE INDEX executions_profile_state_idx
    ON executions(profile_id, state, updated_at, execution_id);
CREATE INDEX executions_session_idx
    ON executions(profile_id, session_name, created_at, execution_id);

CREATE TABLE execution_transitions (
    transition_id INTEGER PRIMARY KEY AUTOINCREMENT,
    execution_id TEXT NOT NULL REFERENCES executions(execution_id)
        ON DELETE CASCADE,
    from_state TEXT,
    to_state TEXT NOT NULL,
    reason TEXT,
    evidence_json TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX execution_transitions_execution_idx
    ON execution_transitions(execution_id, transition_id);

CREATE TABLE execution_batches (
    batch_id TEXT PRIMARY KEY,
    profile_id TEXT NOT NULL REFERENCES profiles(profile_id),
    session_name TEXT NOT NULL,
    state TEXT NOT NULL,
    continue_on_error INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT
);

CREATE TABLE batch_members (
    batch_id TEXT NOT NULL REFERENCES execution_batches(batch_id)
        ON DELETE CASCADE,
    position INTEGER NOT NULL,
    execution_id TEXT NOT NULL REFERENCES executions(execution_id)
        ON DELETE CASCADE,
    PRIMARY KEY(batch_id, position),
    UNIQUE(batch_id, execution_id)
);

CREATE TABLE artifacts (
    artifact_id TEXT PRIMARY KEY,
    profile_id TEXT NOT NULL REFERENCES profiles(profile_id),
    execution_id TEXT REFERENCES executions(execution_id) ON DELETE CASCADE,
    path TEXT NOT NULL UNIQUE,
    media_type TEXT NOT NULL,
    byte_size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    purpose TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX artifacts_execution_idx ON artifacts(execution_id, artifact_id);

CREATE TABLE output_chunks (
    execution_id TEXT NOT NULL REFERENCES executions(execution_id)
        ON DELETE CASCADE,
    sequence INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    stream_name TEXT,
    mime_type TEXT,
    spool_offset INTEGER,
    byte_length INTEGER,
    artifact_id TEXT REFERENCES artifacts(artifact_id),
    display_id TEXT,
    metadata_json TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY(execution_id, sequence)
);

CREATE TABLE kernel_connections (
    profile_id TEXT NOT NULL REFERENCES profiles(profile_id),
    session_name TEXT NOT NULL,
    kernel_id TEXT NOT NULL,
    jupyter_session_id TEXT NOT NULL,
    connection_id TEXT NOT NULL,
    connected_at TEXT NOT NULL,
    disconnected_at TEXT,
    readiness_nonce TEXT,
    readiness_checked_at TEXT,
    readiness_latency_ms REAL,
    readiness_error TEXT,
    PRIMARY KEY(profile_id, session_name)
);
"""

MIGRATION_2 = """
ALTER TABLE executions ADD COLUMN execution_timeout_seconds REAL;
ALTER TABLE executions ADD COLUMN interrupt_requested_state TEXT;
ALTER TABLE executions ADD COLUMN reply_status TEXT;
"""

MIGRATION_3 = """
ALTER TABLE executions ADD COLUMN output_spool_path TEXT;
ALTER TABLE executions ADD COLUMN output_byte_size INTEGER NOT NULL DEFAULT 0;
ALTER TABLE executions ADD COLUMN output_sha256 TEXT;
ALTER TABLE executions ADD COLUMN output_finalized_at TEXT;
"""

MIGRATION_4 = """
ALTER TABLE sessions ADD COLUMN generation TEXT NOT NULL DEFAULT 'legacy';
CREATE TABLE allocation_intents (
    profile_id TEXT NOT NULL REFERENCES profiles(profile_id),
    name TEXT NOT NULL,
    generation TEXT NOT NULL,
    notebook_uuid TEXT NOT NULL,
    variant TEXT NOT NULL,
    hardware TEXT NOT NULL,
    endpoint TEXT,
    state TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(profile_id, name)
);
"""

MIGRATION_5 = """
ALTER TABLE sessions ADD COLUMN runtime_token_expires_at TEXT;
"""


def _locked_operations(cls):
    """Serialize entire operations, including reads after commit, across views."""
    for name, method in list(vars(cls).items()):
        if name.startswith("__") or name in {
            "transaction",
            "create_artifact_from_file",
            "finalize_output",
            "_check_handles",
            "mark_failed",
            "close",
        }:
            continue
        if not callable(method) or isinstance(method, (staticmethod, classmethod)):
            continue

        @functools.wraps(method)
        def locked(self, *args, _method=method, **kwargs):
            with self._lock:
                self._check_handles()
                try:
                    return _method(self, *args, **kwargs)
                except sqlite3.DatabaseError as error:
                    code = getattr(error, "sqlite_errorcode", None)
                    if code is None or (code & 255) in {
                        sqlite3.SQLITE_CORRUPT,
                        sqlite3.SQLITE_NOTADB,
                        sqlite3.SQLITE_IOERR,
                        sqlite3.SQLITE_FULL,
                        sqlite3.SQLITE_CANTOPEN,
                    }:
                        self.mark_failed("sqlite_error")
                    raise

        setattr(cls, name, locked)
    return cls


def _pinned(method):
    @functools.wraps(method)
    def operation(self, *args, **kwargs):
        execution_id = kwargs.get("execution_id") or args[0]
        with self._lock:
            self._pins[execution_id] = self._pins.get(execution_id, 0) + 1
        try:
            return method(self, *args, **kwargs)
        finally:
            with self._lock:
                self._pins[execution_id] -= 1
                if not self._pins[execution_id]:
                    del self._pins[execution_id]

    return operation


@_locked_operations
class DurableStore:
    """One profile view over the shared controller database."""

    def __init__(
        self,
        *,
        paths: StatePaths | None = None,
        profile: ProfileSpec | None = None,
        clock: Callable[[], datetime] = _now,
    ):
        self.paths = paths or StatePaths.discover()
        self._profile = profile or ProfileSpec.from_values(
            config_path=None,
            auth_provider="oauth2",
            oauth_config_path=None,
        )
        self._clock = clock
        self._lock = threading.RLock()
        self._owner = self
        self._pins: dict[str, int] = {}
        self._views: dict[str, DurableStore] = {}
        self._closed = False
        self._expected_inodes: dict[Path, int] = {}
        self.diagnostics: list[StorageDiagnostic] = []
        self.paths.validate_external_path(self.profile.config_path)
        self.paths.validate_external_path(self.profile.oauth_config_path)
        self.paths.ensure()
        self._ownership = filelock.FileLock(
            str(self.paths.ownership_lock), mode=0o600, thread_local=False
        )
        self._ownership.acquire(timeout=0)
        try:
            descriptor = os.open(
                self.paths.database,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                0o600,
            )
        except FileExistsError:
            info = self.paths.database.lstat()
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_nlink != 1
            ):
                self._ownership.release()
                raise ValueError("unsafe controller database path") from None
        else:
            os.close(descriptor)
        self.connection = sqlite3.connect(
            self.paths.database,
            timeout=5,
            isolation_level=None,
            check_same_thread=False,
        )
        self.connection.row_factory = sqlite3.Row
        try:
            self._configure()
            self._migrate()
            self._expected_inodes = {
                path: path.stat().st_ino
                for path in (self.paths.database, Path(f"{self.paths.database}-wal"))
                if path.exists()
            }
            self._register_profile()
            self._import_legacy_state()
        except BaseException:
            self.close()
            raise

    def _check_handles(self) -> None:
        owner = self._owner
        for path, inode in owner._expected_inodes.items():
            if not path.exists() or path.stat().st_ino != inode:
                self.mark_failed("storage_handle_lost")
                raise api_error(
                    "STORAGE_FAILED",
                    "Controller storage handles were lost; history is uncertain",
                    exit_code=ExitCode.CONFLICT,
                    retryable=False,
                    suggested_action="stop_controller_and_recover",
                )

    def mark_failed(self, reason: str) -> None:
        descriptor = os.open(
            self.paths.failure_marker, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600
        )
        try:
            os.write(
                descriptor,
                json.dumps({"reason": reason, "at": _timestamp(_now())}).encode(),
            )
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def require_healthy(self) -> None:
        if self.paths.failure_marker.exists():
            raise api_error(
                "STORAGE_FAILED",
                "Storage history is quarantined by a failure marker",
                exit_code=ExitCode.CONFLICT,
                retryable=False,
                suggested_action="stop_controller_and_recover",
            )

    def verify_execution_source(self, execution_id: str) -> None:
        self.require_healthy()
        record = self.get_execution(execution_id)
        if record is None or not record.source_spool_path:
            raise api_error(
                "EXECUTION_SOURCE_UNAVAILABLE",
                "Execution source is unavailable",
                exit_code=ExitCode.CONFLICT,
                retryable=False,
                suggested_action="inspect_local_state",
            )
        try:
            digest = self.sha256(Path(record.source_spool_path).read_bytes())
        except OSError:
            digest = None
        if digest != record.source_sha256:
            self.mark_failed("queued_source_lost_or_changed")
            raise api_error(
                "EXECUTION_SOURCE_CORRUPT",
                "Execution source failed its SHA-256 check",
                exit_code=ExitCode.CONFLICT,
                retryable=False,
                suggested_action="stop_controller_and_recover",
            )

    def view(self, profile: ProfileSpec) -> DurableStore:
        owner = self._owner
        self.paths.validate_external_path(profile.config_path)
        self.paths.validate_external_path(profile.oauth_config_path)
        if profile.profile_id == owner.profile.profile_id:
            # Context managers on views never close the owner's connection.
            pass
        existing = owner._views.get(profile.profile_id)
        if existing is not None:
            return existing
        view = object.__new__(DurableStore)
        view.paths, view._profile = self.paths, profile
        view.connection, view._lock, view._clock = (
            self.connection,
            self._lock,
            self._clock,
        )
        view._owner, view._pins = owner, owner._pins
        view.diagnostics = []
        view._register_profile()
        view._import_legacy_state()
        owner._views[profile.profile_id] = view
        return view

    @staticmethod
    def sha256(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    @property
    def profile(self) -> ProfileSpec:
        return self._profile

    def _configure(self) -> None:
        self.connection.execute("PRAGMA locking_mode=EXCLUSIVE")
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute("PRAGMA foreign_keys=ON")
        self.connection.execute("PRAGMA busy_timeout=5000")
        self.connection.execute("PRAGMA synchronous=FULL")
        self.paths.database.chmod(0o600)

    def list_profiles(self) -> list[ProfileSpec]:
        rows = self.connection.execute(
            """
                SELECT config_path, auth_provider, oauth_config_path
                FROM profiles ORDER BY profile_id
                """
        ).fetchall()
        return [
            ProfileSpec.from_values(
                config_path=row["config_path"],
                auth_provider=row["auth_provider"],
                oauth_config_path=row["oauth_config_path"],
            )
            for row in rows
        ]

    def active_execution_count(self) -> int:
        return self.connection.execute(
            """
                SELECT COUNT(*) FROM executions
                WHERE state IN ('created', 'queued', 'dispatching', 'running',
                                'disconnected')
                """
        ).fetchone()[0]

    def _migrate(self) -> None:
        current = self.connection.execute("PRAGMA user_version").fetchone()[0]
        if current > DATABASE_SCHEMA_VERSION:
            raise api_error(
                "DATABASE_VERSION_UNSUPPORTED",
                f"Database schema {current} is newer than supported "
                f"{DATABASE_SCHEMA_VERSION}",
                exit_code=ExitCode.CONFLICT,
                retryable=False,
                suggested_action="upgrade_better_colab",
            )
        if current == 0:
            self.connection.executescript(SCHEMA_V1)
            self.connection.execute("PRAGMA user_version=1")
            current = 1
        if current == 1:
            with self.transaction() as connection:
                for statement in MIGRATION_2.split(";"):
                    if statement.strip():
                        connection.execute(statement)
                connection.execute("PRAGMA user_version=2")
            current = 2
        if current == 2:
            with self.transaction() as connection:
                for statement in MIGRATION_3.split(";"):
                    if statement.strip():
                        connection.execute(statement)
                connection.execute("PRAGMA user_version=3")
            current = 3
        if current == 3:
            with self.transaction() as connection:
                for statement in MIGRATION_4.split(";"):
                    if statement.strip():
                        connection.execute(statement)
                connection.execute("PRAGMA user_version=4")
            current = 4
        if current == 4:
            with self.transaction() as connection:
                for statement in MIGRATION_5.split(";"):
                    if statement.strip():
                        connection.execute(statement)
                connection.execute("PRAGMA user_version=5")

    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self.connection.execute("BEGIN IMMEDIATE")
            try:
                yield self.connection
            except BaseException:
                self.connection.rollback()
                raise
            else:
                self.connection.commit()

    def _time(self) -> str:
        return _timestamp(self._clock())

    def _register_profile(self) -> None:
        now = self._time()
        with self.transaction() as connection:
            connection.execute(
                """
                INSERT INTO profiles (
                    profile_id, config_path, auth_provider, oauth_config_path,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(profile_id) DO UPDATE SET
                    updated_at = excluded.updated_at
                """,
                (
                    self.profile.profile_id,
                    str(self.profile.config_path),
                    self.profile.auth_provider,
                    str(self.profile.oauth_config_path),
                    now,
                    now,
                ),
            )

    def _import_legacy_state(self) -> None:
        path = self.profile.config_path
        if not path.is_file():
            return
        try:
            raw = path.read_bytes()
            digest = self.sha256(raw)
            mtime_ns = path.stat().st_mtime_ns
        except OSError as error:
            self.diagnostics.append(
                StorageDiagnostic(
                    code="LEGACY_STATE_UNREADABLE",
                    message=f"Could not read legacy state: {path}",
                    details={"error": str(error)},
                )
            )
            return

        row = self.connection.execute(
            """
            SELECT legacy_import_hash, legacy_imported_at
            FROM profiles WHERE profile_id = ?
            """,
            (self.profile.profile_id,),
        ).fetchone()
        imported_hash = row["legacy_import_hash"]
        if imported_hash is not None:
            if imported_hash != digest:
                self.diagnostics.append(
                    StorageDiagnostic(
                        code="LEGACY_STATE_CHANGED",
                        message=(
                            "Legacy sessions.json changed after its one-time "
                            "SQLite import; SQLite remains authoritative"
                        ),
                        details={"path": str(path)},
                    )
                )
                with self.transaction() as connection:
                    connection.execute(
                        """
                        UPDATE profiles SET legacy_change_reported_at = ?,
                            updated_at = ?
                        WHERE profile_id = ?
                        """,
                        (self._time(), self._time(), self.profile.profile_id),
                    )
            return

        try:
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                raise ValueError("top-level value must be an object")
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as error:
            self.diagnostics.append(
                StorageDiagnostic(
                    code="LEGACY_STATE_INVALID",
                    message=f"Legacy state is not valid session JSON: {path}",
                    details={"error": str(error)},
                )
            )
            return

        imported_at = self._time()
        with self.transaction() as connection:
            for key, value in payload.items():
                if not isinstance(value, dict):
                    continue
                name = str(value.get("name") or key)
                connection.execute(
                    """
                    INSERT INTO sessions (
                        profile_id, name, endpoint, backend_url, runtime_token,
                        variant, hardware, kernel_id, jupyter_session_id,
                        keep_alive_pid, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(profile_id, name) DO NOTHING
                    """,
                    (
                        self.profile.profile_id,
                        name,
                        str(value.get("endpoint") or ""),
                        str(value.get("url") or ""),
                        str(value.get("token") or ""),
                        str(value.get("variant") or "DEFAULT"),
                        str(value.get("accelerator") or "NONE"),
                        value.get("kernel_id"),
                        value.get("session_id"),
                        value.get("keep_alive_pid"),
                        imported_at,
                        imported_at,
                    ),
                )
            connection.execute(
                """
                UPDATE profiles
                SET legacy_import_hash = ?, legacy_imported_at = ?,
                    legacy_observed_mtime_ns = ?, updated_at = ?
                WHERE profile_id = ?
                """,
                (
                    digest,
                    imported_at,
                    mtime_ns,
                    imported_at,
                    self.profile.profile_id,
                ),
            )

    def upsert_session(
        self,
        *,
        name: str,
        endpoint: str,
        backend_url: str,
        runtime_token: str,
        hardware: str,
        variant: str = "DEFAULT",
        kernel_id: str | None = None,
        jupyter_session_id: str | None = None,
        keep_alive_pid: int | None = None,
        generation: str = "legacy",
        runtime_token_expires_at: str | None = None,
    ) -> StoredSession:
        now = self._time()
        with self.transaction() as connection:
            connection.execute(
                """
                INSERT INTO sessions (
                    profile_id, name, endpoint, backend_url, runtime_token,
                    variant, hardware, kernel_id, jupyter_session_id,
                    keep_alive_pid, created_at, updated_at, generation,
                    runtime_token_expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(profile_id, name) DO UPDATE SET
                    endpoint = excluded.endpoint,
                    backend_url = excluded.backend_url,
                    runtime_token = excluded.runtime_token,
                    variant = excluded.variant,
                    hardware = excluded.hardware,
                    kernel_id = excluded.kernel_id,
                    jupyter_session_id = excluded.jupyter_session_id,
                    keep_alive_pid = excluded.keep_alive_pid,
                    generation = excluded.generation,
                    runtime_token_expires_at = excluded.runtime_token_expires_at,
                    updated_at = excluded.updated_at,
                    stopped_at = NULL
                """,
                (
                    self.profile.profile_id,
                    name,
                    endpoint,
                    backend_url,
                    runtime_token,
                    variant,
                    hardware,
                    kernel_id,
                    jupyter_session_id,
                    keep_alive_pid,
                    now,
                    now,
                    generation,
                    runtime_token_expires_at,
                ),
            )
        return self._require_stored_session(name)

    def _require_stored_session(self, name: str) -> StoredSession:
        session = self.get_session(name)
        if session is None:
            raise RuntimeError(f"Session missing after write: {name}")
        return session

    def _require_allocation_intent(self, name: str) -> dict[str, Any]:
        intent = self.allocation_intent(name)
        if intent is None:
            raise RuntimeError(f"Allocation intent missing after write: {name}")
        return intent

    def _require_kernel_connection(
        self, session_name: str
    ) -> KernelConnectionRecord:
        connection = self.get_kernel_connection(session_name)
        if connection is None:
            raise RuntimeError(f"Kernel connection missing after write: {session_name}")
        return connection

    def _require_execution_record(self, execution_id: str) -> ExecutionRecord:
        record = self.get_execution(execution_id)
        if record is None:
            raise RuntimeError(f"Execution missing after write: {execution_id}")
        return record

    def _require_batch(self, batch_id: str) -> BatchRecord:
        batch = self.get_batch(batch_id)
        if batch is None:
            raise RuntimeError(f"Batch missing after write: {batch_id}")
        return batch

    def allocation_intent(self, name: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM allocation_intents WHERE profile_id=? AND name=?",
            (self.profile.profile_id, name),
        ).fetchone()
        return dict(row) if row else None

    def list_allocation_intents(
        self, *, state: str | None = None
    ) -> list[dict[str, Any]]:
        if state is not None:
            rows = self.connection.execute(
                """
                SELECT * FROM allocation_intents
                WHERE profile_id=? AND state=?
                ORDER BY name
                """,
                (self.profile.profile_id, state),
            ).fetchall()
        else:
            rows = self.connection.execute(
                """
                SELECT * FROM allocation_intents
                WHERE profile_id=?
                ORDER BY name
                """,
                (self.profile.profile_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def clear_allocation_intent(
        self, name: str, *, expected_generation: str | None = None
    ) -> dict[str, Any]:
        with self.transaction() as connection:
            existing = self.allocation_intent(name)
            if existing is None:
                raise api_error(
                    "ALLOCATION_INTENT_NOT_FOUND",
                    f"Allocation intent not found: {name}",
                    exit_code=ExitCode.NOT_FOUND,
                    retryable=False,
                    suggested_action="list_allocation_intents",
                )
            if (
                expected_generation is not None
                and existing["generation"] != expected_generation
            ):
                raise api_error(
                    "ALLOCATION_IDENTITY_CHANGED",
                    "Allocation generation changed",
                    exit_code=ExitCode.CONFLICT,
                    retryable=False,
                    suggested_action="inspect_state",
                )
            if existing["state"] in {"allocating", "ready"}:
                raise api_error(
                    "ALLOCATION_INTENT_ACTIVE",
                    f"Allocation intent '{name}' is in active state '{existing['state']}'",
                    exit_code=ExitCode.CONFLICT,
                    retryable=False,
                    suggested_action="inspect_sessions_or_wait",
                )
            connection.execute(
                """
                UPDATE allocation_intents SET state='released', updated_at=?
                WHERE profile_id=? AND name=? AND generation=?
                """,
                (
                    self._time(),
                    self.profile.profile_id,
                    name,
                    existing["generation"],
                ),
            )
        return self._require_allocation_intent(name)

    def begin_allocation(
        self, name: str, variant: str, hardware: str
    ) -> dict[str, Any]:
        self.require_healthy()
        existing = self.allocation_intent(name)
        if existing and existing["state"] != "released":
            raise api_error(
                "ALLOCATION_UNCERTAIN",
                "An unresolved allocation intent prevents another VM allocation",
                exit_code=ExitCode.CONFLICT,
                retryable=False,
                suggested_action="list_remote_sessions_and_cleanup",
                details={
                    "endpoint": existing["endpoint"],
                    "generation": existing["generation"],
                },
            )
        generation, notebook_uuid = str(uuid.uuid4()), str(uuid.uuid4())
        with self.transaction() as connection:
            connection.execute(
                """INSERT INTO allocation_intents VALUES (?, ?, ?, ?, ?, ?, NULL, 'allocating', ?, ?)
                ON CONFLICT(profile_id,name) DO UPDATE SET generation=excluded.generation,
                    notebook_uuid=excluded.notebook_uuid, variant=excluded.variant,
                    hardware=excluded.hardware, endpoint=NULL, state='allocating',
                    created_at=excluded.created_at, updated_at=excluded.updated_at""",
                (
                    self.profile.profile_id,
                    name,
                    generation,
                    notebook_uuid,
                    variant,
                    hardware,
                    self._time(),
                    self._time(),
                ),
            )
        return self._require_allocation_intent(name)

    def update_allocation(
        self, name: str, generation: str, *, state: str, endpoint: str | None = None
    ) -> None:
        with self.transaction() as connection:
            changed = connection.execute(
                """UPDATE allocation_intents SET state=?, endpoint=COALESCE(?,endpoint),
                updated_at=? WHERE profile_id=? AND name=? AND generation=?""",
                (
                    state,
                    endpoint,
                    self._time(),
                    self.profile.profile_id,
                    name,
                    generation,
                ),
            )
            if changed.rowcount != 1:
                raise api_error(
                    "ALLOCATION_IDENTITY_CHANGED",
                    "Allocation generation changed",
                    exit_code=ExitCode.CONFLICT,
                    retryable=False,
                    suggested_action="inspect_state",
                )

    def get_session(self, name: str) -> StoredSession | None:
        row = self.connection.execute(
            """
            SELECT profile_id, name, endpoint, backend_url, runtime_token,
                   variant, hardware, kernel_id, jupyter_session_id,
                   keep_alive_pid, created_at, updated_at, stopped_at, generation,
                   runtime_token_expires_at
            FROM sessions WHERE profile_id = ? AND name = ?
            """,
            (self.profile.profile_id, name),
        ).fetchone()
        return StoredSession.model_validate(dict(row)) if row else None

    def list_sessions(self) -> list[StoredSession]:
        rows = self.connection.execute(
            """
            SELECT profile_id, name, endpoint, backend_url, runtime_token,
                   variant, hardware, kernel_id, jupyter_session_id,
                   keep_alive_pid, created_at, updated_at, stopped_at, generation,
                   runtime_token_expires_at
            FROM sessions WHERE profile_id = ? ORDER BY name
            """,
            (self.profile.profile_id,),
        )
        return [StoredSession.model_validate(dict(row)) for row in rows]

    def update_session_runtime_token(
        self,
        name: str,
        *,
        runtime_token: str,
        backend_url: str | None = None,
        runtime_token_expires_at: str | None = None,
        expected_endpoint: str | None = None,
        expected_generation: str | None = None,
    ) -> StoredSession:
        with self.transaction() as connection:
            current = self.get_session(name)
            if (
                current is None
                or (
                    expected_endpoint is not None
                    and current.endpoint != expected_endpoint
                )
                or (
                    expected_generation is not None
                    and current.generation != expected_generation
                )
            ):
                raise api_error(
                    "SESSION_IDENTITY_CHANGED",
                    "Session identity changed during operation",
                    exit_code=ExitCode.CONFLICT,
                    retryable=False,
                    suggested_action="resolve_session_again",
                )
            result = connection.execute(
                """
                UPDATE sessions SET runtime_token = ?,
                    backend_url = COALESCE(?, backend_url),
                    runtime_token_expires_at = ?,
                    updated_at = ?
                WHERE profile_id = ? AND name = ?
                """,
                (
                    runtime_token,
                    backend_url,
                    runtime_token_expires_at,
                    self._time(),
                    self.profile.profile_id,
                    name,
                ),
            )
            if result.rowcount != 1:
                raise api_error(
                    "SESSION_NOT_FOUND",
                    f"Session not found: {name}",
                    exit_code=ExitCode.NOT_FOUND,
                    retryable=False,
                    suggested_action="ensure_session",
                )
        return self._require_stored_session(name)

    def update_session_connection(
        self,
        name: str,
        *,
        kernel_id: str,
        jupyter_session_id: str,
        expected_endpoint: str | None = None,
        expected_generation: str | None = None,
    ) -> StoredSession:
        with self.transaction() as connection:
            current = self.get_session(name)
            if (
                current is None
                or (
                    expected_endpoint is not None
                    and current.endpoint != expected_endpoint
                )
                or (
                    expected_generation is not None
                    and current.generation != expected_generation
                )
            ):
                raise api_error(
                    "SESSION_IDENTITY_CHANGED",
                    "Session identity changed during operation",
                    exit_code=ExitCode.CONFLICT,
                    retryable=False,
                    suggested_action="resolve_session_again",
                )
            result = connection.execute(
                """
                UPDATE sessions SET kernel_id = ?, jupyter_session_id = ?,
                    updated_at = ?
                WHERE profile_id = ? AND name = ?
                """,
                (
                    kernel_id,
                    jupyter_session_id,
                    self._time(),
                    self.profile.profile_id,
                    name,
                ),
            )
            if result.rowcount != 1:
                raise api_error(
                    "SESSION_NOT_FOUND",
                    f"Session not found: {name}",
                    exit_code=ExitCode.NOT_FOUND,
                    retryable=False,
                    suggested_action="ensure_session",
                )
        return self._require_stored_session(name)

    def record_kernel_connection(
        self,
        session_name: str,
        *,
        kernel_id: str,
        jupyter_session_id: str,
        connection_id: str,
    ) -> KernelConnectionRecord:
        now = self._time()
        with self.transaction() as connection:
            if self.get_session(session_name) is None:
                raise api_error(
                    "SESSION_NOT_FOUND",
                    f"Session not found: {session_name}",
                    exit_code=ExitCode.NOT_FOUND,
                    retryable=False,
                    suggested_action="ensure_session",
                )
            connection.execute(
                """
                INSERT INTO kernel_connections (
                    profile_id, session_name, kernel_id, jupyter_session_id,
                    connection_id, connected_at, disconnected_at,
                    readiness_nonce, readiness_checked_at,
                    readiness_latency_ms, readiness_error
                ) VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, NULL, NULL, NULL)
                ON CONFLICT(profile_id, session_name) DO UPDATE SET
                    kernel_id = excluded.kernel_id,
                    jupyter_session_id = excluded.jupyter_session_id,
                    connection_id = excluded.connection_id,
                    connected_at = excluded.connected_at,
                    disconnected_at = NULL,
                    readiness_nonce = NULL,
                    readiness_checked_at = NULL,
                    readiness_latency_ms = NULL,
                    readiness_error = NULL
                """,
                (
                    self.profile.profile_id,
                    session_name,
                    kernel_id,
                    jupyter_session_id,
                    connection_id,
                    now,
                ),
            )
        return self._require_kernel_connection(session_name)

    def get_kernel_connection(
        self,
        session_name: str,
    ) -> KernelConnectionRecord | None:
        row = self.connection.execute(
            """
            SELECT profile_id, session_name, kernel_id, jupyter_session_id,
                   connection_id, connected_at, disconnected_at,
                   readiness_nonce, readiness_checked_at,
                   readiness_latency_ms, readiness_error
            FROM kernel_connections
            WHERE profile_id = ? AND session_name = ?
            """,
            (self.profile.profile_id, session_name),
        ).fetchone()
        return (
            KernelConnectionRecord.model_validate(dict(row))
            if row is not None
            else None
        )

    def record_kernel_readiness(
        self,
        session_name: str,
        *,
        connection_id: str,
        nonce: str,
        latency_ms: float,
        error: str | None,
    ) -> KernelConnectionRecord:
        checked_at = self._time()
        with self.transaction() as connection:
            result = connection.execute(
                """
                UPDATE kernel_connections
                SET readiness_nonce = ?, readiness_checked_at = ?,
                    readiness_latency_ms = ?, readiness_error = ?
                WHERE profile_id = ? AND session_name = ?
                  AND connection_id = ? AND disconnected_at IS NULL
                """,
                (
                    nonce,
                    checked_at,
                    latency_ms,
                    error,
                    self.profile.profile_id,
                    session_name,
                    connection_id,
                ),
            )
            if result.rowcount != 1:
                raise api_error(
                    "KERNEL_CONNECTION_CHANGED",
                    "Kernel connection changed during readiness probe",
                    exit_code=ExitCode.UNAVAILABLE,
                    retryable=True,
                    suggested_action="retry_session_probe",
                )
        return self._require_kernel_connection(session_name)

    def disconnect_kernel_connection(
        self,
        session_name: str,
        *,
        connection_id: str | None = None,
    ) -> None:
        connection_clause = ""
        parameters: list[Any] = [
            self._time(),
            self.profile.profile_id,
            session_name,
        ]
        if connection_id is not None:
            connection_clause = " AND connection_id = ?"
            parameters.append(connection_id)
        with self.transaction() as connection:
            # connection_clause is a fixed parameterized literal fragment.
            connection.execute(
                f"""
                UPDATE kernel_connections
                SET disconnected_at = ?, readiness_nonce = NULL,
                    readiness_checked_at = NULL,
                    readiness_latency_ms = NULL, readiness_error = NULL
                WHERE profile_id = ? AND session_name = ?
                  {connection_clause}
                """,  # noqa: S608
                parameters,
            )

    def invalidate_kernel_connections(self) -> None:
        with self.transaction() as connection:
            connection.execute(
                """
                UPDATE kernel_connections
                SET disconnected_at = ?, readiness_nonce = NULL,
                    readiness_checked_at = NULL,
                    readiness_latency_ms = NULL, readiness_error = NULL
                WHERE profile_id = ?
                """,
                (self._time(), self.profile.profile_id),
            )

    def delete_session(
        self,
        name: str,
        *,
        expected_endpoint: str | None = None,
        expected_generation: str | None = None,
    ) -> None:
        with self.transaction() as connection:
            current = self.get_session(name)
            if current is None:
                return
            if (
                expected_endpoint is not None and current.endpoint != expected_endpoint
            ) or (
                expected_generation is not None
                and current.generation != expected_generation
            ):
                raise api_error(
                    "SESSION_IDENTITY_CHANGED",
                    "Session identity changed during cleanup",
                    exit_code=ExitCode.CONFLICT,
                    retryable=False,
                    suggested_action="resolve_session_again",
                )
            connection.execute(
                "DELETE FROM sessions WHERE profile_id = ? AND name = ?",
                (self.profile.profile_id, name),
            )

    def update_session_keep_alive_pid(
        self,
        name: str,
        keep_alive_pid: int | None,
    ) -> None:
        with self.transaction() as connection:
            updated = connection.execute(
                """
                UPDATE sessions
                SET keep_alive_pid = ?, updated_at = ?
                WHERE profile_id = ? AND name = ?
                """,
                (
                    keep_alive_pid,
                    self._time(),
                    self.profile.profile_id,
                    name,
                ),
            )
            if updated.rowcount != 1:
                raise api_error(
                    "SESSION_NOT_FOUND",
                    f"Session not found: {name}",
                    exit_code=ExitCode.NOT_FOUND,
                    retryable=False,
                    suggested_action="list_sessions",
                )

    def session_has_active_work(self, name: str) -> bool:
        row = self.connection.execute(
            """
            SELECT 1 FROM executions
            WHERE profile_id = ? AND session_name = ?
              AND state IN (
                  'created', 'queued', 'dispatching', 'running', 'disconnected'
              )
            LIMIT 1
            """,
            (self.profile.profile_id, name),
        ).fetchone()
        return row is not None

    def _atomic_write(self, directory: Path, name: str, data: bytes) -> Path:
        descriptor, temporary = tempfile.mkstemp(
            prefix=f".{name}.",
            dir=directory,
        )
        temporary_path = Path(temporary)
        destination = directory / name
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "wb") as file:
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary_path, destination)
            destination.chmod(0o600)
            directory_descriptor = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(directory_descriptor)
            finally:
                os.close(directory_descriptor)
        except BaseException:
            with contextlib.suppress(OSError):
                os.close(descriptor)
            with contextlib.suppress(OSError):
                temporary_path.unlink()
            raise
        return destination

    @staticmethod
    def _request_hash(request: dict[str, Any]) -> str:
        canonical = json.dumps(
            request,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()

    def create_execution(
        self,
        *,
        execution_id: str,
        session_name: str,
        source: bytes,
        provenance: dict[str, Any],
        request: dict[str, Any],
        idempotency_key: str | None = None,
        execution_timeout_seconds: float | None = None,
    ) -> ExecutionRecord:
        if execution_timeout_seconds is not None and (
            not math.isfinite(execution_timeout_seconds)
            or execution_timeout_seconds <= 0
        ):
            raise api_error(
                "INVALID_EXECUTION_TIMEOUT",
                "execution timeout must be a finite positive number",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="use_a_positive_timeout",
            )
        request_hash = self._request_hash(request)
        source_hash = self.sha256(source)
        source_path: Path | None = None
        try:
            with self.transaction() as connection:
                if idempotency_key is not None:
                    existing = connection.execute(
                        """
                        SELECT execution_id, request_hash FROM executions
                        WHERE profile_id = ? AND idempotency_key = ?
                        """,
                        (self.profile.profile_id, idempotency_key),
                    ).fetchone()
                    if existing is not None:
                        if existing["request_hash"] != request_hash:
                            raise api_error(
                                "IDEMPOTENCY_CONFLICT",
                                "Idempotency key was already used with "
                                "different inputs",
                                exit_code=ExitCode.CONFLICT,
                                retryable=False,
                                suggested_action="use_a_new_idempotency_key",
                            )
                        return self._require_execution(
                            connection, existing["execution_id"]
                        )

                existing_id = connection.execute(
                    "SELECT 1 FROM executions WHERE execution_id = ?",
                    (execution_id,),
                ).fetchone()
                if existing_id:
                    raise api_error(
                        "EXECUTION_ID_CONFLICT",
                        f"Execution already exists: {execution_id}",
                        exit_code=ExitCode.CONFLICT,
                        retryable=False,
                        suggested_action="generate_a_new_execution_id",
                    )

                session = connection.execute(
                    """
                    SELECT endpoint, kernel_id, jupyter_session_id
                    FROM sessions WHERE profile_id = ? AND name = ?
                    """,
                    (self.profile.profile_id, session_name),
                ).fetchone()
                if session is None:
                    raise api_error(
                        "SESSION_NOT_FOUND",
                        f"Session not found: {session_name}",
                        exit_code=ExitCode.NOT_FOUND,
                        retryable=False,
                        suggested_action="ensure_session",
                    )
                source_path = self._atomic_write(
                    self.paths.sources_dir,
                    f"{execution_id}.source",
                    source,
                )
                now = self._time()
                connection.execute(
                    """
                    INSERT INTO executions (
                        execution_id, profile_id, session_name,
                        session_endpoint, kernel_id_snapshot,
                        jupyter_session_id_snapshot, idempotency_key,
                        request_hash, source_kind, source_path, notebook_id,
                        cell_id, cell_index, source_sha256, source_spool_path,
                        state, execution_timeout_seconds,
                        created_at, queued_at, updated_at
                    ) VALUES (
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                    )
                    """,
                    (
                        execution_id,
                        self.profile.profile_id,
                        session_name,
                        session["endpoint"] if session else None,
                        session["kernel_id"] if session else None,
                        session["jupyter_session_id"] if session else None,
                        idempotency_key,
                        request_hash,
                        str(provenance.get("kind") or "stdin"),
                        provenance.get("path"),
                        provenance.get("notebook_id"),
                        provenance.get("cell_id"),
                        provenance.get("cell_index"),
                        source_hash,
                        str(source_path),
                        ExecutionState.QUEUED.value,
                        execution_timeout_seconds,
                        now,
                        now,
                        now,
                    ),
                )
                self._insert_transition(
                    connection,
                    execution_id,
                    None,
                    ExecutionState.CREATED,
                    reason="created",
                    created_at=now,
                )
                self._insert_transition(
                    connection,
                    execution_id,
                    ExecutionState.CREATED,
                    ExecutionState.QUEUED,
                    reason="source_durably_queued",
                    created_at=now,
                )
        except BaseException:
            if source_path is not None:
                with contextlib.suppress(OSError):
                    source_path.unlink()
            raise
        return self._require_execution_record(execution_id)

    def _get_execution(
        self, connection: sqlite3.Connection, execution_id: str
    ) -> ExecutionRecord | None:
        row = connection.execute(
            """
            SELECT execution_id, profile_id, session_name, session_endpoint,
                   kernel_id_snapshot, jupyter_session_id_snapshot,
                   idempotency_key, request_hash, source_kind, source_path,
                   notebook_id, cell_id, cell_index, source_sha256,
                   source_spool_path, state, kernel_message_id,
                   dispatch_confirmed, reply_received, idle_received,
                   completion_source, output_complete,
                   output_spool_path, output_byte_size, output_sha256,
                   output_finalized_at,
                   execution_timeout_seconds, execution_deadline,
                   cancel_requested, interrupt_requested_state, reply_status,
                   reconnect_count, error_name, error_value, traceback_json,
                   created_at, queued_at, started_at,
                   completed_at, updated_at
            FROM executions
            WHERE execution_id = ? AND profile_id = ?
            """,
            (execution_id, self.profile.profile_id),
        ).fetchone()
        return ExecutionRecord.model_validate(dict(row)) if row else None

    def get_execution(self, execution_id: str) -> ExecutionRecord | None:
        return self._get_execution(self.connection, execution_id)

    def read_execution_source(self, execution_id: str) -> bytes:
        record = self.get_execution(execution_id)
        if record is None:
            raise api_error(
                "EXECUTION_NOT_FOUND",
                f"Execution not found: {execution_id}",
                exit_code=ExitCode.NOT_FOUND,
                retryable=False,
                suggested_action="list_executions",
            )
        if record.state is not ExecutionState.QUEUED or not record.source_spool_path:
            raise api_error(
                "EXECUTION_SOURCE_UNAVAILABLE",
                "Execution source is available only while safely queued",
                exit_code=ExitCode.CONFLICT,
                retryable=False,
                suggested_action="refresh_execution_status",
            )
        try:
            source = Path(record.source_spool_path).read_bytes()
        except OSError as error:
            self.mark_failed("queued_source_missing")
            raise api_error(
                "EXECUTION_SOURCE_UNAVAILABLE",
                "Durably queued execution source could not be read",
                exit_code=ExitCode.UNAVAILABLE,
                retryable=False,
                suggested_action="inspect_local_state",
                details={"error": str(error)},
            ) from error
        if self.sha256(source) != record.source_sha256:
            self.mark_failed("queued_source_changed")
            raise api_error(
                "EXECUTION_SOURCE_CORRUPT",
                "Durably queued execution source failed its SHA-256 check",
                exit_code=ExitCode.CONFLICT,
                retryable=False,
                suggested_action="inspect_local_state",
            )
        return source

    def begin_dispatch(
        self,
        execution_id: str,
        *,
        kernel_message_id: str,
        session_endpoint: str,
        kernel_id: str,
        jupyter_session_id: str,
    ) -> ExecutionRecord:
        if not kernel_message_id:
            raise ValueError("kernel_message_id must not be empty")
        with self.transaction() as connection:
            current = self._require_execution(connection, execution_id)
            if current.state is not ExecutionState.QUEUED:
                raise api_error(
                    "INVALID_EXECUTION_TRANSITION",
                    f"Cannot dispatch execution in {current.state.value}",
                    exit_code=ExitCode.CONFLICT,
                    retryable=False,
                    suggested_action="refresh_execution_status",
                )
            now = self._time()
            connection.execute(
                """
                UPDATE executions
                SET state = ?, session_endpoint = ?,
                    kernel_id_snapshot = ?, jupyter_session_id_snapshot = ?,
                    kernel_message_id = ?, updated_at = ?
                WHERE execution_id = ?
                """,
                (
                    ExecutionState.DISPATCHING.value,
                    session_endpoint,
                    kernel_id,
                    jupyter_session_id,
                    kernel_message_id,
                    now,
                    execution_id,
                ),
            )
            self._insert_transition(
                connection,
                execution_id,
                ExecutionState.QUEUED,
                ExecutionState.DISPATCHING,
                reason="request_prepared_before_send",
                evidence={"kernel_message_id": kernel_message_id},
                created_at=now,
            )
        return self._require_execution_record(execution_id)

    def _require_execution(
        self, connection: sqlite3.Connection, execution_id: str
    ) -> ExecutionRecord:
        record = self._get_execution(connection, execution_id)
        if record is None:
            raise api_error(
                "EXECUTION_NOT_FOUND",
                f"Execution not found: {execution_id}",
                exit_code=ExitCode.NOT_FOUND,
                retryable=False,
                suggested_action="list_executions",
            )
        return record

    def _insert_transition(
        self,
        connection: sqlite3.Connection,
        execution_id: str,
        from_state: ExecutionState | None,
        to_state: ExecutionState,
        *,
        reason: str | None,
        evidence: dict[str, Any] | None = None,
        created_at: str | None = None,
    ) -> None:
        connection.execute(
            """
            INSERT INTO execution_transitions (
                execution_id, from_state, to_state, reason,
                evidence_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                execution_id,
                from_state.value if from_state else None,
                to_state.value,
                reason,
                (
                    json.dumps(evidence, sort_keys=True, separators=(",", ":"))
                    if evidence is not None
                    else None
                ),
                created_at or self._time(),
            ),
        )

    def _discard_source(self, source_spool_path: str | None) -> None:
        if source_spool_path:
            with contextlib.suppress(FileNotFoundError):
                Path(source_spool_path).unlink()

    def transition_execution(
        self,
        execution_id: str,
        to_state: ExecutionState,
        *,
        reason: str | None = None,
        evidence: dict[str, Any] | None = None,
        completion_source: CompletionSource | str | None = None,
    ) -> ExecutionRecord:
        with self.transaction() as connection:
            current = self._require_execution(connection, execution_id)
            allowed = ALLOWED_TRANSITIONS.get(current.state, frozenset())
            if to_state not in allowed:
                raise api_error(
                    "INVALID_EXECUTION_TRANSITION",
                    f"Cannot transition {current.state.value} to {to_state.value}",
                    exit_code=ExitCode.CONFLICT,
                    retryable=False,
                    suggested_action="refresh_execution_status",
                    details={
                        "from_state": current.state.value,
                        "to_state": to_state.value,
                    },
                )
            discard_source = to_state in TERMINAL_STATES
            if discard_source and current.output_finalized_at is None:
                raise api_error(
                    "OUTPUT_NOT_FINALIZED",
                    "Output spool must be finalized before a terminal transition",
                    exit_code=ExitCode.CONFLICT,
                    retryable=False,
                    suggested_action="finalize_execution_output",
                )
            if discard_source:
                # Safety wins over replayability if the process crashes before
                # the following transaction commits.
                self._discard_source(current.source_spool_path)
            now = self._time()
            completed_at = now if to_state in TERMINAL_STATES else None
            connection.execute(
                """
                UPDATE executions
                SET state = ?, source_spool_path = CASE WHEN ? THEN NULL
                    ELSE source_spool_path END,
                    completed_at = COALESCE(?, completed_at),
                    completion_source = COALESCE(?, completion_source),
                    updated_at = ?
                WHERE execution_id = ?
                """,
                (
                    to_state.value,
                    int(discard_source),
                    completed_at,
                    completion_source,
                    now,
                    execution_id,
                ),
            )
            self._insert_transition(
                connection,
                execution_id,
                current.state,
                to_state,
                reason=reason,
                evidence=evidence,
                created_at=now,
            )
        return self._require_execution_record(execution_id)

    def confirm_dispatch(
        self,
        execution_id: str,
        *,
        evidence: dict[str, Any] | None = None,
    ) -> ExecutionRecord:
        with self.transaction() as connection:
            current = self._require_execution(connection, execution_id)
            if current.state is not ExecutionState.DISPATCHING:
                raise api_error(
                    "INVALID_EXECUTION_TRANSITION",
                    "Dispatch can be confirmed only from dispatching",
                    exit_code=ExitCode.CONFLICT,
                    retryable=False,
                    suggested_action="refresh_execution_status",
                )
            self._discard_source(current.source_spool_path)
            now = self._time()
            deadline = (
                _timestamp(
                    self._clock() + timedelta(seconds=current.execution_timeout_seconds)
                )
                if current.execution_timeout_seconds is not None
                else None
            )
            connection.execute(
                """
                UPDATE executions
                SET state = ?, dispatch_confirmed = 1,
                    source_spool_path = NULL, started_at = COALESCE(started_at, ?),
                    execution_deadline = COALESCE(execution_deadline, ?),
                    updated_at = ?
                WHERE execution_id = ?
                """,
                (
                    ExecutionState.RUNNING.value,
                    now,
                    deadline,
                    now,
                    execution_id,
                ),
            )
            self._insert_transition(
                connection,
                execution_id,
                ExecutionState.DISPATCHING,
                ExecutionState.RUNNING,
                reason="matching_inbound_message",
                evidence=evidence,
                created_at=now,
            )
        return self._require_execution_record(execution_id)

    def record_execution_evidence(
        self,
        execution_id: str,
        *,
        reply_received: bool = False,
        idle_received: bool = False,
        reply_status: str | None = None,
        error_name: str | None = None,
        error_value: str | None = None,
        traceback: list[str] | None = None,
    ) -> ExecutionRecord:
        if reply_status is not None and reply_status not in {
            "ok",
            "error",
            "aborted",
        }:
            raise ValueError("invalid execute reply status")
        traceback_json = (
            json.dumps(traceback, ensure_ascii=False, separators=(",", ":"))
            if traceback is not None
            else None
        )
        with self.transaction() as connection:
            current = self._require_execution(connection, execution_id)
            if current.state not in {
                ExecutionState.RUNNING,
                ExecutionState.DISCONNECTED,
            }:
                raise api_error(
                    "INVALID_EXECUTION_EVIDENCE",
                    f"Cannot record proof in {current.state.value}",
                    exit_code=ExitCode.CONFLICT,
                    retryable=False,
                    suggested_action="refresh_execution_status",
                )
            connection.execute(
                """
                UPDATE executions
                SET reply_received = CASE WHEN ? THEN 1 ELSE reply_received END,
                    idle_received = CASE WHEN ? THEN 1 ELSE idle_received END,
                    reply_status = COALESCE(?, reply_status),
                    error_name = COALESCE(?, error_name),
                    error_value = COALESCE(?, error_value),
                    traceback_json = COALESCE(?, traceback_json),
                    updated_at = ?
                WHERE execution_id = ?
                """,
                (
                    int(reply_received),
                    int(idle_received),
                    reply_status,
                    error_name,
                    error_value,
                    traceback_json,
                    self._time(),
                    execution_id,
                ),
            )
        return self._require_execution_record(execution_id)

    @staticmethod
    def _terminal_state_from_evidence(
        record: ExecutionRecord,
    ) -> ExecutionState | None:
        if not (record.reply_received and record.idle_received):
            return None
        if record.reply_status == "ok":
            return ExecutionState.FINISHED
        if record.interrupt_requested_state in {
            ExecutionState.INTERRUPTED.value,
            ExecutionState.TIMED_OUT.value,
        } and (
            record.reply_status == "aborted"
            or record.error_name
            in {
                "KeyboardInterrupt",
                "InterruptedError",
                "CancelledError",
            }
        ):
            return ExecutionState(record.interrupt_requested_state)
        if record.reply_status in {"error", "aborted"}:
            return ExecutionState.ERROR
        return None

    def reconcile_after_restart(self) -> list[str]:
        """Resolve durable proof and identify confirmed work to reconnect."""
        rows = self.connection.execute(
            """
            SELECT execution_id FROM executions
            WHERE profile_id = ? AND state IN (?, ?, ?)
            ORDER BY queued_at, execution_id
            """,
            (
                self.profile.profile_id,
                ExecutionState.DISPATCHING.value,
                ExecutionState.RUNNING.value,
                ExecutionState.DISCONNECTED.value,
            ),
        )
        recovery_ids: list[str] = []
        for row in rows:
            execution_id = row["execution_id"]
            record = self.get_execution(execution_id)
            if record is None:
                continue
            if record.state is ExecutionState.DISPATCHING:
                self.mark_output_incomplete(execution_id)
                self.finalize_output(execution_id)
                self.transition_execution(
                    execution_id,
                    ExecutionState.UNKNOWN,
                    reason="controller_restart_before_confirmation",
                    completion_source=CompletionSource.RECOVERY,
                )
                continue

            terminal_state = self._terminal_state_from_evidence(record)
            if terminal_state is not None:
                self.finalize_output(execution_id)
                self.transition_execution(
                    execution_id,
                    terminal_state,
                    reason="terminal_proof_already_durable",
                    evidence={
                        "reply_received": True,
                        "idle_received": True,
                        "reply_status": record.reply_status,
                    },
                    completion_source=CompletionSource.DURABLE_EVIDENCE,
                )
                continue

            if record.state is ExecutionState.RUNNING:
                self.mark_output_incomplete(execution_id)
                self.transition_execution(
                    execution_id,
                    ExecutionState.DISCONNECTED,
                    reason="controller_restarted_during_execution",
                )
            else:
                self.mark_output_incomplete(execution_id)
            recovery_ids.append(execution_id)
        return recovery_ids

    def increment_reconnect_count(self, execution_id: str) -> ExecutionRecord:
        with self.transaction() as connection:
            current = self._require_execution(connection, execution_id)
            if current.state is not ExecutionState.DISCONNECTED:
                raise api_error(
                    "INVALID_EXECUTION_RECONNECT",
                    f"Cannot reconnect execution in {current.state.value}",
                    exit_code=ExitCode.CONFLICT,
                    retryable=False,
                    suggested_action="refresh_execution_status",
                )
            connection.execute(
                """
                UPDATE executions
                SET reconnect_count = reconnect_count + 1, updated_at = ?
                WHERE execution_id = ?
                """,
                (self._time(), execution_id),
            )
        return self._require_execution_record(execution_id)

    def mark_output_incomplete(self, execution_id: str) -> ExecutionRecord:
        with self.transaction() as connection:
            self._require_execution(connection, execution_id)
            connection.execute(
                """
                UPDATE executions SET output_complete = 0, updated_at = ?
                WHERE execution_id = ?
                """,
                (self._time(), execution_id),
            )
        return self._require_execution_record(execution_id)

    def request_execution_cancel(self, execution_id: str) -> ExecutionRecord:
        with self.transaction() as connection:
            current = self._require_execution(connection, execution_id)
            if current.state is ExecutionState.UNKNOWN:
                raise api_error(
                    "EXECUTION_OUTCOME_UNKNOWN",
                    "Unknown execution cannot be cancelled or replayed",
                    exit_code=ExitCode.CONFLICT,
                    retryable=False,
                    suggested_action="inspect_remote_state",
                )
            if current.state in TERMINAL_STATES:
                return current
            now = self._time()
            if current.state is ExecutionState.QUEUED:
                self._discard_source(current.source_spool_path)
                connection.execute(
                    """
                    UPDATE executions
                    SET state = ?, cancel_requested = 1,
                        interrupt_requested_state = ?,
                        source_spool_path = NULL, completion_source = ?,
                        output_sha256 = ?, output_finalized_at = ?,
                        completed_at = ?, updated_at = ?
                    WHERE execution_id = ?
                    """,
                    (
                        ExecutionState.INTERRUPTED.value,
                        ExecutionState.INTERRUPTED.value,
                        "live",
                        self.sha256(b""),
                        now,
                        now,
                        now,
                        execution_id,
                    ),
                )
                self._insert_transition(
                    connection,
                    execution_id,
                    ExecutionState.QUEUED,
                    ExecutionState.INTERRUPTED,
                    reason="cancelled_while_queued",
                    created_at=now,
                )
            else:
                connection.execute(
                    """
                    UPDATE executions
                    SET cancel_requested = 1, interrupt_requested_state = ?,
                        updated_at = ?
                    WHERE execution_id = ?
                    """,
                    (
                        ExecutionState.INTERRUPTED.value,
                        now,
                        execution_id,
                    ),
                )
        return self._require_execution_record(execution_id)

    def request_execution_timeout(self, execution_id: str) -> ExecutionRecord:
        with self.transaction() as connection:
            current = self._require_execution(connection, execution_id)
            if current.state not in {
                ExecutionState.RUNNING,
                ExecutionState.DISCONNECTED,
            }:
                return current
            connection.execute(
                """
                UPDATE executions
                SET interrupt_requested_state = ?, updated_at = ?
                WHERE execution_id = ?
                """,
                (
                    ExecutionState.TIMED_OUT.value,
                    self._time(),
                    execution_id,
                ),
            )
        return self._require_execution_record(execution_id)

    def append_output_event(
        self,
        execution_id: str,
        event: dict[str, Any],
    ) -> list[int]:
        event_type = str(event.get("event_type") or "")
        if not event_type:
            raise ValueError("output event_type is required")
        if event_type == "stream":
            return self._append_text_output(
                execution_id,
                event_type=event_type,
                text=str(event.get("text") or ""),
                metadata={"stream": str(event.get("stream") or "stdout")},
                stream_name=str(event.get("stream") or "stdout"),
            )
        if event_type == "error":
            traceback = event.get("traceback")
            lines = (
                traceback
                if isinstance(traceback, list)
                and all(isinstance(line, str) for line in traceback)
                else []
            )
            return self._append_text_output(
                execution_id,
                event_type=event_type,
                text="\n".join(lines),
                metadata={
                    "error_name": str(event.get("error_name") or "Error"),
                    "error_value": str(event.get("error_value") or ""),
                    "traceback": lines,
                },
            )
        if event_type in {
            "display_data",
            "execute_result",
            "update_display_data",
        }:
            return self._append_mime_output(
                execution_id,
                event_type=event_type,
                event=event,
            )
        metadata = {key: value for key, value in event.items() if key != "event_type"}
        return [
            self._append_output_index(
                execution_id,
                event_type=event_type,
                metadata=metadata,
            )
        ]

    @staticmethod
    def _split_utf8(text: str) -> list[bytes]:
        data = text.encode("utf-8")
        if not data:
            return [b""]
        chunks: list[bytes] = []
        start = 0
        while start < len(data):
            end = min(start + OUTPUT_CHUNK_BYTES, len(data))
            if end < len(data):
                while end > start and data[end] & 0b1100_0000 == 0b1000_0000:
                    end -= 1
            if end == start:
                end = min(start + OUTPUT_CHUNK_BYTES, len(data))
            chunks.append(data[start:end])
            start = end
        return chunks

    def _next_output_sequence(
        self,
        connection: sqlite3.Connection,
        execution_id: str,
    ) -> int:
        row = connection.execute(
            """
            SELECT COALESCE(MAX(sequence), -1) + 1 AS sequence
            FROM output_chunks WHERE execution_id = ?
            """,
            (execution_id,),
        ).fetchone()
        return int(row["sequence"])

    @staticmethod
    def _metadata_json(metadata: dict[str, Any]) -> str:
        return json.dumps(
            metadata,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )

    def _append_text_output(
        self,
        execution_id: str,
        *,
        event_type: str,
        text: str,
        metadata: dict[str, Any],
        stream_name: str | None = None,
        mime_type: str | None = None,
        display_id: str | None = None,
    ) -> list[int]:
        chunks = self._split_utf8(text)
        rollback_path: Path | None = None
        rollback_offset = 0
        try:
            with self.transaction() as connection:
                record = self._require_execution(connection, execution_id)
                if record.output_finalized_at is not None:
                    raise api_error(
                        "OUTPUT_FINALIZED",
                        "Cannot append output after finalization",
                        exit_code=ExitCode.CONFLICT,
                        retryable=False,
                        suggested_action="refresh_execution_status",
                    )
                path = (
                    Path(record.output_spool_path)
                    if record.output_spool_path
                    else self.paths.outputs_dir / f"{execution_id}.text"
                )
                rollback_path = path
                rollback_offset = record.output_byte_size
                descriptor = os.open(
                    path,
                    os.O_CREAT | os.O_RDWR,
                    0o600,
                )
                try:
                    os.fchmod(descriptor, 0o600)
                    os.ftruncate(descriptor, rollback_offset)
                    os.lseek(descriptor, rollback_offset, os.SEEK_SET)
                    for chunk in chunks:
                        view = memoryview(chunk)
                        while view:
                            written = os.write(descriptor, view)
                            view = view[written:]
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)

                first_sequence = self._next_output_sequence(
                    connection,
                    execution_id,
                )
                offset = rollback_offset
                now = self._time()
                sequences: list[int] = []
                for position, chunk in enumerate(chunks):
                    sequence = first_sequence + position
                    sequences.append(sequence)
                    chunk_metadata = (
                        metadata
                        if position == 0
                        else {
                            key: value
                            for key, value in metadata.items()
                            if key not in {"traceback", "error_name", "error_value"}
                        }
                    )
                    connection.execute(
                        """
                        INSERT INTO output_chunks (
                            execution_id, sequence, event_type, stream_name,
                            mime_type, spool_offset, byte_length, display_id,
                            metadata_json, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            execution_id,
                            sequence,
                            event_type,
                            stream_name,
                            mime_type,
                            offset,
                            len(chunk),
                            display_id,
                            self._metadata_json(chunk_metadata),
                            now,
                        ),
                    )
                    offset += len(chunk)
                connection.execute(
                    """
                    UPDATE executions
                    SET output_spool_path = ?, output_byte_size = ?,
                        updated_at = ?
                    WHERE execution_id = ?
                    """,
                    (str(path), offset, now, execution_id),
                )
                return sequences
        except BaseException:
            if rollback_path is not None and rollback_path.exists():
                with (
                    contextlib.suppress(OSError),
                    rollback_path.open("r+b") as file,
                ):
                    file.truncate(rollback_offset)
                    file.flush()
                    os.fsync(file.fileno())
            raise

    def _append_mime_output(
        self,
        execution_id: str,
        *,
        event_type: str,
        event: dict[str, Any],
    ) -> list[int]:
        data = event.get("data")
        representations = data if isinstance(data, dict) else {}
        display_id = (
            str(event["display_id"]) if event.get("display_id") is not None else None
        )
        common: dict[str, Any] = {
            "execution_count": event.get("execution_count"),
            "metadata": (
                event.get("metadata") if isinstance(event.get("metadata"), dict) else {}
            ),
        }
        sequences: list[int] = []
        if not representations:
            return [
                self._append_output_index(
                    execution_id,
                    event_type=event_type,
                    metadata=common,
                    display_id=display_id,
                )
            ]
        for mime_type, value in representations.items():
            mime = str(mime_type)
            if self._is_text_mime(mime):
                text = (
                    value
                    if isinstance(value, str)
                    else json.dumps(
                        value,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                )
                encoded = text.encode("utf-8")
                if len(encoded) <= LARGE_MIME_ARTIFACT_BYTES:
                    sequences.extend(
                        self._append_text_output(
                            execution_id,
                            event_type=event_type,
                            text=text,
                            metadata=common,
                            mime_type=mime,
                            display_id=display_id,
                        )
                    )
                    continue
                artifact_data = encoded
            else:
                artifact_data = self._decode_binary_representation(value)
            artifact = self.create_artifact(
                execution_id=execution_id,
                data=artifact_data,
                media_type=mime,
                purpose="mime_output",
            )
            artifact_id = self.connection.execute(
                "SELECT artifact_id FROM artifacts WHERE path = ?",
                (artifact.path,),
            ).fetchone()["artifact_id"]
            sequences.append(
                self._append_output_index(
                    execution_id,
                    event_type=event_type,
                    metadata=common,
                    mime_type=mime,
                    artifact_id=artifact_id,
                    display_id=display_id,
                )
            )
        return sequences

    @staticmethod
    def _is_text_mime(mime_type: str) -> bool:
        return (
            mime_type.startswith("text/")
            or mime_type
            in {
                "application/json",
                "application/javascript",
                "application/xml",
                "image/svg+xml",
            }
            or mime_type.endswith("+json")
            or mime_type.endswith("+xml")
        )

    @staticmethod
    def _decode_binary_representation(value: Any) -> bytes:
        if isinstance(value, str):
            try:
                return base64.b64decode(value, validate=True)
            except ValueError:
                return value.encode("utf-8")
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")

    def _append_output_index(
        self,
        execution_id: str,
        *,
        event_type: str,
        metadata: dict[str, Any],
        stream_name: str | None = None,
        mime_type: str | None = None,
        artifact_id: str | None = None,
        display_id: str | None = None,
    ) -> int:
        with self.transaction() as connection:
            record = self._require_execution(connection, execution_id)
            if record.output_finalized_at is not None:
                raise api_error(
                    "OUTPUT_FINALIZED",
                    "Cannot append output after finalization",
                    exit_code=ExitCode.CONFLICT,
                    retryable=False,
                    suggested_action="refresh_execution_status",
                )
            sequence = self._next_output_sequence(connection, execution_id)
            connection.execute(
                """
                INSERT INTO output_chunks (
                    execution_id, sequence, event_type, stream_name,
                    mime_type, artifact_id, display_id, metadata_json,
                    created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    execution_id,
                    sequence,
                    event_type,
                    stream_name,
                    mime_type,
                    artifact_id,
                    display_id,
                    self._metadata_json(metadata),
                    self._time(),
                ),
            )
        return sequence

    def list_output_events(self, execution_id: str) -> list[dict[str, Any]]:
        return [event.to_wire() for event in self._read_all_output_events(execution_id)]

    def _read_all_output_events(self, execution_id: str) -> list[OutputEvent]:
        record = self.get_execution(execution_id)
        if record is None:
            raise api_error(
                "EXECUTION_NOT_FOUND",
                f"Execution not found: {execution_id}",
                exit_code=ExitCode.NOT_FOUND,
                retryable=False,
                suggested_action="list_executions",
            )
        rows = self.connection.execute(
            """
            SELECT chunks.sequence, chunks.event_type, chunks.stream_name,
                   chunks.mime_type, chunks.spool_offset, chunks.byte_length,
                   chunks.display_id, chunks.metadata_json,
                   artifacts.path AS artifact_path,
                   artifacts.media_type AS artifact_media_type,
                   artifacts.byte_size AS artifact_byte_size,
                   artifacts.sha256 AS artifact_sha256,
                   artifacts.purpose AS artifact_purpose
            FROM output_chunks AS chunks
            LEFT JOIN artifacts
              ON artifacts.artifact_id = chunks.artifact_id
            WHERE chunks.execution_id = ?
            ORDER BY chunks.sequence
            """,
            (execution_id,),
        )
        return [self._output_event_from_row(record, row) for row in rows]

    def _output_event_from_row(
        self,
        record: ExecutionRecord,
        row: sqlite3.Row,
    ) -> OutputEvent:
        metadata = json.loads(row["metadata_json"]) if row["metadata_json"] else {}
        text: str | None = None
        if row["spool_offset"] is not None and row["byte_length"] is not None:
            if not record.output_spool_path:
                raise api_error(
                    "OUTPUT_SPOOL_MISSING",
                    "Output index references a missing spool",
                    exit_code=ExitCode.UNAVAILABLE,
                    retryable=False,
                    suggested_action="inspect_local_state",
                )
            with Path(record.output_spool_path).open("rb") as spool:
                spool.seek(row["spool_offset"])
                data = spool.read(row["byte_length"])
            if len(data) != row["byte_length"]:
                raise api_error(
                    "OUTPUT_SPOOL_INCOMPLETE",
                    "Output spool is shorter than its durable index",
                    exit_code=ExitCode.UNAVAILABLE,
                    retryable=False,
                    suggested_action="inspect_local_state",
                )
            text = data.decode("utf-8")
        elif "text" in metadata:
            # Read compatibility for schema-v1 inline development records.
            text = str(metadata.pop("text"))
        artifact = (
            Artifact(
                path=row["artifact_path"],
                media_type=row["artifact_media_type"],
                byte_size=row["artifact_byte_size"],
                sha256=row["artifact_sha256"],
                purpose=row["artifact_purpose"],
            )
            if row["artifact_path"] is not None
            else None
        )
        traceback = metadata.get("traceback")
        return OutputEvent(
            cursor=encode_cursor(row["sequence"]),
            event_type=row["event_type"],
            text=text,
            stream=row["stream_name"] or metadata.get("stream"),
            mime_type=row["mime_type"],
            artifact=artifact,
            display_id=row["display_id"],
            execution_count=metadata.get("execution_count"),
            metadata=(
                metadata.get("metadata")
                if isinstance(metadata.get("metadata"), dict)
                else None
            ),
            error_name=metadata.get("error_name"),
            error_value=metadata.get("error_value"),
            traceback=traceback if isinstance(traceback, list) else None,
            wait=metadata.get("wait"),
        )

    def read_output_page(
        self,
        execution_id: str,
        *,
        cursor: str | None,
        max_bytes: int,
    ) -> OutputPage:
        if max_bytes < MIN_OUTPUT_PAGE_BYTES:
            raise api_error(
                "OUTPUT_PAGE_BUDGET_TOO_SMALL",
                f"max_bytes must be at least {MIN_OUTPUT_PAGE_BYTES}",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="increase_max_bytes",
            )
        if max_bytes > MAX_OUTPUT_PAGE_BYTES:
            raise api_error(
                "INVALID_MAX_BYTES",
                f"max_bytes cannot exceed {MAX_OUTPUT_PAGE_BYTES}",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="use_a_supported_byte_budget",
            )
        try:
            offset = decode_cursor(cursor)
        except ValueError as error:
            raise api_error(
                "INVALID_CURSOR",
                "invalid output cursor",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="restart_output_read",
            ) from error
        record = self.get_execution(execution_id)
        if record is None:
            raise api_error(
                "EXECUTION_NOT_FOUND",
                f"Execution not found: {execution_id}",
                exit_code=ExitCode.NOT_FOUND,
                retryable=False,
                suggested_action="list_executions",
            )
        rows = self.connection.execute(
            """
            SELECT chunks.sequence, chunks.event_type, chunks.stream_name,
                   chunks.mime_type, chunks.spool_offset, chunks.byte_length,
                   chunks.display_id, chunks.metadata_json,
                   artifacts.path AS artifact_path,
                   artifacts.media_type AS artifact_media_type,
                   artifacts.byte_size AS artifact_byte_size,
                   artifacts.sha256 AS artifact_sha256,
                   artifacts.purpose AS artifact_purpose
            FROM output_chunks AS chunks
            LEFT JOIN artifacts
              ON artifacts.artifact_id = chunks.artifact_id
            WHERE chunks.execution_id = ? AND chunks.sequence >= ?
            ORDER BY chunks.sequence
            """,
            (execution_id, offset),
        )
        first_row = rows.fetchone()
        if first_row is None:
            maximum = self.connection.execute(
                """
                SELECT COALESCE(MAX(sequence), -1) AS maximum
                FROM output_chunks WHERE execution_id = ?
                """,
                (execution_id,),
            ).fetchone()["maximum"]
            if offset > maximum + 1:
                raise api_error(
                    "INVALID_CURSOR",
                    "output cursor is beyond the execution output",
                    exit_code=ExitCode.USAGE,
                    retryable=False,
                    suggested_action="restart_output_read",
                )
        events: list[OutputEvent] = []
        used = 0
        next_sequence = offset
        has_more = False
        row = first_row
        while row is not None:
            event = self._output_event_from_row(record, row)
            size = len(
                json.dumps(
                    event.to_wire(),
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8")
            )
            if events and used + size > max_bytes:
                has_more = True
                break
            if not events and size > max_bytes:
                raise api_error(
                    "OUTPUT_EVENT_TOO_LARGE",
                    "One output event exceeds the requested page budget",
                    exit_code=ExitCode.USAGE,
                    retryable=False,
                    suggested_action="increase_max_bytes",
                    details={"event_bytes": size},
                )
            events.append(event)
            used += size
            next_sequence = row["sequence"] + 1
            row = rows.fetchone()
        return OutputPage(
            execution_id=execution_id,
            events=events,
            next_cursor=encode_cursor(next_sequence) if has_more else None,
            has_more=has_more,
            output_complete=record.output_complete,
        )

    @_pinned
    def finalize_output(self, execution_id: str) -> list[Artifact]:
        record = self.get_execution(execution_id)
        if record is None:
            raise api_error(
                "EXECUTION_NOT_FOUND",
                f"Execution not found: {execution_id}",
                exit_code=ExitCode.NOT_FOUND,
                retryable=False,
                suggested_action="list_executions",
            )
        existing = self._artifacts_for_execution(
            execution_id,
            purpose="complete_text_output",
        )
        if record.output_finalized_at is not None:
            for artifact in existing:
                self._ensure_artifact_output_index(execution_id, artifact)
            return existing
        byte_size = 0
        digest = self.sha256(b"")
        spool_path: Path | None = None
        if record.output_spool_path:
            spool_path = Path(record.output_spool_path)
            with spool_path.open("rb") as spool:
                os.fsync(spool.fileno())
                digest = hashlib.file_digest(spool, "sha256").hexdigest()
            byte_size = spool_path.stat().st_size
            if byte_size != record.output_byte_size:
                raise api_error(
                    "OUTPUT_SPOOL_INCOMPLETE",
                    "Output spool size does not match its durable index",
                    exit_code=ExitCode.UNAVAILABLE,
                    retryable=False,
                    suggested_action="inspect_local_state",
                )
        if (
            byte_size > OUTPUT_ARTIFACT_THRESHOLD_BYTES
            and not existing
            and spool_path is not None
        ):
            existing = [
                self.create_artifact_from_file(
                    execution_id=execution_id,
                    source=spool_path,
                    media_type="text/plain; charset=utf-8",
                    purpose="complete_text_output",
                )
            ]
        for artifact in existing:
            self._ensure_artifact_output_index(execution_id, artifact)
        with self.transaction() as connection:
            current = self._require_execution(connection, execution_id)
            if current.output_finalized_at is None:
                if current.output_byte_size != record.output_byte_size:
                    raise api_error(
                        "ARTIFACT_METADATA_CHANGED",
                        "Output changed during finalization",
                        exit_code=ExitCode.CONFLICT,
                        retryable=False,
                        suggested_action="inspect_execution",
                    )
                connection.execute(
                    """
                    UPDATE executions
                    SET output_sha256 = ?, output_finalized_at = ?,
                        updated_at = ?
                    WHERE execution_id = ?
                    """,
                    (
                        digest,
                        self._time(),
                        self._time(),
                        execution_id,
                    ),
                )
        return existing

    def _ensure_artifact_output_index(
        self,
        execution_id: str,
        artifact: Artifact,
    ) -> None:
        with self.transaction() as connection:
            self._require_execution(connection, execution_id)
            artifact_row = connection.execute(
                """
                SELECT artifact_id FROM artifacts
                WHERE execution_id = ? AND path = ?
                """,
                (execution_id, artifact.path),
            ).fetchone()
            if artifact_row is None:
                raise api_error(
                    "ARTIFACT_NOT_FOUND",
                    "Execution artifact metadata is missing",
                    exit_code=ExitCode.UNAVAILABLE,
                    retryable=False,
                    suggested_action="inspect_local_state",
                )
            artifact_id = artifact_row["artifact_id"]
            indexed = connection.execute(
                """
                SELECT 1 FROM output_chunks
                WHERE execution_id = ? AND artifact_id = ?
                """,
                (execution_id, artifact_id),
            ).fetchone()
            if indexed is not None:
                return
            sequence = self._next_output_sequence(connection, execution_id)
            connection.execute(
                """
                INSERT INTO output_chunks (
                    execution_id, sequence, event_type, artifact_id,
                    metadata_json, created_at
                ) VALUES (?, ?, 'artifact', ?, '{}', ?)
                """,
                (execution_id, sequence, artifact_id, self._time()),
            )

    def _artifacts_for_execution(
        self,
        execution_id: str,
        *,
        purpose: str | None = None,
    ) -> list[Artifact]:
        parameters: list[Any] = [execution_id]
        purpose_clause = ""
        if purpose is not None:
            purpose_clause = " AND purpose = ?"
            parameters.append(purpose)
        # purpose_clause is a fixed parameterized literal fragment.
        rows = self.connection.execute(
            f"""
            SELECT path, media_type, byte_size, sha256, purpose
            FROM artifacts
            WHERE execution_id = ? {purpose_clause}
            ORDER BY artifact_id
            """,  # noqa: S608
            parameters,
        )
        return [Artifact.model_validate(dict(row)) for row in rows]

    def list_executions(
        self,
        *,
        session_name: str | None = None,
    ) -> list[ExecutionRecord]:
        parameters: list[Any] = [self.profile.profile_id]
        session_clause = ""
        if session_name is not None:
            session_clause = " AND session_name = ?"
            parameters.append(session_name)
        # session_clause is a fixed parameterized literal fragment.
        rows = self.connection.execute(
            f"""
            SELECT execution_id FROM executions
            WHERE profile_id = ? {session_clause}
            ORDER BY created_at DESC, execution_id DESC
            """,  # noqa: S608
            parameters,
        )
        return [self._require_execution_record(row["execution_id"]) for row in rows]

    def list_queued_executions(self) -> list[ExecutionRecord]:
        rows = self.connection.execute(
            """
            SELECT execution_id FROM executions
            WHERE profile_id = ? AND state = ?
            ORDER BY queued_at, execution_id
            """,
            (self.profile.profile_id, ExecutionState.QUEUED.value),
        )
        return [self._require_execution_record(row["execution_id"]) for row in rows]

    def list_transitions(self, execution_id: str) -> list[ExecutionTransition]:
        rows = self.connection.execute(
            """
            SELECT transition_id, execution_id, from_state, to_state,
                   reason, evidence_json, created_at
            FROM execution_transitions
            WHERE execution_id = ? ORDER BY transition_id
            """,
            (execution_id,),
        )
        results = []
        for row in rows:
            values = dict(row)
            evidence_json = values.pop("evidence_json")
            values["evidence"] = (
                json.loads(evidence_json) if evidence_json is not None else None
            )
            results.append(ExecutionTransition.model_validate(values))
        return results

    def create_batch(
        self,
        *,
        batch_id: str,
        session_name: str,
        execution_ids: Sequence[str],
        continue_on_error: bool,
    ) -> BatchRecord:
        if len(set(execution_ids)) != len(execution_ids):
            raise api_error(
                "DUPLICATE_BATCH_MEMBER",
                "Each execution may appear only once in a batch",
                exit_code=ExitCode.CONFLICT,
                retryable=False,
                suggested_action="deduplicate_batch_members",
            )
        now = self._time()
        with self.transaction() as connection:
            for execution_id in execution_ids:
                self._require_execution(connection, execution_id)
            connection.execute(
                """
                INSERT INTO execution_batches (
                    batch_id, profile_id, session_name, state,
                    continue_on_error, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    batch_id,
                    self.profile.profile_id,
                    session_name,
                    "queued",
                    int(continue_on_error),
                    now,
                    now,
                ),
            )
            connection.executemany(
                """
                INSERT INTO batch_members (batch_id, position, execution_id)
                VALUES (?, ?, ?)
                """,
                [
                    (batch_id, position, execution_id)
                    for position, execution_id in enumerate(execution_ids)
                ],
            )
        return self._require_batch(batch_id)

    def create_batch_executions(
        self,
        *,
        batch_id: str,
        session_name: str,
        members: Sequence[dict[str, Any]],
        continue_on_error: bool,
    ) -> BatchRecord:
        if not members:
            raise api_error(
                "BATCH_MEMBERS_REQUIRED",
                "A batch requires at least one execution",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="select_notebook_cells",
            )
        execution_ids = [str(member["execution_id"]) for member in members]
        if len(set(execution_ids)) != len(execution_ids):
            raise api_error(
                "DUPLICATE_BATCH_MEMBER",
                "Each execution may appear only once in a batch",
                exit_code=ExitCode.CONFLICT,
                retryable=False,
                suggested_action="deduplicate_batch_members",
            )
        source_paths: dict[str, Path] = {}
        try:
            for member in members:
                execution_id = str(member["execution_id"])
                source = member["source"]
                if not isinstance(source, bytes):
                    raise TypeError("batch source must be bytes")
                source_paths[execution_id] = self._atomic_write(
                    self.paths.sources_dir,
                    f"{execution_id}.{uuid.uuid4().hex}.source",
                    source,
                )
            with self.transaction() as connection:
                session = connection.execute(
                    """
                    SELECT endpoint, kernel_id, jupyter_session_id
                    FROM sessions WHERE profile_id = ? AND name = ?
                    """,
                    (self.profile.profile_id, session_name),
                ).fetchone()
                if session is None:
                    raise api_error(
                        "SESSION_NOT_FOUND",
                        f"Session not found: {session_name}",
                        exit_code=ExitCode.NOT_FOUND,
                        retryable=False,
                        suggested_action="ensure_session",
                    )
                if connection.execute(
                    "SELECT 1 FROM execution_batches WHERE batch_id = ?",
                    (batch_id,),
                ).fetchone():
                    raise api_error(
                        "BATCH_ID_CONFLICT",
                        f"Batch already exists: {batch_id}",
                        exit_code=ExitCode.CONFLICT,
                        retryable=False,
                        suggested_action="generate_a_new_batch_id",
                    )
                # Placeholders contain only '?' tokens for parameterized execution_ids.
                existing = connection.execute(
                    f"""
                    SELECT execution_id FROM executions
                    WHERE execution_id IN ({",".join("?" for _ in execution_ids)})
                    """,  # noqa: S608
                    execution_ids,
                ).fetchone()
                if existing is not None:
                    raise api_error(
                        "EXECUTION_ID_CONFLICT",
                        f"Execution already exists: {existing['execution_id']}",
                        exit_code=ExitCode.CONFLICT,
                        retryable=False,
                        suggested_action="generate_new_execution_ids",
                    )
                now = self._time()
                connection.execute(
                    """
                    INSERT INTO execution_batches (
                        batch_id, profile_id, session_name, state,
                        continue_on_error, created_at, updated_at
                    ) VALUES (?, ?, ?, 'queued', ?, ?, ?)
                    """,
                    (
                        batch_id,
                        self.profile.profile_id,
                        session_name,
                        int(continue_on_error),
                        now,
                        now,
                    ),
                )
                for position, member in enumerate(members):
                    execution_id = execution_ids[position]
                    source = member["source"]
                    provenance = member["provenance"]
                    request = member["request"]
                    connection.execute(
                        """
                        INSERT INTO executions (
                            execution_id, profile_id, session_name,
                            session_endpoint, kernel_id_snapshot,
                            jupyter_session_id_snapshot, request_hash,
                            source_kind, source_path, notebook_id, cell_id,
                            cell_index, source_sha256, source_spool_path,
                            state, created_at, queued_at, updated_at
                        ) VALUES (
                            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                        )
                        """,
                        (
                            execution_id,
                            self.profile.profile_id,
                            session_name,
                            session["endpoint"],
                            session["kernel_id"],
                            session["jupyter_session_id"],
                            self._request_hash(request),
                            str(provenance.get("kind") or "notebook_cell"),
                            provenance.get("path"),
                            provenance.get("notebook_id"),
                            provenance.get("cell_id"),
                            provenance.get("cell_index"),
                            self.sha256(source),
                            str(source_paths[execution_id]),
                            ExecutionState.QUEUED.value,
                            now,
                            now,
                            now,
                        ),
                    )
                    self._insert_transition(
                        connection,
                        execution_id,
                        None,
                        ExecutionState.CREATED,
                        reason="created",
                        created_at=now,
                    )
                    self._insert_transition(
                        connection,
                        execution_id,
                        ExecutionState.CREATED,
                        ExecutionState.QUEUED,
                        reason="source_durably_queued",
                        created_at=now,
                    )
                    connection.execute(
                        """
                        INSERT INTO batch_members (
                            batch_id, position, execution_id
                        ) VALUES (?, ?, ?)
                        """,
                        (batch_id, position, execution_id),
                    )
        except BaseException:
            for path in source_paths.values():
                with contextlib.suppress(OSError):
                    path.unlink()
            raise
        return self._require_batch(batch_id)

    def get_batch(self, batch_id: str) -> BatchRecord | None:
        row = self.connection.execute(
            """
            SELECT batch_id, profile_id, session_name, state,
                   continue_on_error, created_at, updated_at, completed_at
            FROM execution_batches
            WHERE batch_id = ? AND profile_id = ?
            """,
            (batch_id, self.profile.profile_id),
        ).fetchone()
        return BatchRecord.model_validate(dict(row)) if row else None

    def list_batch_members(self, batch_id: str) -> list[str]:
        return [
            row["execution_id"]
            for row in self.connection.execute(
                """
                SELECT execution_id FROM batch_members
                WHERE batch_id = ? ORDER BY position
                """,
                (batch_id,),
            )
        ]

    def list_active_batches(self) -> list[BatchRecord]:
        rows = self.connection.execute(
            """
            SELECT batch_id FROM execution_batches
            WHERE profile_id = ? AND state IN ('queued', 'running', 'cancelling')
            ORDER BY created_at, batch_id
            """,
            (self.profile.profile_id,),
        )
        return [self._require_batch(row["batch_id"]) for row in rows]

    def set_batch_state(self, batch_id: str, state: str) -> BatchRecord:
        supported = {
            "queued",
            "running",
            "cancelling",
            "finished",
            "error",
            "interrupted",
        }
        if state not in supported:
            raise ValueError(f"unsupported batch state: {state}")
        with self.transaction() as connection:
            current = self.get_batch(batch_id)
            if current is None:
                raise api_error(
                    "BATCH_NOT_FOUND",
                    f"Batch not found: {batch_id}",
                    exit_code=ExitCode.NOT_FOUND,
                    retryable=False,
                    suggested_action="inspect_batch_id",
                )
            if current.state in {"finished", "error", "interrupted"}:
                return current
            now = self._time()
            connection.execute(
                """
                UPDATE execution_batches
                SET state = ?, updated_at = ?,
                    completed_at = CASE
                        WHEN ? IN ('finished', 'error', 'interrupted') THEN ?
                        ELSE completed_at
                    END
                WHERE batch_id = ? AND profile_id = ?
                """,
                (
                    state,
                    now,
                    state,
                    now,
                    batch_id,
                    self.profile.profile_id,
                ),
            )
        return self._require_batch(batch_id)

    def stop_queued_execution(
        self,
        execution_id: str,
        *,
        reason: str,
    ) -> ExecutionRecord:
        current = self.get_execution(execution_id)
        if current is None:
            raise api_error(
                "EXECUTION_NOT_FOUND",
                f"Execution not found: {execution_id}",
                exit_code=ExitCode.NOT_FOUND,
                retryable=False,
                suggested_action="list_executions",
            )
        if current.state is not ExecutionState.QUEUED:
            return current
        self.finalize_output(execution_id)
        return self.transition_execution(
            execution_id,
            ExecutionState.INTERRUPTED,
            reason=reason,
            completion_source=CompletionSource.LIVE,
        )

    def request_batch_cancel(self, batch_id: str) -> BatchRecord:
        batch = self.get_batch(batch_id)
        if batch is None:
            raise api_error(
                "BATCH_NOT_FOUND",
                f"Batch not found: {batch_id}",
                exit_code=ExitCode.NOT_FOUND,
                retryable=False,
                suggested_action="inspect_batch_id",
            )
        if batch.state in {"finished", "error", "interrupted"}:
            return batch
        batch = self.set_batch_state(batch_id, "cancelling")
        for execution_id in self.list_batch_members(batch_id):
            self.request_execution_cancel(execution_id)
        return batch

    def create_artifact(
        self,
        *,
        execution_id: str,
        data: bytes,
        media_type: str,
        purpose: str | None = None,
    ) -> Artifact:
        if self.get_execution(execution_id) is None:
            raise api_error(
                "EXECUTION_NOT_FOUND",
                f"Execution not found: {execution_id}",
                exit_code=ExitCode.NOT_FOUND,
                retryable=False,
                suggested_action="list_executions",
            )
        artifact_id = str(uuid.uuid4())
        path = self._atomic_write(self.paths.artifacts_dir, artifact_id, data)
        digest = f"sha256:{self.sha256(data)}"
        try:
            with self.transaction() as connection:
                connection.execute(
                    """
                    INSERT INTO artifacts (
                        artifact_id, profile_id, execution_id, path, media_type,
                        byte_size, sha256, purpose, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        artifact_id,
                        self.profile.profile_id,
                        execution_id,
                        str(path),
                        media_type,
                        len(data),
                        digest,
                        purpose,
                        self._time(),
                    ),
                )
        except BaseException:
            with contextlib.suppress(OSError):
                path.unlink()
            raise
        return Artifact(
            path=str(path),
            media_type=media_type,
            byte_size=len(data),
            sha256=digest,
            purpose=purpose,
        )

    @_pinned
    def create_artifact_from_file(
        self,
        *,
        execution_id: str,
        source: Path,
        media_type: str,
        purpose: str | None = None,
    ) -> Artifact:
        snapshot = self.get_execution(execution_id)
        if snapshot is None:
            raise api_error(
                "EXECUTION_NOT_FOUND",
                f"Execution not found: {execution_id}",
                exit_code=ExitCode.NOT_FOUND,
                retryable=False,
                suggested_action="list_executions",
            )
        artifact_id = str(uuid.uuid4())
        descriptor, temporary = tempfile.mkstemp(
            prefix=f".{artifact_id}.",
            dir=self.paths.artifacts_dir,
        )
        temporary_path = Path(temporary)
        destination = self.paths.artifacts_dir / artifact_id
        digest = hashlib.sha256()
        byte_size = 0
        try:
            os.fchmod(descriptor, 0o600)
            with (
                source.open("rb") as input_file,
                os.fdopen(
                    descriptor,
                    "wb",
                ) as output_file,
            ):
                while chunk := input_file.read(1024 * 1024):
                    output_file.write(chunk)
                    digest.update(chunk)
                    byte_size += len(chunk)
                output_file.flush()
                os.fsync(output_file.fileno())
            os.replace(temporary_path, destination)
            destination.chmod(0o600)
            directory_descriptor = os.open(
                self.paths.artifacts_dir,
                os.O_RDONLY,
            )
            try:
                os.fsync(directory_descriptor)
            finally:
                os.close(directory_descriptor)
            checksum = f"sha256:{digest.hexdigest()}"
            with self.transaction() as connection:
                current = self._require_execution(connection, execution_id)
                if (
                    current.updated_at != snapshot.updated_at
                    or current.output_byte_size != snapshot.output_byte_size
                ):
                    raise api_error(
                        "ARTIFACT_METADATA_CHANGED",
                        "Execution changed during artifact staging",
                        exit_code=ExitCode.CONFLICT,
                        retryable=False,
                        suggested_action="inspect_execution",
                    )
                connection.execute(
                    """
                    INSERT INTO artifacts (
                        artifact_id, profile_id, execution_id, path, media_type,
                        byte_size, sha256, purpose, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        artifact_id,
                        self.profile.profile_id,
                        execution_id,
                        str(destination),
                        media_type,
                        byte_size,
                        checksum,
                        purpose,
                        self._time(),
                    ),
                )
        except BaseException:
            with contextlib.suppress(OSError):
                os.close(descriptor)
            with contextlib.suppress(OSError):
                temporary_path.unlink()
            with contextlib.suppress(OSError):
                destination.unlink()
            raise
        return Artifact(
            path=str(destination),
            media_type=media_type,
            byte_size=byte_size,
            sha256=checksum,
            purpose=purpose,
        )

    def prune_executions(
        self,
        *,
        before: str | datetime,
        session_name: str | None = None,
        confirm: bool = False,
    ) -> PruneResult:
        before_value = _timestamp(parse_timestamp(before))
        terminal_values = sorted(state.value for state in TERMINAL_STATES)
        placeholders = ",".join("?" for _ in terminal_values)
        parameters: list[Any] = [
            self.profile.profile_id,
            *terminal_values,
            before_value,
        ]
        session_clause = ""
        if session_name is not None:
            session_clause = " AND session_name = ?"
            parameters.append(session_name)
        # placeholders contains only '?' tokens; session_clause is a fixed literal.
        rows = list(
            self.connection.execute(
                f"""
                SELECT execution_id, output_spool_path FROM executions
                WHERE profile_id = ?
                  AND state IN ({placeholders})
                  AND updated_at < ?
                  {session_clause}
                ORDER BY execution_id
                """,  # noqa: S608
                parameters,
            )
        )
        execution_ids = [row["execution_id"] for row in rows]
        if confirm and any(
            execution_id in self._pins for execution_id in execution_ids
        ):
            raise api_error(
                "EXECUTION_PINNED",
                "An execution is staging output; pruning is temporarily blocked",
                exit_code=ExitCode.CONFLICT,
                retryable=True,
                suggested_action="retry_prune",
            )
        output_spool_paths = [
            row["output_spool_path"]
            for row in rows
            if row["output_spool_path"] is not None
        ]
        if execution_ids:
            artifact_placeholders = ",".join("?" for _ in execution_ids)
            # artifact_placeholders contains only '?' tokens.
            artifact_rows = list(
                self.connection.execute(
                    f"""
                    SELECT path, byte_size FROM artifacts
                    WHERE execution_id IN ({artifact_placeholders})
                    ORDER BY artifact_id
                    """,  # noqa: S608
                    execution_ids,
                )
            )
        else:
            artifact_rows = []
        artifact_bytes = sum(row["byte_size"] for row in artifact_rows)
        if not confirm:
            return PruneResult(
                dry_run=True,
                matched=len(execution_ids),
                deleted=0,
                execution_ids=execution_ids,
                artifact_bytes=artifact_bytes,
            )

        with self.transaction() as connection:
            if execution_ids:
                delete_placeholders = ",".join("?" for _ in execution_ids)
                # delete_placeholders contains only '?' tokens.
                connection.execute(
                    f"""
                    DELETE FROM executions
                    WHERE profile_id = ?
                      AND execution_id IN ({delete_placeholders})
                    """,  # noqa: S608
                    [self.profile.profile_id, *execution_ids],
                )
                connection.execute(
                    """
                    DELETE FROM execution_batches
                    WHERE profile_id = ?
                      AND NOT EXISTS (
                          SELECT 1 FROM batch_members
                          WHERE batch_members.batch_id =
                                execution_batches.batch_id
                      )
                    """,
                    (self.profile.profile_id,),
                )
        for row in artifact_rows:
            with contextlib.suppress(FileNotFoundError):
                Path(row["path"]).unlink()
        for path in output_spool_paths:
            with contextlib.suppress(FileNotFoundError):
                Path(path).unlink()
        return PruneResult(
            dry_run=False,
            matched=len(execution_ids),
            deleted=len(execution_ids),
            execution_ids=execution_ids,
            artifact_bytes=artifact_bytes,
        )

    def list_active_executions(self) -> list[ExecutionRecord]:
        rows = self.connection.execute(
            """
            SELECT execution_id FROM executions
            WHERE profile_id = ?
              AND state IN ('dispatching', 'running', 'disconnected')
            ORDER BY execution_id
            """,
            (self.profile.profile_id,),
        )
        return [self._require_execution_record(row["execution_id"]) for row in rows]

    def force_uncertain_active(self, *, reason: str) -> list[str]:
        affected: list[str] = []
        for record in self.list_active_executions():
            execution_id = record.execution_id
            with self.transaction() as connection:
                connection.execute(
                    """
                    UPDATE executions SET output_complete = 0, updated_at = ?
                    WHERE execution_id = ?
                    """,
                    (self._time(), execution_id),
                )
            current = self._require_execution_record(execution_id)
            if current.state is ExecutionState.RUNNING:
                self.transition_execution(
                    execution_id,
                    ExecutionState.DISCONNECTED,
                    reason=reason,
                )
                current = self._require_execution_record(execution_id)
            if current.state in {
                ExecutionState.DISPATCHING,
                ExecutionState.DISCONNECTED,
            }:
                self.finalize_output(execution_id)
                self.transition_execution(
                    execution_id,
                    ExecutionState.UNKNOWN,
                    reason=reason,
                )
                affected.append(execution_id)
        return affected

    def close(self) -> None:
        with self._lock:
            if self._owner is self and not self._closed:
                self._closed = True
                try:
                    self.connection.close()
                finally:
                    self._ownership.release()

    def __enter__(self) -> DurableStore:
        return self

    def __exit__(self, *_args) -> None:
        self.close()
