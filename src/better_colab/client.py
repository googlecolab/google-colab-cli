"""Synchronous public facade for Better Colab."""

from __future__ import annotations

import hashlib
import contextlib
import os
import platform
import re
import signal
import subprocess
import sys
import uuid
from importlib.metadata import PackageNotFoundError, version
from typing import Any
from collections.abc import Iterator
from pydantic import ValidationError

from better_colab.capabilities import get_capabilities
from better_colab.controller_client import ControllerClient
from better_colab.errors import BetterColabError, ExitCode, api_error
from better_colab.models import (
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
    ExecutionWaitResult,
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
        paths: StatePaths | None = None,
    ):
        self.paths = paths or StatePaths.discover()
        self.profile = ProfileSpec.from_values(
            config_path=config_path,
            auth_provider=auth_provider,
            oauth_config_path=oauth_config_path,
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

        credentials = get_credentials(
            str(self.profile.oauth_config_path),
            provider=AuthProvider(self.profile.auth_provider),
        )
        return Client(Prod(), credentials)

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

    def ensure_session(
        self, name: str, *, gpu: str | None = None, tpu: str | None = None
    ) -> SessionSummary:
        self._hardware_request(gpu=gpu, tpu=tpu)
        # Consent is foreground-only. Only its private cache is shared with the controller.
        self._control_client()
        return SessionSummary.model_validate(
            self._rpc("session.ensure", name=name, gpu=gpu, tpu=tpu)
        )

    def list_sessions(self) -> SessionListResult:
        return SessionListResult.model_validate(self._rpc("session.list"))

    def stop_session(self, name: str) -> SessionStopResult:
        return SessionStopResult.model_validate(self._rpc("session.stop", name=name))

    def list_remote_sessions(self) -> RemoteSessionListResult:
        """Read control-plane assignments without touching controller state."""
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

        def value(item):
            return getattr(item, "value", item)

        return RemoteSessionListResult(
            assignments=[
                RemoteAssignment(
                    endpoint=str(a.endpoint),
                    variant=value(getattr(a, "variant", None)),
                    hardware=value(getattr(a, "accelerator", None)),
                    machine_shape=value(getattr(a, "machine_shape", None)),
                )
                for a in assignments
            ]
        )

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

    def _spawn_keep_alive(self, name: str, endpoint: str, generation: str) -> int:
        self.paths.ensure()
        log_path = (
            self.paths.state_dir
            / f"keep-alive-{self.profile.profile_id[:12]}-{uuid.uuid4().hex}.log"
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
            str(self.paths.state_dir),
            "--runtime-dir",
            str(self.paths.runtime_dir),
            "--config",
            str(self.profile.config_path),
            "--auth",
            self.profile.auth_provider,
            "--oauth-config",
            str(self.profile.oauth_config_path),
            "--session",
            name,
            "--endpoint",
            endpoint,
            "--generation",
            generation,
        ]
        try:
            process = subprocess.Popen(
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

    @staticmethod
    def _terminate_keep_alive(pid: int) -> None:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass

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
    ) -> ExecutionResult | ExecutionWaitResult:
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
        digest = hashlib.sha256(source_text.encode("utf-8")).hexdigest()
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
        controller = ControllerClient(paths=self.paths)
        queued = controller.start_execution(
            profile=self.profile,
            execution_id=str(uuid.uuid4()),
            session=session,
            source=source_text,
            provenance=provenance,
            idempotency_key=idempotency_key,
            execution_timeout=execution_timeout,
        )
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

    def close(self) -> None:
        pass

    def __enter__(self) -> BetterColabClient:
        return self

    def __exit__(self, *_args) -> None:
        self.close()
