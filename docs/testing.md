---
title: Testing and verification
version: 0.1.0
last_updated: 2026-12-08
---

# Testing and verification

Every behaviour begins with a failing deterministic test. Unit and conformance
tests live under `tests/` and run without network access or credentials. Live
scenarios under `integration/` run against a real Colab backend, allocate
billable runtimes, and must end by proving that no assignment remains.

```bash
TMPDIR=/tmp uv run pytest tests/                    # deterministic suite (short AF_UNIX socket dir)
uv run pytest tests/test_storage.py -k prune        # one file / one keyword
uv run ruff check .                                 # expanded lint (E,F,W,B,UP,S,C4,SIM), enforced in CI
uv run mypy src/                                    # static type check, enforced in CI
uv run python tools/check_quality.py                # unified ruff + mypy + branch coverage + plugin gate
uv run python tools/package_plugin.py check         # plugin copies match the skill
uv run bash integration/repro_<name>/test.sh        # one live scenario
```

The repository pre-commit configuration runs the full deterministic suite plus
`ruff check` and `ruff format` when its hook is installed. This checkout has no
active hook path; the required checks were run explicitly. CI runs the suite on
Python 3.12 and 3.13 with branch coverage (`--cov --cov-report=xml`, floor in
`pyproject.toml`), expanded `ruff` rules (`E, F, W, B, UP, S, C4, SIM`),
`mypy src/`, plugin drift checks, builds both wheels, and installs the core
wheel into a clean environment to exercise the exact private
`jupyter-kernel-client==1.0.1` boundary. `tools/check_quality.py` runs all four
local gates (`--json` supported) and automatically shortens long Linux `TMPDIR`
paths to `/tmp` for `AF_UNIX` controller sockets.

## Deterministic coverage by area

### Packaging and fork identity

- Parse both project files and assert distribution names and console scripts.
- Assert the core wheel packages `better_colab` and `colab_cli`.
- Compare Better and compatibility help output to enforce the Drive boundary.
- Assert neither executable registers the removed stale skill command.
- Invoke an ordinary command while spying on update code.
- Build both wheel/sdist pairs and inspect entry points, versions, and the
  compatibility wheel's exact dependency.
- Install the core wheel in a clean environment and exercise the exact
  private kernel-client surface used at runtime.

### Session management

Mock assignment API:

- `new` parses a `PostAssignmentResponse` and stores it in the local state.
- `stop` sends a `POST` with the correct XSRF token to the unassign endpoint.
- Typed list and ensure remove only server-absent durable rows, replace a
  stale same-name row, and retain rows when assignment listing fails.
- Typed stop removes a local row after an unassign 404 but propagates other
  control-plane failures.
- The path provided via `-c` is passed to the authentication flow.
- `requests.Session.request` is intercepted to return XSSI-prefixed JSON
  payloads matching captured browser traces.

State store:

- File locking and concurrent reads/writes; `--config` redirects every
  operation to the given path.
- Locking goes through `filelock.ReadWriteLock` on the `<path>.lock` sidecar
  and never imports the POSIX-only `fcntl`.
- Reads use `read_lock()`, writes use `write_lock()`; a write lock held by a
  separate process blocks the in-process write, while a separate-process read
  lock still allows a concurrent read.
- Two `StateStore` instances writing from different threads serialize without
  `RuntimeError` (guards the `is_singleton=False` choice).

### Execution and interactive commands

- `ColabRuntime` sends an `execute_request` over the websocket; `iopub.stream`
  messages are printed to stdout in real time; `image/png` display data
  triggers local saving or display.
- `sys.stdin.isatty()` is mocked to switch `repl` between interactive and
  one-shot piped modes; large piped inputs are not truncated.
- Piped `console` sends `exit\n` and closes the websocket on EOF (regression:
  a bare `\x04` hung); TTY `console` never synthesizes an exit.
- `print_kitty` is a no-op when stdout is not a TTY (regression: ANSI/base64
  leaked into pipes and files).

### File management

- `ls` parses Jupyter `contents` responses for directories and files.
- `upload` base64-encodes binary files for the `PUT` payload; `download`
  decodes the `content` field of the `GET` response.
- `edit` handles modified and unmodified files and opens the system editor
  through mocks without hanging.
- 404 responses surface as "File not found".

### Automation and utility commands

Kernel injection:

- `auth` injects `from google.colab import auth; auth.authenticate_user()`.
- `install` injects `pip install` or `uv install` on the remote kernel.
- `drivemount` injects `drive.mount()` and registers the `colab_request_hook`
  that intercepts credential propagation.
- Automation reuses stored kernel/Jupyter session IDs, persists both IDs
  discovered during reconnect, and retains them when the remote execution
  fails before normal completion.

History and secrets:

- All code sent via `exec` is appended to the session's JSONL history.
- Stdin replies are sent to the kernel while history records only
  `<redacted>`; password prompts use `getpass`; obsolete prompt replies are
  skipped when a newer stdin or shell message is ready.
- EOF, Ctrl-C, invalid/foreign messages, hard wall-clock timeout, and
  off-main-thread deadline rejection never persist values.
- Drive propagation is exercised for success, consent, malformed/oversized/
  non-2xx responses, malicious redirects, string and integer correlation IDs,
  one explicit Continue, already-authorized flow, fresh XSRF tokens, empty
  POST bodies, TTY-unavailable/EOF behaviour, duplicate IDs, queue-drain
  concurrency, network timeout, cancellation, deadlines, and reply failure;
  every accepted request unblocks exactly once and every error stays
  sanitized.
- Unique canaries are seeded through HTTP query parameters, headers, cookies,
  response bodies, authorization URLs, prompts, and replies, then asserted
  absent from log/history files and exception text. Rendered output may
  contain only the intentional prompt and a validated Google consent URL.
- `log` generates an `.ipynb` from a populated history file.

`whoami`:

- Mocked credentials plus `urlopen` produce email, provider, scopes, and a
  human-readable expiry; `HTTPError(400)` exits non-zero without a traceback.
- `--help` never lists `whoami`, but `whoami --help` works.
- `creds.refresh()` runs before `creds.token` is read.

`README`:

- Prints bundled content when package metadata is available, falls back to
  the local file, and exits with an error when both are unavailable.

### The `run` command

Unit tests in `tests/test_run.py`:

1. Happy path creates a session, executes, and unassigns on exit.
2. `--keep` skips unassign and leaves the session in the store.
3. Script arguments arrive as `sys.argv = ['script.py', 'a', 'b', 'c']`.
4. `__name__` is `"__main__"` inside the kernel.
5. An `output_type == "error"` result exits non-zero and still unassigns.
6. `--gpu T4` reaches `client.assign(..., variant=GPU, accelerator=T4)`.
7. A missing script path fails at the Typer level.
8. A nonexistent script exits non-zero before `client.assign` is called.
9. An exception during execute still unassigns (try/finally).

### JSON v1 and typed API

- Invoke the CLI through Typer and parse exactly one stdout line.
- Call the same operations through `BetterColabClient` and assert typed models.
- Exercise stable not-found/usage errors and exit codes.
- Page/reuse cursors and reject malformed/out-of-range values.
- Serialize oversized successes and errors and assert the hard cap.
- Assert all seven health fields survive null/default omission.
- Assert notebook and batch CLI results round-trip through the public models.
- Run retained upstream tests to protect text-mode compatibility.

### Durable state

- Inspect every required pragma, table, schema version, migration, and
  filesystem mode.
- Open two profile views over one database and assert isolation.
- Import legacy state, mutate the source JSON, reopen, and assert a
  diagnostic without re-import.
- Raise after execution insertion and assert row, journal, and spool rollback.
- Validate every permitted/forbidden transition used by current storage.
- Confirm idempotent reuse/conflict and source disposal.
- Delete a session and retain execution history.
- Preview and confirm prune while a queued record remains untouched.

### Controller

- Round-trip frames; reject oversized/non-object input.
- Start a real detached subprocess and inspect socket/PID modes.
- Race 12 clients and assert one spawn and one PID.
- Preserve a stale socket while a test process holds the lifetime lock.
- Reject protocol mismatch without replacing the original PID.
- Wake a blocking condition request from a second connection and time out
  another without polling.
- Route same-named sessions in OAuth2 and ADC profiles independently.
- Refuse normal stop with active work; force and inspect the transition
  journal.
- Report cold election/readiness and warm RPC p95 without flaky CI thresholds
  (reference numbers are recorded in [controller.md](controller.md)).

### Execution lifecycle

Deterministic tests cover both evidence orderings, missing/malformed/mismatched
proof, silent success, prior stdout plus exception metadata, dispatch commit
before send, one-send idempotency, FIFO/concurrent workers, pre/post-confirm
disconnect, queued/running cancellation, completion races, and deadline start.
Conformance tests pin all private `jupyter-kernel-client` access to one
transport adapter.

### Bounded output and artifacts

Deterministic tests cover Unicode chunk boundaries, private file modes,
transactional indexes, cursor replay and advancement, binary/large-text MIME
artifacts, error/clear/update ordering, terminal finalization, checksum
promotion, schema-2 migration, and spool pruning.

### Health and recovery

Deterministic tests cover nonce proof, cache invalidation, durable reply/idle
recovery, ambiguous dispatch, no original send during reconnect, same-kernel
idle boundaries, startup ordering, permanent output gaps, and an eight-client
replacement race after `SIGKILL`.

### Notebooks and batches

Deterministic tests cover path namespacing, missing/duplicate IDs, exact source
hashes, atomic conflicts, guarded writeback, artifact verification, atomic
parent/child creation, stop/continue/cancel behaviour, restart scheduling, and
standalone work after a failed batch.

### Compatibility wrappers

The deterministic suites cover surface isolation, typed routing, output/error
exits, script argument and `SystemExit` behaviour, requirement embedding,
legacy-only lease bypass, endpoint-matched lease ownership, and lease cleanup.

### Agent skill

`tests/test_better_colab_skill.py` enforces metadata, the 4,096-byte limit,
required safety contracts, the visible-terminal Drive handoff, the absence of
extra resource directories, catalogue metadata, and removal of the stale
bundled skill. The skill creator's structural validator is run against the
canonical directory.

Three fresh-agent forward tests cover detached idempotent execution, exception
recovery, guarded notebook replacement, complete cursor traversal, artifact
verification, and cleanup without pruning. Their first pass exposed missing
JSON field paths and artifact-location details; those findings were encoded as
failing tests before the skill was tightened.

### Codex and Claude Code plugins

`tests/test_plugin_package.py` enforces strict semver, metadata, the skill-only
manifests, exact package contents, byte equality with the canonical skill,
matching versions across both manifests and the Claude Code marketplace entry,
deterministic ZIP output, release-tag matching in the workflow, and the absence
of a Codex repository marketplace entry. A drifted copy makes
`tools/package_plugin.py check` fail.

The Codex plugin creator validator is run against both the source directory
and a fresh extraction of the ZIP, and the skill validator on the packaged
copy. When the `claude` CLI is installed, `claude plugin validate` is run
against the Claude Code plugin directory and the repository marketplace.

## Live integration scenarios

Run one scenario with `uv run bash integration/repro_<name>/test.sh` from the
repository root. Each scenario ends by listing sessions and requiring that no
assignment remains. Interactive OAuth consent is the only step an agent cannot
perform itself.

| Scenario | Covers |
| --- | --- |
| `integration/repro_controller_storage/test.sh` | Eight client processes across five simulated sessions with restart/idempotency checks, followed by two disposable CPU assignments and a concurrent 230 MB upload with emergency cleanup against unusable local state. |
| `integration/repro_controller/test.sh` | Cold election/readiness and warm RPC and status-CLI latency; reports timing without CI thresholds. |
| `integration/repro_durable_state/test.sh` | Durable SQLite state across CLI processes. |
| `integration/repro_durable_execution/test.sh` | Silent proof, controlled exception exit/output, detached cross-process observation, idempotent retry, and persistent state across executions on one CPU runtime. |
| `integration/repro_health_recovery/test.sh` | Raw nonce probe, a state-mutating long execution, controller `SIGKILL` after confirmation, replacement election, proof-safe reconciliation to `unknown`, and a kernel counter of exactly one proving no replay. |
| `integration/repro_bounded_output/test.sh` | More than 200 KiB of Unicode text plus large HTML and PNG output walked and replayed in bounded pages from separate CLI invocations, exact reconstruction, artifact checksums and modes. |
| `integration/repro_notebook_batches/test.sh` | Stateful guarded cell execution, explicit output writeback, stop and continue batch policies, undispatched-child isolation, stale-edit rejection, guarded ID assignment. |
| `integration/repro_compatibility_wrappers/test.sh` | Flat session creation, piped REPL, exec success and failure, `run --keep`, install, status, and stop on one CPU assignment, then zero sessions in both local state and the assignments endpoint. |
| `integration/repro_portable_skill/test.sh` | Fresh-agent forward test of the skill workflow: idempotent detached retry, bounded output, artifact checksums, nonzero exception waits and traceback retrieval, hash-guarded notebook mutation, explicit writeback, retained history after release. |
| `integration/repro_plugin_install/test.sh` | Codex plugin install and fresh-context smoke test using a temporary marketplace fixture and isolated `CODEX_HOME`; a prompt outside the repository must load `better-colab:better-colab` from the installed cache. The fixture is deleted. No marketplace entry is created in the repository or the user's configuration. |
| `integration/repro_run_command/test.sh` | `run` forwards argv, cleans up its session, and honours `--keep`. |
| `integration/repro_plot_redirection/test.sh` | `exec` of a matplotlib script with `--output-image`. |
| `integration/repro_variable_persistence/test.sh` | Variables persist across `exec` calls in one session. |
| `integration/repro_piped_console/test.sh` | `echo cmd \| colab console` runs and exits within 30 s. |
| `integration/repro_keep_alive/test.sh` / `integration/repro_keep_alive_scope/test.sh` | Keep-alive daemon spawn, PID persistence, pre-flight ping, reaping on stop; the slow variant soaks past one ping. |
| `integration/repro_bundled_oauth/test.sh` | Bundled OAuth fallback config is loaded when no local config exists. |
| `integration/repro_drive_readonly_provider/test.sh` | Unapproved production provider fails before controller use; optional `--live-development` exercises the exact-scope flow with human consent and cleans up. |

The live recovery scenario intentionally resolves to `unknown` when the
controller misses terminal messages. That is the safe result the design
requires, not a failure of the test.

## Release validation

Release notes under [docs/releases/](releases/) record what was verified for
each tagged version, against which commit, and on what date. The design
documents describe guarantees; testing notes and release notes record evidence.

## Controller storage repair verification (2026-10-03–04)

The deterministic suite passed **574 tests and five subtests** on CPython
3.12.13. `ruff check .`, plugin drift checks, and both wheel builds passed.
Both wheels were installed together in a clean temporary environment; typed
recovery/cleanup imports, command discovery/help, and the pinned private
`jupyter-kernel-client==1.0.1` interface passed smoke checks. Python 3.13 and
non-Linux process-exit behavior were not exercised in this run.

New regressions cover directory setup without database opens, shared connection
and lock across profile views, alias rejection, deleted WAL handles and the
persistent failure marker, concurrent same-name allocation after a real client
socket disconnect, unknown cancellation, failed shutdown journaling and broken
replies, original-process pidfd exit verification, durable-only file resolution,
private response/transport canaries, offline ownership, preservation of evidence,
missing/corrupt state, and export from a rebuilt native-salvage copy. A gated
artifact reader proves that another storage operation proceeds while a copy is
blocked and that pruning cannot remove its pinned execution.

`integration/repro_controller_storage/stress.py` passed with eight real client
processes, five simulated sessions, and 40 executions. After verified shutdown
and restart, repeated idempotency keys produced zero new execution records;
fresh SQLite connections observed all records and `integrity_check=ok`.
Its fake transport exercises scheduling and storage, not the Colab service.
The harness initially retained an offline SQLite connection because a connection
context manager commits but does not close; explicitly closing it fixed the
harness's exclusive-ownership conflict.

The live CLI scenario allocated two disposable CPU assignments in isolated
state. It verified Contents directory lookup and kernel readiness, overlapped a
230,000,000-byte upload with execution on the other VM, and verified uploaded
size and SHA-256 in the VM. Five session-list measurements were 715–1,577 ms;
these include CLI startup and remote reconciliation, not just controller RPC.
The overlap/verification phase took 129.78 s. Earlier single-body uploads
returned HTTP 500; all assignments from those failed attempts were released.
A direct two-chunk live probe succeeded before the bounded uploader was written.
No captured HAR was available for this new chunk sequence; primary Jupyter
source plus live Colab responses were used instead.

After the successful run, both recorded endpoints were released through
`--endpoint` while XDG state/runtime paths deliberately pointed to a regular
file. Complete remote listing verified no assignments remained, and responses
reported `local_bookkeeping_updated=false`. A later independent remote-list
attempt failed because cached OAuth credentials required reauthentication;
it returned a nonzero error and did not provide a new cleanup observation.
No live allocations were made after the successful cleanup verification.

Isolated `integration/repro_controller/test.sh` measurements:

| Measurement | Result |
| --- | --- |
| Cold controller election/readiness | 224.469 ms |
| Warm RPC p50 / p95, 100 samples | 0.078 / 0.125 ms |
| Execution-status CLI p50 / p95, 50 samples | 107.717 / 115.152 ms |
| Execution-status JSON bytes | 377 |

These are observations from this machine, not portable latency guarantees.
Offline recovery preserves evidence and exports candidates; none of these
checks proves that already-lost rows or idempotency history can be reconstructed.

The independent disposable WAL fault reproduced an invisible commit (two rows
in the retained writer versus one in a fresh process) after an unrelated
file-descriptor close and an external journal-mode change. A plain external
reader did not reproduce it. The protected owner rejects that external mode
change after directory setup. Mechanism and falsification evidence are in
[the investigation record](../debug/controller-storage-ownership-20261004/README.md).

## First-class file surface and keep-alive timer verification (2026-11-30)

The deterministic suite passed **605 tests and 5 subtests** on CPython 3.12.13
(run with `TMPDIR=/tmp` to stay within Unix-domain socket path limits), alongside
`ruff check .` and `python tools/package_plugin.py check`. New deterministic tests
cover streaming 1 MiB `/files/` downloads, redirect/size/SHA-256 failure cleanup
without clobbering existing destinations, HTTP timeouts, token-sanitized
errors, `RemoteFileService` (`ls`, `stat`, `mkdir`, `upload`, `download`, `rm`,
cursor paging, symlink and traversal guards), `better-colab file` CLI &
`capabilities` parity, and `KeepAliveManager` idempotency, backoff, 4xx stop,
idle cap refresh, restart rearming, and lock-free pinging.

Live probes and end-to-end verification against disposable Colab CPU runtimes
in isolated state directories confirmed:

- `PUT /api/contents/...` with `{"type": "directory"}` creates directories, and
  `GET /files/<path>?authuser=0&colab-runtime-proxy-token=...&download=1` with
  `allow_redirects=False` streams raw bytes with exact SHA-256 parity for a
  20,971,520-byte file.
- An earlier live `file mkdir content/test_sync/nested` run surfaced that
  Jupyter returns HTTP 500 (not 404) when intermediate parents are missing;
  `_ensure_remote_dir` was updated to create missing parents top-down (with an
  `ensured` set during recursive uploads).
- The full live scenario (`BETTER_COLAB_KEEP_ALIVE_INTERVAL=10`) confirmed
  controller-owned keep-alive timers without spawning helper subprocesses or
  `keep-alive-*.log` files, automatic timer rearming and live TFE ping
  progression across `controller stop` / `controller start`, nested `file mkdir`,
  20 MiB chunked upload (`chunks=3`), `file stat`, cursor-paged `file ls`,
  streaming 20 MiB `file download --expected-sha256` verification and mismatch
  rejection (`CHECKSUM_MISMATCH`), recursive `file upload`/`download`/`rm`, and
  verified remote cleanup with zero leaked test endpoints.

## Proxy token refresh, resilient transfers, and capacity handling verification (2026-11-30)

The deterministic suite passed **633 passed, 5 subtests passed** (`TMPDIR=/tmp uv run pytest tests/ -q`),
alongside `uv run ruff check .` (all checks passed) and
`uv run python tools/package_plugin.py check` (plugin packages synchronized;
`.agents/skills/better-colab/SKILL.md` is 3,939 bytes, within the 4,096-byte budget).

Live probes against a disposable Colab CPU VM observed:

- **Token minting:** Both
  `GET /tun/m/runtime-proxy-token?endpoint=<ep>&port=8080` (`X-Colab-Tunnel: Google`)
  and `GET /tun/m/assignments` return fresh 3600s proxy tokens with `url` that
  authenticate `/api/contents/` immediately (HTTP 200).
- **Upload protocol & throughput:** `PUT /files` returned HTTP 405 and
  `PUT /api/contents` with `Content-Encoding: gzip` returned HTTP 500. Persistent
  `requests.Session` HTTP keep-alive pooling improved chunked `PUT /api/contents`
  throughput over bare `requests.request`: 4 MiB chunks rose from 1.63 to
  2.48 MiB/s, 8 MiB chunks from 2.58 to 3.46 MiB/s, and 24 MiB chunks reached
  3.81 MiB/s (HTTP 200 OK up to 32 MiB binary chunks). Multi-file 4×2 MiB
  concurrent uploads measured 1.91 MiB/s (`workers=1`), 3.43 MiB/s
  (`workers=2`), and 0.95 MiB/s (`workers=4`).

End-to-end live verification against a disposable Colab CPU runtime in isolated
state/runtime/config directories passed all checks and verified zero leaked
assignments on cleanup:

- `session ensure` and `session status` (`runtime_token_expires_at` present;
  neither `runtime_token` nor `backend_url` exposed).
- `session list --remote` correlation (`tracked_session_name`, `accelerator`,
  `hardware`, `variant`, and `machine_shape`).
- Forced proxy token rotation via controller refresh followed by `file ls` and
  `session probe` execution readiness.
- 9 MiB upload (`--chunk-mb 4 --progress --format=json`, `chunks=3`, exact
  SHA-256, single-line JSON stdout and secret-free stderr progress), followed by
  `--skip-existing` (`files_skipped=1, files_transferred=0`).
- `--compress --recursive` directory upload + kernel extraction +
  `file download --expected-sha256` byte parity + staging archive removal.
- Flat wrapper `upload`/`download` JSON parity plus `REMOTE_FILE_NOT_FOUND` (404)
  and `DOWNLOAD_FAILED` redacted timeout `details` (`error_type`, `elapsed_s`,
  `attempts`, zero secret leaks).
- `session intents list` (`ready` / `--state ambiguous`) and
  `session intents reconcile --dry-run`, followed by `session stop`, `released`
  intent verification, `controller stop`, and empty remote assignment check.

## Tier 1 & Tier 2 capability and quality-gate verification (2026-12-08)

Deterministic unit and wired integration suites cover all Tier 1 & Tier 2
features without live network calls:

- `tests/test_usage_cli.py`, `tests/test_cost_guards.py`,
  `tests/test_gpu_allocator.py`, `tests/test_watchdog.py`,
  `tests/test_secrets_injection.py`, `tests/test_file_transfer_guards.py`,
  `tests/test_accounts.py`, `tests/test_drive_mount.py`, `tests/test_ssh.py`,
  `tests/test_upstream_parity.py`, and `tests/test_quality_gates.py`.
- `tests/test_tier1_tier2_integration.py` exercises the wired `better-colab`
  CLI + `BetterColabClient` + `ControllerServer` + `ExecutionCoordinator` end to
  end: `usage` / `usage --all` (preserving auth failures as `ok: false`),
  `session ensure` (`--high-mem`, `--dry-run`, `--free-only`, fail-closed
  `--min-balance`, entitlement pruning on `--gpu H100,A100`, `--min-vram`
  undersized release/retry), `session watchdog set|status|extend|cancel`,
  real-controller secret injection proving `os.environ` visibility inside user
  code and zero canary presence across outputs, artifacts, `sources/`, SQLite
  raw bytes, tracebacks, and notebook `globals()`, `execution start --secret
  --dry-run`, recursive standard/`--compress` upload ignore guards & download
  `--min-free-mb`, `account` CRUD + `-a` + `session list --all`, `drive-mount`
  lifecycle & `--writable` confirmation gate, `ssh run|forward`, and full
  `capabilities --limit 100` parity.
