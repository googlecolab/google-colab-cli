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

"""
`colab run <script.py> [args...]` — shebang-friendly one-shot execution.

Combines `colab new` + `colab exec` + `colab stop` into a single fire-and-forget
invocation. The Python script's body runs in a freshly-allocated Colab kernel
with `sys.argv` set as if it had been invoked via `python script.py [args...]`,
and the VM is automatically released when the script finishes (unless `--keep`
is passed).

Designed to support shebangs:

    #!/usr/bin/env -S colab run --gpu T4
    import torch
    print(torch.cuda.get_device_name(0))

See docs/05_run_command.md for the full design.
"""

import datetime
import logging
import os
import uuid
from typing import List, Optional

import typer
from typing_extensions import Annotated

from colab_cli.client import (
    AttachedRuntimeError,
    HIGH_MEM_MACHINES,
    PostAssignmentResponse,
)
from colab_cli.commands.execution import (
    _build_env_prelude,
    _exit_code_from_outputs,
    _make_script_output_hook,
    _parse_env_vars,
)
from colab_cli.commands.session import (
    GPU_ACCELERATORS,
    TPU_ACCELERATORS,
    assign_runtime,
    resolve_runtime_options,
)
from colab_cli.runtime import ColabRuntime
from colab_cli.state import SessionState, StoreError, cli_command, hidden_note, shown
from colab_cli.utils import is_terminal_error

logger = logging.getLogger(__name__)


def _build_script_payload(
    script_path: str, script_args: List[str], env_vars: Optional[dict[str, str]] = None
) -> str:
    """Wrap the script body so it executes with native-`python`-like semantics.

    Specifically:
      - `sys.argv = [<basename>, *script_args]` so `argparse` etc. work.
      - `__name__ = '__main__'` so `if __name__ == "__main__":` guards fire.
      - Requested `--env KEY=VALUE` pairs are written into `os.environ`.
      - Suppress the IPython UserWarning "To exit: use 'exit', 'quit', or
        Ctrl-D." which fires whenever the script calls `sys.exit(...)`. This
        warning is meaningful in an interactive REPL, but for `colab run` it
        is pure noise that doesn't appear when running `python script.py`.

    The script body is appended verbatim; the prelude is short so any
    traceback line numbers from user code remain close to the original.
    """
    basename = os.path.basename(script_path)
    with open(script_path, "r", encoding="utf-8") as f:
        body = f.read()

    # `repr()` produces a safe, round-trippable Python literal for arbitrary
    # strings (handles quotes, backslashes, non-ASCII).
    argv_literal = f"[{', '.join(repr(x) for x in [basename] + script_args)}]"

    return (
        "import sys, warnings\n"
        f"sys.argv = {argv_literal}\n"
        "__name__ = '__main__'\n"
        "warnings.filterwarnings('ignore', message=\"To exit: use\")\n"
        + _build_env_prelude(env_vars or {})
        + _strip_shebang(body)
    )


def _extract_env_args_from_script_args(
    script_args: List[str],
) -> tuple[List[str], List[str]]:
    """Pull colab's --env options out of variadic script args.

    `colab run` intentionally forwards unknown options after the script path to
    the user's script. Since `--env` is now a colab option, support both
    `colab run --env KEY=VALUE script.py` (Typer parses this) and
    `colab run script.py --env KEY=VALUE` (this helper parses it).
    """
    forwarded_args = []
    env = []
    i = 0
    while i < len(script_args):
        arg = script_args[i]
        if arg == "--env":
            if i + 1 >= len(script_args):
                env.append("")
                i += 1
            else:
                env.append(script_args[i + 1])
                i += 2
        elif arg.startswith("--env="):
            env.append(arg.split("=", 1)[1])
            i += 1
        else:
            forwarded_args.append(arg)
            i += 1
    return forwarded_args, env


def _strip_shebang(body: str) -> str:
    """Remove a leading `#!...\\n` if present. The remote kernel doesn't need
    or understand it (it's a contract between the local kernel and the file's
    executable bit), and leaving it in just adds noise.
    """
    if body.startswith("#!"):
        nl = body.find("\n")
        return body[nl + 1 :] if nl != -1 else ""
    return body


def _create_run_session(
    name: str,
    *,
    gpu: str | None,
    tpu: str | None,
    high_mem: bool,
) -> SessionState:
    """Allocates and persists a fresh Colab runtime for ``colab run``."""
    from colab_cli.common import state

    state.refuse_attached_name(name)
    variant, accelerator, shape = resolve_runtime_options(gpu, tpu, high_mem=high_mem)

    if high_mem and accelerator not in HIGH_MEM_MACHINES:
        typer.echo(
            "[colab] --high-mem ignored: this accelerator only offers one "
            "machine shape.",
            err=True,
        )

    typer.echo(f"[colab] Creating session '{name}'...", err=True)
    res = assign_runtime(
        state.client, variant=variant, accelerator=accelerator, shape=shape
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
            "via": "run",
        },
    )
    return s


def _prepare_run_working_dir(runtime: ColabRuntime, name: str) -> None:
    """Initializes ``/content`` as the working directory on the remote kernel."""
    from colab_cli.common import state

    try:
        runtime.execute_code(
            "import os; os.makedirs('/content', exist_ok=True); os.chdir('/content')"
        )
    except Exception as e:
        if is_terminal_error(e):
            typer.echo(
                f"[colab] Session '{name}' appears to be lost (404/401).",
                err=True,
            )
            state.prune_session(name, attached=False)
            raise typer.Exit(1)
        raise


def _stop_run_session(
    runtime: ColabRuntime,
    name: str,
    s: SessionState,
    *,
    keep: bool,
    reason: str,
    exit_code: int,
) -> int:
    """Clears running state, closes the client runtime, and tears down unless kept."""
    from colab_cli.common import update_matching_state

    s.running = None
    update_matching_state(name, s, log=logger)
    # Best-effort runtime close (keeps remote kernel alive for --keep).
    try:
        runtime.stop()
    except Exception as exc:
        logger.debug("Ignoring runtime close error: %s", exc)

    if not keep:
        cleanup_ok = _teardown(name, s, reason=reason)
        if not cleanup_ok and exit_code == 0:
            return 1
    return exit_code


def _execute_run_script(
    name: str,
    s: SessionState,
    script: str,
    script_args: list[str],
    env_vars: dict[str, str],
    *,
    timeout: float | None,
    keep: bool,
) -> int:
    """Executes ``script`` in ``s``'s kernel and tears down unless ``keep`` is set."""
    from colab_cli.common import state, update_matching_state

    exit_code = 0
    cleanup_reason = "run_completed"

    def on_started(kid):
        s.kernel_id = kid
        update_matching_state(name, s, log=logger)

    def on_sess_started(sid):
        s.session_id = sid
        update_matching_state(name, s, log=logger)

    runtime = ColabRuntime(
        s.url,
        s.token,
        kernel_id=s.kernel_id,
        session_id=s.session_id,
        on_kernel_started=on_started,
        on_session_started=on_sess_started,
    )

    try:
        # Same /content prelude as `colab exec` for consistency.
        _prepare_run_working_dir(runtime, name)

        payload = _build_script_payload(script, script_args, env_vars)
        s.running = f"run({os.path.basename(script)})"
        s.last_execution = (
            script,
            None,
            datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        )
        update_matching_state(name, s, log=logger)

        try:
            outputs = runtime.execute_code(
                payload, output_hook=_make_script_output_hook(), timeout=timeout
            )
        except Exception:
            # Genuine transport-level failure. Cleanup still happens via the
            # outer finally; surface non-zero exit so callers/CI notice.
            exit_code = 1
            cleanup_reason = "run_failed"
            raise
        else:
            exit_code = _exit_code_from_outputs(outputs)
            if exit_code != 0:
                cleanup_reason = "run_failed"
            state.history.log_event(
                name,
                "execution",
                {"code": payload, "outputs": outputs, "via": "run"},
            )
    finally:
        exit_code = _stop_run_session(
            runtime,
            name,
            s,
            keep=keep,
            reason=cleanup_reason,
            exit_code=exit_code,
        )

    return exit_code


def run_command(
    ctx: typer.Context,
    script: Annotated[
        str,
        typer.Argument(
            help="Path to a local Python file to execute on a fresh Colab VM."
        ),
    ],
    script_args: Annotated[
        list[str] | None,
        typer.Argument(
            help=(
                "Arguments forwarded to the script as sys.argv[1:]. "
                "Anything after the script path is passed through verbatim."
            ),
        ),
    ] = None,
    session: Annotated[
        str | None,
        typer.Option(
            "-s",
            "--session",
            help=(
                "Name for the ephemeral session (auto-generated if omitted). "
                "Useful with --keep so you can attach later via `colab exec -s <name>`."
            ),
        ),
    ] = None,
    tpu: Annotated[
        str | None,
        typer.Option(
            help=(
                "TPU accelerator variant. Supported: "
                f"{', '.join(name.upper() for name in TPU_ACCELERATORS)}."
            )
        ),
    ] = None,
    gpu: Annotated[
        str | None,
        typer.Option(
            help=(
                "GPU accelerator variant. Supported: "
                f"{', '.join(name.upper() for name in GPU_ACCELERATORS)}. "
                "If omitted (along with --tpu), a CPU runtime is created."
            ),
        ),
    ] = None,
    high_mem: Annotated[
        bool,
        typer.Option(
            "--high-mem",
            help=(
                "Request a high-RAM machine shape. Requires Colab Pro or Pro+ "
                "entitlement. Ignored for single-shape accelerators "
                "(G4, L4, H100, v5e1, v6e1)."
            ),
        ),
    ] = False,
    keep: Annotated[
        bool,
        typer.Option(
            "--keep",
            help=(
                "Do not stop the session after the script finishes. The session "
                "remains in `colab sessions` until you run `colab stop`."
            ),
        ),
    ] = False,
    timeout: Annotated[
        float | None,
        typer.Option(
            "--timeout",
            help="Seconds to wait without output before failing (0 for no limit)",
        ),
    ] = 30.0,
    env: Annotated[
        list[str] | None,
        typer.Option(
            "--env",
            help=(
                "Set an environment variable in the remote kernel as KEY=VALUE. "
                "Repeat for multiple variables."
            ),
        ),
    ] = None,
) -> None:
    """Run a Python script on a fresh Colab VM, then release the VM

    Designed to be used as a shebang interpreter, e.g.

        #!/usr/bin/env -S colab run --gpu T4

    so a single executable .py file can rent a GPU, run, and clean up after
    itself.
    """
    script_args = script_args or []
    script_args, inline_env = _extract_env_args_from_script_args(script_args)
    env_vars = _parse_env_vars([*(env or []), *inline_env])

    # AGENTS.md item 10: validate locally BEFORE allocating a VM. A typo'd
    # script path should not cost the user real compute.
    if not os.path.isfile(script):
        typer.echo(f"[colab] Script not found: {script}", err=True)
        raise typer.Exit(2)

    name = session or f"run-{uuid.uuid4().hex[:6]}"
    s = _create_run_session(name, gpu=gpu, tpu=tpu, high_mem=high_mem)
    typer.echo(f"[colab] Session READY ({name}). Executing {script}...", err=True)

    exit_code = _execute_run_script(
        name,
        s,
        script,
        script_args,
        env_vars,
        timeout=timeout,
        keep=keep,
    )
    if exit_code != 0:
        raise typer.Exit(exit_code)


def _retry_hint(name: str, endpoint: str, when: str) -> None:
    typer.echo(
        f"[colab] Runtime '{shown(endpoint, '<endpoint>')}' may still be"
        f" assigned; {when}, run {cli_command('stop', name)}."
        f"{hidden_note(endpoint, name)}",
        err=True,
    )


def _teardown(name: str, s: SessionState, *, reason: str) -> bool:
    """Best-effort full session teardown without releasing attached runtimes."""
    from colab_cli.common import state

    typer.echo(
        f"[colab] Stopping session '{shown(name)}'...{hidden_note(name)}",
        err=True,
    )
    try:
        # The script may have outlived the proxy token.
        fresh = state.get_session(
            name, ignore_missing_session=True, allow_attached=True
        )
        if (
            fresh is not None
            and not fresh.attached
            and not state.store.is_attached_endpoint(fresh.endpoint)
        ):
            rt = ColabRuntime(fresh.url, fresh.token, kernel_id=fresh.kernel_id)
            rt.stop(shutdown_kernel=True)
    except Exception:
        pass

    try:
        if state.store.is_attached_endpoint(s.endpoint) is True:
            state.store.remove(name, attached=False)
            typer.echo(
                f"[colab] Forgot session '{shown(name)}'; its runtime is"
                f" attached, so it keeps running.{hidden_note(name)}",
                err=True,
            )
            return True
        state.client.unassign(s.endpoint)
    except AttachedRuntimeError as e:
        typer.echo(f"[colab] Error: {e}", err=True)
        typer.echo(
            f"[colab] Kept session '{shown(name)}'; its runtime is attached,"
            f" so it keeps running.{hidden_note(name)}",
            err=True,
        )
        return False
    except StoreError as e:
        typer.echo(f"[colab] Error: {e}", err=True)
        _retry_hint(name, s.endpoint, "once the store is fixed")
        return False
    except Exception as e:
        err_text = str(e) or type(e).__name__
        logger.warning(
            "Failed to unassign session '%s' (%s): %s",
            shown(name),
            shown(s.endpoint, "<endpoint>"),
            shown(err_text, "<error>"),
        )
        err_shown = shown(err_text, "<error>")
        note = hidden_note(name, err_text)
        typer.echo(
            f"[colab] Failed to stop session '{shown(name)}' ({err_shown}). "
            f"Run {cli_command('stop', name)} to retry.{note}",
            err=True,
        )
        return True

    try:
        state.store.remove(name, attached=False)
    except Exception as exc:
        logger.warning("Could not remove session state: %s", exc)

    try:
        state.history.log_event(name, "session_terminated", {"reason": reason})
    except Exception:
        pass
    typer.echo("[colab] Session terminated.", err=True)
    return True


def register(app: typer.Typer) -> None:
    # `context_settings` lets unknown args after the script path flow through
    # as positional `script_args` so users can pass `--flags-for-the-script`
    # without Typer trying to consume them.
    app.command(
        name="run",
        context_settings={
            "allow_extra_args": True,
            "ignore_unknown_options": True,
        },
    )(run_command)
