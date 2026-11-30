---
title: Local controller and startup election
version: 0.1.0
last_updated: 2026-11-30
---

# Local controller and startup election

Better Colab runs one persistent controller per OS user. It owns long-lived
kernel transports and serves all configuration/auth profiles over a
private Unix-domain socket.

## Runtime paths and permissions

The controller uses `$XDG_RUNTIME_DIR/better-colab` when available; otherwise
it uses `$TMPDIR/better-colab-$UID`. The directory is mode `0700`.

- `controller.sock`: mode `0600` Unix socket
- `controller.pid`: mode `0600` observed PID
- `controller.log`: mode `0600` detached-process diagnostics
- `controller.lock`: mode `0600` lifetime lock
- `startup.lock`: mode `0600` election lock

The lifetime lock is held from before socket bind until cleanup. Startup
clients first connect optimistically. On failure they contend for the election
lock, recheck the handshake, and inspect the lifetime lock. Only an election
winner that proves the lifetime lock free may unlink a stale socket/PID and
spawn a detached controller. Losers recheck after acquiring the election lock
and connect to the winner.

## Internal protocol

Every frame is:

```text
4-byte unsigned big-endian length | compact UTF-8 JSON object
```

The maximum body is 16 MiB. The reader rejects an oversized declared length
without waiting for its body. Requests contain `protocol_version`,
`request_id`, `method`, and object `params`; responses repeat the version and
request ID and contain either `result` or a stable error. A mismatch never
causes automatic controller replacement.

Internal protocol 2 covers profile/session lifecycle, allocation-intent
listing/reconciliation, private connection lookup and token refresh
(`session.connection.refresh`), compatibility endpoint lookup, keep-alive
scheduling, execution and batch operations, pruning, notebook writeback,
conditions, and shutdown. Public JSON remains schema 1. Version skew is a
conflict; clients never replace an incompatible controller or fall back to SQL.

The controller opens one long-lived SQLite connection in EXCLUSIVE/WAL/FULL
mode. Immutable profile views and worker views share that connection and one
reentrant operation lock. Clients and detached keep-alive schedulers never
open the active database. A state-directory ownership lock also excludes a
second owner using a different runtime directory. Directory setup never opens
or closes the database file: SQLite POSIX locks can be released by unrelated
opens/closes in the owning process.

Public results omit credentials. One private profile-scoped connection RPC
provides runtime connection material for Contents API transfers and Drive
operations; tokens and backend URLs are excluded from its model representation
and from public output and transport diagnostics. Blocking lifecycle operations
run in threads. Large artifact copies use execution pins, stage outside the
storage lock, and revalidate metadata before committing. Pruning conflicts
with a pinned execution.

Handshake/status uses process-owned identity and scheduling counters rather
than SQLite. It includes an instance UUID, `storage_health`, and
`active_keep_alives`. The active-work count in status is the in-memory
scheduling count; the normal-stop guard checks durable active work as well.

The controller also owns in-process `KeepAliveManager` asyncio timers for every
active durable session. Timers are armed automatically on `session.ensure` and
controller restart reconciliation, ping TFE in worker threads without holding
storage or session-lifecycle locks, proactively refresh expiring runtime proxy
tokens before their 60-minute TTL without holding locks, refresh idle deadlines
on durable execution or batch submission, and are cancelled cleanly on session
stop or controller shutdown. Kernel workers also refresh expiring or 401/403-rejected
proxy tokens transparently across reconnects. Legacy `session.keep_alive` RPC
requests validate session identity under the lifecycle lock and release it
before pinging.

## Waits

A wait request subscribes to a named in-memory condition revision. If the
revision is not newer than the caller's cursor, the server holds that request
on `asyncio.Condition.wait_for`. Notification increments the revision, stores
the bounded payload, and wakes waiters. Timeout returns one response with
`wait_timed_out:true`; it does not mutate any durable record.

Execution workers publish every durable change onto a profile/execution topic.
An execution wait checks state while holding that topic's condition, then
releases the condition only inside `wait`; this closes the lost-wakeup window
without database polling. The same mechanism is the foundation for batch
waits, which subscribe to a separate profile/parent-batch topic.

## Kernel workers

The controller owns one persistent transport and blocking worker thread per
profile/session kernel. Each worker is the sole consumer of the pinned
client's shell and IOPub queues and drains a FIFO. Different session workers
run concurrently. The asyncio server remains responsive while remote
connection, execution, and interrupt calls block in their owner threads.

The worker publishes state back to the event loop with
`call_soon_threadsafe`; controller wait responses are therefore server-pushed.
Controller startup invalidates stale connection health, reconciles
already-dispatched records from durable evidence, schedules confirmed
reconnects first, and then submits durably safe queued work. Recovery and new
execution for one kernel therefore share the same FIFO and queue consumer.

## Lifecycle safety

`better-colab controller status` is passive. `controller start` performs
election/autostart. `controller stop` verifies exit of the original process.

Normal stop refuses durable `created`, `queued`, `dispatching`, `running`, or
`disconnected` work. Shutdown first closes admission and signals all workers,
then attempts uncertainty journaling. Storage failure or a broken reply cannot
prevent exit. A daemon watchdog enforces a five-second total cleanup deadline
and records uncertain history when the deadline expires. Clients allow six
seconds for verified exit. Linux pidfds bind verification to the original
process, including Python builds without `os.pidfd_open`; socket disappearance
alone never proves shutdown. A shutdown request carries the instance UUID so
it cannot target a successor.

Signals use the same forced-uncertainty path. A hard process death cannot run
cleanup; the next election sees the released OS lock, removes the stale socket,
and starts one replacement. Tests kill the detached controller with `SIGKILL`
and race eight clients; every client observes the same newly elected PID.

## Performance

The executable uses a lazy machine-status entry point for the exact
`execution status ... --format=json` observation path. It parses only the
global profile flags and named expansions needed for that command, then uses
the same typed client, controller RPC, error mapping, and schema-v1 renderer.
All other invocations fall through to the complete Typer command graph. The
public `better_colab` facade also resolves exports lazily, and notebook support
loads `nbformat` only when a notebook operation is requested.

`integration/repro_controller/test.sh` reports timing without flaky CI
thresholds. On the 2026-07-18 reference run it measured:

```json
{"cold_controller_ready_ms":228.141,"warm_rpc_p95_ms":0.358}
{"warm_execution_status_cli_p95_ms":125.812,"execution_status_response_bytes":377}
```

These results meet the targets of sub-second cold readiness, warm socket RPC
p95 below 10 ms, warm status CLI p95 below 150 ms, and status responses below
2 KiB.
