---
title: Session health and proof-safe recovery
version: 0.1.0
last_updated: 2026-10-04
---

# Session health and proof-safe recovery

`better-colab session status NAME --format json` passively observes the
controller-owned connection. `session probe` is the explicit active check.
Both it and the synchronous `BetterColabClient` return the seven mandatory
health fields even when their values are false or null:

```text
controller_alive
backend_alive
kernel_connected
kernel_execution_ready
kernel_probe_at
kernel_probe_latency_ms
kernel_probe_error
```

## Kernel readiness

The worker serializes a readiness request through the same per-kernel FIFO as
durable execution. The adapter builds a raw `execute_request` with
`store_history=false` and a random nonce in `user_expressions`. Readiness
requires all of:

- a shell `execute_reply` with the matching parent message ID and `ok` status;
- the exact nonce in the named user-expression result; and
- a matching IOPub `status: idle`.

Malformed, missing, mismatched, or error results are reported as health errors.
The result is cached only against the current controller connection ID, kernel
ID, and Jupyter session ID. Closing a transport or restarting the controller
invalidates that evidence.

## Restart reconciliation

Startup examines every active durable record before queueing new work:

- unconfirmed `dispatching` becomes `unknown`;
- complete durable reply-plus-idle proof becomes its proven terminal state;
- confirmed `running` becomes `disconnected`; and
- existing `disconnected` work remains recoverable.

Every observation gap permanently sets `output_complete=false`. Recovery is
eligible only when the current session endpoint, kernel ID, and Jupyter session
ID exactly match the dispatch snapshots. A missing session or changed identity
becomes `unknown`.

The original execute request is never reconstructed or resent. Its source was
discarded when dispatch was confirmed. Instead, the worker restores persisted
proof and sends one new `kernel_info_request` as an observation boundary. Late
original-parent messages can finish the original proof. If the new request
receives both its matching reply and idle while original proof remains
incomplete, the execution becomes `unknown`. Reconnect, idle, empty output, or
one half of terminal proof never implies success.

Persisted cancellation and execution deadlines remain effective during
recovery. A terminal interrupt state still requires matching original
reply/idle evidence; ambiguous interrupt delivery remains unknown.

## Controller death

An orderly stop refuses active work. A forced stop first closes dispatch
admission and signals every worker, then attempts to record uncertainty.
SQLite or reply failure cannot prevent exit. A watchdog bounds cleanup to five
seconds; callers allow six seconds and verify the original process exited,
using a pidfd on Linux. Socket disappearance alone is insufficient proof.
`SIGKILL` cannot journal anything, so the next client uses the
startup-election lock and released lifetime lock to remove the stale socket
and elect exactly one replacement. That replacement invalidates health caches,
reconciles recovery work before queued work, and uses the normal kernel FIFO.

## Cleanup when local state is unusable

`session list --remote` (also `sessions --remote`) authenticates in the
foreground and returns only allowlisted assignment metadata: endpoint,
variant, and hardware. It never opens local stores, starts a controller,
looks up session names, or configures file logging. Authentication failures
are nonzero errors, never an empty success.

`session stop --endpoint ENDPOINT` (also `stop --endpoint ENDPOINT`) accepts
exactly one explicit endpoint, obtains fresh XSRF credentials, unassigns it,
and verifies absence in the complete remote assignment list. Unconfirmed
cleanup returns a nonzero error. Success always reports
`local_bookkeeping_updated=false`; stale local rows may still exist.
Name and endpoint selection are mutually exclusive.

## Offline state inspection and salvage

`controller check-state` verifies controller exit and acquires startup,
lifetime, and database ownership locks before inspecting a temporary copy.
It never opens the original database through SQLite. A missing database is a
not-found error, not a healthy empty database.

`controller recover --output-dir DIR` requires the same verified offline
ownership and a new directory outside controller state and runtime directories.
It preserves the database, WAL, SHM, and failure marker in `evidence/`, with a
size/checksum manifest. Files are private (0600) and directories are 0700.
SQLite operates only on `working-copy/`. When the native SQLite CLI is present,
`.recover` scans surviving pages into `salvage.sql`; a separate quarantined
copy is rebuilt with outside database attachment disabled. Tool failure,
unreadable tables, and incomplete rebuilds appear in `diagnostics.json`.

`candidate-sessions.json` and `quarantined-executions.json` contain allowlisted
metadata from readable copies and salvage. They exclude runtime credentials
and source/output contents. Preserved raw evidence and salvage SQL remain
sensitive and private. Recovery never promotes data, clears the failure marker,
resumes executions, or claims that lost rows or idempotency history were restored.
Without the native SQLite tool, export is limited to readable rows from the copy.

Known corruption, replaced/deleted database handles, or source-history loss
create `storage-failure.json` outside SQLite. Allocation and dispatch remain
blocked across restarts even if a later integrity check returns `ok`. Queued
source hashes are checked before scheduling and immediately before sending.
