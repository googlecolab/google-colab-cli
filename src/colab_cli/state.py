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

import collections.abc
import contextlib
import hashlib
import json
import os
import re
import secrets
from datetime import datetime
from typing import Dict, Optional, Tuple, Iterator, IO

import filelock
from pydantic import BaseModel, ConfigDict, Field


class SessionState(BaseModel):
    name: str
    token: str
    url: str
    endpoint: str
    token_expires_at: Optional[datetime] = None
    variant: str = "DEFAULT"
    accelerator: str = "NONE"
    machine_shape: str = "STANDARD"
    kernel_id: Optional[str] = None
    session_id: Optional[str] = None
    last_execution: Optional[Tuple[str, Optional[str], str]] = None
    running: Optional[str] = None


class UpdateNotice(BaseModel):
    model_config = ConfigDict(extra="ignore")

    affects: str
    message: str


SSH_INTERACTIVE = "ssh"
SSH_CMD = "ssh(cmd)"
SSH_PROXY = "ssh(proxy)"
SSH_LABELS = (SSH_INTERACTIVE, SSH_CMD, SSH_PROXY)
_HOLDER_LOCK_TIMEOUT_SECONDS = 3
_HOLDER_NAME = re.compile(
    rf"[0-9]+-[0-9a-f]{{8}}\.({'|'.join(map(re.escape, SSH_LABELS))})"
)


def ssh_busy_label(labels: collections.abc.Set[str]) -> str | None:
    """Returns the highest-priority held label in ``SSH_LABELS``, or None."""
    return next((label for label in SSH_LABELS if label in labels), None)


_RELEASE_DELETES = int(filelock.__version__.split(".")[0]) < 4


def _delete_and_release(lock: filelock.BaseFileLock) -> None:
    """Deletes the lock file under the lock on filelock 4+ before releasing.

    filelock 3 and Windows release() already delete the file.
    """
    if lock.is_locked and not _RELEASE_DELETES:
        with contextlib.suppress(OSError):
            os.unlink(lock.lock_file)
    lock.release()


class SshHolders:
    """The live ``colab ssh`` processes of each session, kept as lock files.

    A process holding a session keeps an exclusive OS lock on its own empty
    file, ``<pid>-<random>.<label>``, in the session's directory. The OS drops
    the lock however the process ends, so a file whose lock can be taken
    belongs to a process that is gone, and whoever takes that lock deletes it.

    Attributes:
      directory: The root holding one directory per session.
    """

    def __init__(self, directory: str):
        """Initializes the instance."""
        self.directory = directory

    def session_dir(self, session: str) -> str:
        """Returns the session's holder directory, named by a hash of the name."""
        digest = hashlib.sha256(session.encode("utf-8")).hexdigest()[:16]
        return os.path.join(self.directory, digest)

    def _ensure_session_dir(self, session_dir: str) -> None:
        for directory in (self.directory, session_dir):
            os.makedirs(directory, mode=_PRIVATE_DIR_MODE, exist_ok=True)
            make_private(directory, _PRIVATE_DIR_MODE)

    def register(self, session: str, label: str) -> filelock.BaseFileLock | None:
        """Marks this process as holding ``session`` until ``unregister``.

        Args:
          session: The session name.
          label: One of ``SSH_LABELS``.

        Returns:
          The held lock to pass to ``unregister``, or None where only soft
          locks exist, so busy state is not tracked.

        Raises:
          ValueError: If ``label`` is not one of ``SSH_LABELS``.
          filelock.Timeout: If the lock is not acquired within
            ``_HOLDER_LOCK_TIMEOUT_SECONDS`` seconds.
          OSError: If the holder file cannot be created.
        """
        if label not in SSH_LABELS:
            raise ValueError(f"unknown ssh holder label: {label!r}")
        self.labels(session)
        session_dir = self.session_dir(session)
        self._ensure_session_dir(session_dir)
        name = f"{os.getpid()}-{secrets.token_hex(4)}.{label}"
        path = os.path.join(session_dir, name)
        holder = filelock.FileLock(
            path,
            timeout=_HOLDER_LOCK_TIMEOUT_SECONDS,
            thread_local=False,
            mode=_OWNER_ONLY_MODE,
        )
        try:
            holder.acquire()
        except FileNotFoundError:
            self._ensure_session_dir(session_dir)
            holder.acquire()
        if isinstance(holder, filelock.SoftFileLock):
            holder.release()
            return None
        return holder

    def unregister(self, session: str, holder: filelock.BaseFileLock) -> None:
        """Releases a holder from ``register``, deleting its file; repeatable."""
        _delete_and_release(holder)
        self.cleanup_session(session)

    def cleanup_session(self, session: str) -> None:
        """Deletes unlocked holder files for ``session`` and removes its empty dir.

        Args:
          session: The session name.
        """
        self.labels(session)
        with contextlib.suppress(OSError):
            os.rmdir(self.session_dir(session))

    def labels(self, session: str) -> set[str]:
        """Returns the labels of the live holders of ``session``.

        A holder whose lock is free belongs to a process that is gone; probing
        it deletes its file. Other entries are left alone. Where only soft locks
        exist, no holder counts as live.

        Args:
          session: The session name.
        """
        session_dir = self.session_dir(session)
        try:
            names = os.listdir(session_dir)
        except OSError:
            return set()
        live = set()
        for name in names:
            match = _HOLDER_NAME.fullmatch(name)
            if not match:
                continue
            probe = filelock.FileLock(
                os.path.join(session_dir, name), timeout=0, mode=_OWNER_ONLY_MODE
            )
            try:
                probe.acquire()
            except filelock.Timeout:
                if not isinstance(probe, filelock.SoftFileLock):
                    live.add(match.group(1))
            except (OSError, NotImplementedError):
                continue
            else:
                _delete_and_release(probe)
        return live


class Settings(BaseModel):
    update_url: str = "https://pypi.org/pypi/google-colab-cli/json"
    notices_url: str = (
        "https://raw.githubusercontent.com/googlecolab/google-colab-cli/"
        "refs/tags/notices/notices.json"
    )
    last_check: Optional[datetime] = None
    enable_update_check: bool = True
    latest_version: Optional[str] = None
    update_notices: list[UpdateNotice] = Field(default_factory=list)
    use_public_api: bool = False
    public_api_supported: Optional[bool] = None
    tunnel_api_supported: Optional[bool] = None


_OWNER_ONLY_MODE = 0o600
_PRIVATE_DIR_MODE = 0o700


def private_opener(path: str, flags: int) -> int:
    """Opens `path` for `open(opener=...)` and returns its file descriptor.

    New files are created readable only by the owner.
    """
    return os.open(path, flags, _OWNER_ONLY_MODE)


def make_private(path: str, mode: int = _OWNER_ONLY_MODE) -> None:
    """Restricts an existing path to owner-only access, ignoring errors."""
    with contextlib.suppress(OSError):
        os.chmod(path, mode)


class _LockedFileStore:
    def __init__(self, path: str):
        self.path = path
        self.lock_path = "%s.lock" % self.path
        # ReadWriteLock gives us shared (concurrent) readers and exclusive
        # writers -- the cross-platform equivalent of fcntl LOCK_SH/LOCK_EX.
        # is_singleton=False keeps each store's lock independent: with the
        # default (True), two StateStore instances for the same path in one
        # process are merged into a single reentrant lock, whose reentrancy
        # guard then raises RuntimeError when two threads contend for the write
        # lock. We want them to actually serialize via the underlying file lock.
        self._rwlock = filelock.ReadWriteLock(self.lock_path, is_singleton=False)
        self._ensure_dir()
        make_private(self.path)

    def _ensure_dir(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)

    def _write_data(self, f: IO, data: str):
        f.seek(0)
        f.truncate()
        f.write(data)
        f.flush()
        os.fsync(f.fileno())

    @contextlib.contextmanager
    def _lock_shared(self) -> Iterator[Optional[IO]]:
        if not os.path.exists(self.path):
            yield None
            return
        with self._rwlock.read_lock():
            with open(self.path, "r") as f:
                yield f

    @contextlib.contextmanager
    def _lock_exclusive(self) -> Iterator[IO]:
        with self._rwlock.write_lock():
            with open(self.path, "a+", opener=private_opener) as f:
                yield f


class SettingsStore(_LockedFileStore):
    def __init__(self, path: Optional[str] = None):
        if not path:
            path = os.path.expanduser("~/.config/colab-cli/settings.json")
        super().__init__(path)

    def load(self) -> Settings:
        with self._lock_shared() as f:
            if f is None:
                return Settings()
            try:
                content = f.read()
                if not content or content.isspace():
                    return Settings()
                data = json.loads(content)
                return Settings.model_validate(data)
            except Exception:
                return Settings()

    def save(self, settings: Settings):
        with self._lock_exclusive() as f:
            self._write_data(f, settings.model_dump_json(indent=2))


class StateStore(_LockedFileStore):
    def __init__(self, path: Optional[str] = None):
        if not path:
            path = os.path.expanduser("~/.config/colab-cli/sessions.json")
        super().__init__(path)
        self.ssh_holders = SshHolders(
            os.path.join(os.path.dirname(self.path), "ssh-holders")
        )

    def _load_raw(self, f) -> Dict[str, SessionState]:
        try:
            f.seek(0)
            content = f.read()
            if not content or content.isspace():
                return {}
            data = json.loads(content)
            return {k: SessionState(**v) for k, v in data.items()}
        except Exception:
            return {}

    def _save_raw(self, f, sessions: Dict[str, SessionState]):
        content = json.dumps(
            {k: v.model_dump(mode="json") for k, v in sessions.items()}, indent=2
        )
        self._write_data(f, content)

    def add(self, state: SessionState):
        with self._lock_exclusive() as f:
            sessions = self._load_raw(f)
            sessions[state.name] = state
            self._save_raw(f, sessions)

    def get(self, name: str) -> Optional[SessionState]:
        with self._lock_shared() as f:
            if f is None:
                return None
            sessions = self._load_raw(f)
            return sessions.get(name)

    def remove(self, name: str):
        with self._lock_exclusive() as f:
            sessions = self._load_raw(f)
            if name in sessions:
                del sessions[name]
                self._save_raw(f, sessions)
        self.ssh_holders.cleanup_session(name)

    def list(self) -> Dict[str, SessionState]:
        with self._lock_shared() as f:
            if f is None:
                return {}
            return self._load_raw(f)
