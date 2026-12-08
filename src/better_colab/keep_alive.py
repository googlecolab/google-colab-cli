"""Controller-owned keep-alive timers and legacy detached scheduler."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
from dataclasses import dataclass
from datetime import datetime, UTC
import logging
import math
import os
from pathlib import Path
import signal
import threading
import time
from typing import Any
from collections.abc import Callable

from colab_cli.utils import get_status_code

from better_colab.controller_client import ControllerClient
from better_colab.errors import BetterColabError
from better_colab.storage import ProfileSpec, StatePaths


DEFAULT_KEEP_ALIVE_INTERVAL_SECONDS = 60.0
MAX_KEEP_ALIVE_IDLE_SECONDS = 24 * 3600.0
MAX_TRANSIENT_BACKOFF_SECONDS = 300.0
MAX_CONSECUTIVE_4XX = 2

logger = logging.getLogger(__name__)


def _timestamp() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _configured_interval(interval_seconds: float | None) -> float:
    if interval_seconds is not None:
        value = float(interval_seconds)
        if math.isfinite(value) and value > 0:
            return value
        return DEFAULT_KEEP_ALIVE_INTERVAL_SECONDS
    raw = os.environ.get("BETTER_COLAB_KEEP_ALIVE_INTERVAL")
    if raw:
        try:
            parsed = float(raw)
        except ValueError:
            parsed = 0.0
        if math.isfinite(parsed) and parsed > 0:
            return max(1.0, parsed)
    return DEFAULT_KEEP_ALIVE_INTERVAL_SECONDS


def _classify_error(error: Exception) -> tuple[bool, str]:
    """Return (is_fatal_4xx, sanitized_label) without exposing credentials."""
    if isinstance(error, BetterColabError):
        code = error.error.code
        return code == "AUTHORIZATION_REQUIRED", code
    status = get_status_code(error)
    if isinstance(status, int):
        return 400 <= status < 500, f"HTTP_{status}"
    return False, type(error).__name__


@dataclass
class _KeepAliveEntry:
    profile: ProfileSpec
    name: str
    endpoint: str
    generation: str
    interval_seconds: float
    last_activity_monotonic: float
    active: bool = True
    last_ping_at: str | None = None
    last_error: str | None = None
    consecutive_4xx: int = 0
    consecutive_errors: int = 0
    task: asyncio.Task[None] | None = None


class KeepAliveManager:
    """In-process asyncio timer registry owned by the controller."""

    def __init__(
        self,
        *,
        loop: asyncio.AbstractEventLoop,
        verify_session: Callable[[ProfileSpec, str, str, str], bool],
        ping: Callable[[ProfileSpec, str], Any],
        refresh_token: Callable[[ProfileSpec, str], Any] | None = None,
        interval_seconds: float | None = None,
        max_idle_seconds: float = MAX_KEEP_ALIVE_IDLE_SECONDS,
    ):
        self._loop = loop
        self._verify_session = verify_session
        self._ping = ping
        self._refresh_token = refresh_token
        self.interval_seconds = _configured_interval(interval_seconds)
        self.max_idle_seconds = float(max_idle_seconds)
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, str], _KeepAliveEntry] = {}
        self._closed = False

    @staticmethod
    def _key(profile: ProfileSpec, name: str) -> tuple[str, str]:
        return (profile.profile_id, name)

    @property
    def active_count(self) -> int:
        with self._lock:
            return sum(1 for entry in self._entries.values() if entry.active)

    def ensure(
        self,
        profile: ProfileSpec,
        name: str,
        endpoint: str,
        generation: str,
        *,
        last_ping_at: str | None = None,
    ) -> None:
        key = self._key(profile, name)
        old_task: asyncio.Task[None] | None = None
        new_entry: _KeepAliveEntry | None = None
        now = time.monotonic()

        with self._lock:
            if self._closed:
                return
            existing = self._entries.get(key)
            if (
                existing is not None
                and existing.active
                and existing.endpoint == endpoint
                and existing.generation == generation
            ):
                existing.last_activity_monotonic = now
                if last_ping_at is not None:
                    existing.last_ping_at = last_ping_at
                return
            if existing is not None:
                existing.active = False
                old_task = existing.task
            new_entry = _KeepAliveEntry(
                profile=profile,
                name=name,
                endpoint=endpoint,
                generation=generation,
                interval_seconds=self.interval_seconds,
                last_activity_monotonic=now,
                active=True,
                last_ping_at=last_ping_at,
            )
            self._entries[key] = new_entry

        with contextlib.suppress(RuntimeError):
            self._loop.call_soon_threadsafe(
                self._activate_entry, key, new_entry, old_task
            )

    def _activate_entry(
        self,
        key: tuple[str, str],
        entry: _KeepAliveEntry,
        old_task: asyncio.Task[None] | None,
    ) -> None:
        if old_task is not None and not old_task.done():
            old_task.cancel()
        with self._lock:
            if (
                self._closed
                or self._entries.get(key) is not entry
                or not entry.active
            ):
                return
            entry.task = self._loop.create_task(self._run_timer(key, entry))

    def touch(self, profile: ProfileSpec, name: str) -> None:
        key = self._key(profile, name)
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and entry.active:
                entry.last_activity_monotonic = time.monotonic()

    def cancel(self, profile: ProfileSpec, name: str) -> None:
        key = self._key(profile, name)
        with self._lock:
            entry = self._entries.pop(key, None)
            if entry is None:
                return
            entry.active = False
            task = entry.task
        if task is not None:
            with contextlib.suppress(RuntimeError):
                self._loop.call_soon_threadsafe(task.cancel)

    def snapshot(self, profile: ProfileSpec, name: str) -> dict[str, Any] | None:
        key = self._key(profile, name)
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            return {
                "keep_alive_active": entry.active,
                "keep_alive_interval_seconds": entry.interval_seconds,
                "keep_alive_last_at": entry.last_ping_at,
                "keep_alive_error": entry.last_error,
            }

    def _entry_is_current(self, key: tuple[str, str], entry: _KeepAliveEntry) -> bool:
        with self._lock:
            return (
                not self._closed
                and self._entries.get(key) is entry
                and entry.active
            )

    def _next_delay(self, entry: _KeepAliveEntry) -> float:
        with self._lock:
            if entry.consecutive_errors <= 0:
                return entry.interval_seconds
            multiplier = 2 ** min(entry.consecutive_errors - 1, 3)
            return min(
                entry.interval_seconds * multiplier,
                MAX_TRANSIENT_BACKOFF_SECONDS,
            )

    async def _run_timer(self, key: tuple[str, str], entry: _KeepAliveEntry) -> None:
        try:
            while self._entry_is_current(key, entry):
                await asyncio.sleep(self._next_delay(entry))
                with self._lock:
                    if (
                        self._closed
                        or self._entries.get(key) is not entry
                        or not entry.active
                    ):
                        return
                    if (
                        time.monotonic() - entry.last_activity_monotonic
                        >= self.max_idle_seconds
                    ):
                        entry.active = False
                        entry.last_error = "MAX_DURATION_REACHED"
                        return
                    profile = entry.profile
                    name = entry.name
                    endpoint = entry.endpoint
                    generation = entry.generation

                try:
                    still_valid = await asyncio.to_thread(
                        self._verify_session,
                        profile,
                        name,
                        endpoint,
                        generation,
                    )
                except Exception as error:
                    is_fatal, label = _classify_error(error)
                    self._record_failure(key, entry, is_fatal=is_fatal, label=label)
                    continue

                if not still_valid:
                    with self._lock:
                        if self._entries.get(key) is entry:
                            entry.active = False
                    return

                try:
                    await asyncio.to_thread(self._ping, profile, endpoint)
                except Exception as error:
                    is_fatal, label = _classify_error(error)
                    if not self._record_failure(
                        key, entry, is_fatal=is_fatal, label=label
                    ):
                        return
                    continue

                with self._lock:
                    if self._entries.get(key) is entry and entry.active:
                        entry.last_ping_at = _timestamp()
                        entry.last_error = None
                        entry.consecutive_4xx = 0
                        entry.consecutive_errors = 0

                if self._refresh_token is not None:
                    try:
                        await asyncio.to_thread(self._refresh_token, profile, name)
                    except Exception as error:
                        _is_fatal, label = _classify_error(error)
                        logger.warning(
                            "Keep-alive token refresh failed for %s: %s",
                            name,
                            label,
                        )
        except asyncio.CancelledError:
            return

    def _record_failure(
        self,
        key: tuple[str, str],
        entry: _KeepAliveEntry,
        *,
        is_fatal: bool,
        label: str,
    ) -> bool:
        logger.warning("Keep-alive ping failed for %s: %s", entry.name, label)
        with self._lock:
            if self._entries.get(key) is not entry or not entry.active:
                return False
            entry.last_error = label
            entry.consecutive_errors += 1
            if is_fatal:
                entry.consecutive_4xx += 1
                if entry.consecutive_4xx >= MAX_CONSECUTIVE_4XX:
                    entry.active = False
                    return False
            else:
                entry.consecutive_4xx = 0
            return True

    async def close(self) -> None:
        with self._lock:
            self._closed = True
            tasks = [
                entry.task
                for entry in self._entries.values()
                if entry.task is not None
            ]
            for entry in self._entries.values():
                entry.active = False
            self._entries.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    asyncio.gather(*tasks, return_exceptions=True),
                    timeout=1.0,
                )


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="better-colab-keep-alive")
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--runtime-dir", required=True)
    parser.add_argument("--config", required=True)
    parser.add_argument("--auth", choices=("oauth2", "adc"), required=True)
    parser.add_argument("--oauth-config", required=True)
    parser.add_argument("--session", required=True)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--generation", required=True)
    parser.add_argument("--interval", type=float, default=60)
    return parser.parse_args(argv)


def run(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    paths = StatePaths(
        state_dir=Path(args.state_dir),
        runtime_dir=Path(args.runtime_dir),
    )
    profile = ProfileSpec.from_values(
        config_path=args.config,
        auth_provider=args.auth,
        oauth_config_path=args.oauth_config,
    )
    stop = threading.Event()
    for signal_name in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signal_name, lambda *_args: stop.set())
    client = ControllerClient(paths=paths)
    failures = 0
    while not stop.is_set():
        try:
            params = client._profile_params(profile)
            params.update(
                name=args.session, endpoint=args.endpoint, generation=args.generation
            )
            # Intentionally no autostart or SQLite fallback.
            result = client.request("session.keep_alive", params, timeout=20)
            if not result["continue"]:
                return 0
            failures = 0
        except Exception:
            failures += 1
            if failures >= 3:
                return 1
        stop.wait(max(1, args.interval))
    return 0


def main() -> None:
    raise SystemExit(run())


if __name__ == "__main__":
    main()
