# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

The package version is derived from the git tag via `hatch-vcs`; each release
below corresponds to a tag of the same name. Better Colab versions start at
0.1.0. The entry below the fork point is the upstream Google Colab CLI changelog
and is retained for attribution.

## [Unreleased]

### Fixed

- Controller-owned SQLite connection and profile/worker views prevent POSIX
  lock loss and invisible WAL commits. Schema 4 records allocation intents and
  session generations; internal protocol 2 excludes old clients while public
  JSON remains schema 1.
- Session lifecycle, keep-alive scheduling, pruning, notebook output, Drive
  identity updates, and compatibility lookup now cross the controller RPC
  boundary. Ambiguous allocation never retries a VM automatically.
- Controller status survives storage failure; shutdown closes admission before
  journaling, enforces a five-second cleanup deadline, and verifies original
  process exit with Linux pidfds. Unknown cancellation is a conflict.

- Durable file commands resolve text and JSON through one private profile
  connection RPC. Bounded 8 MiB Contents uploads support large files; `edit`
  aborts on transport failures and private response errors remain sanitized.
- Allocation failures caught as `ALLOCATION_UNCERTAIN` now attach redacted
  diagnostic `details` (`error_type`, `elapsed_s`, `status_code`, `reason`,
  `validation_errors`), surface them in `session` text errors, and write
  redacted controller diagnostics to `controller.log` (`BETTER_COLAB_LOG_LEVEL`).
- Large file downloads now stream in 1 MiB chunks over `/files/<path>` into a
  verified, atomically replaced temporary file instead of buffering full base64
  JSON responses in memory; Contents API and control-plane HTTP requests now
  enforce bounded timeouts and sanitize query-credential transport errors.
- Controller-owned `KeepAliveManager` timers replace per-session helper
  subprocesses and UUID log files for durable sessions, re-arm across controller
  restarts, refresh idle limits on execution/batch starts, and run network pings
  without holding session-lifecycle or SQLite locks (including legacy
  `session.keep_alive` RPC callers).
- Schema v5 (`runtime_token_expires_at`) tracks Colab's 3600s runtime proxy
  token TTL and automatically rotates proxy tokens and URLs during session
  reconciliation, `KeepAliveManager` ticks (`GET /tun/m/runtime-proxy-token`),
  `session.connection` lookups (`session.connection.refresh`), `ContentsClient`
  HTTP 401/403 retries, and `_KernelWorker` reconnects without interrupting
  long-running sessions.
- `ContentsClient` reuses a persistent pooled `requests.Session`, retries
  transient transport/5xx errors safely (verifying remote `stat` sizes before
  re-sending append chunks), attaches redacted `details` (`error_type`,
  `status_code`, cleaned `reason`, `elapsed_s`, `chunk_index`,
  `bytes_transferred`, `attempts`) to `FILE_OPERATION_FAILED` / `UPLOAD_FAILED` /
  `DOWNLOAD_FAILED`, and unifies flat `better-colab ls|rm|upload|download|edit`
  delegation onto `RemoteFileService`.
- Clean HTTP 503 (`GPU_CAPACITY_UNAVAILABLE`) and transient assignment errors no
  longer wedge session names as `ambiguous` when a post-failure listing check
  confirms no new matching remote assignment was created.
- Security hardening across Contents and control-plane clients: all
  `ContentsClient` requests enforce `allow_redirects=False` and reject path
  traversal segments, `colab_cli.client.Client` validates assignment endpoint
  identifiers and matches `colab_domain` hostnames strictly, and allocation
  error diagnostics filter sensitive HTTP reason phrases with `_clean_reason`.

### Added

- Compute-unit usage command (`better-colab usage [--all]` / `colab usage`)
  reporting balance, hourly burn rate, active assignments, and per-account
  fan-out preserving auth errors.
- Smart GPU allocation and billing safety on `session ensure`: `--high-mem`,
  comma-separated GPU priority lists (`--gpu H100,G4,A100`), entitlement
  pruning, adaptive 429 `--refusal-backoff`, `--min-vram` probing with
  undersized runtime release/retry, cost guards (`--free-only`, `--max-tier`,
  fail-closed `--min-balance`, `--dry-run`), and VM-side auto-stop/idle-stop
  watchdogs (`--max-duration`, `--idle-timeout`, `session watchdog
  set|status|extend|cancel`).
- Safe execution secret injection (`execution start --secret NAME
  [--secrets-file PATH]`) from private `0600` `.env` files with in-memory
  kernel `os.environ` scoping, multi-encoding scrubbing across outputs,
  artifacts, tracebacks, and storage, plus `execution start --dry-run`.
- Safe file transfer defaults: recursive `file upload` (standard and
  `--compress`) skips `.git`, `.env`, keys, and caches unless
  `--include-ignored` is passed (plus repeatable `--ignore`), and `file
  download --min-free-mb` guards local disk free space.
- First-class multi-account profiles (`better-colab account
  add|list|current|use|rename|remove`, global `-a/--account`, and
  `session list --all`).
- SSH over `/colab/ssh` (`better-colab ssh run|proxy|forward`, `colab ssh`)
  enforcing `ed25519`/`ecdsa` keys, and opt-in headless DriveFS mounting
  (`better-colab drive-mount consent-status|status|mount|umount|clear`,
  read-only by default with `--writable --confirm-full-drive` confirmation
  gate).
- Expanded quality gates: branch coverage (`pytest --cov`), `mypy src/`,
  expanded `ruff` rules (`E, F, W, B, UP, S, C4, SIM`), and unified local gate
  runner `tools/check_quality.py` enforced in CI.
- First-class `better-colab file` command group (`ls`, `stat`, `mkdir`, `upload`,
  `download`, `rm`), matching `BetterColabClient.file_*` typed methods,
  `capabilities` entries, cursor-paged directory listings, recursive sync,
  `--expected-sha256` download verification, plus `--retries`, `--timeout`,
  `--chunk-mb`, `--skip-existing`, `--concurrency`, `--compress`, and stderr
  `--progress`.
- `better-colab session ensure --gpu-fallback/--retries/--backoff` patient GPU
  acquisition, `better-colab session intents list|reconcile` for stale
  ambiguous intent cleanup, `tracked_session_name` passive correlation and
  normalized accelerator metadata on `session list --remote`, and
  `runtime_token_expires_at` on `SessionHealthResult`.
- Keep-alive observability fields (`keep_alive_active`,
  `keep_alive_interval_seconds`, `keep_alive_last_at`, `keep_alive_error`) on
  `SessionHealthResult` and `active_keep_alives` on `ControllerStatus`.
- Emergency `session list --remote` / `sessions --remote` and
  `session stop --endpoint` / `stop --endpoint` bypass all local state and
  verify remote cleanup without claiming local bookkeeping was updated.
- Offline `controller check-state` and `controller recover --output-dir`
  preserve original evidence and export quarantined candidates from copies.
  Recovery never promotes data or claims lost idempotency history restored.

## [0.1.0] - 2026-09-09

First release of the unofficial Better Colab fork. Runtime allocation,
authentication, kernel transport, file operations, and interactive commands
come from the official Google Colab CLI and keep their attribution.

### Added

- **Distribution boundary:** the `better-google-colab-cli` core package installs
  only the `better-colab` executable and the synchronous
  `better_colab.BetterColabClient` API. A separate, version-locked
  `better-google-colab-cli-compat` package installs the historical `colab`
  executable, which retains Drive mounting.
- **JSON v1:** every machine-facing command emits one compact
  `{"schema_version":1,"ok":...}` envelope on stdout with stable error codes,
  `retryable`, and `suggested_action`; a 262,144-byte response cap; stable exit
  classes; cursor-paged `capabilities` discovery; and a side-effect-free
  `doctor`.
- **Durable SQLite state:** WAL, `synchronous=FULL`, schema `user_version` 3,
  profile isolation keyed by config path, OAuth config path, and auth provider,
  non-destructive one-time import of the upstream `sessions.json`, append-only
  transition journals, protected `0600`/`0700` storage, and explicit
  `execution prune` (dry run unless confirmed).
- **Local controller:** one per-user process owning persistent kernel
  connections over a mode-`0600` Unix socket with a length-prefixed JSON
  protocol, startup election and lifetime locks, one blocking worker and FIFO
  per kernel, condition-driven waits, detached autostart, `controller
  start|status|stop`, and forced stop that marks active work `unknown`.
- **Durable executions:** `execution start|status|wait|output|cancel|list`
  with fsynced source snapshots, idempotency keys that return the original
  record or fail with `IDEMPOTENCY_CONFLICT` before dispatch, the Jupyter
  message ID committed before a single send, success requiring both a matching
  `execute_reply` and IOPub `status: idle`, verified interrupts and deadlines,
  observational wait timeouts (exit 124), and honest `unknown` for ambiguity.
- **Bounded output and artifacts:** execution-local text spools indexed by
  cursor, stable opaque cursors, 65,536-byte default pages, normalized rich
  output events, immutable artifacts with media type, byte size, and SHA-256,
  and terminal fsync/hash gates.
- **Health and recovery:** nonce-verified `session probe`, seven always-present
  health fields, connection-scoped readiness caching, restart reconciliation
  from durable evidence, same-kernel reconnect for observation only, permanent
  `output_complete=false` after any observation gap, and no replay ever.
- **Guarded notebooks and batches:** `nbformat`-only, path-namespaced cells;
  read-only inspection with source hashes; hash-guarded `notebook update`;
  explicit `notebook ids assign` and `notebook write-output`; and
  `execution batch start|status|wait|cancel` with stop-on-error or
  `--continue-on-error`.
- **Compatibility wrappers:** on `better-colab`, `new`, `sessions`, `status`,
  and `stop` use typed SQLite session operations while `exec`, piped `repl`,
  `run`, and `install` dispatch through the controller; interactive commands
  take exclusive, endpoint-matched session leases; whole-notebook `exec` writes
  only an explicit `*_output.ipynb` copy.
- **Exact-scope Drive credentials:** `better-colab drive-auth
  authorize|status|revoke|clear` and `colab auth --drive-read-only` create a
  `drive.readonly`-only credential inside the leased kernel via a PKCE loopback
  flow. Caller-supplied clients are development-only; production is fail-closed
  until a bundled client matches the compiled SHA-256.
- **Portable agent skill:** `.agents/skills/better-colab/SKILL.md`, under 4 KiB
  and vendor-neutral, packaged byte-for-byte as a skill-only Codex plugin
  (`plugins/better-colab`) and a skill-only Claude Code plugin
  (`plugins/better-colab-claude-code`) with a repository marketplace at
  `.claude-plugin/marketplace.json`. `tools/package_plugin.py check` fails CI
  on any drift.
- **Documentation:** topic-named design docs under `docs/`, a command
  reference (`docs/cli.md`), a consolidated testing guide (`docs/testing.md`),
  and release notes under `docs/releases/`.

### Changed

- Session listing reconciles durable records against the authoritative
  assignment list; server-absent rows are removed, a failed listing fails
  instead of reporting an empty result, and stop treats an unassign 404 as
  already absent.
- Compatibility automation commands (`auth`, `drivemount`, `install`) reuse
  and persist the session's kernel and Jupyter session identity so a credential
  is created in the kernel that later evidence is read from.
- Drive credential propagation follows the official client's protocol: one dry
  run, one explicit Continue in a user-visible terminal, a fresh XSRF token,
  and one bodyless final request accepted only on `success: true`.
- `jupyter-kernel-client` is pinned to exactly 1.0.1; CI installs the built
  wheel into a clean environment and checks the private transport boundary.
- The interactive Jupyter stdin hook sends `input_reply` explicitly and records
  only a redacted marker in history.

### Removed

- The stale bundled `colab-operator` skill and the `colab skill` command.
- Implicit update checks on the `better-colab` surface; `update` is explicit.

### Security

- Local state, settings, OAuth tokens, logs, and JSONL history are private
  (`0700` directories, `0600` files) with symlink, ownership, and hard-link
  checks and atomic same-directory replacement.
- HTTP diagnostics are metadata-only and query-free; control-plane response
  bodies, consent URLs, correlation IDs, and stdin replies are never persisted.
- Injected notebook source clears transient credential objects from kernel
  globals on success and failure.
- Missing or rejected credentials exit nonzero instead of rendering an empty
  success.

## Upstream history

The following entry is from the official Google Colab CLI at the fork point.

### [0.6.0] - 2026-06-16

#### Changed

- **auth:** OAuth2 login now uses a remote copy-paste flow instead of a
  localhost callback server. The CLI prints an authorization URL with
  `redirect_uri=https://sdk.cloud.google.com/applicationdefaultauthcode.html`
  and `token_usage=remote`, then reads the pasted code from stdin. This works
  in headless/remote environments where a browser cannot reach a local
  callback port. (#54)

#### Added

- **display output:** Rich rendering for `display_data` output via a shared
  `render_display_data()` helper. HTML is converted with `html2text` and
  rendered as Markdown, following a `text/markdown > text/html > text/plain`
  priority; `text/plain` is wrapped with `Text.from_ansi` to preserve embedded
  ANSI escapes. Applied consistently across `exec`, `console`/`repl`, and
  automation call sites. (#58)

#### Fixed

- **keep-alive:** Replace the `RuntimeService/KeepAliveAssignment` RPC on
  `colab.pa.googleapis.com` with a Tunnel Frontend (TFE) HTTP ping
  (`GET /tun/m/<endpoint>/keep-alive/` with `X-Colab-Tunnel: Google`) on
  `colab.research.google.com`, authenticated by the user's own bearer token.
  The old RPC required `serviceusage` consumer access to Colab's internal
  project and returned HTTP 403 `USER_PROJECT_DENIED` for every external user,
  causing their sessions to be idle-pruned within minutes. The TFE ping needs
  no project entitlement; because the VM often does not answer on this path, a
  `ReadTimeout` is treated as success while genuine HTTP errors propagate.
  (#14, #61)

#### Removed

- Dead grpc-web client-registry / API-key code path and the now-irrelevant
  `colaboratory`-scope / `pa.googleapis.com` pre-flight remediation messaging,
  superseded by the TFE keep-alive ping. (#61)

[Unreleased]: https://github.com/CameronBadman/better-google-colab-cli/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/CameronBadman/better-google-colab-cli/releases/tag/v0.1.0
[0.6.0]: https://github.com/googlecolab/google-colab-cli/compare/v0.5.11...v0.6.0
