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

import uuid
from typing import Optional, Union

import requests
import typer
from typing_extensions import Annotated

from colab_cli.client import (
    Accelerator,
    Assignment,
    ColabRequestError,
    HIGH_MEM_MACHINES,
    PostAssignmentResponse,
    Shape,
    TooManyAssignmentsError,
    Variant,
    resolve_assign_shape,
    shape_display_label,
)
from colab_cli.utils import get_status_code
from colab_cli.state import SessionState
from colab_cli.runtime import ColabRuntime


def _hardware_label(accelerator: str) -> str:
    """`NONE` -> `CPU`; everything else passes through."""
    return "CPU" if accelerator == "NONE" else accelerator


# Accepted values for `--gpu` / `--tpu`, keyed by the lowercase spelling the
# CLI accepts. Keep the order stable: it is used in `--help` and error text.
GPU_ACCELERATORS = {
    "t4": Accelerator.T4,
    "l4": Accelerator.L4,
    "g4": Accelerator.G4,
    "h100": Accelerator.H100,
    "a100": Accelerator.A100,
}
TPU_ACCELERATORS = {
    "v5e1": Accelerator.V5E1,
    "v6e1": Accelerator.V6E1,
}


def _parse_accelerator(
    value: str, mapping: dict[str, Accelerator], flag: str
) -> Accelerator:
    """Look up an accelerator, raises for unknown values."""
    accelerator = mapping.get(value.lower())
    if accelerator is None:
        supported = ", ".join(name.upper() for name in mapping)
        raise typer.BadParameter(
            f"unsupported value {value!r}. Supported: {supported}.",
            param_hint=flag,
        )
    return accelerator


def _format_session_line(
    name: str,
    endpoint: str,
    accelerator: str,
    variant: str,
    status: Optional[str] = None,
    machine_shape: Optional[str] = None,
) -> str:
    """Single source of truth for session display lines.

    Format: ``[name] endpoint | Hardware: X | Shape: Y | Variant: Z[ | Status: W]``.
    Use ``"?"`` as the name for orphaned server-side assignments with no local
    state.
    """
    parts = [
        f"[{name}] {endpoint}",
        f"Hardware: {_hardware_label(accelerator)}",
        f"Shape: {shape_display_label(machine_shape)}",
        f"Variant: {variant}",
    ]
    if status is not None:
        parts.append(f"Status: {status}")
    return " | ".join(parts)


def resolve_runtime_options(
    gpu: Optional[str] = None,
    tpu: Optional[str] = None,
    *,
    high_mem: bool = False,
) -> tuple[Variant, Accelerator, Shape]:
    """Map CLI flags to backend variant, accelerator, and machine shape."""
    if tpu:
        variant = Variant.TPU
        accelerator = _parse_accelerator(tpu, TPU_ACCELERATORS, "--tpu")
    elif gpu:
        variant = Variant.GPU
        accelerator = _parse_accelerator(gpu, GPU_ACCELERATORS, "--gpu")
    else:
        variant = Variant.DEFAULT
        accelerator = Accelerator.NONE

    shape = resolve_assign_shape(accelerator, high_mem=high_mem)
    return variant, accelerator, shape


def assign_runtime(
    client,
    *,
    variant: Variant,
    accelerator: Accelerator,
    shape: Optional[Shape],
    known_endpoints: Optional[set[str]] = None,
) -> Union[PostAssignmentResponse, Assignment]:
    """Allocate a runtime via ``client.assign`` with actionable error handling."""
    try:
        kwargs = {"variant": variant, "accelerator": accelerator, "shape": shape}
        if known_endpoints:
            kwargs["known_endpoints"] = known_endpoints
        return client.assign(uuid.uuid4(), **kwargs)
    except TooManyAssignmentsError:
        typer.echo(
            "[colab] Allocation refused (precondition failed). This can mean "
            "too many active sessions, or a temporary usage or capacity "
            "limit for the requested runtime. Run `colab stop` to free up a "
            "session, wait and retry, or try a different accelerator.",
            err=True,
        )
        raise typer.Exit(code=1)
    except requests.exceptions.ReadTimeout:
        hardware = _hardware_label(accelerator.value)
        typer.echo(
            f"[colab] Allocation request for {hardware} timed out. "
            "Run `colab sessions` to check if an assignment succeeded on the "
            "server, or set COLAB_CLI_REQUEST_TIMEOUT to allow a longer wait.",
            err=True,
        )
        raise typer.Exit(code=1)
    except ColabRequestError as e:
        status = get_status_code(e)
        if status == 400 and accelerator != Accelerator.NONE:
            typer.echo(
                f"[colab] Backend rejected accelerator '{accelerator.value}'. "
                "You may not have quota or entitlement for this accelerator on "
                "your account. Try a different one (e.g. --gpu T4) or omit "
                "--gpu/--tpu for a CPU runtime.",
                err=True,
            )
            raise typer.Exit(code=1)
        if status in (502, 503, 504):
            hardware = _hardware_label(accelerator.value)
            shape_hint = " or omit --high-mem" if shape == Shape.HIGH_RAM else ""
            typer.echo(
                f"[colab] Backend returned HTTP {status} while allocating "
                f"{hardware}. If this is a newly entitled or first-time Colab "
                "account, open https://colab.research.google.com/ once in a "
                "browser to accept the Colab Terms of Service. Otherwise, "
                "capacity for this runtime may be temporarily unavailable; "
                f"wait and retry, try another accelerator{shape_hint}, or "
                "check `colab sessions`.",
                err=True,
            )
            raise typer.Exit(code=1)
        raise


def new(
    session: Annotated[
        Optional[str], typer.Option("-s", "--session", help="Session name")
    ] = None,
    tpu: Annotated[
        Optional[str],
        typer.Option(
            help=(
                "TPU accelerator variant. Supported: "
                f"{', '.join(name.upper() for name in TPU_ACCELERATORS)}."
            ),
        ),
    ] = None,
    gpu: Annotated[
        Optional[str],
        typer.Option(
            help=(
                "GPU accelerator variant. Supported: "
                f"{', '.join(name.upper() for name in GPU_ACCELERATORS)}."
                "\n\nIf omitted (along with --tpu), a CPU runtime is created."
                "\n\nAvailability varies by Colab subscription tier."
            ),
        ),
    ] = None,
    high_mem: Annotated[
        bool,
        typer.Option(
            "--high-mem",
            help=(
                "Request a high-RAM machine shape (CPU, T4, A100, etc.). "
                "Requires Colab Pro or Pro+ entitlement. Ignored for "
                "accelerators that only offer a single shape "
                "(G4, L4, H100, v5e1, v6e1)."
            ),
        ),
    ] = False,
):
    """Create a new session"""
    from colab_cli.common import state

    name = session or uuid.uuid4().hex[:6]
    variant, accelerator, shape = resolve_runtime_options(gpu, tpu, high_mem=high_mem)

    if high_mem and accelerator not in HIGH_MEM_MACHINES:
        typer.echo(
            "[colab] --high-mem ignored: this accelerator only offers one "
            "machine shape.",
            err=True,
        )

    typer.echo(f"[colab] Creating session '{name}'...")
    known_endpoints = {s.endpoint for s in state.store.list().values()}
    res = assign_runtime(
        state.client,
        variant=variant,
        accelerator=accelerator,
        shape=shape,
        known_endpoints=known_endpoints or None,
    )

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
        token_expires_at=(
            res.runtime_proxy_info.expires_at()
            if hasattr(res, "runtime_proxy_info")
            else None
        ),
        variant=variant.value,
        accelerator=accelerator.value,
        machine_shape=shape.name,
    )

    state.store.add(s)
    state.history.log_event(
        name,
        "session_created",
        {
            "endpoint": endpoint,
            "variant": variant.value,
            "accelerator": accelerator.value,
            "machine_shape": s.machine_shape,
        },
    )
    typer.echo("[colab] Session READY.")


def restart_kernel(
    session: Annotated[
        Optional[str], typer.Option("-s", "--session", help="Session name")
    ] = None,
):
    """Restart a session's kernel"""
    from colab_cli.common import state

    name = state.resolve_session(session)
    s = state.get_session(name)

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


def sessions_command():
    """List all active sessions"""
    from colab_cli.common import state

    sessions, assignments = state.sync_sessions()
    if not assignments:
        typer.echo("[colab] No active sessions found on server.")
        return

    # Build endpoint -> local-name lookup so we can lead with the friendly name.
    name_by_endpoint = {s.endpoint: s.name for s in sessions.values()}
    for a in assignments:
        name = name_by_endpoint.get(a.endpoint, "?")
        # `a.variant` is an int-valued AssignmentVariant (DEFAULT=0/GPU=1/TPU=2);
        # its `.name` matches the user-facing string Variant enum, which is what
        # `status` shows for locally-tracked sessions.
        typer.echo(
            _format_session_line(
                name=name,
                endpoint=a.endpoint,
                accelerator=a.accelerator.value,
                variant=a.variant.name,
                machine_shape=a.machine_shape.name,
            )
        )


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
            machine_shape=s.machine_shape,
        )
    )
    if s.last_execution:
        exec_file, exec_cell, exec_time = s.last_execution
        cell_str = f" | Cell: {exec_cell}" if exec_cell else ""
        typer.echo(f"  Last Execution: {exec_file}{cell_str} at {exec_time}")


def status(
    session: Annotated[
        Optional[str], typer.Option("-s", "--session", help="Session name")
    ] = None,
):
    """Show session status"""
    from colab_cli.common import state

    local_sessions, _ = state.sync_sessions()
    if session:
        s = state.store.get(session)
        if s:
            _print_status_for(s)
        else:
            typer.echo(f"[colab] Session '{session}' not found.", err=True)
            raise typer.Exit(1)
        return

    if not local_sessions:
        typer.echo("[colab] No active sessions.")
        return
    for s in local_sessions.values():
        _print_status_for(s)


def _stopOne(name: str, s: SessionState) -> None:
    """Terminate a single session (kernel, backend, local store)."""
    from colab_cli.common import state

    typer.echo(f"[colab] Stopping session '{name}'...")
    try:
        ColabRuntime(s.url, s.token, kernel_id=s.kernel_id).stop(shutdown_kernel=True)
    except Exception:
        pass
    state.client.unassign(s.endpoint)
    state.store.remove(name)
    state.history.log_event(name, "session_terminated", {"reason": "user_requested"})


def stop(
    session: Annotated[
        Optional[str],
        typer.Option("-s", "--session", help="Session name or endpoint"),
    ] = None,
    allSessions: Annotated[
        bool, typer.Option("--all", help="Stop all active sessions")
    ] = False,
):
    """Stop a session, or all sessions with --all"""
    from colab_cli.common import state

    if allSessions and session is not None:
        typer.echo("[colab] Cannot use --all with -s/--session.", err=True)
        raise typer.Exit(code=2)

    if allSessions:
        sessions, _ = state.sync_sessions()
        if not sessions:
            typer.echo("[colab] No active sessions.")
            return
        for name, s in sessions.items():
            _stopOne(name, s)
        typer.echo(f"[colab] Stopped {len(sessions)} session(s).")
        return

    name = state.resolve_session(session)
    s = state.get_session(name, ignore_missing_session=True)
    if s is not None:
        _stopOne(name, s)
        typer.echo("[colab] Session terminated.")
        return

    match = next(
        (a for a in state.client.list_assignments() if a.endpoint == name), None
    )
    if match is None:
        typer.echo(f"[colab] Session '{name}' not found.", err=True)
        raise typer.Exit(1)

    typer.echo(f"[colab] Stopping session '{name}'...")
    state.client.unassign(match.endpoint)
    for local_name, local_s in state.store.list().items():
        if local_s.endpoint == match.endpoint:
            state.store.remove(local_name)
    state.history.log_event(name, "session_terminated", {"reason": "user_requested"})
    typer.echo("[colab] Session terminated.")


def attach(
    endpoint: Annotated[
        Optional[str],
        typer.Argument(
            help=(
                "Server endpoint ID (from `colab sessions`) to attach. "
                "Omit to auto-attach when exactly one untracked assignment exists."
            )
        ),
    ] = None,
    session: Annotated[
        Optional[str],
        typer.Option("-s", "--session", help="Local session name to assign"),
    ] = None,
):
    """Attach an untracked server runtime into local state"""
    from colab_cli.common import state

    local_sessions, assignments = state.sync_sessions()
    if not assignments:
        typer.echo("[colab] No active sessions found on server.", err=True)
        raise typer.Exit(code=1)

    tracked_by_endpoint = {s.endpoint: name for name, s in local_sessions.items()}

    if endpoint is not None:
        match = next((a for a in assignments if a.endpoint == endpoint), None)
        if match is None:
            typer.echo(
                f"[colab] Server endpoint '{endpoint}' not found. "
                "Run `colab sessions` to list active assignments.",
                err=True,
            )
            raise typer.Exit(code=1)
        if match.endpoint in tracked_by_endpoint:
            existing_name = tracked_by_endpoint[match.endpoint]
            typer.echo(
                f"[colab] Endpoint '{match.endpoint}' is already tracked as "
                f"session '{existing_name}'."
            )
            return
    else:
        untracked = [a for a in assignments if a.endpoint not in tracked_by_endpoint]
        if not untracked:
            typer.echo(
                "[colab] All active server assignments are already tracked locally. "
                "Run `colab status` to view them."
            )
            return
        if len(untracked) > 1:
            typer.echo(
                "[colab] Multiple untracked server assignments found; specify an "
                "endpoint (`colab attach <endpoint> [-s NAME]`):",
                err=True,
            )
            for a in untracked:
                typer.echo(
                    "  "
                    + _format_session_line(
                        name="?",
                        endpoint=a.endpoint,
                        accelerator=a.accelerator.value,
                        variant=a.variant.name,
                        machine_shape=a.machine_shape.name,
                    ),
                    err=True,
                )
            raise typer.Exit(code=2)
        match = untracked[0]

    name = session or uuid.uuid4().hex[:6]
    if state.store.get(name) is not None:
        typer.echo(
            f"[colab] Session '{name}' already exists locally. "
            "Choose a different name with -s/--session.",
            err=True,
        )
        raise typer.Exit(code=1)

    s = SessionState(
        name=name,
        token=match.runtime_proxy_info.token,
        url=match.runtime_proxy_info.url,
        endpoint=match.endpoint,
        token_expires_at=match.runtime_proxy_info.expires_at(),
        variant=match.variant.name,
        accelerator=match.accelerator.value,
        machine_shape=match.machine_shape.name,
    )
    state.store.add(s)
    state.history.log_event(
        name,
        "session_attached",
        {
            "endpoint": match.endpoint,
            "variant": s.variant,
            "accelerator": s.accelerator,
            "machine_shape": s.machine_shape,
        },
    )
    typer.echo(f"[colab] Attached session '{name}' -> {match.endpoint}.")
    typer.echo(
        _format_session_line(
            name=name,
            endpoint=match.endpoint,
            accelerator=s.accelerator,
            variant=s.variant,
            machine_shape=s.machine_shape,
        )
    )


def register(app: typer.Typer):
    app.command()(attach)
    app.command()(new)
    app.command(name="start", hidden=True)(new)
    app.command(name="sessions")(sessions_command)
    app.command(name="restart-kernel")(restart_kernel)
    app.command()(status)
    app.command()(stop)
