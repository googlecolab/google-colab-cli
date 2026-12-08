---
title: Session management
version: 0.1.0
last_updated: 2026-12-08
---

# Session management (`new`, `status`, `stop`, `sessions`)

## Overview
Session management involves interacting with the Colab backend to allocate, monitor, and terminate runtimes.

## Better Colab durable adapters

The primary `better-colab` surface stores sessions in the profile-isolated
controller database. Its flat commands are wrappers over the same synchronous
API used by the agent-oriented group:

- `better-colab new -s NAME` calls `ensure_session`. A same-name durable row is
  reused only when its endpoint remains in the authoritative assignment list;
  otherwise an inactive row is removed and a replacement may be allocated,
  provided no unresolved allocation intent remains.
- `better-colab sessions` reconciles the active profile's durable records with
  the authoritative assignment list and prunes server-absent rows.
- `better-colab status -s NAME` returns the seven-field controller/kernel
  health model; status without a name lists durable sessions.
- `better-colab stop -s NAME` acquires an exclusive session lease, terminates
  the typed keep-alive helper after verified unassignment, and deletes the
  matching endpoint/generation. A server-side 404 is accepted as already absent; other control-plane
  failures leave the local record available for diagnosis. The lease is
  released without reconnecting to a stopped runtime.

Reconciliation fails closed: if authentication or assignment listing fails,
no durable row is deleted and the upstream error is returned. Server sessions
that were never adopted into the durable profile are not imported implicitly.

The grouped `session ensure|list|status|probe|stop` commands remain the
canonical machine-facing interface. The optional `colab` executable retains
the upstream `sessions.json` and server-synchronization behavior.

When `ensure_session` captures an error from `control.assign`:

- Before calling `assign`, `SessionManager` snapshots active remote endpoints
  (reusing reconciliation assignments when present). On retryable capacity or
  transport errors (`HTTP 429/502/503/504`, `Timeout`, `ConnectionError`), it
  waits briefly and re-lists assignments. If no new assignment matching the
  requested `(variant, accelerator)` appeared, the `allocation_intent` is
  released cleanly (so the session name is not wedged) and `GPU_CAPACITY_UNAVAILABLE`
  (HTTP 503) or `ALLOCATION_RETRYABLE_FAILED` (`retryable: true`) is returned
  with redacted `details`. Only if a matching new remote endpoint appeared or the
  post-check failed does the intent become `ambiguous` with `ALLOCATION_UNCERTAIN`
  (`retryable: false`).
- `better-colab session ensure` also accepts comma-separated GPU priority lists
  (`--gpu H100,G4,A100`), `--gpu-fallback`, `--high-mem`, `--retries`,
  `--backoff`, and adaptive 429 `--refusal-backoff` (default 120s, exponential).
  Entitlement rejections (`ENTITLEMENT_REJECTED` / HTTP 400) prune the rejected
  GPU model from subsequent retry cycles without retrying `ALLOCATION_UNCERTAIN`.
  `--min-vram` probes GPU VRAM via `nvidia-smi` after allocation, releases any
  undersized runtime cleanly, and retries.
- Cost guards on `session ensure` run before any control-plane allocation:
  `--free-only` (allows CPU/T4 standard memory only), `--max-tier` (`cpu` < `t4`
  < `l4`/`v5e1` < `a100` < `g4`/`v6e1` < `h100`), fail-closed `--min-balance`
  (rejects with `USAGE_UNKNOWN` if balance cannot be verified and
  `BALANCE_BELOW_FLOOR` below threshold), and `--dry-run` (computes hardware
  plan, estimated CCU/hr, and guard status without allocating).
- VM-side billing safety watchdogs (`--max-duration`, `--idle-timeout`, and
  `better-colab session watchdog set|status|extend|cancel`) install a detached
  stdlib-only daemon on the runtime that monitors wall-clock deadline and
  GPU/CPU idle utilization and terminates the runtime when exceeded.
- `better-colab session intents list|reconcile` inspects and clears stale
  `ambiguous` allocation intents after verifying no untracked matching remote
  assignment exists (or with `--force`).
- `better-colab session list --remote` performs a passive, non-autostarting
  lookup against a running controller socket (when present) to populate
  `tracked_session_name: str | null` alongside `accelerator`, `hardware`,
  `variant`, and `machine_shape`, while preserving emergency operation when local
  state is unusable or broken. `--all` fans out session listing across all
  registered account profiles while preserving per-account errors.
- The detached controller configures redacted stderr logging (written to
  `controller.log`, defaulting to `DEBUG` for `better_colab` and `colab_cli` and
  controllable via `BETTER_COLAB_LOG_LEVEL`).

## Runtime proxy token tracking & refresh

Colab issues short-lived runtime proxy tokens (`tokenExpiresInSeconds = 3600`).
`BetterColab` tracks `runtime_token_expires_at` in SQLite (schema v5) and rotates
the token and `backend_url` automatically before expiry via:

- `SessionManager._reconcile_sessions` from fresh `GET /tun/m/assignments` responses;
- controller `KeepAliveManager` periodic timer ticks (using `GET /tun/m/runtime-proxy-token`);
- on-demand auto-refresh inside `session.connection` (and explicit
  `session.connection.refresh` RPCs);
- single forced refresh + retry on HTTP 401/403 inside `ContentsClient` file
  operations and `_KernelWorker._ensure_transport` kernel reconnects.

`SessionHealthResult` (`session status` / `session probe`) reports non-secret
`runtime_token_expires_at` alongside keep-alive state without exposing tokens.

## Runtime Parameters

The `colab new` command supports selecting specific hardware and runtime environments. Based on the `tpu-v5e1.har` trace and `colab-agent` source code, the following parameters and values are identified:

### 1. Variants (`variant`)
Defines the general class of hardware requested.
- `DEFAULT`: Standard CPU-based runtime.
- `GPU`: Request a GPU-accelerated runtime.
- `TPU`: Request a TPU-accelerated runtime.

### 2. Accelerators (`accelerator`)
Defines the specific hardware model.
- **None**: For `DEFAULT` variant.
- **GPU Accelerators**:
    - `T4`: NVIDIA T4 (standard free-tier GPU).
    - `L4`: NVIDIA L4 (cost-effective modern GPU).
    - `A100`: NVIDIA A100 (high-performance GPU).
    - `H100`: NVIDIA H100 (latest-gen performance GPU).
- **TPU Accelerators**:
    - `V2-8`: TPU v2 (8 cores).
    - `V5E1`: TPU v5e (1 core, optimized for inference/efficient training).
    - `V6E1`: TPU v6e (1 core, high performance).

### 3. CLI Mapping
The CLI maps user flags to these backend parameters:
- `colab new my-session` -> `variant=DEFAULT`, `accelerator=NONE`
- `colab new my-session -gpu=L4` -> `variant=GPU`, `accelerator=L4`
- `colab new my-session -tpu=v5e1` -> `variant=TPU`, `accelerator=V5E1`

## Approach

### 1. New Session (`colab new`)
- **API**: `GET https://colab.sandbox.google.com/tun/m/assign` (based on HAR).
- **Parameters**:
    - `nbh`: Notebook hash. Generated from a unique UUID per CLI session/client instance, transformed to web-safe base64 with specific padding (44 characters total).
    - `nsa`: 1 (Standard flag observed in browser traces, typically for "next-gen session architecture").
    - `variant`: Selected from the list above.
    - `accelerator`: Selected from the list above.
- **State Persistence**: The response contains a `token` and potentially a backend URL or identifier. We will store this in a local JSON file (default `~/.config/colab-cli/sessions.json`).
    - Format: `{ "session_name": { "token": "...", "backend_url": "...", "hardware": "..." } }`

### 2. Session Status (`colab status`)
- **API**: `/api/sessions` or querying the kernel for resource usage via a special "status" message.
- **Metric Collection**: Execute a small snippet on the VM to get memory/CPU usage if the backend API doesn't provide it directly.

### 3. Stop Session (`colab stop`)
- **API**: `POST https://colab.sandbox.google.com/tun/m/unassign/<endpoint>` (based on `tpu-v5e1-unassign.har`).
- **Flow**:
    1.  Perform a `GET` request to the unassign URL to obtain a fresh XSRF token.
    2.  Perform a `POST` request to the same URL with the `X-Goog-Colab-Token` header.
- **Parameters**:
    - `authuser`: 0.
    - `<endpoint>`: The unique session identifier returned during assignment (e.g., `tpu-v5e1-s-kkb-...`).
- **Cleanup**: Remove the session from the local state file upon successful 204 response.

### 4. Session Listing (`colab sessions`)
- **API**: `GET https://colab.research.google.com/tun/m/assignments` (based on `colab-agent` implementation).
- **Function**: Lists all active VM assignments for the user. This is useful for synchronizing local state with actual backend sessions.

### 5. Keep-Alive Protocol
To prevent Colab VMs from being deleted due to idle timeouts (standard is ~90 minutes), the CLI implements a background keep-alive mechanism.
- **Daemon Process**: Since the CLI is a fire-and-forget tool, `colab new` spawns a detached background process running a hidden `keep-alive` command.
- **Tunnel ping**: Every 60 seconds, the daemon issues `GET https://colab.research.google.com/tun/m/<endpoint>/keep-alive/` with the header `X-Colab-Tunnel: Google`, authenticated with the user's own Gaia bearer token (the same credential and host used for `/tun/m/assign`). The Tunnel Frontend (TFE) records `LastActiveTime` before forwarding the request, which refreshes the idle timer. This matches the official `colab-vscode` extension's `sendKeepAlive`. TFE notes the activity on arrival and then forwards to the VM, which often does not answer on this path — so the request commonly read-times-out even though the keep-alive succeeded; a `ReadTimeout` is therefore treated as success, while genuine HTTP errors (e.g. 404 for a deleted assignment) propagate.
  - **Why not the RuntimeService RPC**: The previous implementation called `google.internal.colab.v1.RuntimeService/KeepAliveAssignment` at `colab.pa.googleapis.com` with `X-Goog-User-Project: 1014160490159`. That path requires the caller to be a `serviceusage` consumer of Colab's internal project `1014160490159`, which no ordinary user account is — so it returned HTTP 403 `USER_PROJECT_DENIED` for every external user, causing CLI sessions to be idle-pruned within minutes (issue #14). Dropping the header instead produced HTTP 400 `CONSUMER_INVALID` (public API-key project ≠ bearer-token quota project). The browser only succeeds because it rides the user's `google.com` cookie through an internal cookie-proxy (`colab.clients6.google.com`), which a headless bearer-token client cannot use. The TFE tunnel ping needs no project entitlement and works for any account that can assign a VM.
- **Pre-flight (`colab new`, OAuth2/ADC only)**: Immediately after a successful `assign`, the CLI invokes `keep_alive_assignment` once synchronously. If the response is 403 with a `SCOPE_NOT_PERMITTED` body, it unassigns the new VM (to avoid leaking a billable assignment) and prints a per-provider remediation message before exiting non-zero. Other errors are tolerated — the daemon will retry and surface them via the structured event log. (Because keep-alive now uses the same backend/credential as `assign`, a scope failure at this stage is rare — assignment would normally have failed first.)
- **Structured logging**: The daemon emits `keep_alive_started` (with `pid`, `endpoint`), one `keep_alive_error` per failed iteration (with `status_code`, `error_type`, truncated `error`, `iteration`, `consecutive_4xx`), and `keep_alive_stopped` (with `reason`, `iterations`, `duration_seconds`, optional sanitized `last_error`, optional `expected_endpoint`/`actual_endpoint`). Response bodies are deliberately excluded because control-plane errors can reflect credentials or private request data. All three are rendered specially by `colab log` so users get diagnostic context without parsing JSONL by hand.
- **Termination**:
    - **Explicit**: `colab stop` terminates the daemon using its stored PID.
    - **Implicit**: If a session is pruned (e.g., during `sync_sessions`), its daemon is also terminated.
    - **Safety Fallback**: The daemon automatically terminates after 24 hours to prevent permanent zombie processes.
    - **State Check**: The daemon periodically verifies that its session still exists in the local state store; if missing, it exits.
    - **Repeated 4xx**: After two consecutive 4xx responses, the daemon exits with `reason=consecutive_4xx_errors`. With the TFE tunnel ping, a normal read-timeout is not counted as a 4xx (it is treated as success), so this branch is now reached only by genuine HTTP errors such as a 404 for a deleted/expired assignment.

## TODO / Future Work
- **Resource Usage**: Add real-time resource usage (CPU/RAM/GPU) to the `status` output by executing a diagnostic snippet on the VM.

## Implementation Details
- **Authentication**: Uses `google-auth-oauthlib` with the remote copy-paste OAuth flow documented in `automation.md`; it does not bind a localhost callback server.
- **Global Flags**:
    - `-c`, `--client-oauth-config`: Path to the client secrets JSON file (default: `~/.colab-cli-oauth-config.json`).
    - `--config`: Path to the session state JSON file (default: `~/.config/colab-cli/sessions.json`).
- **Token Storage**: Credentials are atomically persisted to private `~/.config/colab-cli/token.json` after the initial flow or refresh.
- Use `requests` for robust HTTP interactions and `pydantic` for schema validation.
- Authorized requests use bearer credentials in memory; headers, cookies, query credentials, and response bodies are excluded from persistent diagnostics.

### State Persistence & File Locking
- **Stores**: `StateStore` (`sessions.json`) and `SettingsStore` (`settings.json`) both derive from `_LockedFileStore`, which guards concurrent access across independent `colab` invocations and the detached keep-alive daemon.
- **Cross-platform locking**: Locking uses the [`filelock`](https://pypi.org/project/filelock/) library rather than `fcntl.flock`. `fcntl` is POSIX-only and is unavailable on Windows, so the original implementation crashed on import there. `filelock` provides the same advisory cross-process locking on Linux, macOS, and Windows.
- **Private paths**: The default `~/.config/colab-cli` and `history` directories are hardened to `0700`; state, settings, OAuth tokens, logs, JSONL history, and their stable lock files are hardened to `0600`. Leaf symlinks, non-regular files, wrong-owner files, and multiply-linked files fail closed. A caller-supplied `--config` parent is never chmodded, although the private file itself is still mode `0600`.
- **Crash-safe writes**: JSON stores are serialized to a mode-`0600` temporary file in the destination directory, fsynced, atomically replaced, and followed by a directory fsync. Blank or missing files retain default semantics; malformed nonblank JSON raises `LocalStateError` and is preserved for diagnosis instead of silently resetting state.
- **History safety**: Session names containing traversal separators, NULs, or dot-directory aliases are rejected before path construction. Appends hold the same stable per-session write lock used by the idempotent `scrub_legacy_history()` migration, preventing interleaving, partial JSON records, or migration-vs-append lost updates.
- **Shared vs. exclusive**: Each store owns a `filelock.ReadWriteLock` bound to a sidecar file (`<path>.lock`). Reads acquire `read_lock()` (shared — multiple concurrent readers allowed) and writes acquire `write_lock()` (exclusive). This preserves the `LOCK_SH`/`LOCK_EX` distinction of the previous `fcntl` implementation.
- **`is_singleton=False`**: The `ReadWriteLock` is created with `is_singleton=False`. With `filelock`'s default (`True`), two `ReadWriteLock` objects for the same path *within a single process* are deduplicated into one reentrant lock; its reentrancy guard then raises `RuntimeError` when two threads each construct their own `StateStore` and contend for the write lock. Disabling the singleton registry makes each store's lock independent so they serialize via the underlying file lock instead.

## Controller lifecycle ownership & automatic keep-alive timers

Foreground clients request lifecycle RPCs. Per-profile/name locks serialize
allocation, stopping, and execution admission while different sessions may
progress concurrently. Before an allocation, the controller persists requested
hardware, a stable notebook UUID, and a new generation. It records the returned
endpoint before pinging. Losing a socket reply does not cancel the allocation
task. Ambiguous allocation remains recorded and never automatically allocates
another VM; failed cleanup is an explicit conflict. Identity updates and
deletion check the expected endpoint and generation.

For durable Better Colab sessions, keep-alive is owned directly by the
controller via `KeepAliveManager` (`better_colab.keep_alive`) rather than
spawning per-session subprocess helpers or UUID log files:

- **Automatic scheduling & restart recovery:** `SessionManager.ensure_session`,
  `_reconcile_sessions`, and controller startup (`_reconcile_and_resume`) arm
  one asyncio timer per active `(profile, session)` at the configured interval
  (default `60s`, overridable with `BETTER_COLAB_KEEP_ALIVE_INTERVAL >= 1s`).
- **Lock-free pinging:** Each tick verifies the `(endpoint, generation)` tuple
  in SQLite briefly, then runs `keep_alive_assignment` in a worker thread
  **without** holding `_lifecycle_for` or the database lock. Legacy
  `session.keep_alive` RPC callers also release `_lifecycle_for` before making
  their network ping.
- **Backoff, safety cap, and 4xx stop:** Successful pings record
  `keep_alive_last_at` and clear errors. Transient network/5xx failures keep the
  timer active with capped exponential backoff (`<= 300s`) and sanitized error
  codes (never raw URLs/tokens). Two consecutive 4xx/auth errors stop the timer.
  A 24-hour idle safety cap stops untouched timers (`MAX_DURATION_REACHED`) and
  is refreshed whenever `ensure_session` or durable `execution.start` /
  `execution.batch.start` runs.
- **Observability:** `session status` and `session probe` include optional
  `keep_alive_active`, `keep_alive_interval_seconds`, `keep_alive_last_at`, and
  `keep_alive_error` fields; `controller status` reports `active_keep_alives`.
- **Legacy compatibility:** On stop or pruning, `session.keep_alive_pid` (from
  older helpers) is still terminated cleanly if present, and `better_colab.keep_alive`
  retains its module CLI for older helpers during upgrades. Standalone `colab`
  compatibility sessions continue using the detached `keep-alive` helper
  documented above.
