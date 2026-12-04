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

import json
import multiprocessing
import os
import pytest
import stat
import tempfile
import threading
from datetime import datetime, timezone

import filelock

from colab_cli.state import (
    SessionState,
    Settings,
    SettingsStore,
    StateStore,
    StoreFileError,
    UpdateNotice,
    cli_command,
)

OWNER_ONLY = 0o600
WORLD_READABLE = 0o644


@pytest.fixture
def temp_config():
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as f:
        path = f.name
    yield path
    if os.path.exists(path):
        os.remove(path)


def test_state_store_add_get(temp_config):
    store = StateStore(temp_config)
    state = SessionState(
        name="test-session",
        token="token123",
        url="http://localhost",
        endpoint="endpoint456",
        variant="TPU",
        accelerator="V5E1",
    )
    store.add(state)

    # Reload store
    new_store = StateStore(temp_config)
    loaded = new_store.get("test-session")
    assert loaded is not None
    assert loaded.name == "test-session"
    assert loaded.token == "token123"
    assert loaded.variant == "TPU"


def test_state_store_remove(temp_config):
    store = StateStore(temp_config)
    state = SessionState(name="to-be-removed", token="tok", url="url", endpoint="end")
    store.add(state)
    assert store.get("to-be-removed") is not None

    store.remove("to-be-removed")
    assert store.get("to-be-removed") is None

    # Reload check
    new_store = StateStore(temp_config)
    assert new_store.get("to-be-removed") is None


def test_state_store_list(temp_config):
    store = StateStore(temp_config)
    s1 = SessionState(name="s1", token="t1", url="u1", endpoint="e1")
    s2 = SessionState(name="s2", token="t2", url="u2", endpoint="e2")
    store.add(s1)
    store.add(s2)

    sessions = store.list()
    assert len(sessions) == 2
    assert "s1" in sessions
    assert "s2" in sessions


def test_state_store_invalid_json(temp_config):
    with open(temp_config, "w") as f:
        f.write("invalid json")

    store = StateStore(temp_config)
    with pytest.raises(StoreFileError, match="damaged"):
        store.list()


def test_state_store_loads_session_without_token_expiry(temp_config):
    with open(temp_config, "w") as f:
        f.write('{"s": {"name": "s", "token": "t", "url": "u", "endpoint": "e"}}')

    assert StateStore(temp_config).get("s").token_expires_at is None


def test_state_store_round_trips_token_expiry(temp_config):
    expires_at = datetime.now(timezone.utc)
    store = StateStore(temp_config)
    store.add(
        SessionState(
            name="s", token="t", url="u", endpoint="e", token_expires_at=expires_at
        )
    )

    assert store.get("s").token_expires_at == expires_at


def test_state_store_concurrency(temp_config):
    def add_sessions(start, count, path):
        store = StateStore(path)
        for i in range(start, start + count):
            s = SessionState(name=f"s{i}", token="t", url="u", endpoint="e")
            store.add(s)

    t1 = threading.Thread(target=add_sessions, args=(0, 50, temp_config))
    t2 = threading.Thread(target=add_sessions, args=(50, 50, temp_config))

    t1.start()
    t2.start()
    t1.join()
    t2.join()

    new_store = StateStore(temp_config)
    # This might pass or fail depending on luck without locking
    # But usually it fails with 100 iterations.
    assert len(new_store.list()) == 100


def test_settings_store_defaults(temp_config):
    store = SettingsStore(temp_config)
    settings = store.load()
    assert settings.enable_update_check is True
    assert settings.last_check is None
    assert (
        settings.notices_url
        == "https://raw.githubusercontent.com/googlecolab/google-colab-cli/refs/tags/notices/notices.json"
    )
    assert settings.update_notices == []
    assert settings.use_public_api is False
    assert settings.public_api_supported is None
    assert settings.tunnel_api_supported is None


def test_settings_store_save_load(temp_config):
    store = SettingsStore(temp_config)
    settings = Settings(
        enable_update_check=False,
        last_check=datetime(2026, 1, 1),
        notices_url="https://example.com/notices.json",
        update_notices=[UpdateNotice(affects="<1.0.0", message="Upgrade soon")],
        use_public_api=True,
        public_api_supported=True,
        tunnel_api_supported=False,
    )
    store.save(settings)

    loaded = SettingsStore(temp_config).load()
    assert loaded.enable_update_check is False
    assert loaded.last_check == datetime(2026, 1, 1)
    assert loaded.notices_url == "https://example.com/notices.json"
    assert loaded.update_notices == [
        UpdateNotice(affects="<1.0.0", message="Upgrade soon")
    ]
    assert loaded.use_public_api is True
    assert loaded.public_api_supported is True
    assert loaded.tunnel_api_supported is False


# --- Cross-platform locking (filelock ReadWriteLock) behavior ---------------


def test_lock_path_is_derived_from_path(temp_config):
    """The lock sidecar file lives next to the data file with a .lock suffix."""
    store = StateStore(temp_config)
    assert store.lock_path == temp_config + ".lock"


def test_store_uses_readwrite_lock_on_sidecar(temp_config):
    """The store holds a ReadWriteLock bound to the sidecar path."""
    store = StateStore(temp_config)
    assert isinstance(store._rwlock, filelock.ReadWriteLock)
    assert store._rwlock.lock_file == temp_config + ".lock"


def test_separate_store_instances_can_write_from_threads(temp_config):
    """Two StateStore instances writing from different threads must not crash.

    Regression guard for filelock's is_singleton=True default: it merges two
    same-path ReadWriteLock objects into one reentrant lock whose reentrancy
    guard raises RuntimeError when two threads contend for the write lock. We
    pass is_singleton=False so they serialize via the underlying file lock.
    """
    errors = []

    def writer(start):
        store = StateStore(temp_config)
        try:
            for i in range(start, start + 25):
                store.add(SessionState(name=f"n{i}", token="t", url="u", endpoint="e"))
        except Exception as exc:  # pragma: no cover - failure path
            errors.append(repr(exc))

    threads = [threading.Thread(target=writer, args=(s,)) for s in (0, 100)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert len(StateStore(temp_config).list()) == 50


def test_write_acquires_write_lock(temp_config, mocker):
    """Writes go through the ReadWriteLock's exclusive write_lock()."""
    store = StateStore(temp_config)
    spy = mocker.spy(store._rwlock, "write_lock")
    store.add(SessionState(name="s", token="t", url="u", endpoint="e"))
    assert spy.call_count >= 1
    assert store.get("s") is not None


def test_read_acquires_read_lock(temp_config, mocker):
    """Reads go through the ReadWriteLock's shared read_lock()."""
    store = StateStore(temp_config)
    store.add(SessionState(name="s", token="t", url="u", endpoint="e"))

    spy = mocker.spy(store._rwlock, "read_lock")
    assert store.get("s") is not None
    assert spy.call_count >= 1


def test_uses_filelock_not_fcntl(temp_config):
    """The store must lock via the platform-independent filelock library.

    Guards against a regression back to the POSIX-only fcntl.flock approach
    that broke Windows users.
    """
    store = StateStore(temp_config)
    assert store._rwlock.__class__.__module__.startswith("filelock")


def test_no_fcntl_import_in_state_module():
    """The state module must not depend on the POSIX-only fcntl module."""
    import colab_cli.state as state_module

    assert not hasattr(state_module, "fcntl")


def _mp_hold_write_lock(lock_path, hold_for, acquired_evt, release_evt):
    rw = filelock.ReadWriteLock(lock_path)
    with rw.write_lock():
        acquired_evt.set()
        release_evt.wait(timeout=hold_for)


def test_write_lock_blocks_across_processes(temp_config):
    """A write lock held by another process must block the store's write section.

    The cross-process guarantee is the whole point of the fcntl->filelock
    switch, so we hold the write lock from a separate process and confirm the
    in-process writer cannot proceed until it's released.
    """
    store = StateStore(temp_config)
    # Pre-create the data file so add() doesn't race on first creation.
    store.add(SessionState(name="seed", token="t", url="u", endpoint="e"))

    ctx = multiprocessing.get_context("spawn")
    acquired = ctx.Event()
    release = ctx.Event()
    holder = ctx.Process(
        target=_mp_hold_write_lock, args=(store.lock_path, 10, acquired, release)
    )
    holder.start()
    try:
        assert acquired.wait(timeout=5), "holder process never acquired the lock"

        finished = threading.Event()

        def writer():
            store.add(SessionState(name="blocked", token="t", url="u", endpoint="e"))
            finished.set()

        t = threading.Thread(target=writer)
        t.start()

        # While the external process holds the write lock, the writer can't finish.
        assert not finished.wait(timeout=0.75)

        release.set()
        assert finished.wait(timeout=5)
        t.join()
        assert store.get("blocked") is not None
    finally:
        release.set()
        holder.join(timeout=5)


def _mp_hold_read_lock(lock_path, acquired_evt, release_evt):
    rw = filelock.ReadWriteLock(lock_path)
    with rw.read_lock():
        acquired_evt.set()
        release_evt.wait(timeout=10)


def test_readers_are_concurrent_across_processes(temp_config):
    """Shared read locks must allow concurrent readers (the LOCK_SH semantics).

    This is the capability ReadWriteLock buys us over a plain exclusive
    FileLock: while one process holds a read lock, this process can still read.
    """
    store = StateStore(temp_config)
    store.add(SessionState(name="s", token="t", url="u", endpoint="e"))

    ctx = multiprocessing.get_context("spawn")
    acquired = ctx.Event()
    release = ctx.Event()
    holder = ctx.Process(
        target=_mp_hold_read_lock, args=(store.lock_path, acquired, release)
    )
    holder.start()
    try:
        assert acquired.wait(timeout=5), "holder process never acquired the read lock"

        done = threading.Event()
        result = {}

        def reader():
            result["value"] = store.get("s")
            done.set()

        t = threading.Thread(target=reader)
        t.start()

        # The read must complete even though another process holds a read lock.
        assert done.wait(timeout=3), "concurrent read was blocked by another reader"
        t.join()
        assert result["value"] is not None
    finally:
        release.set()
        holder.join(timeout=5)


def _mp_add_sessions(path, start, count):
    store = StateStore(path)
    for i in range(start, start + count):
        store.add(SessionState(name=f"p{i}", token="t", url="u", endpoint="e"))


def test_state_store_multiprocess_concurrency(temp_config):
    """filelock must serialize writes across separate processes (not just threads).

    fcntl.flock is per-open-file-description and advisory; this test exercises
    the cross-process guarantee that motivated the switch.
    """
    ctx = multiprocessing.get_context("spawn")
    p1 = ctx.Process(target=_mp_add_sessions, args=(temp_config, 0, 40))
    p2 = ctx.Process(target=_mp_add_sessions, args=(temp_config, 40, 40))

    p1.start()
    p2.start()
    p1.join()
    p2.join()

    assert p1.exitcode == 0
    assert p2.exitcode == 0
    assert len(StateStore(temp_config).list()) == 80


def test_session_state_attached_defaults_to_false():
    session = SessionState(name="s", token="t", url="u", endpoint="e")

    assert session.attached is False


@pytest.mark.parametrize("attached", [False, True], ids=["cli", "attached"])
def test_state_store_persists_attached_flag(tmp_path, attached):
    path = tmp_path / "sessions.json"
    store = StateStore(str(path))

    store.add(
        SessionState(name="s", token="t", url="u", endpoint="e", attached=attached)
    )

    raw = json.loads(path.read_text())
    assert raw["s"]["attached"] is attached
    loaded = StateStore(str(path)).get("s")
    assert loaded is not None
    assert loaded.attached is attached
    assert not (tmp_path / "sessions.attached.json").exists()


def test_state_store_loads_legacy_record_without_attached_as_false(tmp_path):
    path = tmp_path / "sessions.json"
    path.write_text(
        json.dumps({"s": {"name": "s", "token": "t", "url": "u", "endpoint": "e"}})
    )

    loaded = StateStore(str(path)).get("s")

    assert loaded is not None
    assert loaded.attached is False


def test_is_attached_endpoint(tmp_path):
    store = StateStore(str(tmp_path / "sessions.json"))
    store.add(SessionState(name="cli", token="t", url="u", endpoint="cli-ep"))
    store.add(
        SessionState(name="att", token="t", url="u", endpoint="att-ep", attached=True)
    )

    assert store.is_attached_endpoint("att-ep") is True
    assert store.is_attached_endpoint("cli-ep") is False
    assert store.is_attached_endpoint("missing") is False
    assert store.attached_name_for_endpoint("att-ep") == "att"
    assert store.attached_name_for_endpoint("cli-ep") is None
    assert store.attached_name_for_endpoint("missing") is None


def test_attached_name_for_endpoint_uses_store_key_when_name_differs(tmp_path):
    path = tmp_path / "sessions.json"
    path.write_text(
        json.dumps(
            {
                "alias": {
                    "name": "inner",
                    "token": "t",
                    "url": "u",
                    "endpoint": "att-ep",
                    "attached": True,
                }
            }
        )
    )

    assert StateStore(str(path)).attached_name_for_endpoint("att-ep") == "alias"


def test_default_store_paths_share_config_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))

    settings_store = SettingsStore()
    state_store = StateStore()

    expected_dir = str(tmp_path / ".config" / "colab-cli")
    assert settings_store.path == os.path.join(expected_dir, "settings.json")
    assert state_store.path == os.path.join(expected_dir, "sessions.json")


def test_state_store_creates_missing_parent_dirs(tmp_path):
    path = tmp_path / "new" / "dir" / "sessions.json"
    session = SessionState(name="s", token="t", url="u", endpoint="e")

    store = StateStore(str(path))

    assert path.parent.is_dir()
    store.add(session)
    assert StateStore(str(path)).get("s") == session


def test_settings_store_creates_missing_parent_dirs(tmp_path):
    path = tmp_path / "new" / "dir" / "settings.json"
    settings = Settings(enable_update_check=False, use_public_api=True)

    store = SettingsStore(str(path))

    assert path.parent.is_dir()
    store.save(settings)
    assert SettingsStore(str(path)).load() == settings


def _seed_store(sessions):
    store = StateStore(str(sessions))
    store.add(SessionState(name="s", token="t", url="u", endpoint="e", attached=True))
    return store


@pytest.mark.parametrize("suffix", ["", ".lock"], ids=["data", "lock"])
def test_symlinked_store_file_is_refused(tmp_path, suffix):
    target = tmp_path / "target.json"
    target.write_text("{}")
    target.chmod(OWNER_ONLY)
    (tmp_path / f"sessions.json{suffix}").symlink_to(target)

    with pytest.raises(StoreFileError, match="symbolic link"):
        StateStore(str(tmp_path / "sessions.json")).list()

    assert target.read_text() == "{}"


@pytest.mark.parametrize("suffix", ["", ".lock"], ids=["data", "lock"])
def test_symlink_swapped_in_after_build_is_refused(tmp_path, suffix):
    store = _seed_store(tmp_path / "sessions.json")
    target = tmp_path / "target.json"
    target.write_text("{}")
    swapped = tmp_path / f"sessions.json{suffix}"
    swapped.unlink()
    swapped.symlink_to(target)

    with pytest.raises(StoreFileError, match="symbolic link"):
        store.list()

    assert target.read_text() == "{}"


def test_symlinked_settings_file_still_works(tmp_path):
    target = tmp_path / "dotfiles-settings.json"
    target.write_text('{"enable_update_check": false}')
    (tmp_path / "settings.json").symlink_to(target)
    (tmp_path / "dangling.json").symlink_to(tmp_path / "missing.json")

    store = SettingsStore(str(tmp_path / "settings.json"))
    store.save(store.load())

    assert json.loads(target.read_text())["enable_update_check"] is False
    assert SettingsStore(str(tmp_path / "dangling.json")).load() == Settings()


def test_store_file_checks_are_posix_only(tmp_path, monkeypatch, mocker):
    import colab_cli.state as state_module

    path = tmp_path / "sessions.json"
    path.write_text("{}")
    path.chmod(WORLD_READABLE)
    mocker.patch.object(state_module.filelock, "ReadWriteLock", autospec=True)
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.delattr(os, "getuid")

    assert StateStore(str(path)).list() == {}

    assert stat.S_IMODE(path.stat().st_mode) == WORLD_READABLE


def test_store_file_of_another_user_is_refused(tmp_path, monkeypatch):
    (tmp_path / "sessions.json").write_text("{}")
    monkeypatch.setattr(os, "getuid", lambda: os.stat(tmp_path).st_uid + 1)

    with pytest.raises(StoreFileError, match="another user"):
        StateStore(str(tmp_path / "sessions.json")).list()


def test_unfixable_store_file_mode_is_refused(tmp_path, mocker):
    path = tmp_path / "sessions.json"
    path.write_text("{}")
    path.chmod(WORLD_READABLE)
    mocker.patch.object(os, "chmod", side_effect=OSError("read-only"), autospec=True)

    with pytest.raises(StoreFileError, match="cannot be made private"):
        StateStore(str(path)).list()


def test_cli_command_quotes_name():
    quoted = cli_command("stop", "my run")

    assert quoted == "`colab stop -s 'my run'`"
    assert cli_command("ssh", "plain") == "`colab ssh -s plain`"


@pytest.mark.skipif(
    os.name != "posix" or getattr(os, "geteuid", lambda: -1)() == 0,
    reason="POSIX non-root only",
)
@pytest.mark.parametrize(
    "read_op",
    [lambda s: s.list(), lambda s: s.is_attached_endpoint("e"), lambda s: s.get("x")],
    ids=["list", "attached-guard", "get"],
)
@pytest.mark.parametrize(
    "damage",
    [lambda p: p.write_text("not json"), lambda p: p.chmod(0)],
    ids=["corrupt", "mode-0"],
)
def test_damaged_sessions_file_is_refused(tmp_path, damage, read_op):
    sessions = tmp_path / "sessions.json"
    store = _seed_store(sessions)
    damage(sessions)

    with pytest.raises(StoreFileError):
        read_op(store)


@pytest.mark.parametrize(
    "op", [lambda s: s.list(), lambda s: s.remove("s")], ids=["read", "remove"]
)
def test_dangling_symlink_at_store_path_is_refused(tmp_path, op):
    sessions = tmp_path / "sessions.json"
    store = _seed_store(sessions)
    sessions.unlink()
    sessions.symlink_to(tmp_path / "gone.json")

    with pytest.raises(StoreFileError, match="symbolic link"):
        op(store)

    assert not (tmp_path / "gone.json").exists()


def test_directory_at_store_path_is_refused_untouched(tmp_path):
    dir_path = tmp_path / "dir.json"
    dir_path.mkdir()
    dir_path.chmod(0o755)

    with pytest.raises(StoreFileError, match="not a regular file"):
        StateStore(str(dir_path)).list()

    assert stat.S_IMODE(dir_path.stat().st_mode) == 0o755


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a FIFO")
def test_fifo_at_store_path_on_read_is_refused(tmp_path):
    sessions = tmp_path / "sessions.json"
    store = _seed_store(sessions)
    sessions.unlink()
    os.mkfifo(sessions)

    with pytest.raises(StoreFileError, match="not a regular file"):
        store.list()


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a FIFO")
@pytest.mark.parametrize("suffix", ["", ".lock"], ids=["data", "lock"])
def test_fifo_at_store_or_lock_path_on_write_is_refused(tmp_path, suffix):
    sessions = tmp_path / "sessions.json"
    store = _seed_store(sessions)
    fifo = tmp_path / f"sessions.json{suffix}"
    fifo.unlink()
    os.mkfifo(fifo)

    with pytest.raises(StoreFileError, match="not a regular file"):
        store.add(SessionState(name="t", token="t", url="u", endpoint="e"))


def test_open_closes_file_handle_on_non_store_error(tmp_path, monkeypatch, mocker):
    import builtins
    import colab_cli.state as state_module

    path = tmp_path / "sessions.json"
    store = _seed_store(path)
    opened = []
    real_open = builtins.open

    def tracking_open(*args, **kwargs):
        handle = real_open(*args, **kwargs)
        opened.append(handle)
        return handle

    monkeypatch.setattr(builtins, "open", tracking_open)
    mocker.patch.object(
        state_module,
        "_check_store_file",
        side_effect=OSError("fstat failed"),
        autospec=True,
    )

    with pytest.raises(OSError, match="fstat failed"):
        store._open("r")

    assert len(opened) == 1
    assert opened[0].closed is True
