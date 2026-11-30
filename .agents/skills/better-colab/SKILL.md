---
name: better-colab
description: Operate durable Colab sessions for remote execution, detached jobs, guarded notebooks, artifacts, and cleanup.
---

# Better Colab

`better-colab` writes one JSON object to stdout; progress and logs use stderr.

## Discover and verify

```sh
better-colab doctor --format json
better-colab capabilities --format json
better-colab capabilities execution.start --format json
```

Read `ok`, then `result` or error fields.

## Allocate explicitly

```sh
better-colab session ensure NAME --format json
```

Only `session ensure` allocates (`--gpu`/`--tpu`, `--gpu-fallback`, `--retries`, `--backoff`). Controller timers keep alive and refresh tokens automatically; never poll keep-alive manually. Use `session status`/`probe`, and `session intents list|reconcile` if `ambiguous`.

## Execute safely

```sh
better-colab execution start --session NAME --file PATH \
  --idempotency-key KEY --format json
```

Retry identical stdin/file with its stable key; changed input yields `IDEMPOTENCY_CONFLICT`. For long work, add `--detach`, record `result.execution_id`, then:

```sh
better-colab execution wait EXECUTION_ID --timeout 60 \
  --max-bytes 65536 --format json
```

exit 124 (`wait_timed_out:true`) only observes; repeat without cancelling. `finished` succeeds; `error`, `interrupted`, `timed_out`, and `unknown` do not. Never replay `unknown`. For tracebacks:

```sh
better-colab execution status EXECUTION_ID --include traceback --format json
```

New source needs a new key. `wait` puts page 1 at `result.output`; if `result.output.has_more` is true, pass `result.output.next_cursor`, then `result.has_more` / `result.next_cursor` to:

```sh
better-colab execution output EXECUTION_ID --cursor CURSOR \
  --max-bytes 65536 --format json
```

Never derive cursors. Artifacts at `result.output.events[].artifact` (wait) and `result.events[].artifact` (output) are immutable local files; match `sha256sum PATH` (`shasum -a 256 PATH` macOS) to `sha256:<hex>`. Cancel only with `execution cancel EXECUTION_ID`.

## Files and guarded notebooks

Notebook and source paths are local; manage VM files via `better-colab file ls|stat|mkdir|upload|download|rm --session NAME` (`--recursive`, `--expected-sha256`, `--retries`, `--chunk-mb`, `--skip-existing`, `--concurrency`, `--compress`, `--progress`). Inspect cells first:

```sh
better-colab notebook cells NOTEBOOK --format json
better-colab notebook cell NOTEBOOK --cell-id ID --format json
```

List exposes `result.notebook_sha256` and `result.cells[].source_sha256`; single cell exposes `result.source_sha256`. IDs are path-scoped; never infer or pick duplicates. Add missing IDs:

```sh
better-colab notebook ids assign NOTEBOOK \
  --expected-notebook-sha256 NOTEBOOK_HASH --format json
```

Execute with source guard:

```sh
better-colab execution start --session NAME --notebook NOTEBOOK \
  --cell-id ID --expected-source-sha256 SOURCE_HASH \
  --idempotency-key KEY --format json
```

Edit with guard:

```sh
better-colab notebook update NOTEBOOK --cell-id ID \
  --file SOURCE --expected-sha256 SOURCE_HASH --format json
```

After conflict or edit, re-inspect for the new hash. Use `notebook write-output EXECUTION_ID` only when asked for finished/error runs with complete output and unchanged source.

## Hand off Drive consent

Run in a new user-visible terminal:

```sh
colab drivemount -s NAME
```

User opens URL, approves, and must press Enter there; never use a hidden agent PTY or reconstruct redacted prompts. Verify the mount in-session without exposing Drive names or contents.

## Finish and recover

Check `session list --remote --format json` (`tracked_session_name`) before release:

```sh
better-colab session stop NAME --format json
better-colab session list --format json
```

Confirm absence; `execution prune` is dry-run without `--confirm`. Follow `suggested_action` on retryable errors; reuse keys only for identical inputs.
