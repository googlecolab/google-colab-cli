---
title: Better Colab Claude Code plugin
version: 0.1.0
last_updated: 2026-09-09
---

# Better Colab Claude Code plugin

`plugins/better-colab-claude-code/.claude-plugin/plugin.json` defines the
optional Claude Code plugin. It packages the same canonical skill bytes as the
[Codex plugin](codex-plugin.md) and carries the same version, which the release
workflow checks against the `v*` tag.

The manifest is prominently unofficial and unaffiliated, uses Apache-2.0
metadata, points back to the fork repository, and declares no `agents`,
`commands`, `hooks`, or `mcpServers`. Claude Code discovers the skill from the
default `skills/` directory, so the manifest lists no component paths.

## Package contents

The plugin directory and its archive contain exactly:

- `.claude-plugin/plugin.json`;
- the repository's Apache-2.0 `LICENSE`; and
- `skills/better-colab/SKILL.md`.

The Codex-specific `agents/openai.yaml` catalogue metadata is not copied.
Claude Code namespaces the skill as `/better-colab:better-colab`.

`tools/package_plugin.py sync` copies the licence and canonical
`.agents/skills/better-colab/SKILL.md` byte-for-byte into both plugin
directories. Its `check` command rejects missing, changed, or additional files
in either plugin and requires both manifests to declare the same version. CI
runs that check, so an edit to the canonical skill cannot leave either copy
stale.

`tools/package_plugin.py build` writes
`better-colab-plugin-claude-code-0.1.0.zip` alongside the Codex archive with
sorted entries, fixed timestamps, stable permissions, and a single
`better-colab/` archive root. The release workflow uploads both archives
separately from the Python distributions.

## Marketplace

`.claude-plugin/marketplace.json` at the repository root is a single-entry
Claude Code marketplace whose only plugin source is
`./plugins/better-colab-claude-code`. It exists so the plugin can be installed
directly from GitHub:

```text
/plugin marketplace add CameronBadman/better-google-colab-cli
/plugin install better-colab@better-colab
```

The marketplace entry mirrors the plugin version; the package check fails when
they differ. No Codex marketplace entry exists (`.agents/plugins/marketplace.json`
is intentionally absent).

## Alternatives

A user who does not want a plugin can copy the canonical
`.agents/skills/better-colab/SKILL.md` into `~/.claude/skills/better-colab/`
and invoke `/better-colab`. The instructions are identical because the plugin
contains no additional logic.
