---
name: better-colab
description: Operate durable Colab sessions for remote execution, detached jobs, guarded notebooks, artifacts, and cleanup.
---

# Better Colab

`better-colab` writes one JSON object to stdout; progress/logs go to stderr. Read `ok`, then `result` or error fields.

## Discover, accounts, usage

```sh
better-colab doctor --format json
better-colab capabilities --format json
better-colab capabilities execution.start --format json
```

Inspect balance with `usage [--all]`; manage profiles with `account` and global `-a NAME`.

## Allocate explicitly

```sh
better-colab session ensure NAME --format json
```

Only `session ensure` allocates (`--gpu`/`--tpu`, `--high-mem`, `--min-vram`, `--free-only`/`--max-tier`/`--min-balance`, `--dry-run`, `--max-duration`/`--idle-timeout`; see `capabilities`). Controller timers keep alive and refresh tokens; never poll keep-alive. Use `session status`/`probe`, `session watchdog`, and `session intents` if `ambiguous`.

## Execute safely

```sh
better-colab execution start --session NAME --file PATH \
  --idempotency-key KEY --format json
```

Reuse keys only for identical input (changes yield `IDEMPOTENCY_CONFLICT`). Use `--secret NAME` (`0600` file, scrubbed) or `--dry-run`. For shell/ports use `ssh run|forward`. For long work, add `--detach`, save `result.execution_id`, then:

```sh
better-colab execution wait EXECUTION_ID --timeout 60 \
  --max-bytes 65536 --format json
```

exit 124 (`wait_timed_out:true`) only observes; repeat without cancelling. `finished` succeeds; `error`, `interrupted`, `timed_out`, and `unknown` do not. Never replay `unknown`. Tracebacks:

```sh
better-colab execution status EXECUTION_ID --include traceback --format json
```

`wait` puts page 1 at `result.output`; while `result.output.has_more` or `result.has_more` is true, pass `result.output.next_cursor` / `result.next_cursor` to:

```sh
better-colab execution output EXECUTION_ID --cursor CURSOR \
  --max-bytes 65536 --format json
```

Never derive cursors. Artifacts at `result.output.events[].artifact` (wait) and `result.events[].artifact` (output) are immutable files; match `sha256sum PATH` (`shasum -a 256 PATH` macOS) to `sha256:<hex>`. Cancel via `execution cancel EXECUTION_ID`.

## Files and guarded notebooks

Notebook and source paths are local; manage VM files via `file ls|stat|mkdir|upload|download|rm --session NAME` (upload skips `.git`/`.env`/keys; download guards disk via `--min-free-mb`; see `capabilities`). Inspect first:

```sh
better-colab notebook cells NOTEBOOK --format json
better-colab notebook cell NOTEBOOK --cell-id ID --format json
```

List exposes `result.notebook_sha256` and `result.cells[].source_sha256`; single cell exposes `result.source_sha256`. IDs are path-scoped; never infer or pick duplicates. Assign IDs:

```sh
better-colab notebook ids assign NOTEBOOK \
  --expected-notebook-sha256 NOTEBOOK_HASH --format json
```

Run and edit with guards:

```sh
better-colab execution start --session NAME --notebook NOTEBOOK \
  --cell-id ID --expected-source-sha256 SOURCE_HASH \
  --idempotency-key KEY --format json
better-colab notebook update NOTEBOOK --cell-id ID \
  --file SOURCE --expected-sha256 SOURCE_HASH --format json
```

Re-inspect after conflict or edit. Use `notebook write-output EXECUTION_ID` only when asked for finished/error runs with complete output and unchanged source.

## Hand off Drive consent

Run in a new user-visible terminal:

```sh
colab drivemount -s NAME
```

User approves and must press Enter there; never use a hidden agent PTY or reconstruct redacted prompts. Verify the mount without exposing Drive names/contents. Headless DriveFS uses `drive-mount` (read-only default).

## Finish and recover

Check `session list --remote --format json` (`tracked_session_name`) or `--all` before release:

```sh
better-colab session stop NAME --format json
better-colab session list --format json
```

Confirm absence; `execution prune` is dry-run without `--confirm`. Follow `suggested_action` on retryable errors.
