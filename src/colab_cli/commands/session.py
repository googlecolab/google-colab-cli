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
import os
import subprocess
import sys
import time
import uuid
from typing import Any
import typer
from typing import Annotated

from better_colab.durable_commands import _client_from_cli_state
from better_colab.errors import ExitCode, api_error
from better_colab.legacy import (
    emit_error as emit_json_error,
    emit_success as emit_json_success,
    resolve_session as resolve_json_session,
    session_result,
    wants_json,
)
from better_colab.session_commands import (
    _format_operation as _format_durable_operation,
    _render_health as _render_durable_health,
    _render_list as _render_durable_list,
    _render_stop as _render_durable_stop,
    _render_summary as _render_durable_summary,
)
from colab_cli.client import (
    Accelerator,
    ColabRequestError,
    PostAssignmentResponse,
    Variant,
    resolve_assign_shape,
)
from colab_cli.utils import get_status_code
from colab_cli.state import SessionState
from colab_cli.runtime import ColabRuntime


def _is_scope_error(e: Exception) -> bool:
    """True if a ColabRequestError's response body indicates a missing OAuth scope.

    The frontend returns a `google.rpc.Status` with `code=7` (PERMISSION_DENIED)
    and a `DebugInfo` payload mentioning `SCOPE_NOT_PERMITTED` /
    "insufficient authentication scopes". Match on either substring so we
    don't depend on the exact wording of one of them.
    """
    body = getattr(e, "response_body", None) or ""
    body_str = str(body)
    return (
        "SCOPE_NOT_PERMITTED" in body_str
        or "insufficient authentication scopes" in body_str
    )


def _scope_remediation_message(provider) -> str:
    """User-facing remediation hint, tailored per auth provider.

    Keep-alive is a Tunnel Frontend ping against the Colab session backend
    (colab.research.google.com), authenticated with the user's own Gaia bearer
    token — the same credential and host used to assign the VM. A missing-scope
    error here is rare (assignment would normally have failed first), but if it
    happens the fix is to re-authenticate with the standard Colab scopes.
    """
    # Importing locally to avoid a circular import at module load time.
    from colab_cli.auth import AuthProvider

    common = (
        "Keeping the session alive requires valid Colab credentials for "
        "colab.research.google.com."
    )
    if provider == AuthProvider.ADC:
        return (
            f"{common}\n"
            "Re-authenticate ADC with the standard Colab scopes (the "
            "cloud-platform and openid scopes are required by gcloud itself):\n"
            "  gcloud auth application-default login \\\n"
            "      --scopes=openid,"
            "https://www.googleapis.com/auth/cloud-platform,"
            "https://www.googleapis.com/auth/userinfo.email,"
            "https://www.googleapis.com/auth/colaboratory\n"
            "Then re-run `colab new`."
        )
    # OAuth2 (and any future provider) fallback.
    return (
        f"{common}\n"
        "Delete the cached token at ~/.config/colab-cli/token.json and "
        "re-run `colab new` to trigger a fresh consent flow."
    )


def _hardware_label(accelerator: str) -> str:
    """`NONE` -> `CPU`; everything else passes through."""
    return "CPU" if accelerator == "NONE" else accelerator


def _format_session_line(
    name: str,
    endpoint: str,
    accelerator: str,
    variant: str,
    status: str | None = None,
) -> str:
    """Single source of truth for session display lines.

    Format: ``[name] endpoint | Hardware: X | Variant: Y[ | Status: Z]``.
    Use ``"?"`` as the name for orphaned server-side assignments with no local
    state.
    """
    parts = [
        f"[{name}] {endpoint}",
        f"Hardware: {_hardware_label(accelerator)}",
        f"Variant: {variant}",
    ]
    if status is not None:
        parts.append(f"Status: {status}")
    return " | ".join(parts)


SUPPORTED_GPUS: dict[str, Accelerator] = {
    "a100": Accelerator.A100,
    "h100": Accelerator.H100,
    "l4": Accelerator.L4,
    "t4": Accelerator.T4,
    "g4": Accelerator.G4,
}
SUPPORTED_TPUS: dict[str, Accelerator] = {
    "v5e1": Accelerator.V5E1,
    "v6e1": Accelerator.V6E1,
}


def resolve_accelerator(
    gpu: str | None,
    tpu: str | None,
    *,
    json_output: bool = False,
) -> tuple[Variant, Accelerator]:
    """Validate and resolve --gpu / --tpu flags without silent fallback."""
    if gpu and tpu:
        msg = "Options --gpu and --tpu are mutually exclusive."
        if json_output:
            emit_json_error(
                "CONFLICTING_HARDWARE",
                msg,
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="choose_gpu_or_tpu",
            )
        typer.echo(f"[colab] Error: {msg}", err=True)
        raise typer.Exit(code=2)

    if tpu:
        accelerator = SUPPORTED_TPUS.get(tpu.lower())
        if accelerator is None:
            supported = ", ".join(k.upper() for k in SUPPORTED_TPUS)
            msg = f"Unsupported TPU '{tpu}'. Supported TPUs: {supported}."
            if json_output:
                emit_json_error(
                    "INVALID_TPU",
                    msg,
                    exit_code=ExitCode.USAGE,
                    retryable=False,
                    suggested_action="choose_a_supported_tpu",
                )
            typer.echo(f"[colab] Error: {msg}", err=True)
            raise typer.Exit(code=2)
        return Variant.TPU, accelerator

    if gpu:
        accelerator = SUPPORTED_GPUS.get(gpu.lower())
        if accelerator is None:
            supported = ", ".join(k.upper() for k in SUPPORTED_GPUS)
            msg = f"Unsupported GPU '{gpu}'. Supported GPUs: {supported}."
            if json_output:
                emit_json_error(
                    "INVALID_GPU",
                    msg,
                    exit_code=ExitCode.USAGE,
                    retryable=False,
                    suggested_action="choose_a_supported_gpu",
                )
            typer.echo(f"[colab] Error: {msg}", err=True)
            raise typer.Exit(code=2)
        return Variant.GPU, accelerator

    return Variant.DEFAULT, Accelerator.NONE


def new(
    session: Annotated[
        str | None, typer.Option("-s", "--session", help="Session name")
    ] = None,
    tpu: Annotated[
        str | None,
        typer.Option(
            help="TPU accelerator variant. Supported: v5e1, v6e1.",
        ),
    ] = None,
    gpu: Annotated[
        str | None,
        typer.Option(
            help=(
                "GPU accelerator variant. Supported: T4, L4, G4, H100, A100."
                "\n\nIf omitted (along with --tpu), a CPU runtime is created."
                "\n\nAvailability varies by Colab subscription tier."
            ),
        ),
    ] = None,
    high_mem: Annotated[
        bool,
        typer.Option(
            "--high-mem",
            help="Request a high-RAM machine shape (Shape.HIGHMEM).",
        ),
    ] = False,
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
):
    """Create a new session"""
    from colab_cli.common import state

    if state.durable_wrappers:
        name = session or uuid.uuid4().hex[:6]

        def operation():
            with _client_from_cli_state() as client:
                ensure_kwargs: dict[str, Any] = {"gpu": gpu, "tpu": tpu}
                if high_mem:
                    ensure_kwargs["high_mem"] = True
                return client.ensure_session(name, **ensure_kwargs)

        _format_durable_operation(
            output_format,
            operation,
            _render_durable_summary,
        )
        return

    json_output = wants_json(output_format)
    name = session or uuid.uuid4().hex[:6]
    variant, accelerator = resolve_accelerator(gpu, tpu, json_output=json_output)
    shape = resolve_assign_shape(variant, accelerator, high_mem)

    if not json_output:
        typer.echo(f"[colab] Creating session '{name}'...")
    try:
        res = state.client.assign(
            uuid.uuid4(), variant=variant, accelerator=accelerator, shape=shape
        )
    except ColabRequestError as e:
        # The Colab backend returns 400 when the caller is not entitled to the
        # requested accelerator (e.g. no A100 quota). Translate that to a
        # friendly, actionable message instead of a raw traceback. We only
        # interpret it this way when an accelerator was actually requested;
        # otherwise we re-raise so the user sees the real cause.
        if get_status_code(e) == 400 and accelerator != Accelerator.NONE:
            if json_output:
                emit_json_error(
                    "ACCELERATOR_UNAVAILABLE",
                    f"Backend rejected accelerator '{accelerator.value}'",
                    exit_code=ExitCode.UNAVAILABLE,
                    retryable=True,
                    suggested_action="choose_another_accelerator",
                )
            typer.echo(
                f"[colab] Backend rejected accelerator '{accelerator.value}'. "
                "You may not have quota or entitlement for this accelerator on "
                "your account. Try a different one (e.g. --gpu T4) or omit "
                "--gpu/--tpu for a CPU runtime.",
                err=True,
            )
            raise typer.Exit(code=1) from e
        if json_output:
            status_code = get_status_code(e)
            emit_json_error(
                "AUTHORIZATION_FAILED"
                if status_code in {401, 403}
                else "SESSION_ALLOCATION_FAILED",
                "Colab rejected the session allocation request",
                exit_code=(
                    ExitCode.AUTH if status_code in {401, 403} else ExitCode.UNAVAILABLE
                ),
                retryable=status_code not in {401, 403},
                suggested_action=(
                    "reauthenticate"
                    if status_code in {401, 403}
                    else "retry_session_ensure"
                ),
                details={"status_code": status_code} if status_code else None,
            )
        raise

    if isinstance(res, PostAssignmentResponse):
        token = res.runtime_proxy_info.token
        url = res.runtime_proxy_info.url
        endpoint = res.endpoint
    else:
        token = (
            res.runtime_proxy_info.token
            if hasattr(res, "runtime_proxy_info")
            else getattr(res, "runtime_proxy_token", "")
        )
        url = res.runtime_proxy_info.url if hasattr(res, "runtime_proxy_info") else ""
        endpoint = res.endpoint

    # Importing locally to avoid a top-level circular import via auth.

    s = SessionState(
        name=name,
        token=token,
        url=url,
        endpoint=endpoint,
        variant=variant.value,
        accelerator=accelerator.value,
    )

    # Pre-flight the keep-alive ping once. If it returns a 403 caused by
    # missing OAuth scopes we know the daemon will fail and the VM would be
    # idle-pruned. Catch it now so we (a) never leak a billable assignment,
    # (b) surface an actionable remediation instead of a session that quietly
    # disappears a few minutes later.
    try:
        state.client.keep_alive_assignment(endpoint)
    except ColabRequestError as e:
        if get_status_code(e) == 403 and _is_scope_error(e):
            # Don't leak the assignment we just created.
            with contextlib.suppress(Exception):
                state.client.unassign(endpoint)
            if json_output:
                emit_json_error(
                    "AUTHORIZATION_FAILED",
                    "Credentials are missing a scope required by Colab",
                    exit_code=ExitCode.AUTH,
                    retryable=False,
                    suggested_action="reauthenticate",
                )
            typer.echo(
                "[colab] Keep-alive pre-flight failed: your credentials "
                "are missing an OAuth scope required by Colab.\n",
                err=True,
            )
            typer.echo(_scope_remediation_message(state.auth_provider), err=True)
            raise typer.Exit(code=1) from e
        # Other failures: don't block session creation — the daemon will
        # retry and log via the existing keep_alive_error event path.

    # Persist the session BEFORE spawning the daemon so the daemon's
    # initial `state.store.get(session_name)` check doesn't race and
    # exit with `reason=session_not_found`. We re-persist below to also
    # capture the daemon PID.
    state.store.add(s)
    s.keep_alive_pid = spawn_keep_alive(
        endpoint,
        name,
        auth_provider=state.auth_provider,
        config_path=state.config_path,
    )

    state.store.add(s)
    state.history.log_event(
        name,
        "session_created",
        {
            "endpoint": endpoint,
            "variant": variant.value,
            "accelerator": accelerator.value,
        },
    )
    if json_output:
        emit_json_success(session_result(s, status="ready"))
    else:
        typer.echo("[colab] Session READY.")


def restart_kernel(
    session: Annotated[
        str | None, typer.Option("-s", "--session", help="Session name")
    ] = None,
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
):
    """Restart a session's kernel"""
    from colab_cli.common import state

    json_output = wants_json(output_format)
    name = (
        resolve_json_session(state, session)
        if json_output
        else state.resolve_session(session)
    )
    s = state.store.get(name)
    if s is None and json_output:
        emit_json_error(
            "SESSION_NOT_FOUND",
            f"Session '{name}' not found",
            exit_code=ExitCode.NOT_FOUND,
            retryable=False,
            suggested_action="list_sessions",
        )

    def on_started(kid):
        s.kernel_id = kid
        state.store.add(s)

    def on_sess_started(sid):
        s.session_id = sid
        state.store.add(s)

    runtime = ColabRuntime(
        s.url,
        s.token,
        kernel_id=s.kernel_id,
        session_id=s.session_id,
        on_kernel_started=on_started,
        on_session_started=on_sess_started,
    )

    try:
        runtime.restart()
    finally:
        runtime.stop()
    if json_output:
        emit_json_success({"name": name, "restarted": True})


def sessions_command(
    remote: Annotated[bool, typer.Option("--remote")] = False,
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
):
    """List all active sessions"""
    from colab_cli.common import state

    if state.durable_wrappers or remote:

        def operation():
            with _client_from_cli_state() as client:
                return (
                    client.list_remote_sessions() if remote else client.list_sessions()
                )

        _format_durable_operation(
            output_format,
            operation,
            _render_durable_list,
        )
        return

    json_output = wants_json(output_format)
    sessions, assignments = state.sync_sessions(emit_diagnostics=not json_output)
    if not assignments:
        if json_output:
            emit_json_success({"sessions": []})
            return
        typer.echo("[colab] No active sessions found on server.")
        return

    # Build endpoint -> local-name lookup so we can lead with the friendly name.
    name_by_endpoint = {s.endpoint: s.name for s in sessions.values()}
    results = []
    for a in assignments:
        name = name_by_endpoint.get(a.endpoint, "?")
        # `a.variant` is an int-valued AssignmentVariant (DEFAULT=0/GPU=1/TPU=2);
        # its `.name` matches the user-facing string Variant enum, which is what
        # `status` shows for locally-tracked sessions.
        if json_output:
            results.append(
                {
                    "name": name,
                    "endpoint": a.endpoint,
                    "hardware": _hardware_label(a.accelerator.value),
                    "variant": a.variant.name,
                }
            )
        else:
            typer.echo(
                _format_session_line(
                    name=name,
                    endpoint=a.endpoint,
                    accelerator=a.accelerator.value,
                    variant=a.variant.name,
                )
            )
    if json_output:
        emit_json_success({"sessions": results})


def _print_status_for(s: SessionState) -> None:
    """Print one session's status line plus optional last-execution detail."""
    status = f"BUSY ({s.running})" if s.running else "IDLE"
    typer.echo(
        _format_session_line(
            name=s.name,
            endpoint=s.endpoint,
            accelerator=s.accelerator,
            variant=s.variant,
            status=status,
        )
    )
    if s.last_execution:
        exec_file, exec_cell, exec_time = s.last_execution
        cell_str = f" | Cell: {exec_cell}" if exec_cell else ""
        typer.echo(f"  Last Execution: {exec_file}{cell_str} at {exec_time}")


def status(
    session: Annotated[
        str | None, typer.Option("-s", "--session", help="Session name")
    ] = None,
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
):
    """Show session status"""
    from colab_cli.common import state

    if state.durable_wrappers:

        def operation():
            with _client_from_cli_state() as client:
                if session:
                    return client.session_status(session)
                return client.list_sessions()

        _format_durable_operation(
            output_format,
            operation,
            _render_durable_health if session else _render_durable_list,
        )
        return

    json_output = wants_json(output_format)
    if session:
        s = state.store.get(session)
        if s:
            if json_output:
                status_value = "busy" if s.running else "idle"
                emit_json_success(session_result(s, status=status_value))
            else:
                _print_status_for(s)
        else:
            if json_output:
                emit_json_error(
                    "SESSION_NOT_FOUND",
                    f"Session '{session}' not found",
                    exit_code=ExitCode.NOT_FOUND,
                    retryable=False,
                    suggested_action="list_sessions",
                )
            else:
                typer.echo(f"[colab] Session '{session}' not found.")
        return

    local_sessions, _ = state.sync_sessions(emit_diagnostics=not json_output)
    if not local_sessions:
        if json_output:
            emit_json_success({"sessions": []})
            return
        typer.echo("[colab] No active sessions.")
        return
    if json_output:
        emit_json_success(
            {
                "sessions": [
                    session_result(
                        item,
                        status="busy" if item.running else "idle",
                    )
                    for item in local_sessions.values()
                ]
            }
        )
        return
    for s in local_sessions.values():
        _print_status_for(s)


def stop(
    session: Annotated[
        str | None, typer.Option("-s", "--session", help="Session name")
    ] = None,
    endpoint: Annotated[str | None, typer.Option("--endpoint")] = None,
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
):
    """Stop a session"""
    from colab_cli.common import state

    if state.durable_wrappers or endpoint is not None:

        def operation():
            with _client_from_cli_state() as client:
                if endpoint is not None:
                    if session is not None:
                        raise api_error(
                            "ONE_TARGET_REQUIRED",
                            "Choose exactly one session or endpoint",
                            exit_code=ExitCode.USAGE,
                            retryable=False,
                            suggested_action="specify_one_target",
                        )
                    return client.stop_remote_endpoint(endpoint)
                name = _durable_session_name(client, session)
                return client.stop_session(name)

        _format_durable_operation(
            output_format,
            operation,
            _render_durable_stop,
        )
        return

    json_output = wants_json(output_format)
    name = (
        resolve_json_session(state, session)
        if json_output
        else state.resolve_session(session)
    )
    s = state.store.get(name)
    if not s:
        if json_output:
            emit_json_error(
                "SESSION_NOT_FOUND",
                f"Session '{name}' not found",
                exit_code=ExitCode.NOT_FOUND,
                retryable=False,
                suggested_action="list_sessions",
            )
        else:
            typer.echo(f"[colab] Session '{name}' not found.")
        return

    if not json_output:
        typer.echo(f"[colab] Stopping session '{name}'...")
    if s.keep_alive_pid:
        from colab_cli.common import kill_process

        kill_process(s.keep_alive_pid)

    with contextlib.suppress(Exception):
        runtime = ColabRuntime(s.url, s.token, kernel_id=s.kernel_id)
        runtime.stop(shutdown_kernel=True)

    state.client.unassign(s.endpoint)
    state.store.remove(name)
    state.history.log_event(name, "session_terminated", {"reason": "user_requested"})
    if json_output:
        emit_json_success({"name": name, "stopped": True})
    else:
        typer.echo("[colab] Session terminated.")


def _durable_session_name(client, requested: str | None) -> str:
    if requested:
        return requested
    sessions = client.list_sessions().sessions
    if len(sessions) == 1:
        return sessions[0].name
    if not sessions:
        raise api_error(
            "SESSION_NOT_FOUND",
            "No durable sessions are available",
            exit_code=ExitCode.NOT_FOUND,
            retryable=False,
            suggested_action="ensure_session",
        )
    raise api_error(
        "SESSION_AMBIGUOUS",
        "Multiple durable sessions are available",
        exit_code=ExitCode.CONFLICT,
        retryable=False,
        suggested_action="specify_session",
    )


def spawn_keep_alive(
    endpoint: str, session_name: str, auth_provider=None, config_path=None
):
    """Spawns a detached keep-alive process.

    Both `auth_provider` and `config_path` are propagated as global flags
    so the detached child uses the same authentication strategy AND the
    same session state file as the parent that invoked `colab new`.
    Without this, the child inherits Typer's defaults (`--auth=oauth2`,
    `--config=~/.config/colab-cli/sessions.json`), which causes:
      (a) wrong auth backend, and
      (b) the daemon's `state.store.get(session_name)` check finds nothing
          and exits with `reason=session_not_found` when the parent used
          `--config` to write to a non-default path.
    """
    cmd = [sys.executable, "-m", "colab_cli.cli"]
    if auth_provider is not None:
        cmd.append(f"--auth={auth_provider.value}")
    if config_path is not None:
        cmd.extend(["--config", config_path])
    cmd.extend(["keep-alive", endpoint, session_name])
    # Detach process
    kwargs: dict[str, Any] = {}
    if sys.platform != "win32":
        kwargs["start_new_session"] = True
    else:
        # https://stackoverflow.com/questions/1356540/how-can-i-make-a-python-script-run-in-the-background-as-a-service-on-windows
        CREATE_NEW_PROCESS_GROUP = 0x00000200
        DETACHED_PROCESS = 0x00000008
        kwargs["creationflags"] = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP

    p = subprocess.Popen(  # noqa: S603
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        **kwargs,
    )
    return p.pid


def keep_alive(
    endpoint: Annotated[str, typer.Argument(help="Endpoint ID")],
    session_name: Annotated[str, typer.Argument(help="Session name")],
):
    """Hidden command to run keep-alive loop. Terminate after 24h."""
    from colab_cli.common import state

    state.history.log_event(
        session_name,
        "keep_alive_started",
        {"endpoint": endpoint, "pid": os.getpid()},
    )

    start_time = time.time()
    # 24 hours limit
    max_duration = 24 * 3600
    consecutive_4xx = 0
    iterations = 0
    last_error: dict[str, Any] | None = None

    reason = "time_limit_reached"
    extra: dict[str, Any] = {}
    while time.time() - start_time < max_duration:
        iterations += 1
        # Check if session still exists in local state
        s = state.store.get(session_name)
        if not s:
            reason = "session_not_found"
            break
        if s.endpoint != endpoint:
            reason = "endpoint_mismatch"
            extra["expected_endpoint"] = endpoint
            extra["actual_endpoint"] = s.endpoint
            break

        try:
            state.client.keep_alive_assignment(endpoint)
            consecutive_4xx = 0
            last_error = None
        except Exception as e:
            code = get_status_code(e)
            err_info = {
                "status_code": code,
                "error_type": type(e).__name__,
                "error": str(e)[:500],
            }
            last_error = err_info
            state.history.log_event(
                session_name,
                "keep_alive_error",
                {
                    **err_info,
                    "iteration": iterations,
                    "consecutive_4xx": consecutive_4xx
                    + (1 if code is not None and 400 <= code < 500 else 0),
                },
            )
            if code is not None and 400 <= code < 500:
                consecutive_4xx += 1
                if consecutive_4xx >= 2:
                    reason = "consecutive_4xx_errors"
                    break
            else:
                # For other errors (network), we retry and don't count as 4xx
                pass

        time.sleep(60)

    payload: dict[str, Any] = {
        "reason": reason,
        "iterations": iterations,
        "duration_seconds": round(time.time() - start_time, 2),
    }
    if last_error is not None:
        payload["last_error"] = last_error
    payload.update(extra)
    state.history.log_event(session_name, "keep_alive_stopped", payload)


def register(app: typer.Typer):
    app.command()(new)
    app.command(name="sessions")(sessions_command)
    app.command(name="restart-kernel")(restart_kernel)
    app.command()(status)
    app.command()(stop)
    app.command(hidden=True)(keep_alive)
