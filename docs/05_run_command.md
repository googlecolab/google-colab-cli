---
log:
2026-12-31: Added `--max-lifetime` to bound setup and execution waits and release the created endpoint on expiry, including with `--keep` (#375).
2026-12-02: `_teardown` now keeps the local session record and logs/prints a retry hint (`colab stop -s <name>`) when `unassign` fails, instead of silently deleting local state and orphaning the VM (discussion #309).
2026-11-23: Moved CPython `SystemExit` helpers (`_exit_code_from_outputs`, `_make_script_output_hook`) to `commands/execution.py` so `colab exec` and `colab run` share identical exit-code and `stderr` message semantics (including printing non-integer `sys.exit("msg")` messages to `stderr`).
2026-09-25: Removed keep-alive daemon spawning from session allocation and teardown. `--keep` remains supported and skips unassignment on completion.
2026-08-09: Added `--high-mem` flag (passthrough to session creation; sends `shape=hm` on assign when supported).
2026-05-12: Initial design and implementation of `colab run <script.py> [args...]`. Combines `colab new` + `colab exec` + `colab stop` into a single fire-and-forget invocation so a Python file can use `#!/usr/bin/env -S colab run` as a shebang line and execute on a freshly-allocated Colab VM. Adds `--keep` (skip auto-stop), `--gpu` / `--tpu` (passthrough to session creation), `-s/--session` (name the ephemeral session), and propagates the script's exit status (non-zero on any uncaught exception in the kernel). The script's `sys.argv` is re-set inside the kernel to mirror native `python script.py arg1 arg2` semantics, and `__name__` is set to `"__main__"`.
2026-05-12: Native CPython exit-code semantics for `sys.exit()` / `raise SystemExit(...)` from the script body. The Colab kernel reports a `SystemExit` as `output_type=='error'`, which under the previous logic would have (a) printed the IPython traceback (`An exception has occurred, use %tb...`) and (b) flagged the run as a failure regardless of the integer exit code. Now: `sys.exit()` / `sys.exit(0)` exit 0 silently; `sys.exit(N)` exits N; `sys.exit('msg')` exits 1 (matching CPython). The IPython "To exit: use 'exit', 'quit', or Ctrl-D." UserWarning is filtered via the prelude. Encoded after running `examples/gpu_hello.py` end-to-end and seeing the noisy `SystemExit: 0` traceback at the end of an otherwise-successful GPU run.
2026-06-04: Bumped the default value of the `--timeout` flag from 10.0s to 30.0s so short-but-silent tasks aren't prematurely killed out of the box. Mirrors the same change for `colab exec`.
2026-10-24: `--timeout` is now an idle limit: the run fails only after that many seconds without output, so a script that keeps printing can run as long as it needs, and `--timeout 0` means no limit. The CLI waits for kernel messages itself, in blocking slices of up to one second, instead of using `jupyter-kernel-client`'s `execute_interactive`. That deadline covered the whole run: 1.0.2 enforces it, failing runs after 30s even while they print, and 0.8.0/0.9.0 never enforce it, polling at ~100% CPU once it passes. As a result, on 0.8.0/0.9.0 a script that is silent for longer than `--timeout` now fails (and, without `--keep`, its session is stopped) where it used to complete. See #183.
---

# Design: `colab run` — Shebang-Compatible One-Shot Execution

## Motivation
Inspired by the `llm` shebang pattern (https://til.simonwillison.net/llms/llm-shebang), users should be able to write a single self-contained Python file with a shebang line that:

1. Allocates a Colab VM according to user-supplied flags (CPU / GPU / TPU).
2. Executes the body of the file on that VM.
3. Tears the VM down when execution finishes — UNLESS told otherwise.

This is the natural ergonomic top-end of `colab-cli`: no boilerplate, no stale sessions, a single file is the unit of work.

## User Surface

```
colab run [OPTIONS] SCRIPT [SCRIPT_ARGS]...
```

| Flag | Type | Default | Purpose |
|---|---|---|---|
| `SCRIPT` | positional | — | Local path to a `.py` file. Required. |
| `SCRIPT_ARGS` | variadic | — | Extra args forwarded to the script as `sys.argv[1:]`. |
| `-s`, `--session` | str | auto | Name the ephemeral session (helpful with `--keep`). Auto-generated as `run-<6 hex>` if omitted. |
| `--gpu` | str | None | Same set as `colab new --gpu` (T4, L4, G4, H100, A100). |
| `--tpu` | str | None | Same set as `colab new --tpu` (v5e1, v6e1). |
| `--high-mem` | bool | False | Same as `colab new --high-mem` — request high-RAM when supported. |
| `--keep` | bool | False | Keep the session if the command finishes before any lifetime deadline. |
| `--timeout` | float | 30.0 | Seconds to wait without output before failing. Use `0` to disable the idle limit. |
| `--max-lifetime` | duration | None | Total time from assignment request through execution, in seconds or compact units such as `45s`, `30m`, `2h` or `1h30m`. |

### Maximum lifetime

```bash
colab run --gpu T4 --max-lifetime 1h30m --timeout 0 train.py
```

This run allows long silences and gives allocation, setup and execution a
combined 90 minutes. The command validates the duration before assignment
and records the [UTC expiry](01_session_management.md#optional-maximum-lifetime)
in local state. It uses one monotonic deadline for startup retries, the
`/content` prelude, script output and the final shell reply. Each message
wait is capped by the remaining lifetime and any shorter idle timeout.
Output resets only the idle timeout. Synchronous assignment and kernel
startup calls can delay enforcement until they return.

At expiry, `run` stops waiting, reports the limit on stderr, attempts to
unassign only the endpoint it created and exits 1, even with `--keep`.
Successful cleanup logs `session_terminated` with reason `max_lifetime`.
If release fails, the local record is retained for a manual retry.

**A kept run that finishes early exits immediately.** No process remains to
enforce the deadline. The expiry stays visible in `colab sessions` and
`colab status`. Run `colab stop -s <name>` to release the VM. The same
limitation applies if the creating process is killed.

### Shebang usage
With `--keep` and `--gpu` baked into the shebang line, an entire one-file workload becomes:

```python
#!/usr/bin/env -S colab run --gpu T4
import torch
print(torch.cuda.get_device_name(0))
```

`chmod +x` and `./script.py` is then a single-step "rent a GPU, run, return".

> The `-S` flag of `env` is necessary on Linux/macOS to allow multiple words after `colab run` in a shebang line; without it the kernel passes the whole tail as one argument.

## Behavior

1. **Allocate**: Creates a fresh session (mirrors `colab new`: `assign` → persist `SessionState`). Session name defaults to `run-<6 hex>`.
2. **Execute**: Reads the script file. Prepends a deterministic prelude that re-sets `sys.argv` and `__name__` so the script body sees the same execution context as `python script.py arg1 arg2`:
   ```python
   import sys
   sys.argv = ['<basename>', 'arg1', 'arg2', ...]
   __name__ = '__main__'
   ```
   Then executes the script body in the same kernel cell so any `if __name__ == "__main__":` guard fires.
3. **Detect failure**: If the kernel returns any output of `output_type == "error"` (uncaught exception, syntax error, etc.) the CLI exits non-zero.
4. **Tear down**: When execution finishes before expiry, the CLI performs the following cleanup unless `--keep` was passed.
   - Sends `runtime.stop(shutdown_kernel=True)` (best-effort).
   - Calls `state.client.unassign(endpoint)` to free the billable VM.
   - Only after `unassign` succeeds: removes the session from `StateStore` and logs `session_terminated` with `reason="run_completed"` (or `"run_failed"`). If `unassign` fails, the failure is logged and printed to `stderr` with a `colab stop -s <name>` retry hint, and the local record is kept so the session remains addressable.

A session kept after the command exits can be reused with `colab exec -s <name>` or `colab repl -s <name>` until the user runs `colab stop` or the backend reclaims it.

## AGENTS.md Constraints Honoured
- **Item 7 (fire-and-forget)**: No background threads or daemons are created; commands execute and exit cleanly.
- **Item 10 (live probes allocate real resources)**: The teardown is in a `try/finally` so an exception during execution still releases the VM. Tests assert `unassign` is called even when the script errors.

## Testing Strategy (TDD)

### Lifetime tests (`tests/test_lifetime.py`)

Use the simulated kernel clock to reach the deadline during setup, continuous
output and the final shell reply. Check the exact elapsed time with idle
timeouts disabled, both with and without `--keep`. Verify the exit status,
the single endpoint released, preservation of unrelated or replacement
sessions and the retry path after an unassign failure.

### Unit tests (`tests/test_run.py`)
1. **`test_run_basic_flow`** — Happy path: create session, execute script, unassign on exit. Mocks `client.assign`, `client.unassign`, `ColabRuntime`. Asserts unassign is called.
2. **`test_run_keep_skips_unassign`** — With `--keep`, `unassign` is NOT called and the session remains in the store.
3. **`test_run_passes_argv`** — `colab run script.py a b c` results in a kernel `execute_code` call whose payload contains `sys.argv = ['script.py', 'a', 'b', 'c']`.
4. **`test_run_sets_dunder_main`** — The execute payload contains `__name__ = '__main__'`.
5. **`test_run_propagates_error_exit_code`** — When `runtime.execute_code` returns an output of `output_type == "error"`, the CLI exits non-zero AND still calls `unassign`.
6. **`test_run_with_gpu_flag`** — `colab run --gpu T4 script.py` calls `client.assign(..., variant=GPU, accelerator=T4)`.
7. **`test_run_missing_script_errors`** — `colab run` with no script path errors out (Typer-level).
8. **`test_run_nonexistent_script_errors_before_assign`** — `colab run does-not-exist.py` MUST exit non-zero **without** calling `client.assign` so users don't burn a VM on a typo.
9. **`test_run_unassign_called_on_exception_during_execute`** — If `runtime.execute_code` raises, unassign is still called (try/finally guarantee).
10. **`test_run_teardown_keeps_local_session_when_unassign_fails`** / **`test_run_teardown_keeps_local_session_when_execute_and_unassign_fail`** — If `unassign` raises during teardown, the local session record is kept, `session_terminated` is not logged, and a warning with `colab stop -s <name>` is printed to `stderr` without masking the script's exit status.

### Integration test (`integration/repro_run_command/test.sh`)
- Write a tiny script that prints its argv and exits 0.
- Run `colab run /tmp/script.py hello world`.
- Assert stdout contains `argv=['script.py', 'hello', 'world']`.
- Assert `colab sessions` returns "No active sessions" afterward (cleanup happened).
- Repeat with `--keep`: assert the session shows up in `colab sessions`, then call `colab stop` to clean up.
