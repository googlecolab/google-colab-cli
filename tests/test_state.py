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

import multiprocessing
import os
from pathlib import Path
import stat
import tempfile
import threading
from unittest.mock import patch
import warnings
from datetime import datetime, timezone

import filelock
import pytest

import colab_cli.state as state_module
from colab_cli.state import (
    SSH_INTERACTIVE,
    SSH_PROXY,
    SessionState,
    Settings,
    SettingsStore,
    StateStore,
    UpdateNotice,
)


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
    assert store.list() == {}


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


@pytest.fixture
def holders(tmp_path):
    return StateStore(str(tmp_path / "sessions.json")).ssh_holders


def _holder_path(holders, name):
    os.makedirs(holders.session_dir("s1"), exist_ok=True)
    return os.path.join(holders.session_dir("s1"), name)


def _holder_files(holders):
    session_dir = holders.session_dir("s1")
    return sorted(os.listdir(session_dir)) if os.path.isdir(session_dir) else []


def test_ssh_holders_register_rejects_unknown_label(holders):
    with pytest.raises(ValueError, match="unknown ssh holder label"):
        holders.register("s1", "cmd")


def test_ssh_holders_register_and_unregister(tmp_path, holders):
    assert holders.directory == str(tmp_path / "ssh-holders")

    interactive = holders.register("s1", SSH_INTERACTIVE)
    proxies = [holders.register("s1", SSH_PROXY) for _ in range(2)]

    assert holders.labels("s1") == {SSH_INTERACTIVE, SSH_PROXY}
    assert holders.labels("s2") == set()
    sizes = [os.path.getsize(_holder_path(holders, n)) for n in _holder_files(holders)]
    assert sizes == [0] * 3

    holders.unregister("s1", interactive)
    holders.unregister("s1", interactive)

    assert holders.labels("s1") == {SSH_PROXY}

    holders.unregister("s1", proxies[0])

    assert holders.labels("s1") == {SSH_PROXY}

    holders.unregister("s1", proxies[1])

    assert holders.labels("s1") == set()
    assert _holder_files(holders) == []


@pytest.mark.parametrize(
    "session",
    ["..", "/etc", "../sessions.json"],
    ids=["parent-dir", "absolute-path", "sibling-file"],
)
def test_ssh_holders_stay_inside_their_directory(tmp_path, session):
    store = StateStore(str(tmp_path / "sessions.json"))
    store.add(SessionState(name="s", token="t", url="u", endpoint="e"))
    SettingsStore(str(tmp_path / "settings.json")).save(Settings())
    files = ("sessions.json", "settings.json")
    before = [(tmp_path / name).read_text() for name in files]

    holder = store.ssh_holders.register(session, SSH_INTERACTIVE)

    assert store.ssh_holders.labels(session) == {SSH_INTERACTIVE}
    parent = os.path.dirname(store.ssh_holders.session_dir(session))
    assert parent == str(tmp_path / "ssh-holders")

    store.ssh_holders.unregister(session, holder)
    assert [(tmp_path / name).read_text() for name in files] == before


def _sweep_via_labels(holders, own):
    assert holders.labels("s1") == {SSH_PROXY}


def _sweep_via_register(holders, own):
    holders.unregister("s1", holders.register("s1", SSH_INTERACTIVE))


def _sweep_via_unregister(holders, own):
    holders.unregister("s1", own)


@pytest.mark.parametrize(
    "sweep",
    [_sweep_via_labels, _sweep_via_register, _sweep_via_unregister],
    ids=["labels", "register", "unregister"],
)
@pytest.mark.parametrize("pid", [424242, os.getpid()], ids=["dead-pid", "reused-pid"])
def test_ssh_holders_drop_a_holder_whose_lock_is_free(holders, sweep, pid):
    """Liveness comes from the lock, not the pid."""
    own = holders.register("s1", SSH_PROXY)
    dead = _holder_path(holders, f"{pid}-0000beef.{SSH_INTERACTIVE}")
    Path(dead).touch()

    try:
        sweep(holders, own)

        assert not os.path.exists(dead)
    finally:
        holders.unregister("s1", own)


@pytest.mark.parametrize(
    ("entry", "kept"),
    [
        pytest.param("README", True, id="no-pid-or-label"),
        pytest.param(f"x.{SSH_INTERACTIVE}", True, id="no-pid"),
        pytest.param("12.txt", True, id="unknown-label"),
        pytest.param(f"56.{SSH_INTERACTIVE}", True, id="no-random-part"),
        pytest.param(f"56-0000beef.{SSH_PROXY}", False, id="dead-holder-with-garbage"),
    ],
)
def test_ssh_holders_ignore_foreign_and_unreadable_entries(holders, entry, kept):
    path = _holder_path(holders, entry)
    with open(path, "wb") as f:
        f.write(b"\xff\x00garbage")

    assert holders.labels("s1") == set()
    assert os.path.exists(path) == kept

    held = holders.register("s1", SSH_INTERACTIVE)

    assert holders.labels("s1") == {SSH_INTERACTIVE}

    holders.unregister("s1", held)

    assert os.path.exists(path) == kept


def test_ssh_holders_ignore_directory_named_like_a_holder(holders):
    path = _holder_path(holders, f"77-0000beef.{SSH_INTERACTIVE}")
    os.makedirs(path)

    assert holders.labels("s1") == set()
    assert os.path.exists(path)

    held = holders.register("s1", SSH_INTERACTIVE)

    assert holders.labels("s1") == {SSH_INTERACTIVE}

    holders.unregister("s1", held)

    assert os.path.exists(path)


def test_ssh_holders_ignore_holder_removed_after_listing(holders, mocker):
    path = _holder_path(holders, f"77-0000beef.{SSH_INTERACTIVE}")
    mocker.patch.object(
        os, "listdir", autospec=True, return_value=[os.path.basename(path)]
    )

    labels = holders.labels("s1")

    assert labels == set()
    assert not os.path.exists(path)


def test_ssh_holders_ignore_holder_on_probe_error(holders, mocker):
    path = _holder_path(holders, f"77-0000beef.{SSH_INTERACTIVE}")
    Path(path).touch()
    error = NotImplementedError("no flock")
    mocker.patch.object(filelock.FileLock, "acquire", autospec=True, side_effect=error)

    labels = holders.labels("s1")

    assert labels == set()
    assert os.path.exists(path)


def _patch_soft_filelock(mocker):
    mocker.patch.object(filelock, "FileLock", filelock.SoftFileLock)


def _patch_flock_fallback(mocker):
    acquire = filelock.SoftFileLock.acquire

    def fall_back_then_acquire(lock, *args, **kwargs):
        warnings.warn("flock not supported on this filesystem")
        lock.__class__ = filelock.SoftFileLock
        return acquire(lock, *args, **kwargs)

    mocker.patch.object(
        filelock.FileLock, "acquire", autospec=True, side_effect=fall_back_then_acquire
    )


@pytest.mark.parametrize(
    "patch_locks",
    [_patch_soft_filelock, _patch_flock_fallback],
    ids=["no-os-locks", "flock-unsupported"],
)
def test_ssh_holders_track_nothing_without_os_locks(
    holders, mocker, capsys, patch_locks
):
    holder_name = f"123-0000beef.{SSH_INTERACTIVE}"
    Path(_holder_path(holders, holder_name)).touch()
    patch_locks(mocker)

    registered = holders.register("s1", SSH_INTERACTIVE)
    labels = holders.labels("s1")

    assert registered is None
    assert labels == set()
    assert _holder_files(holders) == [holder_name]
    assert capsys.readouterr().out == ""


def _setup_dead_probe(holders):
    path = _holder_path(holders, f"123-0000beef.{SSH_INTERACTIVE}")
    Path(path).touch()
    return path, lambda: holders.labels("s1")


def _setup_live_unregister(holders):
    own = holders.register("s1", SSH_INTERACTIVE)
    return own.lock_file, lambda: holders.unregister("s1", own)


def _race_on_release(path, racer):
    release = filelock.FileLock.release

    def release_then_race(lock, *args, **kwargs):
        release(lock, *args, **kwargs)
        if lock is not racer and lock.lock_file == path and not racer.is_locked:
            racer.acquire()

    patcher = patch.object(
        filelock.FileLock, "release", autospec=True, side_effect=release_then_race
    )
    patcher.start()
    return patcher


def _race_on_unlink(path, racer):
    unlink = os.unlink

    def unlink_then_race(target, *args, **kwargs):
        unlink(target, *args, **kwargs)
        if os.fspath(target) == path and not racer.is_locked:
            racer.acquire()

    patcher = patch.object(os, "unlink", autospec=True, side_effect=unlink_then_race)
    patcher.start()
    return patcher


@pytest.mark.parametrize(
    "prepare",
    [_setup_dead_probe, _setup_live_unregister],
    ids=["probe", "unregister"],
)
@pytest.mark.parametrize(
    "inject_race",
    [_race_on_unlink, _race_on_release],
    ids=["unlink", "release"],
)
def test_ssh_holders_delete_a_holder_file_only_under_its_lock(
    holders, prepare, inject_race
):
    """A holder that takes a path right after it is deleted or released keeps it."""
    path, run_op = prepare(holders)
    racer = filelock.FileLock(path, timeout=3, thread_local=False)
    patcher = inject_race(path, racer)

    try:
        run_op()
    finally:
        patcher.stop()
    try:
        assert racer.is_locked
        assert os.path.exists(path)
        assert holders.labels("s1") == {SSH_INTERACTIVE}
    finally:
        racer.release()


@pytest.mark.parametrize(
    ("release_deletes", "expected"),
    [
        (True, ["release"]),
        (False, [("unlink", f"/h/1-0000beef.{SSH_INTERACTIVE}"), "release"]),
    ],
    ids=["filelock-3", "filelock-4"],
)
def test_delete_and_release_unlinks_only_where_release_does_not(
    holders, mocker, release_deletes, expected
):
    mocker.patch.object(state_module, "_RELEASE_DELETES", release_deletes)
    calls = []
    lock = mocker.Mock(
        spec=filelock.BaseFileLock,
        is_locked=True,
        lock_file=f"/h/1-0000beef.{SSH_INTERACTIVE}",
    )
    lock.release.side_effect = lambda: calls.append("release")
    mocker.patch.object(
        os, "unlink", autospec=True, side_effect=lambda p: calls.append(("unlink", p))
    )

    holders.unregister("s1", lock)

    assert calls == expected


def _unregister_if_held(holders, registered):
    holder = registered.get("holder")
    if holder is not None:
        holders.unregister("s1", holder)


def test_ssh_holders_register_waits_for_a_probing_reader(holders, mocker):
    mocker.patch.object(
        state_module.secrets, "token_hex", autospec=True, return_value="0000beef"
    )
    path = _holder_path(holders, f"{os.getpid()}-0000beef.{SSH_INTERACTIVE}")
    reader = filelock.FileLock(path, thread_local=False)
    done = threading.Event()
    registered = {}

    def register_holder():
        try:
            registered["holder"] = holders.register("s1", SSH_INTERACTIVE)
        finally:
            done.set()

    reader.acquire()
    t = threading.Thread(target=register_holder)
    try:
        t.start()
        assert not done.wait(timeout=0.1)
        reader.release()
        assert done.wait(timeout=5)
        assert registered["holder"] is not None
        assert holders.labels("s1") == {SSH_INTERACTIVE}
    finally:
        reader.release()
        t.join(timeout=5)
        _unregister_if_held(holders, registered)


def _no_preexisting_dirs(holders, session_dir):
    pass


def _chmod_dirs_0755(holders, session_dir):
    os.makedirs(session_dir, mode=0o755, exist_ok=True)
    os.chmod(holders.directory, 0o755)
    os.chmod(session_dir, 0o755)


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
@pytest.mark.parametrize(
    "prepare_dirs",
    [_no_preexisting_dirs, _chmod_dirs_0755],
    ids=["fresh", "was-0755"],
)
def test_ssh_holders_register_sets_owner_only_modes(holders, prepare_dirs):
    session_dir = holders.session_dir("s1")
    umask = os.umask(0o022)
    try:
        prepare_dirs(holders, session_dir)
        holder = holders.register("s1", SSH_INTERACTIVE)
    finally:
        os.umask(umask)

    try:
        assert stat.S_IMODE(os.stat(holders.directory).st_mode) == 0o700
        assert stat.S_IMODE(os.stat(session_dir).st_mode) == 0o700
        assert stat.S_IMODE(os.stat(holder.lock_file).st_mode) == 0o600
    finally:
        holders.unregister("s1", holder)


def test_ssh_holders_register_ignores_chmod_permission_error(holders, mocker):
    mocker.patch.object(os, "chmod", autospec=True, side_effect=PermissionError)

    holder = holders.register("s1", SSH_INTERACTIVE)

    try:
        assert holders.labels("s1") == {SSH_INTERACTIVE}
    finally:
        holders.unregister("s1", holder)


def test_ssh_holders_register_retries_if_session_dir_is_removed(holders, mocker):
    acquire = filelock.FileLock.acquire
    calls = 0

    def rmdir_then_acquire(lock, *args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            holders.cleanup_session("s1")
            raise FileNotFoundError("session dir removed")
        return acquire(lock, *args, **kwargs)

    mocker.patch.object(
        filelock.FileLock, "acquire", autospec=True, side_effect=rmdir_then_acquire
    )
    session_dir = holders.session_dir("s1")

    holder = holders.register("s1", SSH_INTERACTIVE)

    try:
        assert calls == 2
        assert holder is not None
        assert holder.is_locked
        assert os.name == "nt" or stat.S_IMODE(os.stat(session_dir).st_mode) == 0o700
        assert holders.labels("s1") == {SSH_INTERACTIVE}
    finally:
        holders.unregister("s1", holder)


def test_ssh_holders_register_propagates_second_file_not_found(holders, mocker):
    acquire = mocker.patch.object(
        filelock.FileLock,
        "acquire",
        autospec=True,
        side_effect=FileNotFoundError("missing"),
    )

    with pytest.raises(FileNotFoundError, match="missing"):
        holders.register("s1", SSH_INTERACTIVE)

    assert acquire.call_count == 2


def test_state_store_remove_cleans_dead_holders_and_empty_dir(tmp_path):
    store = StateStore(str(tmp_path / "sessions.json"))
    store.add(SessionState(name="s1", token="t", url="u", endpoint="e"))
    session_dir = store.ssh_holders.session_dir("s1")
    dead = _holder_path(store.ssh_holders, f"424242-0000beef.{SSH_INTERACTIVE}")
    Path(dead).touch()

    store.remove("s1")

    assert store.get("s1") is None
    assert not os.path.exists(dead)
    assert not os.path.exists(session_dir)


def test_state_store_remove_preserves_live_holder_and_dir(tmp_path):
    store = StateStore(str(tmp_path / "sessions.json"))
    store.add(SessionState(name="s1", token="t", url="u", endpoint="e"))
    live = store.ssh_holders.register("s1", SSH_PROXY)
    assert live is not None
    dead = _holder_path(store.ssh_holders, f"424242-0000beef.{SSH_INTERACTIVE}")
    Path(dead).touch()

    try:
        store.remove("s1")

        assert store.get("s1") is None
        assert not os.path.exists(dead)
        assert os.path.exists(live.lock_file)
        assert os.path.isdir(store.ssh_holders.session_dir("s1"))
    finally:
        store.ssh_holders.unregister("s1", live)
