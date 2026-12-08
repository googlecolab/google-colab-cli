"""Controller-only session lifecycle operations; network I/O never holds SQLite locks."""

from __future__ import annotations

import contextlib
from datetime import datetime, timedelta, UTC
import logging
import time
import uuid
from typing import Any

from colab_cli.contents import _clean_reason
from colab_cli.utils import get_status_code
from pydantic import ValidationError
import requests

from better_colab.client import BetterColabClient
from better_colab.errors import BetterColabError, ExitCode, api_error
from better_colab.models import (
    AllocationIntentListResult,
    AllocationIntentReconcileResult,
    AllocationIntentSummary,
    SessionListResult,
    SessionStopResult,
)
from better_colab.storage import DurableStore, StoredSession, parse_timestamp

logger = logging.getLogger(__name__)

DEFAULT_TOKEN_TTL_SECONDS = 3600
TOKEN_REFRESH_MARGIN_SECONDS = 600
_RETRYABLE_ASSIGN_STATUS_CODES = frozenset({429, 502, 503, 504})
_VARIANT_INT_NAMES = {0: "DEFAULT", 1: "GPU", 2: "TPU"}


def _normalize_variant(value: Any) -> str | None:
    if value is None:
        return None
    raw = getattr(value, "value", value)
    if isinstance(raw, int) and not isinstance(raw, bool):
        return _VARIANT_INT_NAMES.get(raw, str(raw))
    text = str(raw).strip().upper()
    return text or None


def _normalize_hardware(value: Any) -> str | None:
    if value is None:
        return None
    raw = getattr(value, "value", value)
    text = str(raw).strip().upper()
    if text == "CPU":
        return "NONE"
    return text or None


def _assignment_matches_request(
    assignment: Any,
    variant: Any,
    accelerator: Any,
) -> bool:
    """Return True if assignment matches requested variant/accelerator or lacks metadata."""
    a_var = _normalize_variant(getattr(assignment, "variant", None))
    a_acc = _normalize_hardware(getattr(assignment, "accelerator", None))
    if a_var is None or a_acc is None:
        return True
    req_var = _normalize_variant(variant)
    req_acc = _normalize_hardware(accelerator)
    return a_var == req_var and a_acc == req_acc


def _token_expires_at(proxy: Any, *, now: datetime | None = None) -> str | None:
    """Compute UTC ISO-Z expiry from RuntimeProxyInfo.token_expires_in_seconds."""
    ttl = getattr(proxy, "token_expires_in_seconds", None)
    if isinstance(ttl, bool) or not isinstance(ttl, (int, float)) or ttl <= 0:
        return None
    base = now or datetime.now(UTC)
    return (
        (base + timedelta(seconds=float(ttl)))
        .astimezone(UTC)
        .isoformat()
        .replace("+00:00", "Z")
    )


def token_needs_refresh(
    session: StoredSession,
    *,
    margin_seconds: float = TOKEN_REFRESH_MARGIN_SECONDS,
    now: datetime | None = None,
) -> bool:
    """Return True when the session's runtime token is within margin of expiry."""
    current_time = now or datetime.now(UTC)
    if session.runtime_token_expires_at:
        try:
            expires_at = parse_timestamp(session.runtime_token_expires_at)
        except Exception:
            return True
        return current_time >= expires_at - timedelta(seconds=margin_seconds)
    # Upgraded v4/legacy session without an explicit expiry: refresh only once the
    # last recorded session update approaches the standard 60-minute proxy TTL.
    try:
        updated_at = parse_timestamp(session.updated_at)
    except Exception:
        return False
    fallback_age = max(0.0, DEFAULT_TOKEN_TTL_SECONDS - margin_seconds)
    return current_time >= updated_at + timedelta(seconds=fallback_age)


def token_is_expired(
    session: StoredSession,
    *,
    now: datetime | None = None,
) -> bool:
    """Return True only when an explicit runtime token expiry is already in the past."""
    if not session.runtime_token_expires_at:
        return False
    current_time = now or datetime.now(UTC)
    try:
        return current_time >= parse_timestamp(session.runtime_token_expires_at)
    except Exception:
        return True


def _allocation_error_details(
    error: BaseException, *, elapsed_s: float
) -> dict[str, Any]:
    """Extract non-secret diagnostic metadata from a failed allocation attempt."""
    details: dict[str, Any] = {
        "error_type": type(error).__name__,
        "elapsed_s": round(elapsed_s, 3),
    }
    if isinstance(error, Exception):
        status_code = get_status_code(error)
        if status_code is not None:
            details["status_code"] = status_code
    response = getattr(error, "response", None)
    reason = _clean_reason(getattr(response, "reason", None))
    if reason is not None:
        details["reason"] = reason
    if isinstance(error, ValidationError):
        details["validation_errors"] = [
            f"{'.'.join(str(part) for part in item.get('loc', ()))}:{item.get('type', '')}"
            for item in error.errors()[:10]
        ]
    return details


class SessionManager:
    def __init__(
        self,
        store: DurableStore,
        coordinator,
        *,
        lifecycle=None,
        keep_alive=None,
        allocation_settle_seconds: float = 1.5,
        sleep=time.sleep,
    ):
        self.store = store
        self.paths, self.profile = store.paths, store.profile
        self.coordinator = coordinator
        self.lifecycle = lifecycle or (lambda *_args: contextlib.nullcontext())
        self.keep_alive = keep_alive
        self._allocation_settle_seconds = max(0.0, float(allocation_settle_seconds))
        self._sleep = sleep

    _hardware_request = staticmethod(BetterColabClient._hardware_request)
    _session_summary = staticmethod(BetterColabClient._session_summary)
    _terminate_keep_alive = staticmethod(BetterColabClient._terminate_keep_alive)

    def _spawn_keep_alive(self, name: str, endpoint: str, generation: str) -> int:
        return BetterColabClient._spawn_keep_alive_process(
            self.paths, self.profile, name, endpoint, generation
        )

    def _control_client(self):
        from colab_cli.auth import AuthProvider, get_credentials
        from colab_cli.client import Client, Prod

        try:
            if self.profile.token_path is not None:
                credentials = get_credentials(
                    str(self.profile.oauth_config_path),
                    provider=AuthProvider(self.profile.auth_provider),
                    interactive=False,
                    token_path=str(self.profile.token_path),
                )
            else:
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
        if self.keep_alive is not None:
            self.keep_alive.cancel(self.profile, session.name)
        if session.keep_alive_pid is not None:
            self._terminate_keep_alive(session.keep_alive_pid)
        intent = self.store.allocation_intent(session.name)
        if intent and intent["generation"] == session.generation:
            self.store.update_allocation(
                session.name, session.generation, state="released"
            )

    def _reconcile_sessions(
        self,
        control: Any | None = None,
        *,
        name_filter: str | None = None,
        assignments: list[Any] | None = None,
    ):
        sessions = [
            s
            for s in self.store.list_sessions()
            if name_filter is None or s.name == name_filter
        ]
        if not sessions:
            return []
        control = control or self._control_client()
        raw_assignments = (
            control.list_assignments() if assignments is None else assignments
        )
        assignments_by_endpoint = {str(a.endpoint): a for a in raw_assignments}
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
                assignment = assignments_by_endpoint.get(session.endpoint)
                if assignment is not None:
                    proxy = getattr(assignment, "runtime_proxy_info", None)
                    proxy_token = getattr(proxy, "token", None) if proxy else None
                    proxy_url = getattr(proxy, "url", None) if proxy else None
                    proxy_expires_at = _token_expires_at(proxy) if proxy else None
                    if (
                        proxy_token
                        and proxy_url
                        and (
                            str(proxy_token) != current.runtime_token
                            or str(proxy_url) != current.backend_url
                            or (
                                proxy_expires_at is not None
                                and proxy_expires_at != current.runtime_token_expires_at
                            )
                        )
                    ):
                        current = self.store.update_session_runtime_token(
                            current.name,
                            runtime_token=str(proxy_token),
                            backend_url=str(proxy_url),
                            runtime_token_expires_at=proxy_expires_at,
                            expected_endpoint=current.endpoint,
                            expected_generation=current.generation,
                        )
                    if self.keep_alive is not None:
                        self.keep_alive.ensure(
                            self.profile,
                            current.name,
                            current.endpoint,
                            current.generation,
                        )
                    reconciled.append(current)
                elif not self.store.session_has_active_work(session.name):
                    self._delete_local_session(session)
        return reconciled

    def refresh_session_token(
        self,
        name: str,
        *,
        force: bool = False,
        margin_seconds: float = TOKEN_REFRESH_MARGIN_SECONDS,
    ) -> StoredSession:
        """Refresh a durable session's runtime proxy token without holding locks."""
        session = self.store.get_session(name)
        if session is None:
            raise api_error(
                "SESSION_NOT_FOUND",
                f"Session not found: {name}",
                exit_code=ExitCode.NOT_FOUND,
                retryable=False,
                suggested_action="ensure_session",
            )
        if not force and not token_needs_refresh(
            session, margin_seconds=margin_seconds
        ):
            return session

        started = time.monotonic()
        try:
            control = self._control_client()
            proxy = control.refresh_runtime_proxy_info(session.endpoint)
        except BetterColabError:
            raise
        except Exception as error:
            details = _allocation_error_details(
                error, elapsed_s=time.monotonic() - started
            )
            logger.warning(
                "Runtime token refresh failed for %s: %s",
                name,
                details,
            )
            raise api_error(
                "TOKEN_REFRESH_FAILED",
                "Failed to refresh runtime proxy token",
                exit_code=ExitCode.UNAVAILABLE,
                retryable=True,
                suggested_action="retry_or_check_credentials",
                details=details,
            ) from None

        if proxy is None or not getattr(proxy, "token", None):
            raise api_error(
                "SESSION_NOT_FOUND",
                f"Remote assignment for session '{name}' no longer exists",
                exit_code=ExitCode.NOT_FOUND,
                retryable=False,
                suggested_action="ensure_session",
            )

        expires_at = _token_expires_at(proxy)
        proxy_url = getattr(proxy, "url", None)
        with self.lifecycle(self.profile, name):
            current = self.store.get_session(name)
            if (
                current is None
                or current.endpoint != session.endpoint
                or current.generation != session.generation
            ):
                raise api_error(
                    "SESSION_IDENTITY_CHANGED",
                    "Session identity changed during token refresh",
                    exit_code=ExitCode.CONFLICT,
                    retryable=False,
                    suggested_action="resolve_session_again",
                )
            return self.store.update_session_runtime_token(
                name,
                runtime_token=str(proxy.token),
                backend_url=str(proxy_url) if proxy_url else None,
                runtime_token_expires_at=expires_at,
                expected_endpoint=session.endpoint,
                expected_generation=session.generation,
            )

    def ensure_session(
        self,
        name,
        *,
        gpu=None,
        tpu=None,
        allowed_hardware: list[str] | None = None,
        high_mem: bool = False,
    ):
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
        raw_assignments: list[Any] | None = None
        existing = self.store.get_session(name)
        if existing is not None:
            raw_assignments = control.list_assignments()
            existing = next(
                (
                    s
                    for s in self._reconcile_sessions(
                        control, name_filter=name, assignments=raw_assignments
                    )
                    if s.name == name
                ),
                None,
            )
        if existing is not None:
            accepted = set(allowed_hardware or []) | {accelerator.value}
            if (
                gpu is not None or tpu is not None or allowed_hardware is not None
            ) and existing.hardware not in accepted:
                raise api_error(
                    "SESSION_HARDWARE_CONFLICT",
                    f"Session '{name}' already uses {existing.hardware}",
                    exit_code=ExitCode.CONFLICT,
                    retryable=False,
                    suggested_action="use_another_session_name",
                )
            if self.keep_alive is not None:
                self.keep_alive.ensure(
                    self.profile,
                    existing.name,
                    existing.endpoint,
                    existing.generation,
                )
            return self._session_summary(existing, status="ready")

        before_endpoints: set[str] | None
        if raw_assignments is not None:
            before_endpoints = {str(a.endpoint) for a in raw_assignments}
        else:
            try:
                before_endpoints = {str(a.endpoint) for a in control.list_assignments()}
            except Exception:
                before_endpoints = None

        self.coordinator.ensure_session_available(self.profile, name)
        intent = self.store.begin_allocation(name, variant.value, accelerator.value)
        generation = intent["generation"]
        started = time.monotonic()
        try:
            assign_kwargs: dict[str, Any] = {
                "variant": variant,
                "accelerator": accelerator,
            }
            if high_mem:
                from colab_cli.client import resolve_assign_shape

                assign_kwargs["shape"] = resolve_assign_shape(
                    variant, accelerator, True
                )
            assignment = control.assign(
                uuid.UUID(intent["notebook_uuid"]),
                **assign_kwargs,
            )
        except BaseException as error:
            details = _allocation_error_details(
                error, elapsed_s=time.monotonic() - started
            )
            status_code = details.get("status_code")
            # Explicit entitlement / tier rejection (HTTP 400 on accelerator)
            # fails before any VM is allocated — verify no new assignment and
            # surface ENTITLEMENT_REJECTED so smart GPU fallback can prune it.
            is_entitlement_candidate = (
                isinstance(error, Exception)
                and status_code == 400
                and accelerator.value != "NONE"
            )
            if is_entitlement_candidate and before_endpoints is not None:
                after_assignments_400: list[Any] | None = None
                try:
                    after_assignments_400 = control.list_assignments()
                except Exception:
                    after_assignments_400 = None
                if after_assignments_400 is not None:
                    new_matching_400 = [
                        str(a.endpoint)
                        for a in after_assignments_400
                        if str(a.endpoint) not in before_endpoints
                        and _assignment_matches_request(a, variant, accelerator)
                    ]
                    if not new_matching_400:
                        self.store.update_allocation(
                            name, generation, state="released"
                        )
                        raise api_error(
                            "ENTITLEMENT_REJECTED",
                            f"Backend rejected accelerator {accelerator.value}",
                            exit_code=ExitCode.UNAVAILABLE,
                            retryable=False,
                            suggested_action="try_fallback_or_lower_tier_hardware",
                            details=details,
                        ) from None
            retryable_candidate = isinstance(error, Exception) and (
                status_code in _RETRYABLE_ASSIGN_STATUS_CODES
                or isinstance(
                    error,
                    (
                        requests.exceptions.Timeout,
                        requests.exceptions.ConnectionError,
                    ),
                )
            )
            if retryable_candidate and before_endpoints is not None:
                if self._allocation_settle_seconds > 0:
                    self._sleep(self._allocation_settle_seconds)
                after_assignments: list[Any] | None = None
                try:
                    after_assignments = control.list_assignments()
                except Exception:
                    after_assignments = None
                if after_assignments is not None:
                    new_matching = [
                        str(a.endpoint)
                        for a in after_assignments
                        if str(a.endpoint) not in before_endpoints
                        and _assignment_matches_request(a, variant, accelerator)
                    ]
                    if not new_matching:
                        self.store.update_allocation(
                            name, generation, state="released"
                        )
                        logger.warning(
                            "Session allocation failed transiently with no new matching assignment for %s (%s/%s): %s",
                            name,
                            variant.value,
                            accelerator.value,
                            details,
                        )
                        if status_code == 429:
                            raise api_error(
                                "ALLOCATION_RATE_LIMITED",
                                "Colab refused allocation due to rate limiting",
                                exit_code=ExitCode.UNAVAILABLE,
                                retryable=True,
                                suggested_action="retry_with_refusal_backoff",
                                details=details,
                            ) from None
                        if status_code == 503:
                            raise api_error(
                                "GPU_CAPACITY_UNAVAILABLE",
                                "Requested Colab runtime capacity is temporarily unavailable",
                                exit_code=ExitCode.UNAVAILABLE,
                                retryable=True,
                                suggested_action="retry_or_fallback_hardware",
                                details=details,
                            ) from None
                        raise api_error(
                            "ALLOCATION_RETRYABLE_FAILED",
                            "Runtime allocation failed transiently with no new matching assignment",
                            exit_code=ExitCode.UNAVAILABLE,
                            retryable=True,
                            suggested_action="retry_session_ensure",
                            details=details,
                        ) from None
                    details["new_matching_endpoints"] = new_matching

            # Even an HTTP/transport failure may follow a successful remote POST.
            logger.warning(
                "Session allocation uncertain for %s (%s/%s): %s",
                name,
                variant.value,
                accelerator.value,
                details,
            )
            self.store.update_allocation(name, generation, state="ambiguous")
            raise api_error(
                "ALLOCATION_UNCERTAIN",
                "Allocation outcome is uncertain; no VM retry is permitted",
                exit_code=ExitCode.CONFLICT,
                retryable=False,
                suggested_action="reconcile_allocation_intents_or_cleanup",
                details=details,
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
                runtime_token_expires_at=_token_expires_at(proxy),
            )
            control.keep_alive_assignment(endpoint)
            if self.keep_alive is not None:
                self.keep_alive.ensure(
                    self.profile,
                    name,
                    endpoint,
                    generation,
                    last_ping_at=datetime.now(UTC)
                    .isoformat()
                    .replace("+00:00", "Z"),
                )
            else:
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

    def list_allocation_intents(
        self, *, state: str | None = None
    ) -> AllocationIntentListResult:
        rows = self.store.list_allocation_intents(state=state)
        return AllocationIntentListResult(
            intents=[
                AllocationIntentSummary(
                    name=row["name"],
                    generation=row["generation"],
                    variant=row["variant"],
                    hardware=row["hardware"],
                    state=row["state"],
                    endpoint=row.get("endpoint"),
                    created_at=row["created_at"],
                    updated_at=row["updated_at"],
                )
                for row in rows
            ]
        )

    def reconcile_allocation_intents(
        self,
        *,
        name: str | None = None,
        force: bool = False,
        dry_run: bool = False,
    ) -> AllocationIntentReconcileResult:
        if name is not None:
            single = self.store.allocation_intent(name)
            if single is None:
                raise api_error(
                    "ALLOCATION_INTENT_NOT_FOUND",
                    f"Allocation intent not found: {name}",
                    exit_code=ExitCode.NOT_FOUND,
                    retryable=False,
                    suggested_action="list_allocation_intents",
                )
            candidates = [single] if single["state"] != "released" else []
        else:
            candidates = [
                row
                for row in self.store.list_allocation_intents()
                if row["state"] in {"ambiguous", "allocating", "allocated"}
                and self.store.get_session(row["name"]) is None
            ]

        if not candidates:
            return AllocationIntentReconcileResult(dry_run=dry_run)

        control = self._control_client()
        assignments = control.list_assignments()
        tracked_endpoints = {s.endpoint for s in self.store.list_sessions()}
        untracked = [
            a for a in assignments if str(a.endpoint) not in tracked_endpoints
        ]

        claimed_endpoints = {
            str(r["endpoint"]) for r in candidates if r.get("endpoint")
        }
        cleared: list[str] = []
        kept: list[str] = []
        remote_matches: dict[str, list[str]] = {}
        for row in candidates:
            intent_name = row["name"]
            if row["state"] == "ready" or (
                row["state"] == "allocating" and not force
            ):
                kept.append(intent_name)
                continue
            intent_ep = row.get("endpoint")
            if intent_ep:
                matches = [
                    str(a.endpoint)
                    for a in untracked
                    if str(a.endpoint) == intent_ep
                ]
            else:
                matches = [
                    str(a.endpoint)
                    for a in untracked
                    if str(a.endpoint) not in claimed_endpoints
                    and _assignment_matches_request(a, row["variant"], row["hardware"])
                ]
            if matches and not force:
                kept.append(intent_name)
                remote_matches[intent_name] = matches
                continue
            if not dry_run:
                self.store.clear_allocation_intent(
                    intent_name, expected_generation=row["generation"]
                )
            cleared.append(intent_name)

        return AllocationIntentReconcileResult(
            dry_run=dry_run,
            cleared=cleared,
            kept=kept,
            remote_match_endpoints=remote_matches,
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
