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

"""End-to-end deterministic integration tests for Tier 1 & Tier 2 capabilities.

Exercises the full wired ``better-colab`` CLI, ``BetterColabClient``,
``ControllerServer``, ``ExecutionCoordinator``, ``RemoteFileService``,
``AccountStore``, and ``DriveFsCredentialStore`` with zero live network calls.
"""

from __future__ import annotations

import asyncio
import base64
from collections import namedtuple
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import queue
import subprocess
import tarfile
import threading
import traceback as tb_mod
from typing import Any
from unittest.mock import MagicMock
import uuid

import pytest
from typer.testing import CliRunner

from better_colab.accounts import AccountStore
from better_colab.cli import app as better_app
from better_colab.client import BetterColabClient
from better_colab.controller import ControllerServer
from better_colab.drive_mount import DriveFsCredentialStore
from better_colab.errors import ExitCode, api_error
from better_colab.kernel_transport import KernelEvent, PreparedExecution
from better_colab.models import (
    ExecutionState,
    ExecutionWaitResult,
    OutputEvent,
    OutputPage,
    SessionListResult,
    SessionSummary,
)
from better_colab.storage import DurableStore, ProfileSpec, StatePaths, StoredSession
from colab_cli.client import ColabRequestError
from colab_cli.consumption import ConsumptionUserInfo

runner = CliRunner()


def _parse_json(output: str) -> dict[str, Any]:
    return json.loads(output.strip())


def _fake_stored_session(name: str = "trainer") -> StoredSession:
    return StoredSession(
        profile_id="prof-test-1",
        name=name,
        endpoint="m-s-endpoint-1",
        backend_url="https://runtime.example",
        runtime_token="tok-private-value",
        hardware="A100",
        variant="GPU",
        generation="gen-1",
        created_at="2026-12-08T00:00:00Z",
        updated_at="2026-12-08T00:00:00Z",
    )


def _event(
    channel: str, message_type: str, parent_id: str, content: dict[str, Any]
) -> KernelEvent:
    return KernelEvent(
        channel=channel,
        message={
            "header": {"msg_type": message_type, "msg_id": str(uuid.uuid4())},
            "parent_header": {"msg_id": parent_id},
            "content": content,
        },
    )


class _RealExecTransport:
    """Fake KernelTransportAdapter that executes code in an isolated namespace."""

    kernel_id = "kernel-secret-e2e"
    jupyter_session_id = "jupyter-secret-e2e"

    def __init__(self) -> None:
        self.events: queue.Queue[KernelEvent] = queue.Queue()
        self.namespace: dict[str, Any] = {}
        self.counter = 0
        self.dispatched_codes: list[str] = []

    def prepare_execution(self, code: str) -> PreparedExecution:
        self.counter += 1
        message_id = f"msg-{self.counter}"
        return PreparedExecution(
            message_id=message_id,
            message={
                "header": {"msg_id": message_id, "msg_type": "execute_request"},
                "msg_id": message_id,
                "msg_type": "execute_request",
                "parent_header": {},
                "metadata": {},
                "content": {"code": code},
            },
        )

    def send(self, prepared: PreparedExecution) -> None:
        message_id = prepared.message_id
        code = prepared.message["content"]["code"]
        self.dispatched_codes.append(code)

        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        reply: dict[str, Any]

        try:
            with (
                contextlib.redirect_stdout(stdout_buf),
                contextlib.redirect_stderr(stderr_buf),
            ):
                exec(compile(code, "<fake-kernel>", "exec"), self.namespace)  # noqa: S102
        except Exception as exc:
            formatted_tb = tb_mod.format_exception(type(exc), exc, exc.__traceback__)
            if stdout_buf.getvalue():
                self.events.put(
                    _event(
                        "iopub",
                        "stream",
                        message_id,
                        {"name": "stdout", "text": stdout_buf.getvalue()},
                    )
                )
            if stderr_buf.getvalue():
                self.events.put(
                    _event(
                        "iopub",
                        "stream",
                        message_id,
                        {"name": "stderr", "text": stderr_buf.getvalue()},
                    )
                )
            self.events.put(
                _event(
                    "iopub",
                    "error",
                    message_id,
                    {
                        "ename": type(exc).__name__,
                        "evalue": str(exc),
                        "traceback": formatted_tb,
                    },
                )
            )
            reply = {
                "status": "error",
                "ename": type(exc).__name__,
                "evalue": str(exc),
                "traceback": formatted_tb,
            }
        else:
            if stdout_buf.getvalue():
                self.events.put(
                    _event(
                        "iopub",
                        "stream",
                        message_id,
                        {"name": "stdout", "text": stdout_buf.getvalue()},
                    )
                )
            if stderr_buf.getvalue():
                self.events.put(
                    _event(
                        "iopub",
                        "stream",
                        message_id,
                        {"name": "stderr", "text": stderr_buf.getvalue()},
                    )
                )
            reply = {"status": "ok", "execution_count": self.counter}

        self.events.put(_event("shell", "execute_reply", message_id, reply))
        self.events.put(
            _event(
                "iopub",
                "status",
                message_id,
                {"execution_state": "idle"},
            )
        )

    def next_event(self, *, timeout: float | None = None) -> KernelEvent:
        try:
            return self.events.get(timeout=timeout)
        except queue.Empty as error:
            raise TimeoutError from error

    def interrupt(self) -> None:
        pass

    def close(self) -> None:
        pass


@contextlib.contextmanager
def _running_controller(paths: StatePaths, transport: _RealExecTransport):
    """Run a real ControllerServer on a dedicated asyncio event-loop thread."""
    loop = asyncio.new_event_loop()
    server = ControllerServer(
        paths=paths,
        transport_factory=lambda _session: transport,
    )
    ready = threading.Event()
    startup_error: list[BaseException] = []

    def _thread_main() -> None:
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(server.start())
        except BaseException as exc:
            startup_error.append(exc)
            ready.set()
            return
        ready.set()
        loop.run_forever()
        loop.run_until_complete(server.close())
        loop.close()

    thread = threading.Thread(target=_thread_main, daemon=True)
    thread.start()
    ready.wait(timeout=5.0)
    if startup_error:
        raise startup_error[0]
    try:
        yield server
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=5.0)


@pytest.fixture
def isolated_cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> StatePaths:
    """Isolate Better Colab state/runtime/accounts/drivefs paths per test."""
    paths = StatePaths(
        state_dir=tmp_path / "state",
        runtime_dir=tmp_path / "run",
    )
    monkeypatch.setenv("COLAB_CLI_ACCOUNTS_DIR", str(tmp_path / "accounts-root"))
    monkeypatch.setenv(
        "BETTER_COLAB_DRIVEFS_CREDENTIALS",
        str(tmp_path / "drivefs" / "credentials.json"),
    )
    monkeypatch.delenv("BETTER_COLAB_ACCOUNT", raising=False)
    monkeypatch.delenv("COLAB_ACCOUNT", raising=False)
    monkeypatch.setattr(StatePaths, "discover", classmethod(lambda cls: paths))
    return paths


# ---------------------------------------------------------------------------
# 1. `better-colab usage` & `better-colab usage --all`
# ---------------------------------------------------------------------------


def test_usage_single_and_all_with_auth_failure_not_converted_to_empty(
    isolated_cli_env: StatePaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = AccountStore()
    ok_acct = store.add_account("acct_ok", email="ok@example.com", activate=True)
    err_acct = store.add_account("acct_err", email="err@example.com")

    def fake_control_client(self: BetterColabClient) -> Any:
        ctrl = MagicMock()
        token_path_str = str(self.profile.token_path or "")
        if token_path_str == err_acct.token_path:
            resp = MagicMock(status_code=401, reason="Unauthorized")
            ctrl.get_consumption_user_info.side_effect = ColabRequestError(
                "unauthorized", request=MagicMock(), response=resp
            )
        else:
            ctrl.get_consumption_user_info.return_value = ConsumptionUserInfo(
                paidComputeUnitsBalance=120.5,
                consumptionRateHourly=4.82,
                assignmentsCount=2,
            )
        return ctrl

    monkeypatch.setattr(BetterColabClient, "_control_client", fake_control_client)

    single = runner.invoke(better_app, ["usage", "--format", "json"])
    assert single.exit_code == 0, single.output
    single_payload = _parse_json(single.output)
    assert single_payload["ok"] is True
    assert single_payload["result"]["paid_compute_units_balance"] == 120.5
    assert single_payload["result"]["consumption_rate_hourly"] == 4.82
    assert single_payload["result"]["assignments_count"] == 2

    all_res = runner.invoke(better_app, ["usage", "--all", "--format", "json"])
    assert all_res.exit_code == 0, all_res.output
    all_payload = _parse_json(all_res.output)
    assert all_payload["ok"] is True
    by_name = {
        entry["account"]: entry for entry in all_payload["result"]["accounts"]
    }
    assert set(by_name) == {ok_acct.name, err_acct.name}
    assert by_name["acct_ok"]["ok"] is True
    assert by_name["acct_ok"]["paid_compute_units_balance"] == 120.5
    # Rule 27: auth failure MUST stay ok=False with an error, never empty success.
    assert by_name["acct_err"]["ok"] is False
    assert by_name["acct_err"].get("error")
    assert all_payload["result"]["total_balance"] == 120.5
    assert all_payload["result"]["total_assignments_count"] == 2


# ---------------------------------------------------------------------------
# 2. `better-colab session ensure` dry-run, cost guards, entitlement pruning, VRAM
# ---------------------------------------------------------------------------


def test_session_ensure_dry_run_high_mem_and_candidates(
    isolated_cli_env: StatePaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rpc_mock = MagicMock(side_effect=AssertionError("dry-run must not call _rpc"))
    ctrl_mock = MagicMock()
    ctrl_mock.get_consumption_user_info.return_value = ConsumptionUserInfo(
        paidComputeUnitsBalance=85.0,
        consumptionRateHourly=0.0,
        assignmentsCount=0,
    )
    monkeypatch.setattr(BetterColabClient, "_rpc", rpc_mock)
    monkeypatch.setattr(BetterColabClient, "_control_client", lambda self: ctrl_mock)

    result = runner.invoke(
        better_app,
        [
            "session",
            "ensure",
            "trainer",
            "--gpu",
            "H100,A100",
            "--high-mem",
            "--dry-run",
            "--format",
            "json",
        ],
    )
    assert result.exit_code == 0, result.output
    payload = _parse_json(result.output)
    assert payload["ok"] is True
    res = payload["result"]
    assert res["dry_run"] is True
    assert res["session"] == "trainer"
    assert res["will_allocate"] is True
    assert res["reusing_session"] is False
    assert res["requested_hardware"] == "h100"
    assert res["candidate_hardware"] == ["h100", "a100"]
    assert res["high_mem"] is True
    assert res["cost_guard_passed"] is True
    assert res["current_balance"] == 85.0
    assert rpc_mock.call_count == 0


def test_session_ensure_free_only_rejects_before_control_client_or_rpc(
    isolated_cli_env: StatePaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctrl_mock = MagicMock(side_effect=AssertionError("must not call _control_client"))
    rpc_mock = MagicMock(side_effect=AssertionError("must not call _rpc"))
    monkeypatch.setattr(BetterColabClient, "_control_client", ctrl_mock)
    monkeypatch.setattr(BetterColabClient, "_rpc", rpc_mock)

    result = runner.invoke(
        better_app,
        [
            "session",
            "ensure",
            "trainer",
            "--gpu",
            "A100",
            "--free-only",
            "--format",
            "json",
        ],
    )
    assert result.exit_code == int(ExitCode.USAGE), result.output
    payload = _parse_json(result.output)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "COST_GUARD_REJECTED"
    assert ctrl_mock.call_count == 0
    assert rpc_mock.call_count == 0


def test_session_ensure_min_balance_fails_closed_when_usage_unknown(
    isolated_cli_env: StatePaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rpc_mock = MagicMock(side_effect=AssertionError("must not call _rpc"))
    monkeypatch.setattr(BetterColabClient, "_rpc", rpc_mock)
    monkeypatch.setattr(
        BetterColabClient,
        "get_usage",
        MagicMock(
            side_effect=api_error(
                "USAGE_FETCH_FAILED",
                "Backend unavailable",
                exit_code=ExitCode.UNAVAILABLE,
                retryable=True,
                suggested_action="retry",
            )
        ),
    )

    result = runner.invoke(
        better_app,
        [
            "session",
            "ensure",
            "trainer",
            "--gpu",
            "T4",
            "--min-balance",
            "50",
            "--format",
            "json",
        ],
    )
    assert result.exit_code == int(ExitCode.UNAVAILABLE), result.output
    payload = _parse_json(result.output)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "USAGE_UNKNOWN"
    assert rpc_mock.call_count == 0


def test_session_ensure_prunes_entitlement_rejected_gpu_and_allocates_fallback(
    isolated_cli_env: StatePaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(BetterColabClient, "_control_client", lambda self: MagicMock())
    tried_gpus: list[str | None] = []
    a100_attempts = 0

    def fake_rpc(self: BetterColabClient, method: str, **params: Any) -> dict[str, Any]:
        nonlocal a100_attempts
        assert method == "session.ensure"
        candidate = params.get("gpu")
        tried_gpus.append(candidate)
        if candidate == "H100":
            raise api_error(
                "ENTITLEMENT_REJECTED",
                "Backend rejected accelerator H100 for this account tier",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="choose_entitled_hardware",
                details={"status_code": 400},
            )
        a100_attempts += 1
        if a100_attempts == 1:
            raise api_error(
                "GPU_CAPACITY_UNAVAILABLE",
                "No A100 capacity right now",
                exit_code=ExitCode.UNAVAILABLE,
                retryable=True,
                suggested_action="retry",
                details={"status_code": 503},
            )
        return SessionSummary(
            name=params["name"],
            endpoint="m-s-a100-ok",
            hardware="A100",
            variant="GPU",
            status="created",
        ).to_wire()

    monkeypatch.setattr(BetterColabClient, "_rpc", fake_rpc)

    result = runner.invoke(
        better_app,
        [
            "session",
            "ensure",
            "trainer",
            "--gpu",
            "H100,A100",
            "--retries",
            "1",
            "--backoff",
            "0.01",
            "--format",
            "json",
        ],
    )
    assert result.exit_code == 0, result.output
    payload = _parse_json(result.output)
    assert payload["ok"] is True
    assert payload["result"]["hardware"] == "A100"
    assert payload["result"]["endpoint"] == "m-s-a100-ok"
    # Cycle 0 tries H100 (pruned) then A100 (503); cycle 1 ONLY retries A100.
    assert tried_gpus == ["H100", "A100", "A100"]


def test_session_ensure_min_vram_releases_undersized_and_accepts_80gb(
    isolated_cli_env: StatePaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(BetterColabClient, "_control_client", lambda self: MagicMock())
    alloc_counter = 0
    stopped_sessions: list[str] = []

    def fake_rpc(self: BetterColabClient, method: str, **params: Any) -> dict[str, Any]:
        nonlocal alloc_counter
        if method == "session.ensure":
            alloc_counter += 1
            return SessionSummary(
                name=params["name"],
                endpoint=f"m-s-a100-{alloc_counter}",
                hardware="A100",
                variant="GPU",
                status="created",
            ).to_wire()
        if method == "session.stop":
            stopped_sessions.append(params["name"])
            return {"name": params["name"], "stopped": True}
        raise AssertionError(f"unexpected RPC {method}")

    vram_responses = iter(
        [
            json.dumps({"vram_mb": 40960}) + "\n",
            json.dumps({"vram_mb": 81920}) + "\n",
        ]
    )

    monkeypatch.setattr(BetterColabClient, "_rpc", fake_rpc)
    monkeypatch.setattr(
        BetterColabClient,
        "_run_internal_session_snippet",
        lambda self, name, source, *, wait_timeout=30.0: next(vram_responses),
    )

    result = runner.invoke(
        better_app,
        [
            "session",
            "ensure",
            "trainer",
            "--gpu",
            "A100",
            "--min-vram",
            "70",
            "--retries",
            "1",
            "--backoff",
            "0.01",
            "--format",
            "json",
        ],
    )
    assert result.exit_code == 0, result.output
    payload = _parse_json(result.output)
    assert payload["ok"] is True
    assert payload["result"]["endpoint"] == "m-s-a100-2"
    assert stopped_sessions == ["trainer"]


# ---------------------------------------------------------------------------
# 3. `better-colab session watchdog set|status|extend|cancel`
# ---------------------------------------------------------------------------


def test_session_watchdog_cli_lifecycle(
    isolated_cli_env: StatePaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snippets_seen: list[str] = []
    responses = iter(
        [
            json.dumps(
                {
                    "active": True,
                    "pid": 4242,
                    "started_at": "2026-12-08T00:00:00Z",
                    "deadline_at": "2026-12-08T01:00:00Z",
                    "max_duration_seconds": 3600,
                    "idle_timeout_seconds": 900,
                }
            ),
            json.dumps(
                {
                    "active": True,
                    "pid": 4242,
                    "deadline_at": "2026-12-08T01:00:00Z",
                    "idle_seconds": 12.5,
                }
            ),
            json.dumps(
                {
                    "active": True,
                    "pid": 4242,
                    "deadline_at": "2026-12-08T01:10:00Z",
                    "max_duration_seconds": 4200,
                }
            ),
            json.dumps(
                {
                    "active": False,
                    "pid": None,
                    "triggered_reason": "cancelled",
                }
            ),
        ]
    )

    def fake_snippet(
        self: BetterColabClient, name: str, source: str, *, wait_timeout: float = 30.0
    ) -> str:
        assert name == "trainer"
        snippets_seen.append(source)
        return next(responses) + "\n"

    monkeypatch.setattr(
        BetterColabClient, "_run_internal_session_snippet", fake_snippet
    )

    set_res = runner.invoke(
        better_app,
        [
            "session",
            "watchdog",
            "set",
            "trainer",
            "--max-duration",
            "3600",
            "--idle-timeout",
            "900",
            "--format",
            "json",
        ],
    )
    assert set_res.exit_code == 0, set_res.output
    set_payload = _parse_json(set_res.output)
    assert set_payload["ok"] is True
    assert set_payload["result"]["active"] is True
    assert set_payload["result"]["pid"] == 4242
    assert set_payload["result"]["max_duration_seconds"] == 3600
    assert set_payload["result"]["idle_timeout_seconds"] == 900

    status_res = runner.invoke(
        better_app,
        ["session", "watchdog", "status", "trainer", "--format", "json"],
    )
    assert status_res.exit_code == 0, status_res.output
    status_payload = _parse_json(status_res.output)
    assert status_payload["result"]["active"] is True
    assert status_payload["result"]["idle_seconds"] == 12.5

    extend_res = runner.invoke(
        better_app,
        [
            "session",
            "watchdog",
            "extend",
            "trainer",
            "--add-seconds",
            "600",
            "--format",
            "json",
        ],
    )
    assert extend_res.exit_code == 0, extend_res.output
    extend_payload = _parse_json(extend_res.output)
    assert extend_payload["result"]["deadline_at"] == "2026-12-08T01:10:00Z"

    cancel_res = runner.invoke(
        better_app,
        ["session", "watchdog", "cancel", "trainer", "--format", "json"],
    )
    assert cancel_res.exit_code == 0, cancel_res.output
    cancel_payload = _parse_json(cancel_res.output)
    assert cancel_payload["result"]["active"] is False
    assert len(snippets_seen) == 4


# ---------------------------------------------------------------------------
# 4. End-to-end Controller + ExecutionCoordinator secret injection & multi-sink scrubbing
# ---------------------------------------------------------------------------


def test_e2e_controller_secret_injection_and_zero_leak_across_all_sinks(
    tmp_path: Path,
) -> None:
    paths = StatePaths(
        state_dir=tmp_path / "state",
        runtime_dir=tmp_path / "run",
    )
    profile = ProfileSpec.from_values(
        config_path=tmp_path / "sessions.json",
        auth_provider="oauth2",
        oauth_config_path=tmp_path / "oauth.json",
    )
    with DurableStore(paths=paths, profile=profile) as store:
        store.upsert_session(
            name="trainer",
            endpoint="m-s-secret-e2e",
            backend_url="https://runtime.example",
            runtime_token="runtime-secret-token",
            hardware="A100",
            variant="GPU",
        )

    canary = "CANARY_SECRET_E2E_9f8e7d6c5b4a"
    canary_b64 = base64.b64encode(canary.encode("utf-8")).decode("ascii")
    expected_digest = hashlib.sha256(canary.encode("utf-8")).hexdigest()

    secrets_file = tmp_path / "secrets.env"
    secrets_file.write_text(f"MY_API_KEY={canary}\n", encoding="utf-8")
    secrets_file.chmod(0o600)

    transport = _RealExecTransport()
    with _running_controller(paths, transport):
        client = BetterColabClient(
            config_path=profile.config_path,
            auth_provider=profile.auth_provider,
            oauth_config_path=profile.oauth_config_path,
            paths=paths,
        )
        # Ensure host process env is clean before and after execution.
        assert "MY_API_KEY" not in os.environ

        user_code = (
            "import hashlib, os, sys\n"
            "_val = os.environ['MY_API_KEY']\n"
            "verified_sha = hashlib.sha256(_val.encode('utf-8')).hexdigest()\n"
            "print(f'stdout leaked {_val}')\n"
            "print(f'stderr leaked {_val}', file=sys.stderr)\n"
            "del _val\n"
            "raise RuntimeError(f'boom {os.environ[\"MY_API_KEY\"]}')\n"
        )
        wait_res = client.start_execution(
            session="trainer",
            source=user_code,
            provenance={"kind": "stdin"},
            secret_names=["MY_API_KEY"],
            secrets_file=secrets_file,
            detach=False,
            wait_timeout=10.0,
        )

        # 1. Confirm executed code actually observed os.environ["MY_API_KEY"] == canary
        #    and env was restored cleanly afterwards.
        assert wait_res.state == ExecutionState.ERROR
        assert transport.namespace.get("verified_sha") == expected_digest
        assert "MY_API_KEY" not in os.environ

        # 2(a). Canary absent from execution output events, paginated output & artifacts.
        output_page = client.execution_output(wait_res.execution_id)
        for serialized_payload in (
            json.dumps(wait_res.to_wire()),
            json.dumps(output_page.to_wire()),
        ):
            assert canary not in serialized_payload
            assert canary_b64 not in serialized_payload
        assert any(
            event.text and "<redacted>" in event.text
            for event in output_page.events
        )
        if paths.artifacts_dir.exists():
            for artifact in paths.artifacts_dir.rglob("*"):
                if artifact.is_file():
                    raw = artifact.read_bytes()
                    assert canary.encode("utf-8") not in raw
                    assert canary_b64.encode("ascii") not in raw

        # 2(b). Canary absent from sources/ directory, entire state_dir & SQLite DB raw bytes.
        assert paths.sources_dir.exists()
        for src_file in paths.sources_dir.rglob("*"):
            if src_file.is_file():
                raw = src_file.read_bytes()
                assert canary.encode("utf-8") not in raw
                assert canary_b64.encode("ascii") not in raw

        assert paths.database.exists()
        for disk_file in (
            list(paths.state_dir.rglob("*")) + list(paths.runtime_dir.rglob("*"))
        ):
            if disk_file.is_file():
                raw = disk_file.read_bytes()
                assert canary.encode("utf-8") not in raw
                assert canary_b64.encode("ascii") not in raw

        # 2(c). Canary absent from execution status traceback & error_value.
        status = client.execution_status(
            wait_res.execution_id,
            include=["traceback", "transitions", "provenance"],
        )
        status_wire = json.dumps(status.to_wire())
        assert canary not in status_wire
        assert canary_b64 not in status_wire
        assert status.error_value is not None
        assert "<redacted>" in status.error_value
        assert status.traceback is not None
        assert any("<redacted>" in line for line in status.traceback)

        # 2(d). Canary and wrapper helper absent from executed notebook globals().
        assert "__bc_sec_run" not in transport.namespace
        for key, val in transport.namespace.items():
            assert canary not in str(key)
            assert canary not in repr(val)
            assert canary_b64 not in repr(val)


# ---------------------------------------------------------------------------
# 5. `better-colab execution start --secret ... --dry-run`
# ---------------------------------------------------------------------------


def test_execution_start_dry_run_with_secret_never_reads_secret_values(
    isolated_cli_env: StatePaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = tmp_path / "train.py"
    script.write_text("import os\nprint(bool(os.environ.get('MY_API_KEY')))\n", encoding="utf-8")
    # Point to a secrets file containing a canary AND forbid parse_env_file from running.
    canary = "CANARY_DRY_RUN_NEVER_READ_777"
    secrets_file = tmp_path / "secrets.env"
    secrets_file.write_text(f"MY_API_KEY={canary}\n", encoding="utf-8")
    secrets_file.chmod(0o600)

    monkeypatch.setattr(
        "better_colab.secrets.load_named_secrets",
        MagicMock(side_effect=AssertionError("dry-run must not load secret values")),
    )

    result = runner.invoke(
        better_app,
        [
            "execution",
            "start",
            "--session",
            "trainer",
            "--file",
            str(script),
            "--secret",
            "MY_API_KEY",
            "--secrets-file",
            str(secrets_file),
            "--dry-run",
            "--format",
            "json",
        ],
    )
    assert result.exit_code == 0, result.output
    assert canary not in result.output
    payload = _parse_json(result.output)
    assert payload["ok"] is True
    assert payload["result"]["dry_run"] is True
    assert payload["result"]["would_queue"] is True
    assert payload["result"]["secrets_requested"] == ["MY_API_KEY"]


# ---------------------------------------------------------------------------
# 6. `better-colab file upload --recursive` (standard & --compress) & `download --min-free-mb`
# ---------------------------------------------------------------------------


class _FakeContentsClient:
    """In-memory stub of ContentsClient recording uploaded files & archives."""

    def __init__(self, _connection: Any, **_kwargs: Any) -> None:
        self.uploaded_files: dict[str, bytes] = {}
        self.created_dirs: list[str] = []
        self.deleted_paths: list[str] = []
        self.remote_files: dict[str, bytes] = {
            "content/big.bin": b"0" * (2 * 1024 * 1024),
        }

    def mkdir(self, path: str) -> dict[str, Any]:
        self.created_dirs.append(path)
        return {"path": path, "name": path.rsplit("/", 1)[-1], "type": "directory"}

    def upload_with_metadata(
        self,
        local_path: str | Path,
        remote_path: str,
        *,
        progress: Any = None,
        file_index: int = 1,
        files_total: int = 1,
    ) -> dict[str, Any]:
        data = Path(local_path).read_bytes()
        self.uploaded_files[remote_path] = data
        return {
            "byte_size": len(data),
            "sha256": f"sha256:{hashlib.sha256(data).hexdigest()}",
            "chunks": 1,
        }

    def stat(self, path: str) -> dict[str, Any]:
        if path in self.remote_files:
            return {
                "path": path,
                "name": path.rsplit("/", 1)[-1],
                "type": "file",
                "size": len(self.remote_files[path]),
            }
        raise FileNotFoundError(path)

    def rm(self, path: str) -> None:
        self.deleted_paths.append(path)

    def close(self) -> None:
        pass


def test_file_upload_recursive_ignores_and_compress_and_download_disk_guard(
    isolated_cli_env: StatePaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tree = tmp_path / "project"
    (tree / ".git").mkdir(parents=True)
    (tree / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    (tree / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (tree / "key.pem").write_text("PRIVATE KEY\n", encoding="utf-8")
    (tree / "src").mkdir()
    (tree / "src" / "app.py").write_text("print('ok')\n", encoding="utf-8")

    created_clients: list[_FakeContentsClient] = []

    def make_contents(connection: Any, **kwargs: Any) -> _FakeContentsClient:
        inst = _FakeContentsClient(connection, **kwargs)
        created_clients.append(inst)
        return inst

    monkeypatch.setattr("better_colab.client.ContentsClient", make_contents)
    monkeypatch.setattr(
        BetterColabClient,
        "_session_connection",
        lambda self, name=None: _fake_stored_session(name or "trainer"),
    )

    # Standard recursive upload: skips .env, .git/, key.pem by default.
    res_default = runner.invoke(
        better_app,
        [
            "file",
            "upload",
            str(tree),
            "content/proj",
            "-s",
            "trainer",
            "--recursive",
            "--format",
            "json",
        ],
    )
    assert res_default.exit_code == 0, res_default.output
    uploaded_default = set(created_clients[-1].uploaded_files.keys())
    assert uploaded_default == {"content/proj/src/app.py"}

    # Standard recursive upload with --include-ignored: includes all sensitive files.
    res_inc = runner.invoke(
        better_app,
        [
            "file",
            "upload",
            str(tree),
            "content/proj",
            "-s",
            "trainer",
            "--recursive",
            "--include-ignored",
            "--format",
            "json",
        ],
    )
    assert res_inc.exit_code == 0, res_inc.output
    uploaded_inc = set(created_clients[-1].uploaded_files.keys())
    assert uploaded_inc == {
        "content/proj/.env",
        "content/proj/.git/config",
        "content/proj/key.pem",
        "content/proj/src/app.py",
    }

    # Compressed recursive upload: inspect tar.gz archive members before & with --include-ignored.
    finished_exec = ExecutionWaitResult(
        execution_id=str(uuid.uuid4()),
        session="trainer",
        state=ExecutionState.FINISHED,
        source_sha256="sha256:" + "0" * 64,
        output_complete=True,
        created_at="2026-12-08T00:00:00Z",
        updated_at="2026-12-08T00:00:00Z",
        wait_timed_out=False,
        output=OutputPage(
            execution_id=str(uuid.uuid4()),
            events=[],
            has_more=False,
        ),
    )
    monkeypatch.setattr(
        BetterColabClient,
        "start_execution",
        lambda self, **_kwargs: finished_exec,
    )

    res_cmp = runner.invoke(
        better_app,
        [
            "file",
            "upload",
            str(tree),
            "content/proj",
            "-s",
            "trainer",
            "--recursive",
            "--compress",
            "--format",
            "json",
        ],
    )
    assert res_cmp.exit_code == 0, res_cmp.output
    tar_bytes = next(iter(created_clients[-1].uploaded_files.values()))
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tf:
        default_members = {m.name for m in tf.getmembers() if m.isfile()}
    assert default_members == {"src/app.py"}

    res_cmp_inc = runner.invoke(
        better_app,
        [
            "file",
            "upload",
            str(tree),
            "content/proj",
            "-s",
            "trainer",
            "--recursive",
            "--compress",
            "--include-ignored",
            "--format",
            "json",
        ],
    )
    assert res_cmp_inc.exit_code == 0, res_cmp_inc.output
    tar_bytes_inc = next(iter(created_clients[-1].uploaded_files.values()))
    with tarfile.open(fileobj=io.BytesIO(tar_bytes_inc), mode="r:gz") as tf:
        inc_members = {m.name for m in tf.getmembers() if m.isfile()}
    assert inc_members == {".env", ".git/config", "key.pem", "src/app.py"}

    # Download with --min-free-mb rejects when local disk free space is too low.
    DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])
    monkeypatch.setattr(
        "better_colab.files.shutil.disk_usage",
        lambda _p: DiskUsage(total=100 * 1024 * 1024, used=90 * 1024 * 1024, free=10 * 1024 * 1024),
    )
    dl_res = runner.invoke(
        better_app,
        [
            "file",
            "download",
            "content/big.bin",
            str(tmp_path / "big.bin"),
            "-s",
            "trainer",
            "--min-free-mb",
            "64",
            "--format",
            "json",
        ],
    )
    assert dl_res.exit_code == int(ExitCode.CONFLICT), dl_res.output
    dl_payload = _parse_json(dl_res.output)
    assert dl_payload["ok"] is False
    assert dl_payload["error"]["code"] == "INSUFFICIENT_LOCAL_DISK"


# ---------------------------------------------------------------------------
# 7. `better-colab account` CRUD + `-a` global flag + `session list --all`
# ---------------------------------------------------------------------------


def test_account_cli_lifecycle_global_flag_and_session_list_all(
    isolated_cli_env: StatePaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add1 = runner.invoke(
        better_app,
        ["account", "add", "acct1", "--email", "one@example.com", "--format", "json"],
    )
    assert add1.exit_code == 0, add1.output
    acct1_info = _parse_json(add1.output)["result"]["account"]

    add2 = runner.invoke(
        better_app,
        ["account", "add", "acct2", "--auth", "adc", "--format", "json"],
    )
    assert add2.exit_code == 0, add2.output

    listed = runner.invoke(better_app, ["account", "list", "--format", "json"])
    assert listed.exit_code == 0, listed.output
    assert [a["name"] for a in _parse_json(listed.output)["result"]["accounts"]] == [
        "acct1",
        "acct2",
    ]

    used = runner.invoke(better_app, ["account", "use", "acct1", "--format", "json"])
    assert used.exit_code == 0, used.output
    assert _parse_json(used.output)["result"]["account"]["active"] is True

    current = runner.invoke(better_app, ["account", "current", "--format", "json"])
    assert current.exit_code == 0, current.output
    assert _parse_json(current.output)["result"]["active_account"] == "acct1"

    renamed = runner.invoke(
        better_app,
        ["account", "rename", "acct2", "acct2b", "--format", "json"],
    )
    assert renamed.exit_code == 0, renamed.output
    acct2b_info = _parse_json(renamed.output)["result"]["account"]
    assert acct2b_info["name"] == "acct2b"

    # Global `-a acct1` flag routes BetterColabClient to acct1's isolated paths.
    observed_profiles: list[ProfileSpec] = []

    def fake_list_sessions(self: BetterColabClient) -> SessionListResult:
        observed_profiles.append(self.profile)
        if str(self.profile.token_path) == acct2b_info["token_path"]:
            raise api_error(
                "AUTHORIZATION_FAILED",
                "ADC expired for acct2b",
                exit_code=ExitCode.AUTH,
                retryable=False,
                suggested_action="reauthenticate",
            )
        return SessionListResult(
            sessions=[
                SessionSummary(
                    name="s-acct1",
                    endpoint="m-s-1",
                    hardware="T4",
                    variant="GPU",
                )
            ]
        )

    monkeypatch.setattr(BetterColabClient, "list_sessions", fake_list_sessions)

    targeted = runner.invoke(
        better_app, ["-a", "acct1", "session", "list", "--format", "json"]
    )
    assert targeted.exit_code == 0, targeted.output
    assert _parse_json(targeted.output)["result"]["sessions"][0]["name"] == "s-acct1"
    assert str(observed_profiles[-1].config_path) == acct1_info["config_path"]
    assert str(observed_profiles[-1].token_path) == acct1_info["token_path"]

    # `session list --all --format json` runs across both accounts and preserves errors.
    all_sessions = runner.invoke(
        better_app, ["session", "list", "--all", "--format", "json"]
    )
    assert all_sessions.exit_code == 0, all_sessions.output
    all_payload = _parse_json(all_sessions.output)["result"]
    assert all_payload["succeeded"] == 1
    assert all_payload["failed"] == 1
    entries = {e["account"]: e for e in all_payload["entries"]}
    assert entries["acct1"]["ok"] is True
    assert entries["acct1"]["data"]["sessions"][0]["name"] == "s-acct1"
    assert entries["acct2b"]["ok"] is False
    assert entries["acct2b"]["error_code"] == "AUTHORIZATION_FAILED"

    # Remove inactive then force-remove active.
    rem2 = runner.invoke(
        better_app, ["account", "remove", "acct2b", "--format", "json"]
    )
    assert rem2.exit_code == 0, rem2.output
    rem1_blocked = runner.invoke(
        better_app, ["account", "remove", "acct1", "--format", "json"]
    )
    assert rem1_blocked.exit_code == int(ExitCode.CONFLICT)
    rem1 = runner.invoke(
        better_app, ["account", "remove", "acct1", "--force", "--format", "json"]
    )
    assert rem1.exit_code == 0, rem1.output


# ---------------------------------------------------------------------------
# 8. `better-colab drive-mount consent-status|status|mount|umount|clear`
# ---------------------------------------------------------------------------


def test_drive_mount_cli_lifecycle_and_writable_gate(
    isolated_cli_env: StatePaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    initial = runner.invoke(
        better_app, ["drive-mount", "consent-status", "--format", "json"]
    )
    assert initial.exit_code == 0, initial.output
    assert _parse_json(initial.output)["result"]["configured"] is False

    secret_canary = "CANARY_DRIVEFS_REFRESH_TOKEN_999"
    DriveFsCredentialStore().save_credentials(
        {
            "refresh_token": secret_canary,
            "client_id": "client-id.apps.googleusercontent.com",
            "client_secret": "CANARY_DRIVEFS_CLIENT_SECRET_999",
            "scopes": ["https://www.googleapis.com/auth/drive.readonly"],
            "account_hint": "drive-user@example.com",
        }
    )

    configured = runner.invoke(
        better_app, ["drive-mount", "consent-status", "--format", "json"]
    )
    assert configured.exit_code == 0, configured.output
    assert secret_canary not in configured.output
    assert "CANARY_DRIVEFS_CLIENT_SECRET_999" not in configured.output
    cfg_result = _parse_json(configured.output)["result"]
    assert cfg_result["configured"] is True
    assert cfg_result["account_hint"] == "drive-user@example.com"

    # Writable mount without --confirm-full-drive MUST be rejected before execution.
    start_exec_spy = MagicMock()
    monkeypatch.setattr(BetterColabClient, "start_execution", start_exec_spy)
    rejected = runner.invoke(
        better_app,
        ["drive-mount", "mount", "-s", "trainer", "--writable", "--format", "json"],
    )
    assert rejected.exit_code == int(ExitCode.USAGE), rejected.output
    assert (
        _parse_json(rejected.output)["error"]["code"]
        == "DRIVE_MOUNT_CONFIRMATION_REQUIRED"
    )
    assert start_exec_spy.call_count == 0

    def _exec_stdout(payload: dict[str, Any]) -> ExecutionWaitResult:
        eid = str(uuid.uuid4())
        return ExecutionWaitResult(
            execution_id=eid,
            session="trainer",
            state=ExecutionState.FINISHED,
            source_sha256="sha256:" + "a" * 64,
            output_complete=True,
            created_at="2026-12-08T00:00:00Z",
            updated_at="2026-12-08T00:00:00Z",
            wait_timed_out=False,
            output=OutputPage(
                execution_id=eid,
                events=[
                    OutputEvent(
                        cursor="c1_1",
                        event_type="stream",
                        stream="stdout",
                        text=json.dumps(payload) + "\n",
                    )
                ],
                has_more=False,
            ),
        )

    responses = iter(
        [
            _exec_stdout(
                {
                    "mounted": True,
                    "mountpoint": "/content/drive",
                    "read_only": True,
                    "error": None,
                }
            ),
            _exec_stdout(
                {
                    "mounted": True,
                    "mountpoint": "/content/drive",
                    "read_only": True,
                    "error": None,
                }
            ),
            _exec_stdout(
                {
                    "mounted": False,
                    "mountpoint": "/content/drive",
                    "read_only": True,
                    "error": None,
                }
            ),
        ]
    )
    monkeypatch.setattr(
        BetterColabClient,
        "start_execution",
        lambda self, **_kwargs: next(responses),
    )

    mounted = runner.invoke(
        better_app, ["drive-mount", "mount", "-s", "trainer", "--format", "json"]
    )
    assert mounted.exit_code == 0, mounted.output
    assert _parse_json(mounted.output)["result"]["mounted"] is True
    assert _parse_json(mounted.output)["result"]["action"] == "mounted"

    status = runner.invoke(
        better_app, ["drive-mount", "status", "-s", "trainer", "--format", "json"]
    )
    assert status.exit_code == 0, status.output
    assert _parse_json(status.output)["result"]["mounted"] is True
    assert _parse_json(status.output)["result"]["action"] == "status"

    umount = runner.invoke(
        better_app, ["drive-mount", "umount", "-s", "trainer", "--format", "json"]
    )
    assert umount.exit_code == 0, umount.output
    assert _parse_json(umount.output)["result"]["mounted"] is False
    assert _parse_json(umount.output)["result"]["action"] == "unmounted"

    cleared = runner.invoke(better_app, ["drive-mount", "clear", "--format", "json"])
    assert cleared.exit_code == 0, cleared.output
    assert _parse_json(cleared.output)["result"]["cleared"] is True


# ---------------------------------------------------------------------------
# 9. `better-colab ssh run|forward` & `capabilities --limit 100`
# ---------------------------------------------------------------------------


def test_ssh_run_and_forward_cli_wiring(
    isolated_cli_env: StatePaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    priv = tmp_path / "id_ed25519"
    pub = tmp_path / "id_ed25519.pub"
    priv.write_text("FAKE-PRIVATE-KEY\n", encoding="utf-8")
    pub.write_text(
        "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKeyForIntegration test@example\n",
        encoding="utf-8",
    )

    monkeypatch.setattr("better_colab.ssh_commands.shutil.which", lambda _b: "/usr/bin/ssh")
    captured_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured_cmds.append(list(cmd))
        return subprocess.CompletedProcess(
            cmd, returncode=0, stdout="gpu-ready\n", stderr=""
        )

    monkeypatch.setattr("better_colab.ssh_commands.subprocess.run", fake_run)

    run_res = runner.invoke(
        better_app,
        [
            "ssh",
            "run",
            "trainer",
            "-i",
            str(pub),
            "--format",
            "json",
            "--",
            "echo",
            "gpu-ready",
        ],
    )
    assert run_res.exit_code == 0, run_res.output
    run_payload = _parse_json(run_res.output)
    assert run_payload["ok"] is True
    assert run_payload["result"]["session"] == "trainer"
    assert run_payload["result"]["exit_code"] == 0
    assert run_payload["result"]["stdout"] == "gpu-ready\n"
    assert any("ProxyCommand=" in part and "ssh proxy trainer" in part for part in captured_cmds[0])

    fwd_res = runner.invoke(
        better_app,
        ["ssh", "forward", "trainer", "8080", "6006", "-i", str(pub)],
    )
    assert fwd_res.exit_code == 0, fwd_res.output
    assert "-N" in captured_cmds[1]
    assert "-L" in captured_cmds[1]
    assert "127.0.0.1:8080:127.0.0.1:6006" in captured_cmds[1]


def test_capabilities_lists_all_tier1_and_tier2_commands(
    isolated_cli_env: StatePaths,
) -> None:
    res = runner.invoke(
        better_app, ["capabilities", "--limit", "100", "--format", "json"]
    )
    assert res.exit_code == 0, res.output
    payload = _parse_json(res.output)
    assert payload["ok"] is True
    commands_by_name = {
        cmd["name"]: {arg["name"] for arg in cmd["arguments"]}
        for cmd in payload["result"]["commands"]
    }

    expected_commands = {
        "usage",
        "account add",
        "account current",
        "account list",
        "account remove",
        "account rename",
        "account use",
        "drive-mount clear",
        "drive-mount consent-status",
        "drive-mount mount",
        "drive-mount status",
        "drive-mount umount",
        "session watchdog cancel",
        "session watchdog extend",
        "session watchdog set",
        "session watchdog status",
        "ssh forward",
        "ssh proxy",
        "ssh run",
    }
    missing = expected_commands - set(commands_by_name)
    assert not missing, f"Missing capability entries: {sorted(missing)}"

    assert {
        "high_mem",
        "free_only",
        "max_tier",
        "min_balance",
        "min_vram",
        "refusal_backoff",
        "max_duration",
        "idle_timeout",
        "dry_run",
    }.issubset(commands_by_name["session ensure"])
    assert {"secret", "secrets_file", "dry_run"}.issubset(
        commands_by_name["execution start"]
    )
    assert {"include_ignored", "ignore"}.issubset(commands_by_name["file upload"])
    assert "min_free_mb" in commands_by_name["file download"]
    assert "all" in commands_by_name["session list"]
