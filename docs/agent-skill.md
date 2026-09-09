---
title: Portable Better Colab skill
version: 0.1.0
last_updated: 2026-08-28
---

# Portable Better Colab skill

The canonical agent guide is
`.agents/skills/better-colab/SKILL.md`. It is a shell-only operational layer
over the same typed runtime and JSON v1 contract available to every caller.
The skill contains no hidden logic, scripts, references, or MCP dependency.
Its one compatibility handoff invokes `colab drivemount` in a new
user-visible terminal because browser consent and the final Enter must remain
under direct user control.

`agents/openai.yaml` supplies optional catalog metadata without changing the
portable instructions. Its default prompt names `$better-colab` explicitly so
an installed skill can be selected directly.

## Content and budget

The skill is constrained by a 4,096-byte hard budget and remains well below
the planned approximate 1,500-token budget. It teaches only:

- passive `doctor` and scoped `capabilities` discovery;
- explicit `session ensure`, readiness checks, and final cleanup;
- durable starts with stable idempotency keys;
- detached waits, exit 124, terminal failure, and unknown-state handling;
- bounded wait/output pages with exact cursor field paths;
- local artifact paths and portable SHA-256 verification;
- path-scoped notebook IDs, exact hash fields, guarded edits, and explicit
  writeback;
- visible-terminal Drive-consent handoff followed by non-secret mount
  verification; and
- dry-run retention/pruning behavior.

The former `skills/colab-operator/SKILL.md` duplicated a long upstream manual
and included stale control-plane and Drive guidance. It and the bundled
`colab skill` compatibility command were removed. Machine-readable capability
discovery now owns the detailed command schema.

## Packaging

The canonical file is copied into the Codex and Claude Code plugin directories
under `plugins/` by the deterministic package tool. CI compares every copy with
the canonical bytes so plugin packaging cannot introduce a divergent
operational manual. See [codex-plugin.md](codex-plugin.md) and
[claude-code-plugin.md](claude-code-plugin.md).
