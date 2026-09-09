# Better Colab (Unofficial)

**Durable, agent-operated compute on Google Colab.**

Google Colab CLI ties the kernel connection to the terminal process that
started the work: when that process exits, no later client can find the
execution, tell "still running" from "unsafe to replay", or page through its
output. Better Colab moves that connection into a persistent local controller
that owns it durably, so an agent can start work once, detach, reconnect from
any later process, page through bounded output, verify artifacts, and change
notebook cells without unsafe replay or overwrite.

> [!NOTE]
> Better Colab is an independent, unofficial fork of
> [Google Colab CLI](https://github.com/googlecolab/google-colab-cli). It is
> not affiliated with or endorsed by Google. Google Colab is a Google service
> and remains subject to Google's terms, quotas, and availability.

## The durable workflow

Start a named CPU session and queue one exact source snapshot:

```bash
better-colab session ensure trainer --format json

better-colab execution start \
  --session trainer \
  --file train.py \
  --idempotency-key training-v1 \
  --detach \
  --format json
```

Record `result.execution_id`. The initiating command has now exited; from a
fresh terminal or agent process:

```bash
better-colab execution wait EXECUTION_ID \
  --timeout 60 \
  --format json

better-colab session stop trainer --format json
```

Exit 124 means only that this observer's 60-second wait expired. It does not
cancel the execution; repeat the wait from any later process. Stop the session
after the execution reaches a terminal state.

## Google Colab CLI and Better Colab

This comparison describes the official CLI implementation inherited at this
fork's branch point, not the Google Colab service itself.

| Concern | Google Colab CLI | Better Colab |
| --- | --- | --- |
| Colab access | Runtime allocation, authentication, execution, files, REPL and console | Retains the upstream implementation and adds an agent-facing control plane |
| Execution owner | The invoking CLI process owns the kernel connection | A private per-user controller owns durable kernel connections |
| Work identity | No durable execution UUID or detached status/wait lifecycle | UUID-backed `start`, `status`, `wait`, `output`, `cancel`, and `list` |
| Retry behavior | A retry is a new invocation | Identical request + key returns the original execution; changed input returns `IDEMPOTENCY_CONFLICT` before dispatch |
| Client loss | Remote work may outlive the client, but later observation is not recoverable through an execution record | Fresh clients reconnect to the same record; ambiguous sends are never replayed |
| Output | Attached streaming/collection in one client | Stable bounded pages, opaque cursors, immutable large/MIME artifacts, size and SHA-256 metadata |
| Notebooks | Whole-notebook execution with an output copy | Read-only inspection, source-hash guards, selected cells, ordered batches, and explicit guarded writeback |

The core distribution installs only `better-colab`. A separate, version-locked
[compatibility distribution](compat/) installs the historical `colab`
executable for upstream-oriented workflows, including Drive mounting.

## Requirements

- Python 3.12 or newer and [`uv`](https://docs.astral.sh/uv/).
- Linux or macOS. The durable controller uses a Unix-domain socket; native
  Windows is not supported.
- A Google account with Colab access and available Colab quota.

## Install

```bash
uv tool install git+https://github.com/CameronBadman/better-google-colab-cli@v0.1.0

better-colab version
better-colab doctor --format json
better-colab capabilities execution.start --format json
```

`doctor` and `capabilities` are passive: they do not authenticate, allocate a
runtime, or start the controller. The first live command uses OAuth2 by default
and, when no cached token exists, asks for one remote copy-and-paste consent
flow. Application Default Credentials are available through the global
`--auth adc` option; see the [authentication design](docs/automation.md) for
the required scopes.

To develop from a clone, run `uv tool install .` in the repository root. To
install the optional `colab` executable, download both wheels from the
[release](https://github.com/CameronBadman/better-google-colab-cli/releases)
into one directory and run
`uv tool install --find-links . better-google-colab-cli-compat`.

### Try it

Save this as `train.py`:

```python
import time

print("better-colab:start", flush=True)
for step in range(1, 4):
    time.sleep(5)
    print(f"better-colab:progress:{step}", flush=True)
print("x" * 70_000)
print("better-colab:complete", flush=True)
```

Run the durable workflow above, close the initiating shell after `start`, and
wait from a fresh shell. The output exceeds the default 65,536-byte page and is
also promoted to a complete-text artifact. Follow `result.output.next_cursor`
unchanged while `result.output.has_more` is true:

```bash
better-colab execution output EXECUTION_ID \
  --cursor NEXT_CURSOR \
  --max-bytes 65536 \
  --format json
```

For output pages after the first, read `result.next_cursor` and continue until
`result.has_more` is false. Artifact records provide a protected local `path`,
`media_type`, `byte_size`, and `sha256` for independent verification.

After `session stop`, confirm nothing remains and stop the idle controller:

```bash
better-colab session list --format json
better-colab controller stop --format json
```

Normal controller stop refuses active durable work. It does not prune terminal
execution history or artifacts.

## Execution safety

Better Colab is conservative at the boundaries where distributed execution
becomes ambiguous:

1. It writes and fsyncs the exact source snapshot before durable queueing.
2. A stable idempotency key hashes the canonical request. Same request means
   same execution; changed request means a conflict before another dispatch.
3. Before sending, the controller records the Jupyter message ID and
   `dispatching` state, then sends that request at most once.
4. Success requires both a structurally valid, matching `execute_reply` and a
   matching IOPub `status: idle`. Output or idleness alone is not success.
5. Recovery observes only the same endpoint, kernel, and Jupyter session. It
   never reconstructs and resends confirmed or ambiguously sent work.

If the evidence cannot prove a terminal result, the execution becomes
`unknown` and `output_complete` remains false. That is an intentional safety
result, not a synthetic success. Durably queued work can resume after a
controller restart; ambiguously dispatched work cannot.

Machine-facing commands emit one schema-v1 JSON object on stdout and send
diagnostics to stderr. Complete responses are capped at 262,144 bytes; output
pages default to 65,536 bytes and are traversed with stable opaque cursors.
Errors include a stable `code`, `retryable` flag, and `suggested_action`.

## Guarded notebook cells and batches

Inspection is read-only and excludes notebook outputs:

```bash
better-colab notebook cells analysis.ipynb --format json
better-colab notebook cell analysis.ipynb \
  --cell-id setup \
  --format json
```

Execute exactly the inspected source by returning its hash:

```bash
better-colab execution start \
  --session trainer \
  --notebook analysis.ipynb \
  --cell-id setup \
  --expected-source-sha256 SOURCE_HASH \
  --idempotency-key analysis-setup-v1 \
  --format json
```

Edits are atomic and can reject stale source instead of overwriting it:

```bash
better-colab notebook update analysis.ipynb \
  --cell-id setup \
  --file setup.py \
  --expected-sha256 SOURCE_HASH \
  --format json
```

Selected cells can run as one ordered durable batch:

```bash
better-colab execution batch start \
  --session trainer \
  --notebook analysis.ipynb \
  --cell-id setup \
  --cell-id train \
  --detach \
  --format json
```

Batches stop after the first failed child by default;
`--continue-on-error` is explicit. Reads and executions never mutate the source
notebook. Missing IDs require guarded `notebook ids assign`; output mutation
requires an explicit `notebook write-output EXECUTION_ID`, which refuses
changed source, incomplete output, or an unrelated notebook.

## Drive credentials

The core `drive-auth` family manages an exact-scope, read-only Drive credential
inside an assigned runtime. It does not mount Drive and does not reuse the
CLI's control-plane credential:

```bash
better-colab drive-auth authorize SESSION
better-colab drive-auth status SESSION --format json
```

No production OAuth client is bundled. A caller-supplied `--oauth-config` can
test the mechanism but is always reported as development with
`production_authorized=false`. Production requires Google's restricted-scope
approval and a bundled client whose bytes match the compiled SHA-256. See the
[exact-scope provider design](docs/automation.md#exact-scope-drive-runtime-credentials).

## Using it from an agent

One compact, vendor-neutral skill,
[`.agents/skills/better-colab/SKILL.md`](.agents/skills/better-colab/SKILL.md),
teaches the whole workflow: passive discovery, explicit allocation, idempotent
attached or detached execution, cursor traversal, artifact verification,
notebook guards, and cleanup. It delegates exact syntax to `doctor` and scoped
`capabilities`, so it stays under 4 KiB. There is no MCP dependency and no
provider-specific execution path; every packaging below ships the same bytes,
and CI fails if any copy drifts.

### Any shell agent

Install `better-colab`, give the agent shell access, and load the skill file
as context (or let it read `better-colab capabilities --format json`
directly). Nothing else is required.

### Codex

The [Codex plugin](plugins/better-colab/) packages the skill as a skill-only
plugin: no MCP server, app, or hook. Codex installs plugins through a
marketplace, and this repository publishes no Codex marketplace entry, so point
a local marketplace at the plugin directory (or at the extracted
`better-colab-plugin-0.1.0.zip` from the release page) and run:

```text
codex plugin marketplace add PATH_TO_MARKETPLACE
codex plugin add better-colab@MARKETPLACE_NAME
```

`integration/repro_plugin_install/test.sh` is a complete worked example. Invoke
the skill as `$better-colab`. See [docs/codex-plugin.md](docs/codex-plugin.md).

### Claude Code

The [Claude Code plugin](plugins/better-colab-claude-code/) packages the same
skill and is listed by a marketplace in this repository:

```text
/plugin marketplace add CameronBadman/better-google-colab-cli
/plugin install better-colab@better-colab
```

Then invoke `/better-colab:better-colab`. Alternatively copy the skill file to
`~/.claude/skills/better-colab/SKILL.md`. See
[docs/claude-code-plugin.md](docs/claude-code-plugin.md).

## Documentation

- [Architecture and public contracts](DESIGN.md)
- [Command reference](docs/cli.md)
- [JSON v1 and typed Python API](docs/json-api.md)
- [Durable SQLite state](docs/durable-state.md)
- [Local controller](docs/controller.md)
- [Execution lifecycle](docs/execution-lifecycle.md)
- [Bounded output and artifacts](docs/bounded-output.md)
- [Health and proof-safe recovery](docs/recovery.md)
- [Guarded notebooks and batches](docs/notebooks.md)
- [Compatibility wrappers](docs/compatibility.md)
- [Fork identity and packaging](docs/packaging.md)
- [Agent skill](docs/agent-skill.md), [Codex plugin](docs/codex-plugin.md),
  [Claude Code plugin](docs/claude-code-plugin.md)
- [Testing and verification](docs/testing.md)
- [Release notes](docs/releases/) and [changelog](CHANGELOG.md)
- [Upstream demo walkthroughs](docs/demos.md)

## Licence and contributing

Better Colab is licensed under the [Apache License 2.0](LICENSE). It preserves
the upstream Apache-2.0 licence, Google source headers, attribution, upstream
links, and Git history; new fork-specific code uses the same licence.

See [CONTRIBUTING.md](CONTRIBUTING.md) for the current contribution policy and
use the [issue tracker](https://github.com/CameronBadman/better-google-colab-cli/issues)
for fork-specific defects and proposals.

## Acknowledgements

Better Colab builds on the official Google Colab CLI, whose runtime
allocation, authentication, kernel transport, file operations, and interactive
commands it retains with attribution; the fork's control plane was built
during OpenAI Build Week as a human–agent collaboration with GPT-5.6 Sol and
OpenAI Codex, with every claim checked against the installed package and a
real Colab runtime rather than taken from generated explanations.
