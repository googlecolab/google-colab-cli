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

import contextlib
import json
import logging
import os
import uuid
from datetime import datetime
from typing import Dict, Optional, Tuple, Iterator, IO

import filelock
from pydantic import BaseModel, ConfigDict, Field

logger = logging.getLogger(__name__)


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


def private_opener(path: str, flags: int) -> int:
    """Opens `path` for `open(opener=...)` and returns its file descriptor.

    New files are created readable only by the owner.
    """
    return os.open(path, flags, _OWNER_ONLY_MODE)


def make_private(path: str) -> None:
    """Restricts an existing file to owner-only access, ignoring errors."""
    with contextlib.suppress(OSError):
        os.chmod(path, _OWNER_ONLY_MODE)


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

    def _write_atomic(self, data: str):
        parent = os.path.dirname(os.path.abspath(self.path)) or "."
        os.makedirs(parent, exist_ok=True)
        tmp_path = os.path.join(
            parent, f".{os.path.basename(self.path)}.{uuid.uuid4().hex}.tmp"
        )
        fd = os.open(
            tmp_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            _OWNER_ONLY_MODE,
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, self.path)
            tmp_path = None
        finally:
            if tmp_path is not None:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_path)

    @contextlib.contextmanager
    def _lock_shared(self) -> Iterator[Optional[IO]]:
        if not os.path.exists(self.path):
            yield None
            return
        with self._rwlock.read_lock():
            if not os.path.exists(self.path):
                yield None
                return
            with open(self.path, "r", encoding="utf-8") as f:
                yield f

    @contextlib.contextmanager
    def _lock_exclusive(self) -> Iterator[None]:
        with self._rwlock.write_lock():
            yield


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
        with self._lock_exclusive():
            self._write_atomic(settings.model_dump_json(indent=2))


class StateStore(_LockedFileStore):
    def __init__(self, path: Optional[str] = None):
        if not path:
            path = os.path.expanduser("~/.config/colab-cli/sessions.json")
        super().__init__(path)

    def _parse_sessions(self, content: str) -> Dict[str, SessionState]:
        if not content or content.isspace():
            return {}
        try:
            data = json.loads(content)
        except Exception:
            return {}
        if not isinstance(data, dict):
            return {}
        sessions: Dict[str, SessionState] = {}
        for k, v in data.items():
            try:
                sessions[k] = SessionState(**v)
            except Exception as e:
                logger.warning(
                    "Skipping corrupt session entry %r in %s: %s", k, self.path, e
                )
        return sessions

    def _load_raw(self, f) -> Dict[str, SessionState]:
        try:
            f.seek(0)
            return self._parse_sessions(f.read())
        except Exception:
            return {}

    def _read_current(self) -> Dict[str, SessionState]:
        if not os.path.exists(self.path):
            return {}
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                return self._parse_sessions(f.read())
        except Exception:
            return {}

    def _save_sessions(self, sessions: Dict[str, SessionState]):
        content = json.dumps(
            {k: v.model_dump(mode="json") for k, v in sessions.items()}, indent=2
        )
        self._write_atomic(content)

    def add(self, state: SessionState):
        with self._lock_exclusive():
            sessions = self._read_current()
            sessions[state.name] = state
            self._save_sessions(sessions)

    def get(self, name: str) -> Optional[SessionState]:
        with self._lock_shared() as f:
            if f is None:
                return None
            sessions = self._load_raw(f)
            return sessions.get(name)

    def remove(self, name: str):
        with self._lock_exclusive():
            sessions = self._read_current()
            if name in sessions:
                del sessions[name]
                self._save_sessions(sessions)

    def list(self) -> Dict[str, SessionState]:
        with self._lock_shared() as f:
            if f is None:
                return {}
            return self._load_raw(f)
