---
title: The run command
version: 0.1.0
last_updated: 2026-07-18
---

# The `run` command: shebang-compatible one-shot execution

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
| `--keep` | bool | False | Do **not** stop the session after the script finishes. |
| `--timeout` | float | 30.0 | Timeout in seconds for code execution to prevent hanging on silent tasks. |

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

### Primary `better-colab` surface

`better-colab run` composes `BetterColabClient.ensure_session`,
`start_execution`, and `stop_session`. It validates and snapshots the local
script before allocation, then dispatches the argv/`__main__` wrapper through
the same at-most-once durable controller path as `execution start`. Unless
`--keep` is set, terminal success, user exception, and `SystemExit` all reach
the lease-aware stop in `finally`. `SystemExit(0)` is silent success,
`SystemExit(N)` returns `N`, and a string value is printed to stderr with exit
1. `--keep` retains the durable session and its state for later calls.

### Optional `colab` compatibility surface

1. **Allocate**: Creates a fresh session (mirrors `colab new` end-to-end: `assign` → keep-alive pre-flight → spawn keep-alive daemon → persist `SessionState`). Session name defaults to `run-<6 hex>`.
2. **Execute**: Reads the script file. Prepends a deterministic prelude that re-sets `sys.argv` and `__name__` so the script body sees the same execution context as `python script.py arg1 arg2`:
   ```python
   import sys
   sys.argv = ['<basename>', 'arg1', 'arg2', ...]
   __name__ = '__main__'
   ```
   Then executes the script body in the same kernel cell so any `if __name__ == "__main__":` guard fires.
3. **Detect failure**: If the kernel returns any output of `output_type == "error"` (uncaught exception, syntax error, etc.) the CLI exits non-zero.
4. **Tear down**: In a `finally` block, unless `--keep` was passed, the CLI:
   - Sends `runtime.stop(shutdown_kernel=True)` (best-effort).
   - Calls `state.client.unassign(endpoint)` to free the billable VM.
   - Removes the session from `StateStore`.
   - Kills the keep-alive daemon (`kill_process(s.keep_alive_pid)`).
   - Logs `session_terminated` with `reason="run_completed"` (or `"run_failed"`).

If `--keep` is set, the session remains visible in `colab sessions` and `colab status` and can be reused with `colab exec -s <name>`, `colab repl -s <name>`, etc., until the user runs `colab stop` (or the keep-alive daemon hits its 24h cap).

## AGENTS.md Constraints Honoured
- **Item 7 (no background threads)**: The keep-alive daemon is the existing detached process from `colab new`; this command introduces no new threads.
- **Item 10 (live probes allocate real resources)**: The teardown is in a `try/finally` so an exception during execution still releases the VM. Tests assert `unassign` is called even when the script errors.
- **Item 16 (daemon flag propagation)**: Reuses `spawn_keep_alive(...)` which already propagates `--auth` and `--config`.
- **Item 17 (persist-before-spawn)**: Uses the same persist-before-spawn pattern as `colab new`.
