---
title: Better Colab Codex plugin
version: 0.1.0
last_updated: 2026-08-28
---

# Better Colab Codex plugin

`plugins/better-colab/.codex-plugin/plugin.json` defines the optional Codex
plugin. Version `0.1.0` matches the first schema-stable Better Colab CLI
release. The release workflow rejects a `v*` tag whose value does not match
that manifest version.

The manifest is prominently unofficial and unaffiliated, uses Apache-2.0
metadata, points back to the fork repository, and declares only
`skills: "./skills/"`. It has no MCP server, app, hook, Drive capability, or
marketplace metadata. The [Claude Code plugin](claude-code-plugin.md) packages
the same skill bytes under `plugins/better-colab-claude-code`.

The packaged skill may hand `colab drivemount` to a new user-visible terminal.
That is an instruction to run the installed compatibility CLI, not an embedded
Drive connector or credential flow; the user completes browser consent and
presses Enter directly in that terminal.

## Package contents

The plugin archive contains exactly:

- `.codex-plugin/plugin.json`;
- the repository's Apache-2.0 `LICENSE`;
- `skills/better-colab/SKILL.md`; and
- `skills/better-colab/agents/openai.yaml`.

`tools/package_plugin.py sync` copies the licence and canonical
`.agents/skills/better-colab` files byte-for-byte. Its `check` command rejects
missing, changed, or additional package files. CI runs that check, so an edit
to the canonical skill cannot silently leave the plugin copy stale.

`tools/package_plugin.py build` writes
`better-colab-plugin-0.1.0.zip` with sorted entries, fixed timestamps, stable
permissions, and a single `better-colab/` archive root. Repeated builds from
identical source produce the same SHA-256. The release workflow uploads this
ZIP separately from the Python wheels and source distributions, preventing
the plugin archive from being sent to PyPI.
