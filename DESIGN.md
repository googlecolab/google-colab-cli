---
title: Better Colab architecture
version: 0.1.0
last_updated: 2026-09-09
---

# Better Colab design

Better Colab is an unofficial Apache-2.0 fork of Google Colab CLI. The fork
keeps upstream history, attribution, the `colab_cli` implementation package,
and practical command compatibility. Its primary products are the
`better-google-colab-cli` distribution, the `better-colab` executable, and the
synchronous `better_colab.BetterColabClient` API.

An optional `better-google-colab-cli-compat` distribution is version-locked to
the core package and installs the historical `colab` executable. The core
wheel never installs `colab`. Drive support is confined to that compatibility
surface.

## Design goals

The common path must work for a generic automation agent with only shell
access and one compact, vendor-neutral skill. Agent latency, command round
trips, serialized bytes, and context usage are product budgets. The interface
therefore uses compact schema-versioned JSON, stable error codes, durable
idempotency, bounded cursor pages, and explicit opt-in expansion.

The implementation must never claim execution success from incomplete
evidence. It records the exact Jupyter message ID before sending, dispatches
once, and requires both the matching `execute_reply` and matching IOPub
`status: idle`. Disconnects and recovery gaps are represented explicitly
rather than hidden behind replay or optimistic inference.

## Portable agent skill

`.agents/skills/better-colab/SKILL.md` is the single canonical operational
guide for shell-capable agents. It stays below 4 KiB, uses no scripts or
references, and delegates detailed syntax to scoped `capabilities` responses.
The guide names exact JSON paths only where they remove an otherwise unsafe
round trip: execution IDs, wait/output cursors, notebook hashes, and artifact
records.

The skill covers passive preflight, explicit allocation, idempotent attached
or detached execution, non-mutating wait timeouts, explicit uncertainty,
bounded output, local artifact verification, guarded notebook mutation,
explicit output writeback, and cleanup without implicit retention changes.
It contains no Drive workflow, hidden provider behavior, or MCP dependency.

The old 9.7 KiB `colab-operator` manual and its bundled compatibility command
were removed rather than maintained as a divergent second source. Structural,
byte-budget, and content-contract tests guard the canonical skill. Fresh-agent
forward tests drove missing field paths back into the guide, and one live CPU
integration verifies the resulting workflow end to end.

## Codex and Claude Code plugins

`plugins/better-colab` packages the canonical skill as an optional Codex
plugin after the JSON and execution schemas stabilized. Its strict-semver
`0.1.0` manifest declares only `skills: "./skills/"`, Apache-2.0 metadata, and
shell capability. There is no MCP server, app, hook, or Drive capability.

The deterministic package tool copies the canonical skill metadata and
licence byte-for-byte, rejects unexpected files, and builds a reproducible ZIP
with one plugin root. CI checks source equality; tag releases also require the
plugin version to equal the CLI `v*` tag and publish the plugin archive
separately from Python distributions.

The official plugin validator accepts both the source tree and extracted ZIP.
An isolated install smoke test uses a temporary Codex home and temporary
marketplace fixture, then proves a fresh prompt outside this repository loads
`better-colab:better-colab` from the installed cache. The fixture is deleted;
no Codex marketplace entry is created.

`plugins/better-colab-claude-code` packages the same skill bytes as a
skill-only Claude Code plugin. Because Claude Code installs plugins through a
marketplace, `.claude-plugin/marketplace.json` at the repository root lists
that one plugin; the package check requires its version to match both plugin
manifests. Neither plugin contains an MCP server, hook, agent, or command.

## Public boundary

The primary command groups are:

- `capabilities` and `doctor`
- `session ensure|list|status|probe|stop`
- `execution start|status|wait|output|cancel|list|prune`
- `execution batch start|status|wait|cancel`
- `notebook cells|cell|update|ids assign|write-output`

The complete command reference, including the retained flat commands, is
[docs/cli.md](docs/cli.md).

All machine-facing commands support `--format json` and write exactly one
compact object to stdout:

```json
{"schema_version":1,"ok":true,"result":{}}
```

Errors use the same envelope and include a stable code, human message,
retryability, and a suggested action. Serialized responses, including their
trailing newline, are capped at 262,144 bytes. Output pages default to 65,536
bytes. Execution lists default to 20 records; notebook-cell lists default to
100; collection pages never exceed 100 items.

The implemented JSON v1 foundation lives in `better_colab.models`,
`better_colab.protocol`, and `better_colab.errors`. Models are strict,
immutable Pydantic values. Their wire form omits optional null/default fields,
except for the seven session health fields, which are always present.
`better-colab capabilities` is scoped and cursor-paged; it reports this
contract and the complete durable command vocabulary without embedding
a long manual in an agent skill. `better-colab doctor` is side-effect-free and
does not initialize logging, authentication, controller state, or a network
client.

The retained flat commands are adapters, not a second execution engine.
On `better-colab`, `new`, `sessions`, `status`, and `stop` use the typed
SQLite session operations; `exec`, piped `repl`, `run`, and `install` dispatch
through the durable controller. The optional `colab` executable keeps the
upstream direct-runtime behavior. Both surfaces retain human-readable text by
default, and non-interactive JSON adapters suppress progress and protected
runtime data.

The typed Python layer returns the same public models without importing Typer,
Rich, or terminal rendering. `BetterColabClient` implements capabilities,
doctor, controller lifecycle, pruning, durable execution, session health,
guarded notebook documents, output writeback, and cell batches. `execution
start` never allocates a runtime: `session ensure` is the only compound
operation allowed to allocate.

## Controller

One long-lived per-user controller owns persistent kernel connections and
serves local clients over a mode-`0600` Unix socket. It uses a versioned,
length-prefixed JSON protocol with request IDs and a 16 MiB request limit.
An `asyncio` server coordinates one dedicated blocking worker and FIFO per
kernel because the pinned `jupyter-kernel-client` transport is synchronous.
Different kernels may execute concurrently.

The socket lives under `$XDG_RUNTIME_DIR/better-colab`, falling back to a
UID-owned mode-`0700` directory under `$TMPDIR`. A lifetime lock distinguishes
the active controller; a separate election lock serializes startup and stale
socket removal. Foreground clients perform interactive OAuth bootstrap. A
detached controller consumes cached credentials only and returns
`AUTH_INTERACTION_REQUIRED` when consent is needed.

Waits are condition-driven controller requests rather than CLI status polling.
Normal controller stop refuses while work is active. Forced stop marks affected
executions uncertain. Interactive legacy commands take an exclusive session
lease and temporarily release the controller's kernel connection. Lease
acquisition is refused while durable work is active; release reconnects and
nonce-probes the same kernel identity. Session stop uses a non-reconnecting
lease before unassigning.

The process/election/protocol foundation is implemented. Clients first attempt
a handshake, then serialize startup through a separate mode-`0600` election
lock. Only the election winner may remove a stale socket/PID file, and only
after proving the lifetime lock is free. The detached child acquires that
lifetime lock before binding, writes a mode-`0600` PID file, and remains alive
until explicit stop or a process signal.

Each internal frame is a four-byte network-order length followed by compact
UTF-8 JSON. Frames above 16 MiB are rejected from their header before the body
is read. Every request/response carries protocol version and request ID; a
version mismatch is returned as a conflict and never triggers replacement of a
healthy controller.

Controller condition waits hold one request open on an `asyncio.Condition`.
Worker threads publish durable transitions into the event loop and wake all
interested requests, so execution waits do not poll SQLite or controller
status. Profile
parameters are canonicalized at the controller boundary, and session listings
exclude runtime URLs/tokens.

`better-colab controller start|status|stop` provides explicit lifecycle
control. Status is a passive observation and never autostarts. Normal stop
returns `CONTROLLER_BUSY` when any record is `created`, `queued`,
`dispatching`, `running`, or `disconnected`. Forced stop makes output
incomplete and journals running work
through `disconnected -> unknown` (or ambiguous dispatch directly to
`unknown`) before closing the socket.

On startup the controller invalidates every prior connection-scoped readiness
cache, reconciles ambiguous durable states, and schedules confirmed recovery
before ordinary queued work on each kernel FIFO. Concurrent clients replacing
a hard-killed controller still elect exactly one PID through the startup and
lifetime locks.

Controller-wide profile and active-work queries use short-lived, query-only
SQLite snapshots. Kernel transports remain persistent, but a stale WAL reader
cannot poison future handshakes or stop decisions. Profile-specific worker
transactions retain their normal scoped durable stores.

## Durable state

SQLite is authoritative and uses WAL, foreign keys, `busy_timeout`,
`synchronous=FULL`, explicit transactions, and `PRAGMA user_version`. It is
stored at `${XDG_STATE_HOME:-~/.local/state}/better-colab/controller.sqlite3`;
protected output/source spools and immutable artifacts are siblings under
`artifacts/`.

Schema version 3 is implemented in `better_colab.storage`. Version 1 creates
the core tables; migration 2 adds execution-timeout duration, interrupt intent,
and validated reply-status evidence; migration 3 adds text-spool location,
committed byte count, terminal SHA-256, and finalization time. The database and
payload files are mode `0600`; Better Colab state, artifact, source, output,
and runtime directories are mode `0700`. The store pre-creates the database
with restrictive permissions before SQLite can open it. A newer unknown
`user_version` is a hard conflict rather than a best-effort downgrade.

The schema records profiles, sessions, executions, append-only transitions,
batches, ordered output chunks, artifacts, and kernel-connection evidence.
Profile identity incorporates normalized config path, authentication provider,
and OAuth configuration path.

On first access, the matching upstream `sessions.json` is imported
non-destructively and retained as a backup. The import hash and timestamp are
recorded; later legacy-file changes produce a diagnostic, never an automatic
second import.

The profile key is SHA-256 over canonical resolved config and OAuth paths plus
the normalized auth provider. Profile-filtered keys allow OAuth2 and ADC (or
separate `--config` files) to use the same controller database without seeing
one another's sessions or execution records.

Execution creation writes and fsyncs the exact source snapshot to a protected
temporary file, atomically renames it, then inserts the execution and its
`created -> queued` transition journal in one `BEGIN IMMEDIATE` transaction.
If any insert fails, both database state and the source file are removed.
Identical idempotency-key reuse returns the original record; a different
canonical request fails before another spool is created.

Source disposal is biased toward at-most-once safety: the queued source is
unlinked before committing confirmed dispatch or terminal ambiguity. A crash
in that narrow window can remove replayability but can never make an already
sent request replayable. Session rows have no cascading ownership over
executions, so history survives stop/pruning of runtime assignments.

`execution prune` is implemented as a typed/store/CLI operation. Omitting
confirmation is always a dry run; only terminal states older than the supplied
timezone-aware timestamp are eligible. Confirmed deletion cascades journals,
output indexes, batch memberships, and artifact metadata, then unlinks the
pre-enumerated artifact and text-spool files. Queued/running/disconnected work
is never matched.

## Execution proof and recovery

The durable state graph is:

```text
created -> queued
queued -> dispatching | interrupted
dispatching -> running | unknown
running -> finished | error | interrupted | timed_out | disconnected
disconnected -> running | finished | error | interrupted | timed_out | unknown
```

The controller prepares the exact Jupyter request and message ID, commits
`dispatching`, then sends once. The first matching inbound message confirms
dispatch. Reply and idle may arrive in either order; both are required.
Output or idle alone, malformed replies, mismatched parents, and reconnect
idleness never imply completion.

A pre-confirmation disconnect becomes terminal `unknown` and is never replayed.
A confirmed disconnect remains recoverable using the same kernel and Jupyter
session identities, but any observation gap permanently makes
`output_complete=false`. On restart, only `created` and `queued` work can be
dispatched from retained source. Ambiguous dispatch becomes `unknown`;
confirmed running work reconnects only for observation, without replay.

Recovery is implemented without retaining or reconstructing the original
request. The worker requires the recorded endpoint, kernel ID, and Jupyter
session ID, restores only durable reply/idle/error evidence, and sends a new
`kernel_info_request` as an observation boundary. Late messages matching the
original parent may still complete the execution. If the boundary proves the
same kernel idle before terminal proof is complete, the result is `unknown`;
idle or reconnection alone never implies success.

`session status` passively reports controller/connection evidence.
`session probe` serializes through the kernel FIFO and executes a raw
`store_history=false` request whose user expression must return an exact random
nonce, followed by matching idle. Its result and the synchronous API always
include the seven mandatory health fields. Readiness is cached only for the
current connection/kernel identity and is cleared on transport loss or
controller restart.

Idempotency keys hash the canonical request. Identical reuse returns the
existing execution; different reuse returns `IDEMPOTENCY_CONFLICT`. A wait
timeout is observational, exits 124, and never mutates or cancels work.
Execution deadlines begin only after confirmed running and become `timed_out`
only after a verified interrupt.

This lifecycle is implemented. One persistent blocking worker and FIFO owns
each profile/session kernel, while different sessions may execute
concurrently. `better-colab execution start|status|wait|output|cancel|list`
and the synchronous typed equivalents share the controller contract.
Attached execution waits indefinitely by default; detach returns after durable
queueing. Status is always an exit-0 observation, attached terminal failures
exit 1, and observational wait timeout exits 124 without cancellation.

## Output, notebooks, and batches

Text output is appended to an execution-local spool and indexed transactionally
by cursor. Binary and large MIME payloads become atomic immutable artifacts
with byte size, media type, and SHA-256. Terminal transitions occur only after
spool fsync and hashing. Cursor reuse is stable, and advancing never duplicates
bytes. Large complete text spools are additionally exposed as cursor-indexed
artifacts while remaining readable in bounded pages. Each output event keeps
its stream, MIME type, display identity, execution count, display metadata, or
error metadata as applicable. `wait` returns the first page; callers continue
with `execution output` only while `has_more` is true.

Notebook access uses `nbformat` exclusively. Notebook identity is the SHA-256
of its canonical resolved absolute path; cell identity is always namespaced by
that notebook and its cell ID. Lists omit source and output; single-cell
inspection returns exact source and its SHA-256 but still omits output. Reads
never mutate. Missing IDs require an explicit, notebook-hash-guarded assignment
command, while duplicate IDs make ID selection fail. Cell edits are atomic and
source-hash guarded. Execution captures selected source before queueing.
Output writeback is an explicit operation requiring the original notebook
identity, cell ID, source hash, complete output, verified artifact hashes, and
a terminal finished/error execution.

Batches atomically create one parent UUID and one durable child execution per
selected cell. They run on the existing kernel FIFO and stop on the first
error unless `continue_on_error` is selected; undispatched children become
`interrupted` with reason `batch_stopped`. Cancellation records parent intent
and applies normal execution cancellation semantics to each child. Controller
restart resumes the batch policy rather than independently scheduling its
queued members.
