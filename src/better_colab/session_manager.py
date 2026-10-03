"""Controller-only session lifecycle operations; network I/O never holds SQLite locks."""

from __future__ import annotations

import uuid
import contextlib
from typing import Any

from better_colab.client import BetterColabClient
from better_colab.errors import ExitCode, api_error
from better_colab.models import SessionListResult, SessionStopResult
from better_colab.storage import DurableStore


class SessionManager:
    def __init__(self, store: DurableStore, coordinator, *, lifecycle=None):
        self.store = store
        self.paths, self.profile = store.paths, store.profile
        self.coordinator = coordinator
        self.lifecycle = lifecycle or (lambda *_args: contextlib.nullcontext())

    _hardware_request = staticmethod(BetterColabClient._hardware_request)
    _session_summary = staticmethod(BetterColabClient._session_summary)
    _spawn_keep_alive = BetterColabClient._spawn_keep_alive
    _terminate_keep_alive = staticmethod(BetterColabClient._terminate_keep_alive)

    def _control_client(self):
        from colab_cli.auth import AuthProvider, get_credentials
        from colab_cli.client import Client, Prod

        try:
            credentials = get_credentials(
                str(self.profile.oauth_config_path),
                provider=AuthProvider(self.profile.auth_provider),
                interactive=False,
            )
        except (Exception, SystemExit) as error:
            raise api_error(
                "AUTHORIZATION_REQUIRED",
                "Colab credentials require foreground authorization",
                exit_code=ExitCode.AUTH,
                retryable=False,
                suggested_action="authorize_cli_in_foreground",
            ) from error
        return Client(Prod(), credentials)

    def _delete_local_session(self, session):
        self.store.delete_session(
            session.name,
            expected_endpoint=session.endpoint,
            expected_generation=session.generation,
        )
        if session.keep_alive_pid is not None:
            self._terminate_keep_alive(session.keep_alive_pid)
        intent = self.store.allocation_intent(session.name)
        if intent and intent["generation"] == session.generation:
            self.store.update_allocation(
                session.name, session.generation, state="released"
            )

    def _reconcile_sessions(
        self, control: Any | None = None, *, name_filter: str | None = None
    ):
        sessions = [
            s
            for s in self.store.list_sessions()
            if name_filter is None or s.name == name_filter
        ]
        if not sessions:
            return []
        control = control or self._control_client()
        endpoints = {str(a.endpoint) for a in control.list_assignments()}
        reconciled = []
        for session in sessions:
            with self.lifecycle(self.profile, session.name):
                current = self.store.get_session(session.name)
                if (
                    current is None
                    or current.generation != session.generation
                    or current.endpoint != session.endpoint
                ):
                    continue
                if session.endpoint in endpoints:
                    reconciled.append(session)
                elif not self.store.session_has_active_work(session.name):
                    self._delete_local_session(session)
        return reconciled

    def ensure_session(self, name, *, gpu=None, tpu=None):
        if not isinstance(name, str) or not name:
            raise api_error(
                "SESSION_REQUIRED",
                "Session name must not be empty",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="specify_session",
            )
        self.store.require_healthy()
        variant, accelerator = self._hardware_request(gpu=gpu, tpu=tpu)
        control = self._control_client()
        existing = self.store.get_session(name)
        if existing is not None:
            existing = next(
                (
                    s
                    for s in self._reconcile_sessions(control, name_filter=name)
                    if s.name == name
                ),
                None,
            )
        if existing is not None:
            if (
                gpu is not None or tpu is not None
            ) and existing.hardware != accelerator.value:
                raise api_error(
                    "SESSION_HARDWARE_CONFLICT",
                    f"Session '{name}' already uses {existing.hardware}",
                    exit_code=ExitCode.CONFLICT,
                    retryable=False,
                    suggested_action="use_another_session_name",
                )
            return self._session_summary(existing, status="ready")
        self.coordinator.ensure_session_available(self.profile, name)
        intent = self.store.begin_allocation(name, variant.value, accelerator.value)
        generation = intent["generation"]
        try:
            assignment = control.assign(
                uuid.UUID(intent["notebook_uuid"]),
                variant=variant,
                accelerator=accelerator,
            )
        except BaseException as error:
            # Even an HTTP/transport failure may follow a successful remote POST.
            self.store.update_allocation(name, generation, state="ambiguous")
            raise api_error(
                "ALLOCATION_UNCERTAIN",
                "Allocation outcome is uncertain; no VM retry is permitted",
                exit_code=ExitCode.CONFLICT,
                retryable=False,
                suggested_action="list_remote_sessions_and_cleanup",
            ) from error
        endpoint = str(assignment.endpoint)
        try:
            self.store.update_allocation(
                name, generation, state="allocated", endpoint=endpoint
            )
            proxy = getattr(assignment, "runtime_proxy_info", None)
            self.store.upsert_session(
                name=name,
                endpoint=endpoint,
                backend_url=str(proxy.url if proxy else assignment.runtime_proxy_url),
                runtime_token=str(
                    proxy.token if proxy else assignment.runtime_proxy_token
                ),
                variant=variant.value,
                hardware=accelerator.value,
                generation=generation,
            )
            control.keep_alive_assignment(endpoint)
            pid = self._spawn_keep_alive(name, endpoint, generation)
            self.store.update_session_keep_alive_pid(name, pid)
            self.store.update_allocation(name, generation, state="ready")
        except BaseException as error:
            try:
                control.unassign(endpoint)
                if endpoint in {str(a.endpoint) for a in control.list_assignments()}:
                    raise RuntimeError("unassignment unconfirmed")
            except BaseException:
                self.store.mark_failed("allocation_cleanup_unconfirmed")
                raise api_error(
                    "ALLOCATION_CLEANUP_UNCONFIRMED",
                    "Allocated VM cleanup is unconfirmed",
                    exit_code=ExitCode.CONFLICT,
                    retryable=False,
                    suggested_action="stop_remote_endpoint",
                    details={"endpoint": endpoint},
                ) from error
            self.store.delete_session(
                name, expected_endpoint=endpoint, expected_generation=generation
            )
            self.store.update_allocation(name, generation, state="released")
            raise
        return self._session_summary(self.store.get_session(name), status="ready")

    def list_sessions(self):
        return SessionListResult(
            sessions=[self._session_summary(s) for s in self._reconcile_sessions()]
        )

    def stop_session(self, name):
        session = self.store.get_session(name)
        if session is None:
            raise api_error(
                "SESSION_NOT_FOUND",
                f"Session not found: {name}",
                exit_code=ExitCode.NOT_FOUND,
                retryable=False,
                suggested_action="list_sessions",
            )
        lease = self.coordinator.acquire_session_lease(self.profile, name)
        try:
            control = self._control_client()
            from colab_cli.client import ColabRequestError
            from colab_cli.utils import get_status_code

            try:
                control.unassign(session.endpoint)
            except ColabRequestError as error:
                if get_status_code(error) != 404:
                    raise
            if session.endpoint in {
                str(a.endpoint) for a in control.list_assignments()
            }:
                raise api_error(
                    "CLEANUP_UNCONFIRMED",
                    "Remote unassignment is unconfirmed",
                    exit_code=ExitCode.UNAVAILABLE,
                    retryable=False,
                    suggested_action="list_remote_sessions_and_cleanup",
                )
            self._delete_local_session(session)
        finally:
            self.coordinator.release_session_lease(
                self.profile, name, lease, reconnect=False
            )
        return SessionStopResult(name=name, stopped=True)
