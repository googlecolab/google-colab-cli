---
name: better-colab
description: Operate durable Colab sessions for remote execution, detached jobs, guarded notebooks, artifacts, and cleanup.
---

# Better Colab

`better-colab` writes one JSON object to stdout; diagnostics use stderr.

## Discover and verify

Start with:

```sh
better-colab doctor --format json
better-colab capabilities --format json
```

For uncertain syntax:

```sh
better-colab capabilities execution.start --format json
```

Read `ok`, then `result` or error fields.

## Allocate explicitly

Choose a stable name:

```sh
better-colab session ensure NAME --format json
```

Only `session ensure` allocates. Add `--gpu GPU` or `--tpu TPU` when requested.
Use `session status NAME` for stored state and `session probe NAME` for live
readiness.

## Execute safely

Attached:

```sh
better-colab execution start --session NAME --file PATH \
  --idempotency-key KEY --format json
```

Code may use stdin. Retry identical input with its stable key; changed input
produces `IDEMPOTENCY_CONFLICT`.

For long work, add `--detach`, record `result.execution_id`, then:

```sh
better-colab execution wait EXECUTION_ID --timeout 60 \
  --max-bytes 65536 --format json
```

exit 124 (`wait_timed_out:true`) only observes; repeat without cancelling.
`finished` succeeds. `error`, `interrupted`, `timed_out`, and `unknown` do not.
Never replay `unknown`. For exceptions, retain output and inspect:

```sh
better-colab execution status EXECUTION_ID --include traceback --format json
```

New source needs a new key.

`wait` includes its first page at `result.output`: when
`result.output.has_more` is true, pass `result.output.next_cursor` unchanged.
Later pages use `result.has_more` and `result.next_cursor`:

```sh
better-colab execution output EXECUTION_ID --cursor CURSOR \
  --max-bytes 65536 --format json
```

Repeat until false; never derive opaque cursors. Artifacts are at
`result.output.events[].artifact` after wait and `result.events[].artifact`
later. Paths are local immutable files retained after stop. Match
`sha256sum PATH` (Linux) or `shasum -a 256 PATH` (macOS) to `sha256:<hex>`
before reading or copying.
Use `execution cancel EXECUTION_ID` only when intended.

## Guard notebook cells

Notebook and source paths are local. Inspect first:

```sh
better-colab notebook cells NOTEBOOK --format json
better-colab notebook cell NOTEBOOK --cell-id ID --format json
```

The list exposes `result.notebook_sha256` and `result.cells[].source_sha256`;
one cell exposes `result.source_sha256`. IDs are path-scoped; never infer one
or select a duplicate. For missing IDs:

```sh
better-colab notebook ids assign NOTEBOOK \
  --expected-notebook-sha256 NOTEBOOK_HASH --format json
```

Execute exactly the inspected cell:

```sh
better-colab execution start --session NAME --notebook NOTEBOOK \
  --cell-id ID --expected-source-sha256 SOURCE_HASH \
  --idempotency-key KEY --format json
```

For edits, always preserve the inspected source guard:

```sh
better-colab notebook update NOTEBOOK --cell-id ID \
  --file SOURCE --expected-sha256 SOURCE_HASH --format json
```

On conflict, re-inspect. After an edit, re-inspect and use the new hash.
Writeback is never implicit; use `notebook write-output EXECUTION_ID` only when
requested for a finished/error execution with complete output and unchanged
source.

## Hand off Drive consent

For browser consent, launch the complete command in a new user-visible terminal:

```sh
colab drivemount -s NAME
```

The user opens the URL, approves, and must press Enter there. Never use a
hidden agent PTY or reconstruct a redacted prompt.
After success, verify the mount in the same session without exposing Drive names
or contents.

## Finish and recover

Observe or cancel outstanding work before release:

```sh
better-colab session stop NAME --format json
better-colab session list --format json
```

Confirm absence. Keep records/artifacts; `execution prune` is dry-run unless
confirmed. Follow retryable errors' `suggested_action`; preserve a key only
for the same request.
