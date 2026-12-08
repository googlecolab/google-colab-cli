"""Offline inspection and quarantined export. Originals are never opened by SQLite."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import select
import shutil
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import filelock

from better_colab.errors import BetterColabError, ExitCode, api_error
from better_colab.models import StateCheckResult, StateRecoveryResult
from better_colab.storage import StatePaths
from better_colab.process_identity import open_pidfd


@contextlib.contextmanager
def offline_ownership(paths: StatePaths):
    from better_colab.controller_client import ControllerClient

    try:
        ControllerClient(paths=paths).status()
    except BetterColabError as error:
        if error.error.code != "CONTROLLER_NOT_RUNNING":
            raise
    else:
        raise api_error(
            "CONTROLLER_RUNNING",
            "Stop and verify controller exit before recovery",
            exit_code=ExitCode.CONFLICT,
            retryable=False,
            suggested_action="stop_controller",
        )
    paths.ensure()
    locks = [
        filelock.FileLock(str(p), mode=0o600)
        for p in (paths.startup_lock, paths.lifetime_lock, paths.ownership_lock)
    ]
    acquired = []
    try:
        for lock in locks:
            lock.acquire(timeout=0)
            acquired.append(lock)
        if paths.pid_file.exists():
            pid = int(paths.pid_file.read_text().strip())
            if os.name == "posix":
                try:
                    descriptor = open_pidfd(pid)
                except ProcessLookupError:
                    pass
                else:
                    if descriptor is None:
                        raise filelock.Timeout(str(paths.lifetime_lock))
                    try:
                        if not select.select([descriptor], [], [], 0)[0]:
                            raise filelock.Timeout(str(paths.lifetime_lock))
                    finally:
                        os.close(descriptor)
            else:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    pass
                else:
                    raise filelock.Timeout(str(paths.lifetime_lock))
        yield
    except filelock.Timeout as error:
        raise api_error(
            "STORAGE_OWNED",
            "Cannot verify exclusive offline ownership and controller exit",
            exit_code=ExitCode.CONFLICT,
            retryable=False,
            suggested_action="stop_controller",
        ) from error
    finally:
        for lock in reversed(acquired):
            lock.release()


def _private_json(path: Path, payload) -> None:
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, "w") as output:
        json.dump(payload, output, indent=2)
        output.flush()
        os.fsync(output.fileno())


def _copy_evidence(paths: StatePaths, output: Path) -> Path:
    if not paths.database.exists():
        raise api_error(
            "STATE_NOT_FOUND",
            "No durable database exists to inspect or recover",
            exit_code=ExitCode.NOT_FOUND,
            retryable=False,
            suggested_action="check_state_location",
        )
    resolved = output.resolve()
    if any(
        resolved == root.resolve() or root.resolve() in resolved.parents
        for root in (paths.state_dir, paths.runtime_dir)
    ):
        raise api_error(
            "INVALID_RECOVERY_DIRECTORY",
            "Recovery output must be outside controller storage",
            exit_code=ExitCode.USAGE,
            retryable=False,
            suggested_action="choose_a_new_output_directory",
        )
    output.mkdir(parents=True, mode=0o700, exist_ok=False)
    evidence = output / "evidence"
    evidence.mkdir(mode=0o700)
    work = output / "working-copy"
    work.mkdir(mode=0o700)
    manifest = []
    for source in (
        paths.database,
        Path(f"{paths.database}-wal"),
        Path(f"{paths.database}-shm"),
        paths.failure_marker,
    ):
        if not source.exists():
            continue
        if source.is_symlink():
            raise ValueError("refusing symlinked storage evidence")
        destination = evidence / source.name
        shutil.copyfile(source, destination)
        destination.chmod(0o600)
        manifest.append(
            {
                "file": source.name,
                "bytes": destination.stat().st_size,
                "sha256": hashlib.sha256(destination.read_bytes()).hexdigest(),
            }
        )
        shutil.copyfile(destination, work / source.name)
        (work / source.name).chmod(0o600)
    _private_json(
        output / "manifest.json",
        {
            "files": manifest,
            "promoted": False,
            "warning": "Recovered rows are candidates. Missing rows and idempotency history cannot be reconstructed reliably.",
        },
    )
    return work / paths.database.name


def check_state(paths: StatePaths) -> StateCheckResult:
    import tempfile

    with (
        offline_ownership(paths),
        tempfile.TemporaryDirectory(prefix="better-colab-check-") as temporary,
    ):
        copy = _copy_evidence(paths, Path(temporary) / "check")
        connection = sqlite3.connect(copy)
        try:
            try:
                integrity = [
                    row[0] for row in connection.execute("PRAGMA integrity_check")
                ]
            except sqlite3.DatabaseError:
                integrity = ["database unreadable"]
        finally:
            connection.close()
        return StateCheckResult(
            integrity=integrity, storage_failure_recorded=paths.failure_marker.exists()
        )


def recover_state(paths: StatePaths, output: Path) -> StateRecoveryResult:
    with offline_ownership(paths):
        copy = _copy_evidence(paths, output)
        diagnostics: list[dict[str, Any]] = []
        sources = [("working-copy", copy)]
        # Native .recover scans surviving pages. Rebuild only a separate quarantine.
        executable = shutil.which("sqlite3")
        if executable:
            with (output / "salvage.sql").open("wb") as sql:
                os.fchmod(sql.fileno(), 0o600)
                try:
                    completed = subprocess.run(  # noqa: S603
                        [executable, str(copy), ".recover"],
                        stdout=sql,
                        stderr=subprocess.DEVNULL,
                        timeout=30,
                        check=False,
                    )
                    diagnostics.append({"native_salvage_exit": completed.returncode})
                except subprocess.TimeoutExpired:
                    diagnostics.append({"native_salvage_timed_out": True})
            rebuilt_path = output / "working-copy" / "salvaged.sqlite3"
            descriptor = os.open(
                rebuilt_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600
            )
            os.close(descriptor)
            rebuilt = sqlite3.connect(rebuilt_path)
            # Even malformed salvage must never attach or write an outside database.
            rebuilt.set_authorizer(
                lambda action, arg1, arg2, *rest: (
                    sqlite3.SQLITE_DENY
                    if action in (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH)
                    or (action == sqlite3.SQLITE_FUNCTION and arg2 == "load_extension")
                    else sqlite3.SQLITE_OK
                )
            )
            try:
                rebuilt.executescript((output / "salvage.sql").read_text())
            except (sqlite3.DatabaseError, UnicodeError):
                diagnostics.append({"salvage_rebuild_partial_or_unreadable": True})
            finally:
                rebuilt.close()
            sources.append(("native-salvage", rebuilt_path))
        else:
            diagnostics.append({"native_salvage_available": False})
        candidates: list[dict[str, Any]] = []
        quarantine: list[dict[str, Any]] = []
        for origin, database in sources:
            connection = sqlite3.connect(database)
            for table, fields, target in (
                (
                    "sessions",
                    "profile_id,name,endpoint,variant,hardware,created_at,updated_at",
                    candidates,
                ),
                (
                    "executions",
                    "execution_id,profile_id,session_name,state,source_sha256,request_hash,created_at,updated_at",
                    quarantine,
                ),
            ):
                try:
                    # Both table and column lists are constant literals from above.
                    cursor = connection.execute(
                        f"SELECT {fields} FROM {table}"  # noqa: S608
                    )
                    names = [item[0] for item in cursor.description]
                    for row in cursor:
                        candidate = dict(zip(names, row, strict=True))
                        if candidate not in target:
                            target.append(candidate)
                except sqlite3.DatabaseError:
                    diagnostics.append(
                        {
                            "source": origin,
                            "table": table,
                            "partial_or_unreadable": True,
                        }
                    )
            connection.close()
        _private_json(output / "candidate-sessions.json", candidates)
        _private_json(output / "quarantined-executions.json", quarantine)
        _private_json(output / "diagnostics.json", diagnostics)
        return StateRecoveryResult(
            output_dir=str(output),
            candidate_sessions=len(candidates),
            quarantined_executions=len(quarantine),
        )
