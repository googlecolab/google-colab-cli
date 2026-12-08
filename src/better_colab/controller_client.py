"""Synchronous Unix-socket client and single-instance startup election."""

from __future__ import annotations

import contextlib
import select
import os
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import filelock

from better_colab.controller_protocol import (
    ProtocolError,
    encode_frame,
    recv_frame,
)
from better_colab.errors import BetterColabError, ExitCode, api_error
from better_colab.models import ErrorDetail
from better_colab.protocol import INTERNAL_PROTOCOL_VERSION
from better_colab.storage import ProfileSpec, StatePaths
from better_colab.process_identity import open_pidfd


class ControllerClient:
    """Blocking local RPC client with safe controller autostart."""

    _processes: dict[Path, subprocess.Popen] = {}
    _processes_lock = threading.Lock()

    def __init__(
        self,
        *,
        paths: StatePaths | None = None,
        startup_timeout: float = 5.0,
        connect_timeout: float = 1.0,
    ):
        self.paths = paths or StatePaths.discover()
        self.startup_timeout = startup_timeout
        self.connect_timeout = connect_timeout
        self._last_pid: int | None = None
        self._pidfd: int | None = None
        self._instance_id: str | None = None
        self._exit_verified = False

    def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        request_id = str(uuid.uuid4())
        frame = {
            "protocol_version": INTERNAL_PROTOCOL_VERSION,
            "request_id": request_id,
            "method": method,
            "params": params or {},
        }
        socket_timeout = self.connect_timeout if timeout is None else timeout
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(socket_timeout)
                connection.connect(str(self.paths.socket))
                connection.sendall(encode_frame(frame))
                response = recv_frame(connection)
        except (OSError, ProtocolError) as error:
            raise api_error(
                "CONTROLLER_NOT_RUNNING",
                "Better Colab controller is not reachable",
                exit_code=ExitCode.UNAVAILABLE,
                retryable=True,
                suggested_action="start_controller",
                details={"error": str(error)},
            ) from error

        if response.get("protocol_version") != INTERNAL_PROTOCOL_VERSION:
            raise api_error(
                "PROTOCOL_VERSION_MISMATCH",
                "Controller response uses an incompatible protocol",
                exit_code=ExitCode.CONFLICT,
                retryable=False,
                suggested_action="restart_controller_with_matching_cli",
            )
        if response.get("request_id") != request_id:
            raise api_error(
                "CONTROLLER_RESPONSE_MISMATCH",
                "Controller response request_id did not match",
                exit_code=ExitCode.CONFLICT,
                retryable=False,
                suggested_action="restart_controller",
            )
        if not response.get("ok"):
            raw_error = response.get("error") or {}
            raise BetterColabError(
                ErrorDetail(
                    code=str(raw_error.get("code") or "CONTROLLER_ERROR"),
                    message=str(
                        raw_error.get("message") or "Controller request failed"
                    ),
                    retryable=bool(raw_error.get("retryable", False)),
                    suggested_action=str(
                        raw_error.get("suggested_action") or "inspect_controller_status"
                    ),
                    details=raw_error.get("details"),
                ),
                ExitCode(response.get("exit_code", ExitCode.UNAVAILABLE)),
            )
        result = response.get("result")
        if not isinstance(result, dict):
            raise api_error(
                "CONTROLLER_RESPONSE_INVALID",
                "Controller result must be an object",
                exit_code=ExitCode.CONFLICT,
                retryable=False,
                suggested_action="restart_controller",
            )
        if "pid" in result:
            self._last_pid = int(result["pid"])
        return result

    def status(self) -> dict[str, Any]:
        return self.request("controller.status")

    def ensure_running(self) -> dict[str, Any]:
        try:
            return self.status()
        except BetterColabError as error:
            if error.error.code != "CONTROLLER_NOT_RUNNING":
                raise

        self.paths.ensure()
        election = filelock.FileLock(
            str(self.paths.startup_lock),
            mode=0o600,
        )
        try:
            election.acquire(timeout=self.startup_timeout)
        except filelock.Timeout as error:
            raise api_error(
                "CONTROLLER_START_TIMEOUT",
                "Timed out waiting for controller startup election",
                exit_code=ExitCode.UNAVAILABLE,
                retryable=True,
                suggested_action="retry_controller_start",
            ) from error
        try:
            self.paths.startup_lock.chmod(0o600)
            try:
                return self.status()
            except BetterColabError as error:
                if error.error.code != "CONTROLLER_NOT_RUNNING":
                    raise

            deadline = time.monotonic() + self.startup_timeout
            if self._lifetime_lock_held():
                return self._wait_for_start(deadline)

            # The election winner is the only process allowed to unlink these
            # stale endpoints, and only after proving no lifetime owner exists.
            self.paths.socket.unlink(missing_ok=True)
            self.paths.pid_file.unlink(missing_ok=True)
            self._spawn_controller()
            return self._wait_for_start(deadline)
        finally:
            election.release()

    def _lifetime_lock_held(self) -> bool:
        probe = filelock.FileLock(
            str(self.paths.lifetime_lock),
            mode=0o600,
        )
        try:
            probe.acquire(timeout=0)
        except filelock.Timeout:
            return True
        else:
            probe.release()
            return False

    def _spawn_controller(self) -> None:
        descriptor = os.open(
            self.paths.log_file,
            os.O_CREAT | os.O_APPEND | os.O_WRONLY,
            0o600,
        )
        log = os.fdopen(descriptor, "ab", buffering=0)
        command = [
            sys.executable,
            "-m",
            "better_colab.controller",
            "serve",
            "--state-dir",
            str(self.paths.state_dir),
            "--runtime-dir",
            str(self.paths.runtime_dir),
        ]
        try:
            process = subprocess.Popen(  # noqa: S603
                command,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=(sys.platform != "win32"),
                close_fds=True,
            )
        finally:
            log.close()
        self.paths.log_file.chmod(0o600)
        with self._processes_lock:
            self._processes[self.paths.socket] = process

    def _wait_for_start(self, deadline: float) -> dict[str, Any]:
        last_error: BetterColabError | None = None
        while time.monotonic() < deadline:
            try:
                return self.status()
            except BetterColabError as error:
                if error.error.code != "CONTROLLER_NOT_RUNNING":
                    raise
                last_error = error
            time.sleep(0.01)
        raise api_error(
            "CONTROLLER_START_TIMEOUT",
            "Controller did not become ready before the startup deadline",
            exit_code=ExitCode.UNAVAILABLE,
            retryable=True,
            suggested_action="inspect_controller_log",
            details=(
                {"last_error": last_error.error.message}
                if last_error is not None
                else None
            ),
        )

    @staticmethod
    def _profile_params(profile: ProfileSpec) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "config_path": str(profile.config_path),
            "auth_provider": profile.auth_provider,
            "oauth_config_path": str(profile.oauth_config_path),
        }
        if profile.token_path is not None:
            payload["token_path"] = str(profile.token_path)
        return {"profile": payload}

    def ensure_profile(self, profile: ProfileSpec) -> dict[str, Any]:
        self.ensure_running()
        return self.request("profile.ensure", self._profile_params(profile))

    def list_profile_sessions(
        self,
        profile: ProfileSpec,
    ) -> list[dict[str, Any]]:
        self.ensure_running()
        result = self.request("profile.sessions", self._profile_params(profile))
        return result["sessions"]

    def session_status(
        self,
        *,
        profile: ProfileSpec,
        name: str,
    ) -> dict[str, Any]:
        self.ensure_running()
        params = self._profile_params(profile)
        params["name"] = name
        return self.request("session.status", params)

    def session_probe(
        self,
        *,
        profile: ProfileSpec,
        name: str,
        timeout: float,
    ) -> dict[str, Any]:
        self.ensure_running()
        params = self._profile_params(profile)
        params.update({"name": name, "timeout": timeout})
        return self.request(
            "session.probe",
            params,
            timeout=max(self.connect_timeout, timeout + 1),
        )

    def acquire_session_lease(
        self,
        *,
        profile: ProfileSpec,
        name: str,
    ) -> dict[str, Any]:
        self.ensure_running()
        params = self._profile_params(profile)
        params["name"] = name
        return self.request(
            "session.lease.acquire",
            params,
            timeout=max(self.connect_timeout, 6),
        )

    def release_session_lease(
        self,
        *,
        profile: ProfileSpec,
        name: str,
        lease_id: str,
        reconnect: bool,
    ) -> dict[str, Any]:
        params = self._profile_params(profile)
        params.update(
            {
                "name": name,
                "lease_id": lease_id,
                "reconnect": reconnect,
            }
        )
        return self.request(
            "session.lease.release",
            params,
            timeout=max(self.connect_timeout, 12),
        )

    def start_execution(
        self,
        *,
        profile: ProfileSpec,
        execution_id: str,
        session: str,
        source: str,
        provenance: dict[str, Any],
        idempotency_key: str | None,
        execution_timeout: float | None,
        secret_names: list[str] | None = None,
        secrets: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        self.ensure_running()
        params = self._profile_params(profile)
        params.update(
            {
                "execution_id": execution_id,
                "session": session,
                "source": source,
                "provenance": provenance,
                "idempotency_key": idempotency_key,
                "execution_timeout": execution_timeout,
            }
        )
        if secret_names:
            params["secret_names"] = list(secret_names)
        if secrets:
            params["secrets"] = dict(secrets)
        return self.request("execution.start", params)

    def start_batch(
        self,
        *,
        profile: ProfileSpec,
        batch_id: str,
        session: str,
        members: list[dict[str, Any]],
        continue_on_error: bool,
    ) -> dict[str, Any]:
        self.ensure_running()
        params = self._profile_params(profile)
        params.update(
            {
                "batch_id": batch_id,
                "session": session,
                "members": members,
                "continue_on_error": continue_on_error,
            }
        )
        return self.request("execution.batch.start", params)

    def batch_status(
        self,
        *,
        profile: ProfileSpec,
        batch_id: str,
    ) -> dict[str, Any]:
        self.ensure_running()
        params = self._profile_params(profile)
        params["batch_id"] = batch_id
        return self.request("execution.batch.status", params)

    def wait_batch(
        self,
        *,
        profile: ProfileSpec,
        batch_id: str,
        timeout: float | None,
    ) -> dict[str, Any]:
        self.ensure_running()
        params = self._profile_params(profile)
        params.update({"batch_id": batch_id, "timeout": timeout})
        socket_timeout = (
            max(self.connect_timeout, timeout + 1)
            if timeout is not None
            else max(self.connect_timeout, 3601)
        )
        return self.request(
            "execution.batch.wait",
            params,
            timeout=socket_timeout,
        )

    def cancel_batch(
        self,
        *,
        profile: ProfileSpec,
        batch_id: str,
    ) -> dict[str, Any]:
        self.ensure_running()
        params = self._profile_params(profile)
        params["batch_id"] = batch_id
        return self.request("execution.batch.cancel", params)

    def execution_status(
        self,
        *,
        profile: ProfileSpec,
        execution_id: str,
        include: list[str] | None = None,
    ) -> dict[str, Any]:
        self.ensure_running()
        params = self._profile_params(profile)
        params.update(
            {
                "execution_id": execution_id,
                "include": include or [],
            }
        )
        return self.request("execution.status", params)

    def wait_execution(
        self,
        *,
        profile: ProfileSpec,
        execution_id: str,
        timeout: float | None,
        cursor: str | None,
        max_bytes: int,
    ) -> dict[str, Any]:
        self.ensure_running()
        params = self._profile_params(profile)
        params.update(
            {
                "execution_id": execution_id,
                "timeout": timeout,
                "cursor": cursor,
                "max_bytes": max_bytes,
            }
        )
        # An indefinite public wait is implemented in bounded one-hour socket
        # leases by the server/client pair, so a lost controller remains
        # observable instead of looking like a permanently blocked syscall.
        socket_timeout = (
            max(self.connect_timeout, timeout + 1)
            if timeout is not None
            else max(self.connect_timeout, 3601)
        )
        return self.request("execution.wait", params, timeout=socket_timeout)

    def execution_output(
        self,
        *,
        profile: ProfileSpec,
        execution_id: str,
        cursor: str | None,
        max_bytes: int,
    ) -> dict[str, Any]:
        self.ensure_running()
        params = self._profile_params(profile)
        params.update(
            {
                "execution_id": execution_id,
                "cursor": cursor,
                "max_bytes": max_bytes,
            }
        )
        return self.request("execution.output", params)

    def cancel_execution(
        self,
        *,
        profile: ProfileSpec,
        execution_id: str,
    ) -> dict[str, Any]:
        self.ensure_running()
        params = self._profile_params(profile)
        params["execution_id"] = execution_id
        return self.request("execution.cancel", params)

    def list_executions(
        self,
        *,
        profile: ProfileSpec,
        session: str | None,
        cursor: str | None,
        limit: int,
    ) -> dict[str, Any]:
        self.ensure_running()
        params = self._profile_params(profile)
        params.update(
            {
                "session": session,
                "cursor": cursor,
                "limit": limit,
            }
        )
        return self.request("execution.list", params)

    def wait_condition(
        self,
        *,
        topic: str,
        after_revision: int,
        timeout: float | None,
    ) -> dict[str, Any]:
        self.ensure_running()
        socket_timeout = (
            max(self.connect_timeout, timeout + 1)
            if timeout is not None
            else max(self.connect_timeout, 3600)
        )
        return self.request(
            "condition.wait",
            {
                "topic": topic,
                "after_revision": after_revision,
                "timeout": timeout,
            },
            timeout=socket_timeout,
        )

    def notify_condition(
        self,
        *,
        topic: str,
        payload: Any,
    ) -> dict[str, Any]:
        self.ensure_running()
        return self.request(
            "condition.notify",
            {"topic": topic, "payload": payload},
        )

    def stop(self, *, force: bool = False) -> dict[str, Any]:
        status = self.status()
        self._last_pid = status["pid"]
        self._instance_id = status["instance_id"]
        self._pidfd = open_pidfd(self._last_pid)
        if self._pidfd is not None:
            verified = self.status()
            if verified["instance_id"] != self._instance_id:
                os.close(self._pidfd)
                self._pidfd = None
                raise api_error(
                    "CONTROLLER_INSTANCE_CHANGED",
                    "Controller changed before shutdown",
                    exit_code=ExitCode.CONFLICT,
                    retryable=False,
                    suggested_action="inspect_controller_status",
                )
        try:
            return self.request(
                "controller.stop",
                {"force": force, "instance_id": self._instance_id},
                timeout=6,
            )
        except BetterColabError as error:
            if error.error.code == "CONTROLLER_NOT_RUNNING" and self._pidfd is not None:
                self.wait_until_stopped(timeout=6)
                return {"stopping": True, "forced": force, "affected": []}
            if self._pidfd is not None:
                os.close(self._pidfd)
                self._pidfd = None
            raise

    def wait_until_stopped(self, *, timeout: float) -> None:
        if self._exit_verified:
            return
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._pidfd is not None:
                if select.select([self._pidfd], [], [], 0)[0]:
                    os.close(self._pidfd)
                    self._pidfd = None
                    self._exit_verified = True
                    self._reap_spawned_process()
                    return
            elif self._last_pid is not None:
                try:
                    os.kill(self._last_pid, 0)
                except ProcessLookupError:
                    self._reap_spawned_process()
                    return
            time.sleep(0.01)
        raise api_error(
            "CONTROLLER_STOP_TIMEOUT",
            "Controller did not stop before the deadline",
            exit_code=ExitCode.UNAVAILABLE,
            retryable=True,
            suggested_action="inspect_controller_log",
        )

    def _reap_spawned_process(self) -> None:
        with self._processes_lock:
            process = self._processes.pop(self.paths.socket, None)
        if process is not None:
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=1)
