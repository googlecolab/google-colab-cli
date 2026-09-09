#!/usr/bin/env python3
"""Synchronize, check, and reproducibly archive the Better Colab agent plugins.

Two skill-only plugins are packaged from one canonical skill:

- ``plugins/better-colab`` is the Codex plugin (``.codex-plugin/plugin.json``).
- ``plugins/better-colab-claude-code`` is the Claude Code plugin
  (``.claude-plugin/plugin.json``), listed by the repository marketplace at
  ``.claude-plugin/marketplace.json``.

Every packaged copy must equal the canonical bytes under ``.agents/skills``.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import sys
import zipfile


ROOT = Path(__file__).resolve().parents[1]
CANONICAL_SKILL = ROOT / ".agents" / "skills" / "better-colab"
MARKETPLACE = ROOT / ".claude-plugin" / "marketplace.json"
PLUGIN_NAME = "better-colab"
ARCHIVE_TIMESTAMP = (1980, 1, 1, 0, 0, 0)
FORBIDDEN_COMPONENTS = ("apps", "hooks", "mcpServers", "agents", "commands")


@dataclass(frozen=True)
class Target:
    key: str
    root: Path
    manifest: Path
    copies: dict[Path, Path]
    archive_stem: str


def _target(
    key: str, directory: str, manifest_dir: str, stem: str, *, openai: bool
) -> Target:
    root = ROOT / "plugins" / directory
    copies = {
        ROOT / "LICENSE": root / "LICENSE",
        CANONICAL_SKILL / "SKILL.md": root / "skills" / PLUGIN_NAME / "SKILL.md",
    }
    if openai:
        copies[CANONICAL_SKILL / "agents" / "openai.yaml"] = (
            root / "skills" / PLUGIN_NAME / "agents" / "openai.yaml"
        )
    return Target(
        key=key,
        root=root,
        manifest=root / manifest_dir / "plugin.json",
        copies=copies,
        archive_stem=stem,
    )


TARGETS = {
    "codex": _target(
        "codex", "better-colab", ".codex-plugin", "better-colab-plugin", openai=True
    ),
    "claude-code": _target(
        "claude-code",
        "better-colab-claude-code",
        ".claude-plugin",
        "better-colab-plugin-claude-code",
        openai=False,
    ),
}

# Backwards-compatible names used by tests and documentation.
PLUGIN = TARGETS["codex"].root
MANIFEST = TARGETS["codex"].manifest


def expected_files(target: Target) -> set[Path]:
    return {target.manifest, *target.copies.values()}


def plugin_files(target: Target) -> set[Path]:
    return {path for path in target.root.rglob("*") if path.is_file()}


def synchronize() -> None:
    for target in TARGETS.values():
        for source, destination in target.copies.items():
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(source.read_bytes())


def _load_json(path: Path, errors: list[str], label: str) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        errors.append(f"{label} is missing or invalid JSON")
        return None
    if not isinstance(value, dict):
        errors.append(f"{label} must be a JSON object")
        return None
    return value


def _check_target(target: Target, errors: list[str]) -> dict | None:
    expected = expected_files(target)
    actual = plugin_files(target)
    for path in sorted(expected - actual):
        errors.append(f"missing {path.relative_to(ROOT)}")
    for path in sorted(actual - expected):
        errors.append(f"unexpected {path.relative_to(ROOT)}")
    for source, destination in target.copies.items():
        if destination.is_file() and destination.read_bytes() != source.read_bytes():
            errors.append(
                f"{destination.relative_to(ROOT)} differs from "
                f"{source.relative_to(ROOT)}"
            )
    manifest = _load_json(target.manifest, errors, f"{target.key} plugin manifest")
    if manifest is None:
        return None
    if manifest.get("name") != PLUGIN_NAME:
        errors.append(f"{target.key} plugin manifest name must be {PLUGIN_NAME}")
    if not isinstance(manifest.get("version"), str) or not manifest["version"]:
        errors.append(f"{target.key} plugin manifest must declare a version")
    for forbidden in FORBIDDEN_COMPONENTS:
        if forbidden in manifest:
            errors.append(f"{target.key} plugin manifest must not declare {forbidden}")
    if target.key == "codex" and manifest.get("skills") != "./skills/":
        errors.append("codex plugin manifest must discover only ./skills/")
    return manifest


def _check_marketplace(version: str | None, errors: list[str]) -> None:
    marketplace = _load_json(MARKETPLACE, errors, "Claude Code marketplace")
    if marketplace is None:
        return
    plugins = marketplace.get("plugins")
    if not isinstance(plugins, list) or len(plugins) != 1:
        errors.append("Claude Code marketplace must list exactly one plugin")
        return
    entry = plugins[0]
    claude = TARGETS["claude-code"]
    expected_source = "./" + claude.root.relative_to(ROOT).as_posix()
    if entry.get("name") != PLUGIN_NAME:
        errors.append(f"Claude Code marketplace entry name must be {PLUGIN_NAME}")
    if entry.get("source") != expected_source:
        errors.append(f"Claude Code marketplace source must be {expected_source}")
    if version is not None and entry.get("version") != version:
        errors.append(
            "Claude Code marketplace version differs from the plugin manifest"
        )


def check() -> list[str]:
    errors: list[str] = []
    versions: dict[str, str] = {}
    for target in TARGETS.values():
        manifest = _check_target(target, errors)
        if manifest is not None and isinstance(manifest.get("version"), str):
            versions[target.key] = manifest["version"]
    if len(set(versions.values())) > 1:
        errors.append(f"plugin manifest versions differ: {versions}")
    _check_marketplace(versions.get("claude-code"), errors)
    return errors


def require_clean_package() -> None:
    errors = check()
    if errors:
        for error in errors:
            print(error, file=sys.stderr)
        raise SystemExit(1)


def build_archive(target: Target, out_dir: Path) -> Path:
    manifest = json.loads(target.manifest.read_text(encoding="utf-8"))
    version = manifest["version"]
    out_dir.mkdir(parents=True, exist_ok=True)
    archive = (out_dir / f"{target.archive_stem}-{version}.zip").resolve()
    with zipfile.ZipFile(
        archive,
        "w",
        compression=zipfile.ZIP_DEFLATED,
        compresslevel=9,
    ) as package:
        for path in sorted(expected_files(target)):
            relative = path.relative_to(target.root).as_posix()
            info = zipfile.ZipInfo(
                f"{PLUGIN_NAME}/{relative}",
                date_time=ARCHIVE_TIMESTAMP,
            )
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            package.writestr(info, path.read_bytes(), compresslevel=9)
    return archive


def build_archives(out_dir: Path, keys: list[str]) -> list[Path]:
    require_clean_package()
    return [build_archive(TARGETS[key], out_dir) for key in keys]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    subcommands.add_parser("sync", help="Copy canonical skill and licence bytes")
    subcommands.add_parser("check", help="Fail if any plugin package drifts")
    build = subcommands.add_parser(
        "build", help="Build deterministic ZIP archives (one path per line)"
    )
    build.add_argument("--out-dir", type=Path, default=ROOT / "dist")
    build.add_argument(
        "--target",
        choices=sorted(TARGETS),
        action="append",
        help="Build only this plugin (repeatable); default builds all",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if args.command == "sync":
        synchronize()
        require_clean_package()
        for target in TARGETS.values():
            print(target.root)
    elif args.command == "check":
        require_clean_package()
        print("Plugin packages are synchronized.")
    else:
        keys = args.target or sorted(TARGETS)
        for archive in build_archives(args.out_dir, keys):
            print(archive)


if __name__ == "__main__":
    main()
