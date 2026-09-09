# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Better Colab is an unofficial Apache-2.0 fork of Google Colab CLI. It keeps the upstream
`colab_cli` package (runtime allocation, auth, file ops, interactive commands) and adds an
agent-first control plane in `better_colab`: a persistent per-user controller, durable
SQLite execution records, at-most-once dispatch, bounded cursor-paged output, and guarded
notebook operations. Primary products: the `better-colab` executable and the synchronous
`better_colab.BetterColabClient` Python API.

`AGENTS.md` is the long-form, numbered log of hard-won operational lessons (34 entries as of
this writing). Read it before touching auth, keep-alive, Drive, daemons, or the kernel
transport. `DESIGN.md` is the architecture/contract document; `docs/<topic>.md` are per-area
design docs (`docs/cli.md` is the command reference, `docs/testing.md` collects validation
notes, `docs/releases/` holds per-tag evidence).

## Commands

Toolchain is `uv` (Python >= 3.12). Always run from the repo root so `uv run` resolves the
editable install rather than a globally installed `colab`/`better-colab` on `PATH`.

```bash
uv sync --all-groups                      # install runtime + dev deps
uv run pytest tests/                      # deterministic unit suite (~20s, ~550 tests)
uv run pytest tests/test_storage.py       # one file
uv run pytest tests/test_execution_lifecycle.py -k "replay"   # one test by keyword
uv run ruff check .                       # lint (CI fails on this)
uv run ruff check . --fix && uv run ruff format .
uv run python tools/package_plugin.py check   # both plugin copies match the skill (CI); `sync` to regenerate
uv build --out-dir dist                   # core wheel; `uv build compat --out-dir compat-dist` for the shim
uv run better-colab doctor --format json  # passive; no auth, allocation, or controller start
```

Pre-commit (`.githooks/pre-commit` → `.pre-commit-config.yaml`) runs the full pytest suite plus
ruff check/format on every commit.

Live integration tests hit a real Colab backend and allocate billable runtimes:

```bash
uv run bash integration/repro_<name>/test.sh
```

Every live run must end with `better-colab session list --format json` (or `colab sessions`)
showing nothing orphaned. See `integration/README.md` for the scenario table.

## Architecture

### Two packages, one Typer app factory

- `src/colab_cli/` — retained upstream implementation. `cli.py:create_app()` builds the Typer
  surface; `commands/{session,execution,files,automation,run,utility}.py` register flat
  commands (`new`, `sessions`, `exec`, `repl`, `console`, `ls`, `upload`, `auth`, `drivemount`,
  `install`, `run`, ...). `common.py` holds the lazy `State` singleton (store, client, history,
  auth provider, `durable_wrappers` flag). `runtime.py:ColabRuntime` wraps the pinned
  `jupyter-kernel-client==1.0.1` for direct kernel execution.
- `src/better_colab/` — the fork's control plane. `cli.py` calls `create_app(include_drive=False,
  durable_wrappers=True)` and registers the `capabilities`, `doctor`, `drive-auth`, `execution`,
  `controller`, `session`, `notebook` groups. `entrypoint.py:main` is the installed script; it
  has a hand-rolled fast path for `execution status ... --format json` that bypasses Typer
  import for latency, then falls back to `better_colab.cli.main`.
- The `better-colab` executable never installs `colab` and excludes Drive mounting. The
  separate `compat/` distribution (`better-google-colab-cli-compat`, version-locked via
  `compat/hatch_build.py`) installs the historical `colab` script pointing at
  `colab_cli.cli:main` with `include_drive=True`. `tests/test_fork_identity.py` enforces this
  boundary.

### Durable wrappers vs. direct runtime

When `state.durable_wrappers` is true (the `better-colab` surface), the flat commands `new`,
`sessions`, `status`, `stop` use typed SQLite session ops, and `exec`, piped `repl`, `run`,
`install` dispatch through the controller. On the `colab` surface they use upstream direct
runtime behavior. `better_colab/legacy.py` provides the JSON v1 adapters for these flat
commands; `better_colab/compatibility.py:compatibility_session_lease` hands a controller-owned
kernel to legacy interactive code via an exclusive lease (refused while durable work is active,
matched by endpoint rather than name).

### Controller (`controller.py`, `controller_client.py`, `controller_protocol.py`)

One long-lived per-user process owns persistent kernel connections and serves clients over a
mode-0600 Unix socket under `$XDG_RUNTIME_DIR/better-colab` (fallback: 0700 dir under
`$TMPDIR`). Length-prefixed JSON frames (4-byte header, 16 MiB cap, protocol version +
request ID). An `asyncio` server drives one blocking worker thread + FIFO per kernel because
the transport is synchronous; different kernels run concurrently. Startup is serialized by an
election lock; a lifetime lock identifies the live controller. Waits are condition-driven
controller requests (`asyncio.Condition`), never SQLite polling. Detached controllers use
cached credentials only and return `AUTH_INTERACTION_REQUIRED` rather than prompting.
`controller stop` refuses while work is active (`CONTROLLER_BUSY`); `--force` marks affected
executions `unknown`.

### Durable state (`storage.py`, the largest module)

SQLite (WAL, `synchronous=FULL`, foreign keys, `PRAGMA user_version`, currently schema v3) at
`${XDG_STATE_HOME:-~/.local/state}/better-colab/controller.sqlite3`; spools and immutable
artifacts under a sibling `artifacts/`. Files are 0600, directories 0700. Profiles are keyed
by SHA-256 of (config path, OAuth config path, auth provider) so OAuth2 and ADC users of the
same DB never see each other's records. Upstream `sessions.json` is imported once,
non-destructively. Execution creation fsyncs the exact source snapshot, then inserts the
execution plus its `created -> queued` transition in one `BEGIN IMMEDIATE` transaction.
Idempotency keys hash the canonical request: same key + same request returns the original
record; same key + different request is `IDEMPOTENCY_CONFLICT` before any dispatch.

### Execution proof (`execution.py`, `kernel_transport.py`)

State graph: `created -> queued -> dispatching -> running -> finished|error|interrupted|
timed_out|disconnected`, with `disconnected` recoverable and `unknown` as the honest terminal
for ambiguity. The controller records the Jupyter message ID and commits `dispatching`
*before* sending once. Success requires both a matching `execute_reply` and a matching IOPub
`status: idle`; output, idleness, malformed replies, or reconnect idleness alone never prove
completion. Recovery observes the same endpoint/kernel/Jupyter-session only; it never
reconstructs or resends a request. Any observation gap makes `output_complete=false`
permanently. `kernel_transport.py` is the single adapter for all private
`jupyter-kernel-client` access; `tests/test_kernel_transport.py` pins conformance against the
exact 1.0.1 internals, and CI smoke-tests the built wheel for the same boundary.

### JSON v1 contract (`models.py`, `protocol.py`, `errors.py`, `capabilities.py`)

Machine-facing commands take `--format json` and emit exactly one compact object on stdout:
`{"schema_version":1,"ok":true,"result":{...}}` or an error envelope with stable `code`,
`retryable`, `suggested_action`. Diagnostics go to stderr. Responses are capped at 262,144
bytes; output pages default to 65,536 bytes with opaque cursors. Models are strict, immutable
Pydantic; wire form omits null/default fields except the seven always-present session health
fields. Exit codes: 0 observation, 1 attached terminal failure, 124 observational wait timeout
(never cancels). `BetterColabClient` (`client.py`) returns the same models without importing
Typer/Rich.

### Notebooks and batches (`notebooks.py`, `notebook_commands.py`)

All access via `nbformat`. Notebook identity = SHA-256 of canonical absolute path; cells are
namespaced by notebook + cell ID. Reads never mutate and omit outputs. Edits are atomic and
source-hash guarded (`--expected-sha256`). Output writeback is an explicit command requiring
matching notebook, cell, source hash, complete output, and a terminal execution. Batches create
one parent UUID + one child execution per cell on the same kernel FIFO; stop-on-first-error
unless `--continue-on-error`.

### Auth: two unrelated layers, never conflate them

1. **CLI → Colab control plane** (`colab_cli/auth.py:get_credentials`, global
   `--auth oauth2|adc`). OAuth2 uses a *remote copy-paste* flow with
   `redirect_uri=https://sdk.cloud.google.com/applicationdefaultauthcode.html`; token cached at
   `~/.config/colab-cli/token.json`; bundled fallback client in `src/colab_cli/oauth_config.json`.
   Never revert to OOB (Google blocked it). ADC users must re-login with explicit scopes
   including `userinfo.email` and `colaboratory` (see AGENTS.md).
2. **VM-side credentials** (`colab auth`, `drivemount`, `drive-auth`): code injected into the
   running kernel. `better_colab/drive_readonly.py` is a fail-closed exact-scope
   `drive.readonly` provider; without a package-bundled client matching the compiled approved
   SHA-256 it always reports development mode with `production_authorized=false`.

Keep-alive is a TFE HTTP ping to `colab.research.google.com/tun/m/<endpoint>/keep-alive/`
where `ReadTimeout` counts as success. Do not reintroduce the `colab.pa.googleapis.com`
`KeepAliveAssignment` RPC (403 for all external users).

## Project conventions

- **TDD is mandatory.** Write the failing deterministic test first. Every durable transition,
  crash boundary, and recovery path has a test; new behavior needs the same.
- **Update the design doc with the code.** When behavior changes, revise the matching
  `docs/<topic>.md` (or `DESIGN.md`), bump its `last_updated`, and add a line under
  `## [Unreleased]` in `CHANGELOG.md`. Docs have no change-log or status frontmatter.
- **Live verification before "done".** Unit tests with mocks are not sufficient for features
  that touch Colab; run the relevant `integration/repro_*/test.sh` yourself when it is
  non-interactive. Only OAuth consent and fresh `colab auth` codes require the human.
- **Live probes allocate real VMs.** Prefer GET-only probes; record every endpoint you create
  and unassign it before finishing.
- **Never claim success from incomplete evidence.** `unknown` and `output_complete=false` are
  intentional safety results, not bugs to paper over.
- **Secrets are a negative property.** Redaction tests seed unique canaries through every sink
  (query params, headers, cookies, bodies, stdin replies, history, exception strings, notebook
  globals) and assert absence. Never persist control-plane response bodies or raw
  correlation IDs.
- **Portable skill drift.** `.agents/skills/better-colab/SKILL.md` (< 4 KiB, no scripts) is
  canonical; `plugins/better-colab/` (Codex) and `plugins/better-colab-claude-code/` (Claude
  Code, listed by `.claude-plugin/marketplace.json`) hold byte-for-byte copies enforced by
  `tools/package_plugin.py check` and `tests/test_plugin_package.py`. Edit the source, then
  `sync`. Both manifests and the marketplace entry must share the release version.
- **Testing flat commands.** `tests/conftest.py` autouse-patches `colab_cli.common.state`,
  `ColabRuntime` in every command module, `setup_logging`, and the compatibility lease. Mock
  `is_stdin_tty` via `mocker.patch("colab_cli.commands.execution.is_stdin_tty", ...)` for
  TTY-branching commands so tests never block on stdin.
- **Detached children re-parse argv.** Propagate every global flag (`--auth`, `--config`,
  `-c`) before the subcommand when spawning daemons, and persist state before spawning.
- **Attribution.** Upstream files keep Google's Apache-2.0 headers; new fork code uses the same
  licence. The README's first line must contain "Unofficial" (tested).
- `debug/` and `security/` hold investigation notes (hypotheses/findings/eliminated, threat
  model) and are working documents, not specs.
