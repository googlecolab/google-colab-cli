# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import zipfile

import pytest


ROOT = Path(__file__).parents[1]
PLUGIN = ROOT / "plugins" / "better-colab"
MANIFEST = PLUGIN / ".codex-plugin" / "plugin.json"
CLAUDE_PLUGIN = ROOT / "plugins" / "better-colab-claude-code"
CLAUDE_MANIFEST = CLAUDE_PLUGIN / ".claude-plugin" / "plugin.json"
MARKETPLACE = ROOT / ".claude-plugin" / "marketplace.json"
PACKAGER = ROOT / "tools" / "package_plugin.py"
DESIGN = ROOT / "docs" / "codex-plugin.md"
CLAUDE_DESIGN = ROOT / "docs" / "claude-code-plugin.md"
TESTING = ROOT / "docs" / "testing.md"
CANONICAL_SKILL = ROOT / ".agents" / "skills" / "better-colab" / "SKILL.md"
SEMVER = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)


def _files(root: Path) -> set[str]:
    return {
        path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()
    }


def _run_packager(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(PACKAGER), *args],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )


def test_plugin_manifest_is_skill_only_and_release_versioned():
    manifest = json.loads(MANIFEST.read_text())

    assert manifest["name"] == "better-colab"
    assert manifest["version"] == "0.1.0"
    assert SEMVER.fullmatch(manifest["version"])
    assert manifest["license"] == "Apache-2.0"
    assert manifest["skills"] == "./skills/"
    assert manifest["author"]["name"] == "Cameron Badman"
    assert manifest["repository"] == (
        "https://github.com/CameronBadman/better-google-colab-cli"
    )
    assert "unofficial" in manifest["description"].lower()
    assert manifest["interface"]["displayName"] == "Better Colab"
    assert manifest["interface"]["category"] == "Developer Tools"
    assert manifest["interface"]["capabilities"] == ["Shell"]
    assert "$better-colab" in manifest["interface"]["defaultPrompt"][0]
    assert "mcpServers" not in manifest
    assert "apps" not in manifest
    assert "hooks" not in manifest


def test_plugin_contains_only_manifest_license_and_canonical_skill():
    assert _files(PLUGIN) == {
        ".codex-plugin/plugin.json",
        "LICENSE",
        "skills/better-colab/SKILL.md",
        "skills/better-colab/agents/openai.yaml",
    }
    assert (PLUGIN / "LICENSE").read_bytes() == (ROOT / "LICENSE").read_bytes()
    assert (
        PLUGIN / "skills" / "better-colab" / "SKILL.md"
    ).read_bytes() == CANONICAL_SKILL.read_bytes()
    assert (
        PLUGIN / "skills" / "better-colab" / "agents" / "openai.yaml"
    ).read_bytes() == (
        ROOT / ".agents" / "skills" / "better-colab" / "agents" / "openai.yaml"
    ).read_bytes()


def test_claude_code_plugin_is_skill_only_and_shares_the_release_version():
    manifest = json.loads(CLAUDE_MANIFEST.read_text())
    codex = json.loads(MANIFEST.read_text())

    assert manifest["name"] == "better-colab"
    assert manifest["version"] == codex["version"]
    assert SEMVER.fullmatch(manifest["version"])
    assert manifest["license"] == "Apache-2.0"
    assert manifest["author"]["name"] == "Cameron Badman"
    assert manifest["repository"] == (
        "https://github.com/CameronBadman/better-google-colab-cli"
    )
    assert "unofficial" in manifest["description"].lower()
    for component in ("mcpServers", "hooks", "agents", "commands", "apps"):
        assert component not in manifest

    assert _files(CLAUDE_PLUGIN) == {
        ".claude-plugin/plugin.json",
        "LICENSE",
        "skills/better-colab/SKILL.md",
    }
    assert (CLAUDE_PLUGIN / "LICENSE").read_bytes() == (ROOT / "LICENSE").read_bytes()
    assert (
        CLAUDE_PLUGIN / "skills" / "better-colab" / "SKILL.md"
    ).read_bytes() == CANONICAL_SKILL.read_bytes()


def test_claude_code_marketplace_lists_only_the_packaged_plugin():
    marketplace = json.loads(MARKETPLACE.read_text())
    manifest = json.loads(CLAUDE_MANIFEST.read_text())

    assert marketplace["name"] == "better-colab"
    assert marketplace["owner"]["name"] == "Cameron Badman"
    assert marketplace["description"]
    assert len(marketplace["plugins"]) == 1
    entry = marketplace["plugins"][0]
    assert entry["name"] == "better-colab"
    assert entry["source"] == "./plugins/better-colab-claude-code"
    assert entry["version"] == manifest["version"]
    assert "unofficial" in entry["description"].lower()


@pytest.mark.skipif(shutil.which("claude") is None, reason="claude CLI not installed")
def test_claude_code_validator_accepts_plugin_and_marketplace():
    for target in (str(CLAUDE_PLUGIN), "."):
        result = subprocess.run(
            ["claude", "plugin", "validate", target],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "Validation passed" in result.stdout


def test_plugin_packager_checks_and_builds_reproducible_archives(tmp_path):
    _run_packager("check")
    first = _run_packager("build", "--out-dir", str(tmp_path)).stdout.split()
    archives = [Path(line) for line in first]
    assert {path.name for path in archives} == {
        "better-colab-plugin-0.1.0.zip",
        "better-colab-plugin-claude-code-0.1.0.zip",
    }
    hashes = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in archives}

    second = _run_packager("build", "--out-dir", str(tmp_path)).stdout.split()
    assert [Path(line) for line in second] == archives
    for path, digest in hashes.items():
        assert hashlib.sha256(path.read_bytes()).hexdigest() == digest

    with zipfile.ZipFile(tmp_path / "better-colab-plugin-0.1.0.zip") as package:
        assert set(package.namelist()) == {
            "better-colab/.codex-plugin/plugin.json",
            "better-colab/LICENSE",
            "better-colab/skills/better-colab/SKILL.md",
            "better-colab/skills/better-colab/agents/openai.yaml",
        }
        archived_manifest = json.loads(
            package.read("better-colab/.codex-plugin/plugin.json")
        )
    assert archived_manifest["version"] == "0.1.0"

    with zipfile.ZipFile(
        tmp_path / "better-colab-plugin-claude-code-0.1.0.zip"
    ) as package:
        assert set(package.namelist()) == {
            "better-colab/.claude-plugin/plugin.json",
            "better-colab/LICENSE",
            "better-colab/skills/better-colab/SKILL.md",
        }
        assert package.read("better-colab/skills/better-colab/SKILL.md") == (
            CANONICAL_SKILL.read_bytes()
        )


def test_plugin_packager_rejects_a_drifted_copy(tmp_path):
    copy = CLAUDE_PLUGIN / "skills" / "better-colab" / "SKILL.md"
    original = copy.read_bytes()
    try:
        copy.write_bytes(original + b"\n# drift\n")
        result = subprocess.run(
            [sys.executable, str(PACKAGER), "check"],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
    finally:
        copy.write_bytes(original)
    assert result.returncode == 1
    assert "differs from .agents/skills/better-colab/SKILL.md" in result.stderr


def test_ci_checks_plugin_copies_and_release_tag_versions():
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    release = (ROOT / ".github" / "workflows" / "release.yml").read_text()

    assert "tools/package_plugin.py check" in ci
    assert "tools/package_plugin.py build" in release
    assert "plugins/better-colab/.codex-plugin/plugin.json" in release
    assert "plugins/better-colab-claude-code/.claude-plugin/plugin.json" in release
    assert "github.ref_name" in release
    assert "better-colab-plugin-*.zip" in release
    assert not (ROOT / ".agents" / "plugins" / "marketplace.json").exists()


def test_plugin_docs_record_packaging_and_validation():
    content = DESIGN.read_text()
    claude = CLAUDE_DESIGN.read_text()
    testing = TESTING.read_text()

    assert "plugins/better-colab/.codex-plugin/plugin.json" in content
    assert "tools/package_plugin.py" in content
    assert "plugins/better-colab-claude-code/.claude-plugin/plugin.json" in claude
    assert ".claude-plugin/marketplace.json" in claude
    assert "/plugin marketplace add CameronBadman/better-google-colab-cli" in claude
    assert "integration/repro_plugin_install/test.sh" in testing
    assert "temporary marketplace fixture" in testing
    assert "No marketplace entry" in testing
    assert "claude plugin validate" in testing
