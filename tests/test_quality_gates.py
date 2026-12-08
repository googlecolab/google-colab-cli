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

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tomllib
from types import ModuleType


ROOT = Path(__file__).parents[1]
PYPROJECT = ROOT / "pyproject.toml"
CI_WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
QUALITY_SCRIPT = ROOT / "tools" / "check_quality.py"


def _load_quality_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_quality", QUALITY_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_pyproject_defines_static_analysis_and_coverage_gates():
    data = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    tool = data["tool"]

    pytest_cfg = tool["pytest"]["ini_options"]
    assert pytest_cfg["testpaths"] == ["tests"]
    assert "--strict-markers" in pytest_cfg["addopts"]
    assert "--strict-config" in pytest_cfg["addopts"]

    cov_run = tool["coverage"]["run"]
    assert "src/better_colab" in cov_run["source"]
    assert "src/colab_cli" in cov_run["source"]
    assert cov_run["branch"] is True

    cov_report = tool["coverage"]["report"]
    assert isinstance(cov_report["fail_under"], (int, float))
    assert cov_report["fail_under"] > 0
    assert cov_report["show_missing"] is True

    mypy_cfg = tool["mypy"]
    assert mypy_cfg["python_version"] == "3.12"
    assert mypy_cfg["mypy_path"] == "src"
    assert mypy_cfg["check_untyped_defs"] is True
    assert mypy_cfg["warn_unused_ignores"] is True
    assert mypy_cfg["warn_redundant_casts"] is True

    ruff_cfg = tool["ruff"]
    assert ruff_cfg["target-version"] == "py312"
    ruff_lint = ruff_cfg["lint"]
    for code in ("E", "F", "W", "B", "UP", "S", "C4", "SIM"):
        assert code in ruff_lint["select"]
    assert "tests/*" in ruff_lint["per-file-ignores"]

    dev_deps = data["dependency-groups"]["dev"]
    assert any(dep.startswith("mypy") for dep in dev_deps)
    assert any(dep.startswith("types-requests") for dep in dev_deps)


def test_ci_workflow_enforces_coverage_mypy_ruff_and_packaging():
    workflow = CI_WORKFLOW.read_text(encoding="utf-8")

    assert "uv run pytest tests/ --cov" in workflow
    assert "--cov-report=xml" in workflow
    assert "uv run ruff check ." in workflow
    assert "uv run mypy src/" in workflow
    assert "uv run python tools/package_plugin.py check" in workflow
    assert "uv build --out-dir dist" in workflow
    assert "uv build compat --out-dir compat-dist" in workflow


def test_check_quality_flag_parsing():
    quality = _load_quality_module()

    defaults = quality.parse_args([])
    assert defaults.ruff is True
    assert defaults.mypy is True
    assert defaults.coverage is True
    assert defaults.plugin is True
    assert defaults.json_output is False

    disabled = quality.parse_args(
        ["--no-ruff", "--no-mypy", "--no-coverage", "--no-plugin", "--json"]
    )
    assert disabled.ruff is False
    assert disabled.mypy is False
    assert disabled.coverage is False
    assert disabled.plugin is False
    assert disabled.json_output is True

    gates = quality.build_gates(
        ruff=True, mypy=False, coverage=True, plugin=False, python_executable="/py"
    )
    assert [gate.name for gate in gates] == ["ruff", "coverage"]
    assert gates[0].command == ("/py", "-m", "ruff", "check", ".")
    assert gates[1].needs_short_tmpdir is True
    assert "--cov" in gates[1].command
    assert "--cov-report=xml:coverage.xml" in gates[1].command


def test_check_quality_shortens_long_tmpdir_on_linux_for_af_unix():
    quality = _load_quality_module()
    long_dir = "/tmp/" + "very_long_nested_directory_" * 3

    shortened = quality.build_pytest_env({"TMPDIR": long_dir}, platform="linux")
    assert shortened["TMPDIR"] == "/tmp"

    short_dir = "/tmp/short"
    preserved = quality.build_pytest_env({"TMPDIR": short_dir}, platform="linux")
    assert preserved["TMPDIR"] == short_dir

    non_linux = quality.build_pytest_env({"TMPDIR": long_dir}, platform="darwin")
    assert non_linux["TMPDIR"] == long_dir


def test_check_quality_json_output_success_and_failure(mocker, capsys):
    quality = _load_quality_module()
    captured_envs: list[dict[str, str]] = []

    def fake_run(cmd, *, cwd, env, capture_output, text, check):
        assert cwd == quality.ROOT
        assert capture_output is True
        assert text is True
        assert check is False
        captured_envs.append(env)
        returncode = 1 if "mypy" in cmd else 0
        return subprocess.CompletedProcess(cmd, returncode=returncode, stdout="", stderr="")

    mocker.patch.object(quality.subprocess, "run", side_effect=fake_run)
    mocker.patch.dict(
        quality.os.environ,
        {"TMPDIR": "/tmp/" + "x" * 60},
        clear=False,
    )

    rc = quality.main(["--json"])
    assert rc == 1

    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert isinstance(payload["total_duration_seconds"], (int, float))
    assert [gate["name"] for gate in payload["gates"]] == [
        "ruff",
        "mypy",
        "coverage",
        "plugin",
    ]
    by_name = {gate["name"]: gate for gate in payload["gates"]}
    assert by_name["ruff"]["status"] == "passed"
    assert by_name["ruff"]["exit_code"] == 0
    assert by_name["mypy"]["status"] == "failed"
    assert by_name["mypy"]["exit_code"] == 1
    assert by_name["coverage"]["status"] == "passed"
    assert by_name["plugin"]["status"] == "passed"
    # Verify pytest gate received shortened TMPDIR when inherited TMPDIR was > 40 chars
    if sys.platform.startswith("linux"):
        assert captured_envs[2]["TMPDIR"] == "/tmp"

    # Also verify all-pass exit code 0 when failing gate is skipped
    rc_pass = quality.main(["--no-mypy", "--json"])
    assert rc_pass == 0
    pass_payload = json.loads(capsys.readouterr().out)
    assert pass_payload["ok"] is True
    assert [gate["name"] for gate in pass_payload["gates"]] == [
        "ruff",
        "coverage",
        "plugin",
    ]
