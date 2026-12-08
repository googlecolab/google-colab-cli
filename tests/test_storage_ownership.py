import asyncio
import os
import sqlite3
import uuid
from types import SimpleNamespace
from unittest.mock import Mock
import threading

import pytest

from better_colab.controller import ControllerServer
from better_colab.errors import BetterColabError
from better_colab.models import ExecutionState
from better_colab.storage import DurableStore, ProfileSpec, StatePaths


def profile(tmp_path, provider="oauth2"):
    return ProfileSpec.from_values(
        config_path=tmp_path / "legacy.json",
        auth_provider=provider,
        oauth_config_path=None,
    )


def test_directory_setup_never_opens_active_database(tmp_path, monkeypatch):
    paths = StatePaths(tmp_path / "state", tmp_path / "run")
    with DurableStore(paths=paths, profile=profile(tmp_path)) as store:
        actual = os.open
        opened = []

        def tracked(path, *args, **kwargs):
            opened.append(str(path))
            return actual(path, *args, **kwargs)

        monkeypatch.setattr(os, "open", tracked)
        paths.ensure()
        assert str(paths.database) not in opened
        assert (
            store.connection.execute("PRAGMA locking_mode").fetchone()[0] == "exclusive"
        )


def test_profile_views_share_connection_and_lock(tmp_path):
    paths = StatePaths(tmp_path / "state", tmp_path / "run")
    with DurableStore(paths=paths, profile=profile(tmp_path)) as owner:
        with owner.view(profile(tmp_path, "adc")) as view:
            assert view.connection is owner.connection
            assert view._lock is owner._lock
            view.upsert_session(
                name="same",
                endpoint="adc",
                backend_url="https://vm",
                runtime_token="secret",
                hardware="CPU",
            )
            assert owner.get_session("same") is None
        assert owner.connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    with sqlite3.connect(paths.database) as fresh:
        assert fresh.execute("SELECT endpoint FROM sessions").fetchone()[0] == "adc"


def test_directory_setup_preserves_sqlite_lock_against_external_mode_change(tmp_path):
    import subprocess
    import sys

    paths = StatePaths(tmp_path / "state", tmp_path / "run")
    with DurableStore(paths=paths, profile=profile(tmp_path)) as store:
        paths.ensure()
        child = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sqlite3,sys; c=sqlite3.connect(sys.argv[1],timeout=.05); c.execute('PRAGMA journal_mode=DELETE'); c.close()",
                str(paths.database),
            ],
            capture_output=True,
            text=True,
            timeout=3,
        )
        assert child.returncode != 0
        assert "database is locked" in child.stderr
        store.upsert_session(
            name="visible",
            endpoint="e",
            backend_url="https://vm",
            runtime_token="secret",
            hardware="CPU",
        )
    fresh = sqlite3.connect(paths.database)
    try:
        assert fresh.execute("SELECT name FROM sessions").fetchone()[0] == "visible"
        assert fresh.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        fresh.close()


def test_import_alias_rejected_before_opening_database(tmp_path):
    paths = StatePaths(tmp_path / "state", tmp_path / "run")
    alias = ProfileSpec.from_values(
        config_path=paths.database, auth_provider="oauth2", oauth_config_path=None
    )
    with pytest.raises(BetterColabError, match="alias"):
        DurableStore(paths=paths, profile=alias)


def test_unknown_cancellation_is_conflict(tmp_path):
    paths = StatePaths(tmp_path / "state", tmp_path / "run")
    with DurableStore(paths=paths, profile=profile(tmp_path)) as store:
        store.upsert_session(
            name="s",
            endpoint="e",
            backend_url="https://vm",
            runtime_token="secret",
            hardware="CPU",
        )
        record = store.create_execution(
            execution_id=str(uuid.uuid4()),
            session_name="s",
            source=b"pass",
            provenance={"kind": "stdin"},
            request={},
        )
        store.transition_execution(record.execution_id, ExecutionState.DISPATCHING)
        store.finalize_output(record.execution_id)
        store.transition_execution(record.execution_id, ExecutionState.UNKNOWN)
        with pytest.raises(BetterColabError) as error:
            store.request_execution_cancel(record.execution_id)
        assert error.value.error.code == "EXECUTION_OUTCOME_UNKNOWN"


def test_status_and_shutdown_survive_storage_failure(tmp_path, monkeypatch):
    async def scenario():
        server = ControllerServer(
            paths=StatePaths(tmp_path / "state", tmp_path / "run")
        )
        await server.start()
        try:
            monkeypatch.setattr(
                server,
                "_active_execution_count",
                lambda: (_ for _ in ()).throw(sqlite3.DatabaseError()),
            )
            assert server._status()["instance_id"]
            monkeypatch.setattr(
                server,
                "_force_active_uncertain",
                lambda **kw: (_ for _ in ()).throw(sqlite3.DatabaseError()),
            )
            await server._force_and_stop("test")
            assert server._stop_event.is_set()
        finally:
            await server.close()

    asyncio.run(scenario())


def test_same_name_allocation_is_serialized_and_survives_disconnected_reply(
    tmp_path, monkeypatch
):
    from better_colab.session_manager import SessionManager
    from better_colab.protocol import INTERNAL_PROTOCOL_VERSION
    from better_colab.controller_client import ControllerClient

    control = Mock()
    gate, entered = threading.Event(), threading.Event()
    assignment = SimpleNamespace(
        endpoint="e",
        runtime_proxy_info=SimpleNamespace(url="https://vm", token="TOKEN-CANARY"),
    )

    def assign(*args, **kwargs):
        entered.set()
        assert gate.wait(2)
        return assignment

    control.assign.side_effect = assign
    control.list_assignments.return_value = [assignment]
    monkeypatch.setattr(SessionManager, "_control_client", lambda self: control)
    monkeypatch.setattr(SessionManager, "_spawn_keep_alive", lambda *args: None)

    async def scenario():
        paths = StatePaths(tmp_path / "state", tmp_path / "run")
        server = ControllerServer(paths=paths)
        await server.start()
        params = ControllerClient._profile_params(profile(tmp_path))
        params["name"] = "same"

        def request():
            return {
                "protocol_version": INTERNAL_PROTOCOL_VERSION,
                "request_id": str(uuid.uuid4()),
                "method": "session.ensure",
                "params": params,
            }

        try:
            from better_colab.controller_protocol import write_frame

            _reader, writer = await asyncio.open_unix_connection(paths.socket)
            await write_frame(writer, request())
            assert await asyncio.to_thread(entered.wait, 2)
            writer.close()
            await writer.wait_closed()
            second = asyncio.create_task(server._dispatch(request()))
            assert server._status()["controller_alive"]
            gate.set()
            results = [await second]
            assert results[0]["endpoint"] == "e"
            assert control.assign.call_count == 1
            assert "TOKEN-CANARY" not in repr(results)
        finally:
            gate.set()
            await server.close()

    asyncio.run(scenario())


def test_slow_artifact_copy_releases_database_lock_and_pins_execution(
    tmp_path, monkeypatch
):
    from concurrent.futures import ThreadPoolExecutor
    from pathlib import Path

    paths = StatePaths(tmp_path / "state", tmp_path / "run")
    with DurableStore(paths=paths, profile=profile(tmp_path)) as store:
        store.upsert_session(
            name="s",
            endpoint="e",
            backend_url="https://vm",
            runtime_token="secret",
            hardware="CPU",
        )
        record = store.create_execution(
            execution_id=str(uuid.uuid4()),
            session_name="s",
            source=b"pass",
            provenance={"kind": "stdin"},
            request={},
        )
        store.finalize_output(record.execution_id)
        store.transition_execution(record.execution_id, ExecutionState.INTERRUPTED)
        source = tmp_path / "artifact.bin"
        source.write_bytes(b"artifact data")
        opened, release = threading.Event(), threading.Event()
        actual_open = Path.open

        class SlowReader:
            def __init__(self, stream):
                self.stream = stream

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.stream.close()

            def read(self, size):
                opened.set()
                assert release.wait(3)
                return self.stream.read(size)

        def slow_open(path, *args, **kwargs):
            stream = actual_open(path, *args, **kwargs)
            return SlowReader(stream) if path == source else stream

        monkeypatch.setattr(Path, "open", slow_open)
        with ThreadPoolExecutor(max_workers=2) as pool:
            copy = pool.submit(
                store.create_artifact_from_file,
                execution_id=record.execution_id,
                source=source,
                media_type="application/octet-stream",
            )
            try:
                assert opened.wait(2)
                assert (
                    pool.submit(store.get_session, "s").result(timeout=1).endpoint
                    == "e"
                )
                with pytest.raises(BetterColabError):
                    pool.submit(
                        store.prune_executions,
                        before="2999-01-01T00:00:00+00:00",
                        confirm=True,
                    ).result(timeout=1)
            finally:
                release.set()
            assert copy.result(timeout=2).byte_size == len(b"artifact data")


def test_deleted_wal_blocks_apparently_successful_writes_across_restart(tmp_path):
    paths = StatePaths(tmp_path / "state", tmp_path / "run")
    with DurableStore(paths=paths, profile=profile(tmp_path)) as store:
        Path = type(paths.database)
        Path(f"{paths.database}-wal").unlink()
        with pytest.raises(BetterColabError) as error:
            store.upsert_session(
                name="invisible",
                endpoint="e",
                backend_url="https://vm",
                runtime_token="secret",
                hardware="CPU",
            )
        assert error.value.error.code == "STORAGE_FAILED"
        assert paths.failure_marker.exists()
    with (
        DurableStore(paths=paths, profile=profile(tmp_path)) as store,
        pytest.raises(BetterColabError),
    ):
        store.begin_allocation("s", "DEFAULT", "NONE")
