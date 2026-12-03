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
import errno
import json
import os
import shlex
import stat
from collections.abc import Iterator, Mapping
from datetime import datetime
from typing import Dict, IO, Optional, Tuple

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
    attached: bool = False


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


_DEFAULT_CONFIG_DIR = "~/.config/colab-cli"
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


def shown(value: str, placeholder: str = "<name>") -> str:
    """Returns a store value for a message, or `placeholder` if unprintable.

    A hand-edited store file can hold names with escape sequences that would
    rewrite the terminal; dropping those characters could name another
    session.

    Args:
      value: A session name or endpoint read from the store.
      placeholder: What to show instead of a `value` that is not printable.
    """
    return value if value.isprintable() else placeholder


def hidden_note(*values: str) -> str:
    """Returns the note for a message that hides any of `values`, or ""."""
    if all(value.isprintable() for value in values):
        return ""
    return " A value in angle brackets has characters that cannot be shown."


def cli_command(verb: str, name: str, option: str = "-s") -> str:
    """Returns a `colab VERB OPTION NAME` hint with the name shell-quoted.

    A name that is not printable becomes `<name>`, or `<endpoint>` for
    --attach, so the hint names no session; the message adds `hidden_note`.

    Args:
      verb: The `colab` subcommand, with any options that go before OPTION.
      name: The session name or endpoint that OPTION takes.
      option: The option that takes `name`.
    """
    if not name.isprintable():
        placeholder = "<endpoint>" if option == "--attach" else "<name>"
        return f"`colab {verb} {option} {placeholder}`"
    return f"`colab {verb} {option} {shlex.quote(name)}`"


class StoreError(Exception):
    """A session store problem that the CLI reports as an error message."""


class StoreFileError(StoreError):
    """A store file is unsafe to use, unreadable or damaged."""

    def __init__(self, path: str, reason: str):
        super().__init__(f"Refusing to use '{path}': {reason}. Fix or remove it.")


def _check_store_file(path: str, fd: int | None = None) -> None:
    """Fails on POSIX unless `path` is a regular file of this user (0600)."""
    if os.name != "posix":
        return
    info = os.fstat(fd) if fd is not None else os.lstat(path)
    if stat.S_ISLNK(info.st_mode):
        raise StoreFileError(path, "it is a symbolic link")
    if not stat.S_ISREG(info.st_mode):
        raise StoreFileError(path, "it is not a regular file")
    if info.st_uid != os.getuid():
        raise StoreFileError(path, "it belongs to another user")
    if stat.S_IMODE(info.st_mode) != _OWNER_ONLY_MODE:
        try:
            os.chmod(fd if fd is not None else path, _OWNER_ONLY_MODE)
        except OSError as e:
            raise StoreFileError(path, "it cannot be made private") from e


_STORE_OPEN_FLAGS = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)


def _store_opener(path: str, flags: int) -> int:
    return private_opener(path, flags | _STORE_OPEN_FLAGS)


def _open_error(path: str, e: OSError) -> StoreFileError:
    if e.errno == errno.ELOOP:
        return StoreFileError(path, "it is a symbolic link")
    with contextlib.suppress(OSError):
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return StoreFileError(path, "it is not a regular file")
    return StoreFileError(path, e.strerror or "it cannot be opened")


class _LockedFileStore:
    _refuses_unsafe_files = True

    def __init__(self, path: str):
        self.path = path
        self.lock_path = "%s.lock" % self.path
        for existing in (self.path, self.lock_path):
            if self._refuses_unsafe_files and os.path.lexists(existing):
                _check_store_file(existing)
        self._ensure_dir()
        # ReadWriteLock gives us shared (concurrent) readers and exclusive
        # writers -- the cross-platform equivalent of fcntl LOCK_SH/LOCK_EX.
        # is_singleton=False keeps each store's lock independent: with the
        # default (True), two StateStore instances for the same path in one
        # process are merged into a single reentrant lock, whose reentrancy
        # guard then raises RuntimeError when two threads contend for the write
        # lock. We want them to actually serialize via the underlying file lock.
        self._rwlock = filelock.ReadWriteLock(self.lock_path, is_singleton=False)
        if not self._refuses_unsafe_files:
            make_private(self.path)

    def _ensure_dir(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)

    def _write_data(self, f: IO, data: str):
        f.seek(0)
        f.truncate()
        f.write(data)
        f.flush()
        os.fsync(f.fileno())

    def _open(self, mode: str) -> IO:
        if not self._refuses_unsafe_files:
            return open(self.path, mode, opener=private_opener)
        try:
            f = open(self.path, mode, opener=_store_opener)
        except OSError as e:
            raise _open_error(self.path, e) from e
        try:
            _check_store_file(self.path, f.fileno())
        except StoreFileError:
            f.close()
            raise
        return f

    @contextlib.contextmanager
    def _locked(self, lock) -> Iterator[None]:
        if self._refuses_unsafe_files and os.path.lexists(self.lock_path):
            _check_store_file(self.lock_path)
        with contextlib.ExitStack() as stack:
            try:
                stack.enter_context(lock)
            except OSError as e:
                raise _open_error(self.lock_path, e) from e
            yield

    @contextlib.contextmanager
    def _lock_shared(self) -> Iterator[Optional[IO]]:
        exists = os.path.lexists if self._refuses_unsafe_files else os.path.exists
        if not exists(self.path):
            yield None
            return
        with self._locked(self._rwlock.read_lock()):
            with self._open("r") as f:
                yield f

    @contextlib.contextmanager
    def _lock_exclusive(self) -> Iterator[IO]:
        with self._locked(self._rwlock.write_lock()):
            with self._open("a+") as f:
                yield f


class SettingsStore(_LockedFileStore):
    _refuses_unsafe_files = False

    def __init__(self, path: Optional[str] = None):
        if not path:
            path = os.path.expanduser(
                os.path.join(_DEFAULT_CONFIG_DIR, "settings.json")
            )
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
            path = os.path.expanduser(
                os.path.join(_DEFAULT_CONFIG_DIR, "sessions.json")
            )
        super().__init__(path)

    def _load_raw(self, f) -> Dict[str, SessionState]:
        try:
            f.seek(0)
            content = f.read()
            if not content or content.isspace():
                return {}
            data = json.loads(content)
            return {k: SessionState(**v) for k, v in data.items()}
        except Exception as e:
            raise StoreFileError(self.path, "it is damaged") from e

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

    def remove(self, name: str, *, attached: bool | None = None) -> None:
        """Removes session ``name`` if its ``attached`` flag matches.

        Args:
          name: Store key for the session record to remove.
          attached: When not None, only remove the record if its ``attached``
            flag matches this boolean value.

        Raises:
          StoreFileError: If the store file is unsafe, unreadable, or damaged.
        """
        if not os.path.lexists(self.path):
            return
        with self._lock_exclusive() as f:
            sessions = self._load_raw(f)
            current = sessions.get(name)
            if current is not None and (
                attached is None or (current.attached is True) == attached
            ):
                del sessions[name]
                self._save_raw(f, sessions)

    def update_matching(self, name: str, state: SessionState) -> None:
        """Saves ``state`` under ``name`` when endpoint and attached match.

        Args:
          name: Store key for the session record.
          state: Updated ``SessionState`` to persist.

        Raises:
          StoreFileError: If the store file is unsafe, unreadable, or damaged.
        """
        if not os.path.lexists(self.path):
            return
        with self._lock_exclusive() as f:
            sessions = self._load_raw(f)
            cur = sessions.get(name)
            if cur and (cur.endpoint, cur.attached) == (state.endpoint, state.attached):
                sessions[name] = state
                self._save_raw(f, sessions)

    def list(self) -> Dict[str, SessionState]:
        with self._lock_shared() as f:
            if f is None:
                return {}
            return self._load_raw(f)

    def attached_name_for_endpoint(self, endpoint: str) -> str | None:
        """Returns the attached session key using ``endpoint``, if any.

        Args:
          endpoint: Colab runtime endpoint identifier.

        Returns:
          The stored attached session key matching ``endpoint``, or None.
        """
        for key, session in self.list().items():
            if session.attached and session.endpoint == endpoint:
                return key
        return None

    def is_attached_endpoint(self, endpoint: str) -> bool:
        """Returns whether any attached session in the store uses ``endpoint``.

        Args:
          endpoint: Colab runtime endpoint identifier.

        Returns:
          True if at least one stored session has ``attached=True`` and
          matches ``endpoint``, False otherwise.
        """
        return self.attached_name_for_endpoint(endpoint) is not None

    def check_attach(self, endpoint: str) -> str:
        """Validates ``endpoint`` against the store and returns its name.

        Args:
          endpoint: Colab runtime endpoint identifier to attach.

        Returns:
          The local session name to use for ``endpoint``.

        Raises:
          AttachConflictError: If ``endpoint`` clashes with a stored CLI or
            attached session.
          StoreFileError: If the store file is unsafe, unreadable, or damaged.
        """
        return attached_target(self.list(), endpoint)[1]

    def save_attached(self, record: SessionState) -> SessionState:
        """Re-checks clashes and saves ``record`` under the store lock.

        Args:
          record: Attached ``SessionState`` to persist.

        Returns:
          The persisted ``SessionState`` with its resolved name and
          ``attached=True``.

        Raises:
          AttachConflictError: If ``record.endpoint`` clashes with a stored
            CLI or attached session.
          StoreFileError: If the store file is unsafe, unreadable, or damaged.
        """
        with self._lock_exclusive() as f:
            sessions = self._load_raw(f)
            key, name = attached_target(sessions, record.endpoint)
            saved = record.model_copy(update={"name": name, "attached": True})
            sessions[key] = saved
            self._save_raw(f, sessions)
        return saved


class AttachConflictError(StoreError):
    """An attached record would clash with a stored session."""


def attached_target(
    sessions: Mapping[str, SessionState], endpoint: str
) -> tuple[str, str]:
    """Returns ``(store_key, record_name)`` to save ``endpoint`` under.

    Args:
      sessions: Existing session records keyed by store key.
      endpoint: Colab runtime endpoint identifier to attach.

    Returns:
      A ``(store_key, record_name)`` tuple preserving any existing attached key
      and name for ``endpoint`` or defaulting to ``(endpoint, endpoint)``.

    Raises:
      AttachConflictError: If a CLI session already uses ``endpoint`` or the
        target key/name, or another attached session already uses ``endpoint``
        as its key or name.
    """
    known = [
        (k, s.name)
        for k, s in sessions.items()
        if s.attached is True and s.endpoint == endpoint
    ]
    key, name = known[0] if known else (endpoint, endpoint)
    reserved = {endpoint, key, name}
    for k, s in sessions.items():
        if s.attached is not True and (
            s.endpoint == endpoint or k in reserved or s.name in reserved
        ):
            raise AttachConflictError(
                f"'{shown(endpoint, '<endpoint>')}' is in use by the CLI session"
                f" '{shown(k)}'; connect to it with"
                f" {cli_command('ssh', k)}.{hidden_note(endpoint, k)}"
            )
    if not known:
        for k, s in sessions.items():
            if s.attached is True and endpoint in (k, s.name):
                raise AttachConflictError(
                    f"'{shown(endpoint)}' is already an attached session for"
                    f" another runtime; forget it with {cli_command('stop', k)},"
                    f" then attach again.{hidden_note(endpoint, k)}"
                )
    return key, name
