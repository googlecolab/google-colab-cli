---
title: Command reference
version: 0.1.0
last_updated: 2026-12-08
---

# `better-colab` command reference

This page lists every command the core `better-colab` executable exposes, with
its options and the contract it follows. The authoritative machine-readable
form is `better-colab capabilities --format json`; this page is the human
rendering of the same surface. The optional `colab` executable from the
compatibility distribution adds `drivemount` and keeps the upstream direct-
runtime behaviour for the flat commands; see [compatibility.md](compatibility.md).

## Global options

Global options go before the subcommand.

| Option | Default | Meaning |
| --- | --- | --- |
| `-c, --client-oauth-config PATH` | `~/.colab-cli-oauth-config.json` | OAuth client config for the `oauth2` provider; falls back to the bundled client when absent. |
| `--config PATH` | `~/.config/colab-cli/sessions.json` | Legacy session state file. Together with the OAuth path and auth provider it selects the durable profile. |
| `--auth oauth2\|adc` | `oauth2` | Control-plane credential provider. `oauth2` uses a remote copy-paste consent flow; `adc` uses Application Default Credentials. |
| `-a, --account NAME` | | Select one registered account profile (overrides active account; also via `BETTER_COLAB_ACCOUNT`). |
| `--logtostderr` | off | Mirror the diagnostic log to stderr. |

## Output contract

Machine-facing commands accept `--format json` and write exactly one compact
object to stdout:

```json
{"schema_version":1,"ok":true,"result":{}}
```

Errors keep the envelope and replace `result` with `error` containing a stable
`code`, a `message`, a `retryable` flag, and a `suggested_action`. Diagnostics
go to stderr. Responses are capped at 262,144 bytes; output pages default to
65,536 bytes and are traversed with opaque cursors. Details are in
[json-api.md](json-api.md).

| Exit | Meaning |
| --- | --- |
| 0 | Success or a successful observation, including observing an `error` or `unknown` execution through `status`. |
| 1 | Attached execution, batch, or flat command observed a proven terminal failure. |
| 2 | Usage error. |
| 3 | Authentication or permission failure. |
| 4 | Not found. |
| 5 | Conflict (idempotency, stale hash, busy controller, protocol mismatch). |
| 6 | Retryable unavailability. |
| 124 | Observational wait timeout. The work is not cancelled; repeat the wait. |

## Passive discovery

These commands never authenticate, allocate a runtime, start the controller,
or write the legacy log.

### `capabilities [COMMAND]`

Discover the machine-facing command contract: schema and protocol versions,
byte and page limits, and per-command argument schemas.

| Option | Default | Meaning |
| --- | --- | --- |
| `COMMAND` | | Inspect one command; dots stand for spaces (`execution.start`). |
| `--cursor TEXT` | | Opaque page cursor. |
| `--limit N` | 20 | Commands per page (1–100). |
| `--format text\|json` | text | |

### `doctor`

Report paths, package, Python and platform versions, and the seven health
fields from passive local evidence only.

## Controller

One controller per OS user owns the kernel connections. See
[controller.md](controller.md).

| Command | Behaviour |
| --- | --- |
| `controller start` | Elect or connect to the controller and return its handshake. |
| `controller status` | Observe controller state without starting it. |
| `controller stop [--force]` | Stop the controller. Refuses with `CONTROLLER_BUSY` while any execution is `created`, `queued`, `dispatching`, `running`, or `disconnected`. `--force` marks that work `unknown` with `output_complete=false` first. |
| `controller check-state` | Require verified offline ownership and inspect a temporary database copy. |
| `controller recover --output-dir DIR` | Preserve evidence and export quarantined candidates into a new directory. Never promote or resume recovered data. |

All accept `--format`. Forced shutdown signals workers before attempting
journaling and still exits when persistence fails. Successful stop requires
verified original-process exit; cleanup has a five-second total deadline.

## Sessions

Durable sessions are named per profile. `session ensure` is the only command
in the durable surface that allocates a runtime. See [sessions.md](sessions.md)
and [recovery.md](recovery.md).

### `session ensure NAME`

Return the existing named session or allocate one. Accelerator names follow
Colab (`T4`, `L4`, `G4`, `H100`, `A100`; `v5e1`, `v6e1`). Supports comma-separated
priority lists (`--gpu H100,G4,A100`), `--tpu`, `--gpu-fallback`, `--high-mem`,
`--retries`, `--backoff`, `--refusal-backoff`, `--min-vram`, cost guards
(`--free-only`, `--max-tier`, fail-closed `--min-balance`), `--dry-run`, and
VM-side watchdogs (`--max-duration`, `--idle-timeout`).

### `session watchdog set|status|extend|cancel NAME`

Install (`--max-duration`, `--idle-timeout`, `--check-interval`), inspect,
extend (`--add-seconds`), or cancel the VM-side auto-stop/idle-stop watchdog.

### `session intents list|reconcile`

Inspect (`--state`) or reconcile (`[NAME] [--dry-run] [--force]`) unresolved
`ambiguous` allocation intents against remote assignments.

### `session list [--remote] [--all]`

List durable sessions in the active profile after reconciling them against the
authoritative assignment list. Server-absent rows are removed; a failed listing
fails rather than reporting an empty result. `--all` fans out across all
registered account profiles while preserving per-account errors.

`--remote` never starts the controller or opens local SQLite; when a controller
is already running it passively includes `tracked_session_name` alongside
`accelerator`, `hardware`, `variant`, and `machine_shape`.

### `session status NAME`

Observe cached connection health without executing code. Always returns the
seven health fields: `controller_alive`, `backend_alive`, `kernel_connected`,
`kernel_execution_ready`, `kernel_probe_at`, `kernel_probe_latency_ms`,
`kernel_probe_error`. Also reports controller-owned keep-alive state
(`keep_alive_active`, `keep_alive_interval_seconds`, `keep_alive_last_at`, and
`keep_alive_error`) and non-secret `runtime_token_expires_at` when tracked.

### `session probe NAME [--timeout SECONDS]`

Execute a no-history nonce request through the kernel FIFO and require the
matching reply, the exact nonce, and a matching idle. Default timeout 10 s.

### `session stop NAME | --endpoint ENDPOINT`

Take a non-reconnecting lease, unassign the runtime, and remove the session
row only after verifying remote absence. Execution history and artifacts are
retained. `--endpoint` bypasses local bookkeeping and verifies exactly one
explicit endpoint absent after unassignment; success reports
`local_bookkeeping_updated=false`. Unconfirmed cleanup fails.

## Executions

Durable executions are UUID-backed records with at-most-once dispatch and
reply-plus-idle proof. See [execution-lifecycle.md](execution-lifecycle.md)
and [bounded-output.md](bounded-output.md).

### `execution start`

Durably execute one exact source snapshot on an existing session. Never
allocates.

| Option | Meaning |
| --- | --- |
| `--session NAME` (required) | Existing session. |
| `--file PATH` | Read exact UTF-8 source from a file. Omit `--file` and `--notebook` to read stdin. |
| `--notebook PATH` | Read one guarded notebook cell instead. |
| `--cell-id ID` / `--cell-index N` | Select the notebook cell. |
| `--expected-source-sha256 HASH` | Reject a changed source snapshot. |
| `--idempotency-key KEY` | Stable retry key. Identical request returns the original execution; a changed request returns `IDEMPOTENCY_CONFLICT` before dispatch. |
| `--execution-timeout SECONDS` | Interrupt deadline, counted from confirmed `running`. |
| `--detach` | Return after durable queueing. |
| `--wait-timeout SECONDS` | Bound only this caller's attached wait (exit 124). |
| `--secret NAME` (repeatable) | Inject named secret from private `0600` `.env` file into kernel `os.environ` only during execution and scrub outputs/tracebacks/storage. |
| `--secrets-file PATH` | Override local secrets file (default `BETTER_COLAB_SECRETS_FILE` or `~/.config/better-colab/secrets.env`). |
| `--dry-run` | Validate source, hash, and secret names without reading secret values or queueing execution. |

Attached start waits indefinitely by default and exits 1 on `error`,
`interrupted`, `timed_out`, or `unknown`.

### `execution status EXECUTION_ID [--include NAME]`

Observe durable state without changing it. Always exits 0 when the record
exists. `--include` is repeatable and accepts `provenance`, `transitions`, and
`traceback`. This exact JSON path uses a low-latency entry point that bypasses
the full command graph.

### `execution wait EXECUTION_ID [--timeout S] [--cursor C] [--max-bytes N]`

Hold one controller request until a state transition or the caller timeout.
Returns the first output page at `result.output`; continue with
`execution output` while `result.output.has_more` is true. Timeout exits 124
and never cancels.

### `execution output EXECUTION_ID [--cursor C] [--max-bytes N]`

Read one stable bounded page. Replaying a cursor returns the same page;
advancing never repeats a byte. `--max-bytes` accepts 512–131,072 and defaults
to 65,536. Artifact events carry a protected local `path`, `media_type`,
`byte_size`, and `sha256`.

### `execution cancel EXECUTION_ID`

Queued work becomes `interrupted` without touching the kernel. Running work
records intent and sends one interrupt; it becomes `interrupted` only when
matching reply-plus-idle proof confirms it.

### `execution list [--session NAME] [--cursor C] [--limit N]`

List durable records, newest first, 20 per page by default (maximum 100).

### `execution prune --before TIMESTAMP [--session NAME] [--dry-run | --confirm]`

Delete terminal execution data older than a timezone-aware timestamp. Omitting
`--confirm` is always a dry run. Queued, running, and disconnected work never
matches. Confirmed deletion removes journals, output indexes, batch
memberships, artifact metadata, and the enumerated artifact and spool files.

### `execution batch start`

Queue selected notebook cells as one ordered durable batch on an existing
session. See [notebooks.md](notebooks.md).

| Option | Meaning |
| --- | --- |
| `--session NAME` (required) | Existing session. |
| `--notebook PATH` (required) | Local notebook. |
| `--cell-id ID` / `--cell-index N` (repeatable) | Cells in notebook order. |
| `--continue-on-error` | Dispatch later cells after a child error. Default stops and marks remaining children `interrupted` with reason `batch_stopped`. |
| `--detach` | Return after durable queueing. |
| `--wait-timeout SECONDS` | Bound only this caller's attached wait. |

### `execution batch status|wait|cancel BATCH_ID`

`status` observes the parent and its ordered children (exit 0). `wait` holds
until terminal parent state or `--timeout` (exit 124). `cancel` cancels queued
children and requests interrupt of running work.

## Files

First-class file commands resolve the active profile's durable session through
the controller and run transfers in the foreground with streaming downloads and
bounded 8 MiB chunked uploads. See [files.md](files.md).

| Command | Behaviour |
| --- | --- |
| `file ls [PATH] [--session NAME] [--cursor C] [--limit N]` | List directory entries or file metadata, sorted directories-first, with cursor pagination (1–100 items). |
| `file stat PATH [--session NAME]` | Inspect metadata (`type`, `size`, `last_modified`) via `content=0`. |
| `file mkdir PATH [--session NAME]` | Create a remote directory and missing parent directories. |
| `file upload LOCAL REMOTE [--session NAME] [--recursive] [--retries N] [--timeout S] [--chunk-mb N] [--skip-existing] [--concurrency N] [--compress] [--progress] [--include-ignored] [--ignore GLOB]` | Upload a file (`byte_size`, `sha256`, `chunks`) or directory tree (skipping `.git`, `.env`, keys, and caches by default) over a pooled persistent HTTP session with safe chunk recovery and token refresh. |
| `file download REMOTE LOCAL [--session NAME] [--recursive] [--expected-sha256 HASH] [--retries N] [--timeout S] [--skip-existing] [--progress] [--min-free-mb N]` | Stream-download a file (atomic replace, optional SHA-256 verification, local free-space guard defaulting to 512 MiB) or directory tree with retries and token refresh. |
| `file rm PATH [--session NAME] [--recursive]` | Delete a remote file or directory (depth-first with `--recursive`). |

## Notebooks

Notebook access is local, uses `nbformat` exclusively, and never mutates a
file on read. See [notebooks.md](notebooks.md).

### `notebook cells PATH [--cursor C] [--limit N]`

List cell metadata (IDs, types, `source_sha256`) without source or outputs,
100 per page by default. Also returns `notebook_sha256`.

### `notebook cell PATH --cell-id ID | --index N`

Return one cell's exact source and `source_sha256`, without outputs. Duplicate
IDs make selection fail.

### `notebook update PATH (--cell-id ID | --index N) --file SOURCE [--expected-sha256 HASH]`

Atomically replace one cell's source. With `--expected-sha256`, stale source is
rejected instead of overwritten.

### `notebook ids assign PATH --expected-notebook-sha256 HASH`

Assign IDs to cells that lack them. This is the only operation that adds IDs,
and it requires the hash of the entire current file.

### `notebook write-output EXECUTION_ID`

Write an execution's complete output back into the cell it was read from. It
requires a terminal `finished` or `error` execution, complete output, the
original notebook identity and cell ID, unchanged source, and verified artifact
hashes.

## Drive read-only runtime credentials

`drive-auth` manages an exact-scope `drive.readonly` credential inside an
assigned runtime. It never mounts Drive and never reuses the CLI's
control-plane token. Without a package-bundled, externally approved OAuth
client it always reports development mode with `production_authorized=false`.
See [automation.md](automation.md#exact-scope-drive-runtime-credentials).

| Command | Behaviour |
| --- | --- |
| `drive-auth authorize SESSION [--oauth-config PATH] [--no-open-browser] [--timeout S]` | Run the PKCE loopback consent flow and create the credential inside the leased kernel. Default deadline 600 s. |
| `drive-auth status SESSION` | Refresh-check and report non-secret metadata only. |
| `drive-auth revoke SESSION --confirm` | Revoke remotely, then delete locally only after proven success. |
| `drive-auth clear SESSION --confirm` | Delete the VM-local credential without claiming remote revocation. |

## Compute-unit usage, accounts, SSH, and headless DriveFS

| Command | Behaviour |
| --- | --- |
| `usage [--all]` | Show compute-unit balance, hourly burn rate, and active assignments (or fan out across all registered accounts with `--all`). |
| `account add\|list\|current\|use\|rename\|remove` | Manage isolated named account profiles (`accounts.json`, mode `0600`). |
| `ssh run SESSION [--identity-file PATH] [--timeout S] [--max-bytes N] [--format text\|json] -- CMD...` | Run one-shot shell commands over `/colab/ssh` (ed25519/ecdsa keys) and return exact exit codes. |
| `ssh proxy SESSION [--identity-file PATH]` | OpenSSH `ProxyCommand` WebSocket-stdio bridge to `/colab/ssh`. |
| `ssh forward SESSION LOCAL_PORT [REMOTE_PORT] [--identity-file PATH]` | Forward a loopback TCP port over `/colab/ssh`. |
| `drive-mount consent-status\|status\|mount\|umount\|clear` | Opt-in headless DriveFS mounting using a dedicated `0600` credential store; read-only by default (`--writable` requires `--confirm-full-drive`). |

## Retained flat commands

These upstream-style commands remain for humans and scripts. On `better-colab`
the session and execution commands are adapters over the durable controller;
the interactive ones take an exclusive session lease. Most accept
`-s/--session NAME` and, where marked, `--format json`.

| Command | Behaviour | JSON |
| --- | --- | --- |
| `new [--gpu G] [--tpu T]` | Allocate a session (adapter for `session ensure`). | yes |
| `sessions` | List sessions. | yes |
| `status` | Show one session's status. | yes |
| `stop` | Stop a session. | yes |
| `exec [-f FILE] [--output-image PATH] [--timeout S] [--write-output]` | Execute a file, stdin, or a whole notebook through the durable controller. Notebook runs are read-only unless `--write-output` creates a `*_output.ipynb` copy. Exits nonzero on proven failure. | no |
| `repl [--output-image PATH]` | Interactive REPL; piped stdin executes once through the controller. | no |
| `console` | Raw TTY console; piped stdin exits cleanly on EOF. | no |
| `run SCRIPT [ARGS...] [--gpu G] [--tpu T] [--keep] [--timeout S]` | Allocate, execute, and release in one call; usable as a shebang interpreter. Propagates the script's exit status. | no |
| `install [PACKAGES...] [-r FILE]` | Install packages on the VM through durable execution. | yes |
| `ls [PATH]`, `rm PATH`, `upload LOCAL REMOTE`, `download REMOTE LOCAL` | Jupyter Contents API file operations. | yes |
| `edit REMOTE` | Edit a remote file in the local editor. | no |
| `restart-kernel` | Restart a session's kernel. | no |
| `log [-n N] [-t TYPE] [-o FILE]` | View or export session history (`.ipynb`, `.md`, `.txt`, `.jsonl`). | no |
| `url [--host ORIGIN] [--open]` | Print a browser URL that attaches the Colab frontend to an existing session. | no |
| `auth [--drive-read-only] [--oauth-config PATH] [--no-open-browser] [--timeout S]` | Authenticate on the VM (classic) or create the exact-scope Drive credential. | no |
| `version`, `update [--install]`, `pay`, `readme`, `help [COMMAND]` | Utilities. `update` never runs implicitly. | no |

The `colab` compatibility executable additionally provides
`drivemount [--read-only]`, which requires browser consent in a user-visible
terminal.

Both executables support `sessions --remote` and `stop --endpoint ENDPOINT`
without local state. Better Colab file commands resolve a private durable
connection through the controller; text and JSON choose the same profile-scoped
session. Compatibility `colab` file commands retain their legacy namespace.
