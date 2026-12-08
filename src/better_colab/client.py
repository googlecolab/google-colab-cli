"""Synchronous public facade for Better Colab."""

from __future__ import annotations

import hashlib
import contextlib
import math
import os
from pathlib import Path
import platform
import re
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from importlib.metadata import PackageNotFoundError, version
from typing import Any
from collections.abc import Callable
from collections.abc import Iterator
from pydantic import ValidationError

from better_colab.capabilities import get_capabilities
from better_colab.controller_client import ControllerClient
from better_colab.errors import BetterColabError, ExitCode, api_error
from better_colab.models import (
    AllocationIntentListResult,
    AllocationIntentReconcileResult,
    BatchResult,
    BatchWaitResult,
    CapabilitiesResult,
    ControllerStatus,
    ControllerStopResult,
    DoctorResult,
    DriveAuthOperationResult,
    DriveAuthStatusResult,
    ExecutionListResult,
    ExecutionResult,
    ExecutionState,
    ExecutionWaitResult,
    FileDeleteResult,
    FileListResult,
    FileStatResult,
    FileTransferResult,
    NotebookCell,
    NotebookCellsResult,
    NotebookIdsResult,
    NotebookWriteResult,
    OutputPage,
    PruneResult,
    SessionHealthResult,
    SessionListResult,
    SessionStopResult,
    SessionSummary,
    RemoteAssignment,
    RemoteSessionListResult,
    RemoteSessionStopResult,
    StateCheckResult,
    StateRecoveryResult,
)
from better_colab.protocol import (
    DEFAULT_EXECUTION_LIMIT,
    DEFAULT_NOTEBOOK_CELL_LIMIT,
    DEFAULT_OUTPUT_PAGE_BYTES,
    SCHEMA_VERSION,
)
from better_colab.storage import ProfileSpec, StatePaths, StoredSession


ContentsClient: Any = None


def _notebook_document(path):
    from better_colab.notebooks import NotebookDocument

    return NotebookDocument(path)


def _package_version() -> str:
    try:
        return version("better-google-colab-cli")
    except PackageNotFoundError:
        return "unknown"


class BetterColabClient:
    """Thread-compatible synchronous client with no terminal dependencies."""

    def __init__(
        self,
        *,
        config_path: str | os.PathLike[str] | None = None,
        auth_provider: str = "oauth2",
        oauth_config_path: str | os.PathLike[str] | None = None,
        token_path: str | os.PathLike[str] | None = None,
        paths: StatePaths | None = None,
    ):
        self.paths = paths or StatePaths.discover()
        self.profile = ProfileSpec.from_values(
            config_path=config_path,
            auth_provider=auth_provider,
            oauth_config_path=oauth_config_path,
            token_path=token_path,
        )

    def capabilities(
        self,
        command: str | None = None,
        *,
        cursor: str | None = None,
        limit: int = DEFAULT_EXECUTION_LIMIT,
    ) -> CapabilitiesResult:
        return get_capabilities(command=command, cursor=cursor, limit=limit)

    def doctor(self) -> DoctorResult:
        runtime_dir = self.paths.runtime_dir
        controller_socket = runtime_dir / "controller.sock"
        return DoctorResult(
            controller_alive=controller_socket.is_socket(),
            backend_alive=False,
            kernel_connected=False,
            kernel_execution_ready=False,
            kernel_probe_at=None,
            kernel_probe_latency_ms=None,
            kernel_probe_error=None,
            schema_versions=[SCHEMA_VERSION],
            package_version=_package_version(),
            python_version=platform.python_version(),
            platform=sys.platform,
            state_path=str(self.paths.database),
            runtime_dir=str(runtime_dir),
        )

    def prune_executions(
        self,
        *,
        before: str,
        session: str | None = None,
        confirm: bool = False,
    ) -> PruneResult:
        return PruneResult.model_validate(
            self._rpc(
                "execution.prune", before=before, session=session, confirm=confirm
            )
        )

    def _rpc(self, method: str, **params) -> dict[str, Any]:
        controller = ControllerClient(paths=self.paths)
        controller.ensure_running()
        values = controller._profile_params(self.profile)
        values.update(params)
        return controller.request(method, values, timeout=120)

    def _session_connection(self, name: str | None = None) -> StoredSession:
        """Private connection material, never a public result or log payload."""
        try:
            return StoredSession.model_validate(
                self._rpc("session.connection", name=name)
            )
        except ValidationError:
            raise api_error(
                "INVALID_CONTROLLER_RESPONSE",
                "Controller returned invalid private connection metadata",
                exit_code=ExitCode.CONFLICT,
                retryable=False,
                suggested_action="check_controller_version",
            ) from None

    def _refresh_session_connection(
        self, name: str | None = None, *, force: bool = True
    ) -> StoredSession:
        """Refresh and return private connection material for a durable session."""
        try:
            return StoredSession.model_validate(
                self._rpc("session.connection.refresh", name=name, force=force)
            )
        except ValidationError:
            raise api_error(
                "INVALID_CONTROLLER_RESPONSE",
                "Controller returned invalid private connection metadata",
                exit_code=ExitCode.CONFLICT,
                retryable=False,
                suggested_action="check_controller_version",
            ) from None

    def _update_session_connection(
        self, session: StoredSession, *, kernel_id: str, jupyter_session_id: str
    ) -> None:
        self._rpc(
            "session.connection.update",
            name=session.name,
            endpoint=session.endpoint,
            generation=session.generation,
            kernel_id=kernel_id,
            jupyter_session_id=jupyter_session_id,
        )

    def _lookup_endpoint(self, endpoint: str) -> str | None:
        return self._rpc("session.lookup_endpoint", endpoint=endpoint).get("name")

    def controller_status(self) -> ControllerStatus:
        controller = ControllerClient(paths=self.paths)
        try:
            result = controller.status()
        except BetterColabError as error:
            if error.error.code != "CONTROLLER_NOT_RUNNING":
                raise
            return ControllerStatus(controller_alive=False)
        return ControllerStatus.model_validate(result)

    def controller_check_state(self) -> StateCheckResult:
        from better_colab.recovery import check_state

        return check_state(self.paths)

    def controller_recover(
        self, output_dir: str | os.PathLike[str]
    ) -> StateRecoveryResult:
        from pathlib import Path
        from better_colab.recovery import recover_state

        return recover_state(self.paths, Path(output_dir))

    def controller_start(self) -> ControllerStatus:
        result = ControllerClient(paths=self.paths).ensure_running()
        return ControllerStatus.model_validate(result)

    def controller_stop(
        self,
        *,
        force: bool = False,
        wait_timeout: float = 6,
    ) -> ControllerStopResult:
        controller = ControllerClient(paths=self.paths)
        try:
            result = controller.stop(force=force)
        except BetterColabError as error:
            if error.error.code != "CONTROLLER_NOT_RUNNING":
                raise
            return ControllerStopResult(
                stopping=False,
                forced=force,
                affected=[],
                controller_alive=False,
            )
        controller.wait_until_stopped(timeout=wait_timeout)
        return ControllerStopResult(
            **result,
            controller_alive=False,
        )

    def session_status(self, name: str) -> SessionHealthResult:
        result = ControllerClient(paths=self.paths).session_status(
            profile=self.profile,
            name=name,
        )
        return SessionHealthResult.model_validate(result)

    def _control_client(self):
        from colab_cli.auth import AuthProvider, get_credentials
        from colab_cli.client import Client, Prod

        if self.profile.token_path is not None:
            credentials = get_credentials(
                str(self.profile.oauth_config_path),
                provider=AuthProvider(self.profile.auth_provider),
                token_path=str(self.profile.token_path),
            )
        else:
            credentials = get_credentials(
                str(self.profile.oauth_config_path),
                provider=AuthProvider(self.profile.auth_provider),
            )
        return Client(Prod(), credentials)

    def get_usage(self):
        """Fetch current account compute-unit balance and burn rate."""
        from better_colab.usage_commands import UsageResult

        try:
            info = self._control_client().get_consumption_user_info()
        except BetterColabError:
            raise
        except (Exception, SystemExit) as error:
            raise api_error(
                "USAGE_FETCH_FAILED",
                "Failed to fetch Colab compute-unit usage",
                exit_code=ExitCode.UNAVAILABLE,
                retryable=True,
                suggested_action="check_credentials_and_retry",
            ) from error
        return UsageResult(
            paid_compute_units_balance=float(info.paid_compute_units_balance),
            consumption_rate_hourly=float(info.consumption_rate_hourly),
            assignments_count=int(info.assignments_count),
        )

    def get_usage_all(self, *, accounts_dir: Path | None = None):
        """Fetch compute-unit usage across all registered account profiles."""
        from better_colab.accounts import AccountStore, run_across_accounts
        from better_colab.usage_commands import AccountUsageEntry, UsageAllResult

        store = AccountStore(base_dir=accounts_dir)

        def _fetch_for_account(record) -> dict[str, Any]:
            with BetterColabClient(
                config_path=record.config_path,
                auth_provider=record.auth_provider,
                oauth_config_path=record.oauth_config_path,
                token_path=record.token_path,
                paths=self.paths,
            ) as acct_client:
                return acct_client.get_usage().to_wire()

        fanout = run_across_accounts(store, _fetch_for_account)
        entries: list[AccountUsageEntry] = []
        total_balance = 0.0
        total_rate = 0.0
        total_assignments = 0
        for item in fanout.entries:
            if item.ok and item.data is not None:
                bal = float(item.data.get("paid_compute_units_balance", 0.0))
                rate = float(item.data.get("consumption_rate_hourly", 0.0))
                count = int(item.data.get("assignments_count", 0))
                total_balance += bal
                total_rate += rate
                total_assignments += count
                entries.append(
                    AccountUsageEntry(
                        account=item.account,
                        ok=True,
                        paid_compute_units_balance=bal,
                        consumption_rate_hourly=rate,
                        assignments_count=count,
                    )
                )
            else:
                entries.append(
                    AccountUsageEntry(
                        account=item.account,
                        ok=False,
                        error=item.error_message or item.error_code or "usage_failed",
                    )
                )
        return UsageAllResult(
            accounts=entries,
            total_balance=total_balance,
            total_consumption_rate_hourly=total_rate,
            total_assignments_count=total_assignments,
        )

    def list_sessions_all(
        self, *, remote: bool = False, accounts_dir: Path | None = None
    ):
        """List sessions across all registered account profiles."""
        from better_colab.accounts import AccountStore, run_across_accounts

        store = AccountStore(base_dir=accounts_dir)

        def _list_for_account(record) -> dict[str, Any]:
            with BetterColabClient(
                config_path=record.config_path,
                auth_provider=record.auth_provider,
                oauth_config_path=record.oauth_config_path,
                token_path=record.token_path,
                paths=self.paths,
            ) as acct_client:
                result = (
                    acct_client.list_remote_sessions()
                    if remote
                    else acct_client.list_sessions()
                )
                return result.to_wire()

        return run_across_accounts(store, _list_for_account)

    @staticmethod
    def _hardware_request(
        *,
        gpu: str | None,
        tpu: str | None,
    ):
        from colab_cli.client import Accelerator, Variant

        if gpu is not None and tpu is not None:
            raise api_error(
                "CONFLICTING_HARDWARE",
                "gpu and tpu are mutually exclusive",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="choose_gpu_or_tpu",
            )
        if gpu is not None:
            accelerators = {
                "a100": Accelerator.A100,
                "h100": Accelerator.H100,
                "l4": Accelerator.L4,
                "t4": Accelerator.T4,
                "g4": Accelerator.G4,
            }
            accelerator = accelerators.get(gpu.lower())
            if accelerator is None:
                raise api_error(
                    "INVALID_GPU",
                    f"Unsupported GPU: {gpu}",
                    exit_code=ExitCode.USAGE,
                    retryable=False,
                    suggested_action="choose_a_supported_gpu",
                )
            return Variant.GPU, accelerator
        if tpu is not None:
            accelerators = {
                "v5e1": Accelerator.V5E1,
                "v6e1": Accelerator.V6E1,
            }
            accelerator = accelerators.get(tpu.lower())
            if accelerator is None:
                raise api_error(
                    "INVALID_TPU",
                    f"Unsupported TPU: {tpu}",
                    exit_code=ExitCode.USAGE,
                    retryable=False,
                    suggested_action="choose_a_supported_tpu",
                )
            return Variant.TPU, accelerator
        return Variant.DEFAULT, Accelerator.NONE

    @staticmethod
    def _session_summary(record, *, status: str | None = None) -> SessionSummary:
        return SessionSummary(
            name=record.name,
            endpoint=record.endpoint,
            hardware=("CPU" if record.hardware == "NONE" else record.hardware),
            variant=record.variant,
            status=status,
        )

    def _extract_execution_stdout(self, result: Any) -> str:
        output = getattr(result, "output", None)
        events = getattr(output, "events", None) or []
        parts: list[str] = []
        for event in events:
            if getattr(event, "event_type", None) == "stream" and (
                getattr(event, "stream", "stdout") == "stdout"
            ):
                text = getattr(event, "text", None)
                if text:
                    parts.append(str(text))
        return "".join(parts)

    def _run_internal_session_snippet(
        self, name: str, source: str, *, wait_timeout: float = 30.0
    ) -> str:
        exec_res = self.start_execution(
            session=name,
            source=source,
            provenance={"kind": "stdin"},
            detach=False,
            wait_timeout=wait_timeout,
        )
        state_val = str(getattr(exec_res.state, "value", exec_res.state))
        if state_val != ExecutionState.FINISHED.value:
            raise api_error(
                "SESSION_HELPER_EXECUTION_FAILED",
                f"Session helper command ended in state '{state_val}'",
                exit_code=ExitCode.UNAVAILABLE,
                retryable=True,
                suggested_action="check_session_health_and_retry",
                details={
                    "execution_state": state_val,
                    "error_name": getattr(exec_res, "error_name", None),
                },
            )
        return self._extract_execution_stdout(exec_res)

    def session_watchdog_set(
        self,
        name: str,
        *,
        max_duration_seconds: int | None = None,
        idle_timeout_seconds: int | None = None,
        check_interval_seconds: int = 30,
    ):
        from better_colab.watchdog import (
            WatchdogConfig,
            build_watchdog_install_source,
            parse_watchdog_output,
        )

        config = WatchdogConfig(
            max_duration_seconds=max_duration_seconds,
            idle_timeout_seconds=idle_timeout_seconds,
            check_interval_seconds=check_interval_seconds,
        )
        source = build_watchdog_install_source(config)
        stdout = self._run_internal_session_snippet(name, source)
        return parse_watchdog_output(name, stdout)

    def session_watchdog_status(self, name: str):
        from better_colab.watchdog import (
            build_watchdog_status_source,
            parse_watchdog_output,
        )

        stdout = self._run_internal_session_snippet(name, build_watchdog_status_source())
        return parse_watchdog_output(name, stdout)

    def session_watchdog_extend(self, name: str, *, add_seconds: int):
        from better_colab.watchdog import (
            build_watchdog_extend_source,
            parse_watchdog_output,
        )

        stdout = self._run_internal_session_snippet(
            name, build_watchdog_extend_source(add_seconds)
        )
        return parse_watchdog_output(name, stdout)

    def session_watchdog_cancel(self, name: str):
        from better_colab.watchdog import (
            build_watchdog_cancel_source,
            parse_watchdog_output,
        )

        stdout = self._run_internal_session_snippet(name, build_watchdog_cancel_source())
        return parse_watchdog_output(name, stdout)

    def _passive_session_record(self, name: str) -> dict[str, Any] | None:
        """Best-effort passive lookup for one named session without autostarting."""
        try:
            socket_path = self.paths.socket
            if not socket_path.is_socket():
                return None
            controller = ControllerClient(paths=self.paths, connect_timeout=1.0)
            result = controller.request(
                "profile.sessions",
                controller._profile_params(self.profile),
                timeout=1.0,
            )
            for item in result.get("sessions") or []:
                if isinstance(item, dict) and item.get("name") == name:
                    return item
        except Exception:
            return None
        return None

    def ensure_session(
        self,
        name: str,
        *,
        gpu: str | None = None,
        tpu: str | None = None,
        gpu_fallback: list[str] | None = None,
        retries: int = 0,
        backoff: float = 5.0,
        high_mem: bool = False,
        free_only: bool = False,
        max_tier: str | None = None,
        min_balance: float | None = None,
        min_vram_gb: float | None = None,
        refusal_backoff: float = 120.0,
        max_duration_seconds: int | None = None,
        idle_timeout_seconds: int | None = None,
        dry_run: bool = False,
    ) -> Any:
        from better_colab.cost_guards import (
            build_ensure_dry_run_plan,
            enforce_cost_guard,
            validate_cost_guard_policy,
        )
        from better_colab.gpu_allocator import (
            AllocationPolicy,
            allocate_with_policy,
            build_vram_probe_source,
            parse_gpu_candidates,
            parse_vram_probe_mb,
        )

        if isinstance(retries, bool) or not isinstance(retries, int) or retries < 0:
            raise api_error(
                "INVALID_RETRIES",
                "retries must be a non-negative integer",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="use_a_nonnegative_retry_count",
            )
        if (
            isinstance(backoff, bool)
            or not isinstance(backoff, (int, float))
            or not math.isfinite(backoff)
            or backoff <= 0
        ):
            raise api_error(
                "INVALID_BACKOFF",
                "backoff must be a finite positive number of seconds",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="use_a_positive_backoff",
            )
        if tpu is not None and gpu_fallback is not None:
            raise api_error(
                "CONFLICTING_HARDWARE",
                "tpu and gpu_fallback are mutually exclusive",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="choose_gpu_or_tpu",
            )
        if gpu is not None and tpu is not None:
            raise api_error(
                "CONFLICTING_HARDWARE",
                "gpu and tpu are mutually exclusive",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="choose_gpu_or_tpu",
            )

        guard_policy = validate_cost_guard_policy(
            free_only=free_only,
            max_tier=max_tier,
            min_balance=min_balance,
        )
        if max_duration_seconds is not None or idle_timeout_seconds is not None:
            from better_colab.watchdog import WatchdogConfig

            WatchdogConfig(
                max_duration_seconds=max_duration_seconds,
                idle_timeout_seconds=idle_timeout_seconds,
            )

        candidates: list[str | None]
        allowed_hardware: list[str] | None = None
        if gpu is not None or gpu_fallback is not None:
            parsed = parse_gpu_candidates(gpu, gpu_fallback)
            candidates = list(parsed)
            allowed_list = [
                self._hardware_request(gpu=item, tpu=None)[1].value
                for item in candidates
                if item is not None
            ]
            if len(allowed_list) > 1:
                allowed_hardware = allowed_list
        else:
            self._hardware_request(gpu=None, tpu=tpu)
            candidates = [None]

        candidate_labels = [
            (item.upper() if item is not None else (tpu.upper() if tpu else "CPU"))
            for item in candidates
        ]

        if dry_run:
            existing = self._passive_session_record(name)
            return build_ensure_dry_run_plan(
                session=name,
                requested_hardware=candidate_labels[0],
                candidate_hardware=candidate_labels,
                high_mem=high_mem,
                policy=guard_policy,
                existing_endpoint=(
                    str(existing["endpoint"])
                    if existing and existing.get("endpoint")
                    else None
                ),
                existing_hardware=(
                    str(existing["hardware"])
                    if existing and existing.get("hardware")
                    else None
                ),
                usage_fetcher=self.get_usage,
            )

        # Enforce cost guards before touching allocation (fail-closed on unknown usage).
        usage_cache: list[Any] = []

        def _cached_usage():
            if not usage_cache:
                usage_cache.append(self.get_usage())
            return usage_cache[0]

        has_cost_guard = (
            guard_policy.free_only
            or guard_policy.max_tier is not None
            or guard_policy.min_balance is not None
        )
        if has_cost_guard:
            for hw_label in candidate_labels:
                enforce_cost_guard(
                    guard_policy,
                    hardware=hw_label,
                    high_mem=high_mem,
                    usage_fetcher=_cached_usage
                    if guard_policy.min_balance is not None
                    else None,
                )

        # Consent is foreground-only. Only its private cache is shared with the controller.
        self._control_client()

        def _rpc_ensure(candidate_gpu: str | None) -> SessionSummary:
            rpc_kwargs: dict[str, Any] = {
                "name": name,
                "gpu": candidate_gpu,
                "tpu": tpu,
            }
            if allowed_hardware is not None:
                rpc_kwargs["allowed_hardware"] = allowed_hardware
            if high_mem:
                rpc_kwargs["high_mem"] = True
            return SessionSummary.model_validate(
                self._rpc("session.ensure", **rpc_kwargs)
            )

        if len(candidates) == 1 and retries == 0 and min_vram_gb is None:
            summary = _rpc_ensure(candidates[0])
        else:
            alloc_policy = AllocationPolicy(
                retries=retries,
                backoff_seconds=float(backoff),
                refusal_backoff_seconds=float(refusal_backoff),
                min_vram_gb=min_vram_gb,
            )

            def _vram_probe(allocated: SessionSummary) -> int | None:
                stdout = self._run_internal_session_snippet(
                    allocated.name, build_vram_probe_source(), wait_timeout=30.0
                )
                return parse_vram_probe_mb(stdout)

            def _release_undersized(allocated: SessionSummary) -> None:
                self.stop_session(allocated.name)

            outcome = allocate_with_policy(
                candidates=candidates,
                attempt_fn=_rpc_ensure,
                policy=alloc_policy,
                fallback_label=(tpu if tpu is not None else "CPU"),
                vram_probe_fn=_vram_probe if min_vram_gb is not None else None,
                release_fn=_release_undersized if min_vram_gb is not None else None,
                sleep_fn=time.sleep,
            )
            summary = outcome.summary

        if max_duration_seconds is not None or idle_timeout_seconds is not None:
            self.session_watchdog_set(
                summary.name,
                max_duration_seconds=max_duration_seconds,
                idle_timeout_seconds=idle_timeout_seconds,
            )
        return summary

    def list_allocation_intents(
        self, *, state: str | None = None
    ) -> AllocationIntentListResult:
        return AllocationIntentListResult.model_validate(
            self._rpc("session.intents.list", state=state)
        )

    def reconcile_allocation_intents(
        self,
        *,
        name: str | None = None,
        force: bool = False,
        dry_run: bool = False,
    ) -> AllocationIntentReconcileResult:
        return AllocationIntentReconcileResult.model_validate(
            self._rpc(
                "session.intents.reconcile",
                name=name,
                force=force,
                dry_run=dry_run,
            )
        )

    def list_sessions(self) -> SessionListResult:
        return SessionListResult.model_validate(self._rpc("session.list"))

    def stop_session(self, name: str) -> SessionStopResult:
        return SessionStopResult.model_validate(self._rpc("session.stop", name=name))

    def _passive_tracked_endpoints(self) -> dict[str, str]:
        """Best-effort correlation lookup without autostarting controller or touching SQLite."""
        try:
            socket_path = self.paths.socket
            if not socket_path.is_socket():
                return {}
            controller = ControllerClient(paths=self.paths, connect_timeout=1.0)
            result = controller.request(
                "profile.sessions",
                {
                    "profile": {
                        "config_path": str(self.profile.config_path),
                        "auth_provider": self.profile.auth_provider,
                        "oauth_config_path": str(self.profile.oauth_config_path),
                    }
                },
                timeout=1.0,
            )
            sessions = result.get("sessions") or []
            return {
                str(item["endpoint"]): str(item["name"])
                for item in sessions
                if isinstance(item, dict) and item.get("endpoint") and item.get("name")
            }
        except Exception:
            return {}

    def list_remote_sessions(self) -> RemoteSessionListResult:
        """Read control-plane assignments without autostarting the controller."""
        try:
            assignments = self._control_client().list_assignments()
        except (Exception, SystemExit) as error:
            raise api_error(
                "REMOTE_LIST_FAILED",
                "Remote assignment listing failed",
                exit_code=ExitCode.UNAVAILABLE,
                retryable=True,
                suggested_action="check_cli_credentials_and_retry",
            ) from error

        tracked = self._passive_tracked_endpoints()

        def raw_value(item):
            return getattr(item, "value", item)

        def variant_label(item):
            if item is None:
                return None
            name = getattr(item, "name", None)
            if isinstance(name, str):
                return name
            raw = raw_value(item)
            if isinstance(raw, int) and not isinstance(raw, bool):
                return {0: "DEFAULT", 1: "GPU", 2: "TPU"}.get(raw, str(raw))
            return str(raw)

        items: list[RemoteAssignment] = []
        for assignment in assignments:
            endpoint = str(assignment.endpoint)
            acc_val = raw_value(getattr(assignment, "accelerator", None))
            acc_str = str(acc_val) if acc_val is not None else None
            hw_str = "CPU" if acc_str == "NONE" else acc_str
            items.append(
                RemoteAssignment(
                    endpoint=endpoint,
                    variant=variant_label(getattr(assignment, "variant", None)),
                    hardware=hw_str,
                    accelerator=acc_str,
                    machine_shape=raw_value(getattr(assignment, "machine_shape", None)),
                    tracked_session_name=tracked.get(endpoint),
                )
            )
        return RemoteSessionListResult(assignments=items)

    def stop_remote_endpoint(self, endpoint: str) -> RemoteSessionStopResult:
        """Release exactly one endpoint and verify absence from the full remote list."""
        if not isinstance(endpoint, str) or not re.fullmatch(
            r"[A-Za-z0-9_-]{1,256}", endpoint
        ):
            raise api_error(
                "INVALID_ENDPOINT",
                "Provide exactly one remote endpoint",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="list_remote_sessions",
            )
        try:
            control = self._control_client()
            from colab_cli.client import ColabRequestError
            from colab_cli.utils import get_status_code

            try:
                control.unassign(endpoint)
            except ColabRequestError as error:
                if get_status_code(error) != 404:
                    raise
            remaining = control.list_assignments()
            if any(str(a.endpoint) == endpoint for a in remaining):
                raise RuntimeError("endpoint still assigned")
        except (Exception, SystemExit) as error:
            raise api_error(
                "REMOTE_CLEANUP_UNCONFIRMED",
                "Remote cleanup could not be confirmed",
                exit_code=ExitCode.UNAVAILABLE,
                retryable=False,
                suggested_action="list_remote_sessions_and_retry_endpoint",
            ) from error
        return RemoteSessionStopResult(
            endpoint=endpoint, stopped=True, local_bookkeeping_updated=False
        )

    @staticmethod
    def _spawn_keep_alive_process(
        paths: StatePaths,
        profile: ProfileSpec,
        name: str,
        endpoint: str,
        generation: str,
    ) -> int:
        paths.ensure()
        log_path = (
            paths.state_dir
            / f"keep-alive-{profile.profile_id[:12]}-{uuid.uuid4().hex}.log"
        )
        descriptor = os.open(
            log_path,
            os.O_CREAT | os.O_APPEND | os.O_WRONLY,
            0o600,
        )
        log = os.fdopen(descriptor, "ab", buffering=0)
        command = [
            sys.executable,
            "-m",
            "better_colab.keep_alive",
            "--state-dir",
            str(paths.state_dir),
            "--runtime-dir",
            str(paths.runtime_dir),
            "--config",
            str(profile.config_path),
            "--auth",
            profile.auth_provider,
            "--oauth-config",
            str(profile.oauth_config_path),
            "--session",
            name,
            "--endpoint",
            endpoint,
            "--generation",
            generation,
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
        log_path.chmod(0o600)
        return process.pid

    def _spawn_keep_alive(self, name: str, endpoint: str, generation: str) -> int:
        return self._spawn_keep_alive_process(
            self.paths, self.profile, name, endpoint, generation
        )

    @staticmethod
    def _terminate_keep_alive(pid: int) -> None:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGTERM)

    def session_probe(
        self,
        name: str,
        *,
        timeout: float = 10,
    ) -> SessionHealthResult:
        result = ControllerClient(paths=self.paths).session_probe(
            profile=self.profile,
            name=name,
            timeout=timeout,
        )
        return SessionHealthResult.model_validate(result)

    def _drive_runtime_target(self, name: str, *, probe_timeout: float):
        from better_colab.drive_readonly import RuntimeTarget

        session = self._session_connection(name)
        if session is None:
            raise api_error(
                "SESSION_NOT_FOUND",
                f"Session not found: {name}",
                exit_code=ExitCode.NOT_FOUND,
                retryable=False,
                suggested_action="ensure_session",
            )
        health = self.session_probe(name, timeout=probe_timeout)
        if not health.kernel_execution_ready:
            raise api_error(
                "SESSION_NOT_READY",
                f"Session is not execution-ready: {name}",
                exit_code=ExitCode.UNAVAILABLE,
                retryable=True,
                suggested_action="probe_session_and_retry",
            )
        session = self._session_connection(name)
        if session is None:
            raise api_error(
                "SESSION_NOT_FOUND",
                f"Session not found after probe: {name}",
                exit_code=ExitCode.NOT_FOUND,
                retryable=False,
                suggested_action="ensure_session",
            )

        def persist_identity(kernel_id: str, jupyter_session_id: str) -> None:
            self._update_session_connection(
                session,
                kernel_id=kernel_id,
                jupyter_session_id=jupyter_session_id,
            )

        return RuntimeTarget(
            name=session.name,
            url=session.backend_url,
            token=session.runtime_token,
            kernel_id=session.kernel_id,
            session_id=session.jupyter_session_id,
            persist_identity=persist_identity,
        )

    @staticmethod
    def _drive_provider():
        from better_colab.drive_readonly import DriveReadonlyProvider

        return DriveReadonlyProvider()

    def drive_auth_authorize(
        self,
        name: str,
        *,
        oauth_config_path: str | os.PathLike[str] | None = None,
        open_browser: bool = True,
        timeout: float = 600,
    ) -> DriveAuthOperationResult:
        provider = self._drive_provider()
        prepared_authorization = provider.prepare_authorization(
            oauth_config_path,
            timeout=timeout,
        )
        target = self._drive_runtime_target(
            name,
            probe_timeout=min(10, timeout),
        )
        with self.session_lease(name, reconnect=True):
            return provider.authorize(
                target,
                oauth_config_path=oauth_config_path,
                open_browser=open_browser,
                timeout=timeout,
                _prepared_authorization=prepared_authorization,
            )

    def drive_auth_status(self, name: str) -> DriveAuthStatusResult:
        target = self._drive_runtime_target(name, probe_timeout=10)
        with self.session_lease(name, reconnect=True):
            return self._drive_provider().status(target)

    def drive_auth_revoke(
        self,
        name: str,
        *,
        confirm: bool = False,
    ) -> DriveAuthOperationResult:
        if not confirm:
            raise api_error(
                "CONFIRMATION_REQUIRED",
                "Drive credential revocation requires --confirm",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="repeat_with_confirm",
            )
        target = self._drive_runtime_target(name, probe_timeout=10)
        with self.session_lease(name, reconnect=True):
            return self._drive_provider().revoke(target)

    def drive_auth_clear(
        self,
        name: str,
        *,
        confirm: bool = False,
    ) -> DriveAuthOperationResult:
        if not confirm:
            raise api_error(
                "CONFIRMATION_REQUIRED",
                "Local Drive credential deletion requires --confirm",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="repeat_with_confirm",
            )
        target = self._drive_runtime_target(name, probe_timeout=10)
        with self.session_lease(name, reconnect=True):
            return self._drive_provider().clear(target)

    @contextlib.contextmanager
    def session_lease(
        self,
        name: str,
        *,
        reconnect: bool = True,
    ) -> Iterator[None]:
        controller = ControllerClient(paths=self.paths)
        acquired = controller.acquire_session_lease(
            profile=self.profile,
            name=name,
        )
        lease_id = acquired["lease_id"]
        try:
            yield
        finally:
            controller.release_session_lease(
                profile=self.profile,
                name=name,
                lease_id=lease_id,
                reconnect=reconnect,
            )

    def start_execution(
        self,
        *,
        session: str,
        source: str | bytes,
        provenance: dict[str, Any],
        expected_source_sha256: str | None = None,
        idempotency_key: str | None = None,
        execution_timeout: float | None = None,
        detach: bool = False,
        wait_timeout: float | None = None,
        secret_names: list[str] | None = None,
        secrets_file: str | os.PathLike[str] | None = None,
        dry_run: bool = False,
    ) -> Any:
        if detach and wait_timeout is not None:
            raise api_error(
                "CONFLICTING_FLAGS",
                "detach and wait_timeout are mutually exclusive",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="choose_detach_or_wait_timeout",
            )
        if isinstance(source, bytes):
            try:
                source_text = source.decode("utf-8")
            except UnicodeDecodeError as error:
                raise api_error(
                    "SOURCE_NOT_UTF8",
                    "Execution source must be valid UTF-8",
                    exit_code=ExitCode.USAGE,
                    retryable=False,
                    suggested_action="provide_utf8_source",
                ) from error
        else:
            source_text = source
        source_bytes = source_text.encode("utf-8")
        digest = hashlib.sha256(source_bytes).hexdigest()
        if expected_source_sha256 is not None:
            expected = expected_source_sha256.removeprefix("sha256:").lower()
            if expected != digest:
                raise api_error(
                    "SOURCE_HASH_MISMATCH",
                    "Source changed since it was inspected",
                    exit_code=ExitCode.CONFLICT,
                    retryable=False,
                    suggested_action="reinspect_source",
                    details={
                        "expected": f"sha256:{expected}",
                        "actual": f"sha256:{digest}",
                    },
                )
        validated_secret_names: list[str] = []
        loaded_secrets: dict[str, str] | None = None
        if secret_names:
            from better_colab.secrets import (
                load_named_secrets,
                validate_secret_names,
            )

            validated_secret_names = validate_secret_names(secret_names)
            if not dry_run:
                loaded_secrets = load_named_secrets(
                    validated_secret_names,
                    secrets_file=Path(secrets_file) if secrets_file is not None else None,
                )

        if dry_run:
            from better_colab.cost_guards import ExecutionStartDryRunResult

            warnings: list[str] = []
            if self._passive_session_record(session) is None:
                warnings.append(
                    f"Session '{session}' not observed in passive local controller state"
                )
            return ExecutionStartDryRunResult(
                dry_run=True,
                session=session,
                would_queue=True,
                source_sha256=f"sha256:{digest}",
                source_bytes=len(source_bytes),
                idempotency_key=idempotency_key,
                existing_execution_id=None,
                idempotency_conflict=False,
                secrets_requested=validated_secret_names,
                warnings=warnings,
            )

        controller = ControllerClient(paths=self.paths)
        start_kwargs: dict[str, Any] = {
            "profile": self.profile,
            "execution_id": str(uuid.uuid4()),
            "session": session,
            "source": source_text,
            "provenance": provenance,
            "idempotency_key": idempotency_key,
            "execution_timeout": execution_timeout,
        }
        if validated_secret_names and loaded_secrets:
            start_kwargs["secret_names"] = validated_secret_names
            start_kwargs["secrets"] = loaded_secrets
        queued = controller.start_execution(**start_kwargs)
        result = ExecutionResult.model_validate(queued)
        if detach:
            return result
        return self.wait_execution(
            result.execution_id,
            timeout=wait_timeout,
        )

    def execution_status(
        self,
        execution_id: str,
        *,
        include: list[str] | None = None,
    ) -> ExecutionResult:
        result = ControllerClient(paths=self.paths).execution_status(
            profile=self.profile,
            execution_id=execution_id,
            include=include,
        )
        return ExecutionResult.model_validate(result)

    def wait_execution(
        self,
        execution_id: str,
        *,
        timeout: float | None = None,
        cursor: str | None = None,
        max_bytes: int = DEFAULT_OUTPUT_PAGE_BYTES,
    ) -> ExecutionWaitResult:
        result = ControllerClient(paths=self.paths).wait_execution(
            profile=self.profile,
            execution_id=execution_id,
            timeout=timeout,
            cursor=cursor,
            max_bytes=max_bytes,
        )
        return ExecutionWaitResult.model_validate(result)

    def execution_output(
        self,
        execution_id: str,
        *,
        cursor: str | None = None,
        max_bytes: int = DEFAULT_OUTPUT_PAGE_BYTES,
    ) -> OutputPage:
        result = ControllerClient(paths=self.paths).execution_output(
            profile=self.profile,
            execution_id=execution_id,
            cursor=cursor,
            max_bytes=max_bytes,
        )
        return OutputPage.model_validate(result)

    def cancel_execution(self, execution_id: str) -> ExecutionResult:
        result = ControllerClient(paths=self.paths).cancel_execution(
            profile=self.profile,
            execution_id=execution_id,
        )
        return ExecutionResult.model_validate(result)

    def list_executions(
        self,
        *,
        session: str | None = None,
        cursor: str | None = None,
        limit: int = DEFAULT_EXECUTION_LIMIT,
    ) -> ExecutionListResult:
        result = ControllerClient(paths=self.paths).list_executions(
            profile=self.profile,
            session=session,
            cursor=cursor,
            limit=limit,
        )
        return ExecutionListResult.model_validate(result)

    def start_batch(
        self,
        *,
        session: str,
        notebook: str | os.PathLike[str],
        cell_ids: list[str] | None = None,
        cell_indexes: list[int] | None = None,
        continue_on_error: bool = False,
        detach: bool = False,
        wait_timeout: float | None = None,
    ) -> BatchResult | BatchWaitResult:
        if detach and wait_timeout is not None:
            raise api_error(
                "CONFLICTING_FLAGS",
                "detach and wait_timeout are mutually exclusive",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="choose_detach_or_wait_timeout",
            )
        cells = _notebook_document(notebook).execution_cells(
            cell_ids=cell_ids,
            indexes=cell_indexes,
        )
        members = [
            {
                "execution_id": str(uuid.uuid4()),
                "source": cell.source,
                "provenance": {
                    "kind": "notebook_cell",
                    "path": cell.path,
                    "notebook_id": cell.notebook_id,
                    "cell_id": cell.cell_id,
                    "cell_index": cell.index,
                },
            }
            for cell in cells
        ]
        batch_id = str(uuid.uuid4())
        result = ControllerClient(paths=self.paths).start_batch(
            profile=self.profile,
            batch_id=batch_id,
            session=session,
            members=members,
            continue_on_error=continue_on_error,
        )
        started = BatchResult.model_validate(result)
        if detach:
            return started
        return self.wait_batch(started.batch_id, timeout=wait_timeout)

    def batch_status(self, batch_id: str) -> BatchResult:
        result = ControllerClient(paths=self.paths).batch_status(
            profile=self.profile,
            batch_id=batch_id,
        )
        return BatchResult.model_validate(result)

    def wait_batch(
        self,
        batch_id: str,
        *,
        timeout: float | None = None,
    ) -> BatchWaitResult:
        result = ControllerClient(paths=self.paths).wait_batch(
            profile=self.profile,
            batch_id=batch_id,
            timeout=timeout,
        )
        return BatchWaitResult.model_validate(result)

    def cancel_batch(self, batch_id: str) -> BatchResult:
        result = ControllerClient(paths=self.paths).cancel_batch(
            profile=self.profile,
            batch_id=batch_id,
        )
        return BatchResult.model_validate(result)

    def notebook_cells(
        self,
        path: str | os.PathLike[str],
        *,
        cursor: str | None = None,
        limit: int = DEFAULT_NOTEBOOK_CELL_LIMIT,
    ) -> NotebookCellsResult:
        return _notebook_document(path).cells(cursor=cursor, limit=limit)

    def notebook_cell(
        self,
        path: str | os.PathLike[str],
        *,
        cell_id: str | None = None,
        index: int | None = None,
    ) -> NotebookCell:
        return _notebook_document(path).cell(cell_id=cell_id, index=index)

    def update_notebook_cell(
        self,
        path: str | os.PathLike[str],
        *,
        source: str,
        cell_id: str | None = None,
        index: int | None = None,
        expected_sha256: str | None = None,
    ) -> NotebookCell:
        return _notebook_document(path).update_source(
            source=source,
            cell_id=cell_id,
            index=index,
            expected_sha256=expected_sha256,
        )

    def assign_notebook_ids(
        self,
        path: str | os.PathLike[str],
        *,
        expected_notebook_sha256: str,
    ) -> NotebookIdsResult:
        return _notebook_document(path).assign_ids(
            expected_notebook_sha256=expected_notebook_sha256,
        )

    def write_notebook_output(
        self,
        execution_id: str,
    ) -> NotebookWriteResult:
        return NotebookWriteResult.model_validate(
            self._rpc("notebook.write_output", execution_id=execution_id)
        )

    @staticmethod
    def _validate_transfer_options(
        *,
        retries: int | None = None,
        timeout: float | None = None,
        chunk_mb: int | None = None,
        concurrency: int = 1,
    ) -> None:
        if retries is not None and (
            isinstance(retries, bool) or not isinstance(retries, int) or retries < 0
        ):
            raise api_error(
                "INVALID_RETRIES",
                "retries must be a non-negative integer",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="use_a_nonnegative_retry_count",
            )
        if timeout is not None and (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise api_error(
                "INVALID_TIMEOUT",
                "timeout must be a finite positive number of seconds",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="use_a_positive_timeout",
            )
        if chunk_mb is not None and (
            isinstance(chunk_mb, bool)
            or not isinstance(chunk_mb, int)
            or chunk_mb < 1
            or chunk_mb > 64
        ):
            raise api_error(
                "INVALID_CHUNK_SIZE",
                "chunk_mb must be an integer between 1 and 64",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="use_a_supported_chunk_size",
            )
        if (
            isinstance(concurrency, bool)
            or not isinstance(concurrency, int)
            or concurrency < 1
            or concurrency > 8
        ):
            raise api_error(
                "INVALID_CONCURRENCY",
                "concurrency must be an integer between 1 and 8",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="use_a_supported_concurrency",
            )

    @contextlib.contextmanager
    def _file_service_context(
        self,
        session: str | None,
        *,
        retries: int | None = None,
        timeout: float | None = None,
        chunk_mb: int | None = None,
        concurrency: int = 1,
    ):
        from better_colab.files import RemoteFileService

        contents_cls = ContentsClient
        if contents_cls is None:
            from colab_cli.contents import ContentsClient as _ContentsClient

            contents_cls = _ContentsClient
        connection = self._session_connection(session)
        kwargs: dict[str, Any] = {
            "pool_maxsize": max(4, concurrency),
            "refresh_auth": lambda: self._refresh_session_connection(
                connection.name, force=True
            ),
        }
        if retries is not None:
            kwargs["retries"] = retries
        if timeout is not None:
            kwargs["timeout"] = timeout
        if chunk_mb is not None:
            kwargs["chunk_bytes"] = int(chunk_mb) * 1024 * 1024
        contents = contents_cls(connection, **kwargs)
        try:
            yield RemoteFileService(connection.name, contents)
        finally:
            close = getattr(contents, "close", None)
            if callable(close):
                close()

    def _file_service(self, session: str | None):
        from better_colab.files import RemoteFileService

        contents_cls = ContentsClient
        if contents_cls is None:
            from colab_cli.contents import ContentsClient as _ContentsClient

            contents_cls = _ContentsClient
        connection = self._session_connection(session)
        return RemoteFileService(
            connection.name,
            contents_cls(
                connection,
                refresh_auth=lambda: self._refresh_session_connection(
                    connection.name, force=True
                ),
            ),
        )

    def file_ls(
        self,
        session: str | None = None,
        path: str = "content",
        *,
        cursor: str | None = None,
        limit: int = DEFAULT_NOTEBOOK_CELL_LIMIT,
    ) -> FileListResult:
        with self._file_service_context(session) as service:
            return service.ls(path, cursor=cursor, limit=limit)

    def file_stat(self, session: str | None, path: str) -> FileStatResult:
        with self._file_service_context(session) as service:
            return service.stat(path)

    def file_mkdir(self, session: str | None, path: str) -> FileStatResult:
        with self._file_service_context(session) as service:
            return service.mkdir(path)

    def file_upload(
        self,
        session: str | None,
        local_path: str | os.PathLike[str],
        remote_path: str,
        *,
        recursive: bool = False,
        retries: int | None = None,
        timeout: float | None = None,
        chunk_mb: int | None = None,
        skip_existing: bool = False,
        concurrency: int = 1,
        compress: bool = False,
        progress: Callable[[Any], None] | None = None,
        include_ignored: bool = False,
        ignore_patterns: list[str] | None = None,
    ) -> FileTransferResult:
        self._validate_transfer_options(
            retries=retries,
            timeout=timeout,
            chunk_mb=chunk_mb,
            concurrency=concurrency,
        )
        if compress and skip_existing:
            raise api_error(
                "CONFLICTING_FLAGS",
                "--compress cannot be combined with --skip-existing",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="choose_compress_or_skip_existing",
            )
        if compress:
            return self._file_upload_compressed(
                session,
                local_path,
                remote_path,
                recursive=recursive,
                retries=retries,
                timeout=timeout,
                chunk_mb=chunk_mb,
                progress=progress,
                include_ignored=include_ignored,
                ignore_patterns=ignore_patterns,
            )
        with self._file_service_context(
            session,
            retries=retries,
            timeout=timeout,
            chunk_mb=chunk_mb,
            concurrency=concurrency,
        ) as service:
            kwargs: dict[str, Any] = {"recursive": recursive}
            if skip_existing:
                kwargs["skip_existing"] = True
            if concurrency != 1:
                kwargs["concurrency"] = concurrency
            if progress is not None:
                kwargs["progress"] = progress
            if include_ignored:
                kwargs["include_ignored"] = True
            if ignore_patterns is not None:
                kwargs["ignore_patterns"] = ignore_patterns
            return service.upload(local_path, remote_path, **kwargs)

    def _file_upload_compressed(
        self,
        session: str | None,
        local_path: str | os.PathLike[str],
        remote_path: str,
        *,
        recursive: bool = False,
        retries: int | None = None,
        timeout: float | None = None,
        chunk_mb: int | None = None,
        progress: Callable[[Any], None] | None = None,
        include_ignored: bool = False,
        ignore_patterns: list[str] | None = None,
    ) -> FileTransferResult:
        from better_colab.files import (
            DEFAULT_UPLOAD_IGNORE_PATTERNS,
            _matches_ignore_pattern,
            normalize_remote_path,
        )

        local = Path(local_path)
        normalized = normalize_remote_path(remote_path)
        if local.is_symlink() and local.is_dir():
            raise api_error(
                "UNSAFE_LOCAL_SYMLINK",
                f"Refusing to traverse symlinked directory: {local}",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="pass_a_regular_directory",
            )
        if not local.exists():
            raise api_error(
                "LOCAL_FILE_NOT_FOUND",
                f"Local path not found: {local}",
                exit_code=ExitCode.NOT_FOUND,
                retryable=False,
                suggested_action="check_local_path",
            )
        is_dir = local.is_dir()
        if is_dir and not recursive:
            raise api_error(
                "DIRECTORY_REQUIRES_RECURSIVE",
                f"Local path is a directory; pass --recursive: {local}",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="retry_with_recursive",
            )
        if not is_dir and not local.is_file():
            raise api_error(
                "LOCAL_FILE_NOT_FOUND",
                f"Local file not found: {local}",
                exit_code=ExitCode.NOT_FOUND,
                retryable=False,
                suggested_action="check_local_path",
            )

        effective_ignores: tuple[str, ...] = (
            ()
            if include_ignored and not ignore_patterns
            else (
                tuple(ignore_patterns)
                if include_ignored and ignore_patterns
                else (
                    tuple(DEFAULT_UPLOAD_IGNORE_PATTERNS) + tuple(ignore_patterns or ())
                )
            )
        )
        file_count = 0
        dir_count = 0
        with tempfile.NamedTemporaryFile(suffix=".tar.gz", delete=False) as tmp_handle:
            tmp_path = Path(tmp_handle.name)
        try:
            with tarfile.open(tmp_path, "w:gz", compresslevel=6) as tar:
                if is_dir:
                    for current_root, dirnames, filenames in os.walk(
                        local, followlinks=False
                    ):
                        current = Path(current_root)
                        dirnames.sort()
                        filenames.sort()
                        kept_dirs: list[str] = []
                        for dirname in dirnames:
                            candidate = current / dirname
                            rel = candidate.relative_to(local).as_posix()
                            if effective_ignores and _matches_ignore_pattern(
                                rel, dirname, effective_ignores
                            ):
                                continue
                            if candidate.is_symlink():
                                raise api_error(
                                    "UNSAFE_LOCAL_SYMLINK",
                                    f"Refusing to traverse local symlink: {candidate}",
                                    exit_code=ExitCode.USAGE,
                                    retryable=False,
                                    suggested_action="remove_symlinks_from_upload_tree",
                                )
                            kept_dirs.append(dirname)
                            tar.add(candidate, arcname=rel, recursive=False)
                            dir_count += 1
                        dirnames[:] = kept_dirs
                        for filename in filenames:
                            candidate = current / filename
                            rel = candidate.relative_to(local).as_posix()
                            if effective_ignores and _matches_ignore_pattern(
                                rel, filename, effective_ignores
                            ):
                                continue
                            if candidate.is_symlink():
                                raise api_error(
                                    "UNSAFE_LOCAL_SYMLINK",
                                    f"Refusing to upload local symlink: {candidate}",
                                    exit_code=ExitCode.USAGE,
                                    retryable=False,
                                    suggested_action="remove_symlinks_from_upload_tree",
                                )
                            tar.add(candidate, arcname=rel, recursive=False)
                            file_count += 1
                else:
                    if local.is_symlink():
                        raise api_error(
                            "UNSAFE_LOCAL_SYMLINK",
                            f"Refusing to upload local symlink: {local}",
                            exit_code=ExitCode.USAGE,
                            retryable=False,
                            suggested_action="pass_a_regular_file",
                        )
                    tar.add(local, arcname="payload", recursive=False)
                    file_count = 1

            staging_remote = f"content/.bc-upload-{uuid.uuid4().hex}.tar.gz"
            with self._file_service_context(
                session,
                retries=retries,
                timeout=timeout,
                chunk_mb=chunk_mb,
            ) as service:
                upload_kwargs: dict[str, Any] = {}
                if progress is not None:
                    upload_kwargs["progress"] = progress
                uploaded = service.upload(tmp_path, staging_remote, **upload_kwargs)
                target_fs = "/" + normalized
                archive_fs = "/" + staging_remote
                if is_dir:
                    extract_code = (
                        "import os, tarfile\n"
                        "from pathlib import Path\n"
                        f"_arch = Path({archive_fs!r})\n"
                        f"_dest = Path({target_fs!r})\n"
                        "_dest.mkdir(parents=True, exist_ok=True)\n"
                        "_dest_resolved = _dest.resolve()\n"
                        "with tarfile.open(_arch, 'r:gz') as _tf:\n"
                        "    for _m in _tf.getmembers():\n"
                        "        if not (_m.isreg() or _m.isdir()):\n"
                        "            raise ValueError(f'Unsupported tar entry: {_m.name}')\n"
                        "        _p = (_dest_resolved / _m.name).resolve()\n"
                        "        if not _p.is_relative_to(_dest_resolved):\n"
                        "            raise ValueError(f'Unsafe tar entry: {_m.name}')\n"
                        "    if hasattr(tarfile, 'data_filter'):\n"
                        "        _tf.extractall(_dest_resolved, filter='data')\n"
                        "    else:\n"
                        "        _tf.extractall(_dest_resolved)\n"
                    )
                else:
                    extract_code = (
                        "import os, shutil, tarfile, tempfile\n"
                        "from pathlib import Path\n"
                        f"_arch = Path({archive_fs!r})\n"
                        f"_dest = Path({target_fs!r})\n"
                        "_dest.parent.mkdir(parents=True, exist_ok=True)\n"
                        "with tarfile.open(_arch, 'r:gz') as _tf:\n"
                        "    _m = _tf.getmember('payload')\n"
                        "    with _tf.extractfile(_m) as _src, tempfile.NamedTemporaryFile(dir=_dest.parent, delete=False) as _tmp:\n"
                        "        shutil.copyfileobj(_src, _tmp)\n"
                        "        _tmp_name = _tmp.name\n"
                        "    os.replace(_tmp_name, _dest)\n"
                    )
                try:
                    exec_res = self.start_execution(
                        session=service.session_name,
                        source=extract_code,
                        provenance={"kind": "stdin"},
                        detach=False,
                        wait_timeout=300,
                    )
                    state_val = str(getattr(exec_res.state, "value", exec_res.state))
                    if state_val != ExecutionState.FINISHED.value:
                        raise api_error(
                            "COMPRESSED_EXTRACT_FAILED",
                            f"Remote archive extraction ended in state '{state_val}'",
                            exit_code=ExitCode.UNAVAILABLE,
                            retryable=True,
                            suggested_action="retry_upload_without_compress_or_inspect_execution",
                            details={
                                "execution_state": state_val,
                                "error_name": exec_res.error_name,
                            },
                        )
                finally:
                    with contextlib.suppress(Exception):
                        service.contents.rm(staging_remote)

                return FileTransferResult(
                    session=service.session_name,
                    operation="upload",
                    local_path=str(local),
                    remote_path=normalized,
                    byte_size=uploaded.byte_size,
                    files_transferred=file_count,
                    directories_created=dir_count,
                    sha256=uploaded.sha256,
                    chunks=uploaded.chunks,
                )
        finally:
            with contextlib.suppress(FileNotFoundError):
                tmp_path.unlink()

    def file_download(
        self,
        session: str | None,
        remote_path: str,
        local_path: str | os.PathLike[str],
        *,
        recursive: bool = False,
        expected_sha256: str | None = None,
        retries: int | None = None,
        timeout: float | None = None,
        skip_existing: bool = False,
        progress: Callable[[Any], None] | None = None,
        min_free_mb: int | None = None,
    ) -> FileTransferResult:
        self._validate_transfer_options(retries=retries, timeout=timeout)
        with self._file_service_context(
            session, retries=retries, timeout=timeout
        ) as service:
            kwargs: dict[str, Any] = {
                "recursive": recursive,
                "expected_sha256": expected_sha256,
            }
            if skip_existing:
                kwargs["skip_existing"] = True
            if progress is not None:
                kwargs["progress"] = progress
            if min_free_mb is not None:
                kwargs["min_free_mb"] = min_free_mb
            return service.download(remote_path, local_path, **kwargs)

    def file_rm(
        self,
        session: str | None,
        path: str,
        *,
        recursive: bool = False,
    ) -> FileDeleteResult:
        with self._file_service_context(session) as service:
            return service.rm(path, recursive=recursive)

    def close(self) -> None:
        pass

    def __enter__(self) -> BetterColabClient:
        return self

    def __exit__(self, *_args) -> None:
        self.close()
