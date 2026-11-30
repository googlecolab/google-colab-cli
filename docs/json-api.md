---
title: JSON v1 and typed Python API
version: 0.1.0
last_updated: 2026-11-30
---

# JSON v1 and typed API

The `better_colab` package is the public synchronous API. It currently exposes
`BetterColabClient`, strict immutable result models, `BetterColabError`, and
the stable `ExitCode` enum. It contains no terminal rendering; Typer command
functions adapt returned models at the outermost boundary.

## Envelope and exit contract

Success has exactly three top-level fields:

```json
{"schema_version":1,"ok":true,"result":{}}
```

Failure replaces `result` with an error containing `code`, `message`,
`retryable`, and `suggested_action`. Optional structured details are omitted
when absent. JSON is compact UTF-8 with one trailing newline. The serialized
response—including errors and that newline—cannot exceed 262,144 bytes. When a
result or remote error is too large, the renderer substitutes the bounded
`RESPONSE_TOO_LARGE` error.

Exit codes are `0` for successful operations/observations, `1` for attached
execution failure, `2` for usage, `3` for authentication/permission, `4` for
not found, `5` for conflict, `6` for retryable unavailability, and `124` for an
observational wait timeout.

## Capability discovery and cursors

`better-colab capabilities --format json` returns supported schema/internal
protocol versions, byte/page limits, and at most 20 concise command schemas by
default. `--cursor` reads the next stable page and `--limit` is bounded to
1–100. Supplying a scoped name such as `execution.start` returns only that
command. Compatibility Drive mounting is excluded; exact-scope `drive-auth`
commands are discoverable.

Cursors are versioned short strings. They are intentionally opaque at the
public boundary: consumers persist and return them but never derive or edit
them. Reusing a cursor returns the same page.

## Doctor

`better-colab doctor --format json` reports paths, package/Python/platform
versions, and the seven mandatory health fields. It reports only passive local
socket evidence and makes no authentication, controller, or backend call. It also skips legacy file logging, so
capability discovery and doctor work in read-only/sandboxed homes.

`BetterColabClient.session_status(name)` and `session_probe(name, timeout=...)`
return `SessionHealthResult`. The matching `better-colab session status|probe`
commands use the same model. Unlike optional fields elsewhere in compact JSON,
the following are always serialized: `controller_alive`, `backend_alive`,
`kernel_connected`, `kernel_execution_ready`, `kernel_probe_at`,
`kernel_probe_latency_ms`, and `kernel_probe_error`. Controller-owned keep-alive
metadata (`keep_alive_active`, `keep_alive_interval_seconds`,
`keep_alive_last_at`, `keep_alive_error`) and non-secret `runtime_token_expires_at`
are included when tracked. `ControllerStatus` also reports `active_keep_alives`.

## Flat-command migration

The retained non-interactive flat commands continue to accept `--format json`
where applicable. On `better-colab`, `new`, `sessions`, `status`, `stop`, and
`install` now consume the same typed durable operations as their grouped
counterparts. The optional `colab` surface keeps the direct compatibility
adapters. Better Colab file commands use a private controller connection RPC;
compatibility file commands retain the legacy namespace.
Text remains the default. JSON mode:

- writes one envelope and no progress text to stdout;
- never returns runtime URLs or bearer tokens;
- structures file listings rather than parsing display lines;
- suppresses remote installer stream rendering;
- maps missing sessions/files and remote failures to stable exit classes;
- applies the same hard response cap as agent-native commands.

Interactive edit, REPL, console, VM auth, and compatibility-only Drive
operations deliberately remain outside this adapter.

## Durable execution models

The synchronous client now implements execution start, status, wait, output,
cancel, and list. `ExecutionResult`, `ExecutionWaitResult`,
`ExecutionListResult`, and `OutputPage` are shared directly with JSON mode;
the typed layer has no Typer, Rich, or terminal-rendering dependency.

`OutputPage` contains ordered `OutputEvent` values. Text is bounded and
cursor-readable; binary and large MIME representations contain an `Artifact`
with a protected local path, media type, byte size, and `sha256:<hex>`.
Large complete text output is also emitted as an artifact event after its
cursor-readable chunks. Stream names, MIME types, display IDs/counts and
metadata, clear-output behavior, and structured error fields are retained.

Execution status is an observation and returns normally even for `error` or
`unknown`. Attached start/wait still returns the typed observation but the CLI
exits 1 for a proven terminal failure. Caller wait timeout returns current
state with `wait_timed_out=true` and the CLI exits 124; it is not an exception
and does not request cancellation.

## Notebook and batch models

`NotebookCellsResult` provides bounded metadata pages without source or
outputs. `NotebookCell` adds exact source for one path-namespaced cell.
`NotebookIdsResult` and `NotebookWriteResult` report explicit guarded
mutations. The synchronous client exposes the same inspect, update, ID
assignment, execution-selection, and output-writeback behavior as the CLI.

`BatchResult` contains the parent UUID, policy, state, and ordered child
`ExecutionResult` values. `BatchWaitResult` adds the observational
`wait_timed_out` field. Attached terminal batch failure exits 1 while
status remains an exit-0 observation; wait timeout exits 124 without
cancelling children.

## Emergency cleanup and offline state models

Public JSON remains schema 1; internal controller protocol 2 rejects version
skew without replacing a live controller or falling back to local SQL.
`ControllerStatus` includes instance identity and storage health independently
of database access. Private connection credentials never enter public models.

The typed client provides `list_remote_sessions()` returning
`RemoteSessionListResult` (each `RemoteAssignment` includes mandatory
`tracked_session_name: str | null` alongside `accelerator`, `hardware`,
`variant`, and `machine_shape`), `stop_remote_endpoint(endpoint)` returning
`RemoteSessionStopResult`, `list_allocation_intents()` /
`reconcile_allocation_intents()`, `controller_check_state()` returning
`StateCheckResult`, and `controller_recover(output_dir)` returning
`StateRecoveryResult`. Remote cleanup bypasses local state and controller
startup (correlating tracked session names passively only if a controller socket
already exists). Successful endpoint stop always serializes
`local_bookkeeping_updated=false`. Offline recovery always serializes
`promoted=false` and `lost_history_restored=false`; its rows are quarantined
candidates. See [recovery.md](recovery.md) for ownership and evidence rules.

## First-class remote file models

`BetterColabClient` exposes `file_ls`, `file_stat`, `file_mkdir`, `file_upload`,
`file_download`, and `file_rm`, returning `FileListResult`, `FileStatResult`,
`FileTransferResult` (with optional `files_skipped` and `bytes_skipped` when
`--skip-existing` skips transfers), and `FileDeleteResult`. Directory listings
share the same opaque cursor pagination and 100-item ceiling; file transfers
use a persistent pooled `requests.Session`, automatically refresh expired
runtime tokens once on HTTP 401/403, retry transient failures safely, attach
redacted diagnostic `details` on failure, verify size and optional
`expected_sha256` before atomic replacement, and reject traversal entry names
(`UNSAFE_REMOTE_PATH`) or local symlinks (`UNSAFE_LOCAL_SYMLINK`). See
[files.md](files.md).
