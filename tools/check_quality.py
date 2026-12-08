#!/usr/bin/env python3
"""Run repository static analysis, coverage, and packaging quality gates.

Executes the configured quality gates in sequence:

1. ``ruff check .``
2. ``mypy src/``
3. ``pytest tests/ --cov --cov-report=term-missing --cov-report=xml:coverage.xml``
4. ``python tools/package_plugin.py check``

When invoking ``pytest`` on Linux, ``TMPDIR`` is shortened to ``/tmp`` if the
inherited temp directory path exceeds the safe length for ``AF_UNIX`` sockets.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import sys
import time


ROOT = Path(__file__).resolve().parents[1]
MAX_UNIX_TMPDIR_LEN = 40
SHORT_TMPDIR = "/tmp"  # noqa: S108


@dataclass(frozen=True)
class GateSpec:
    name: str
    command: tuple[str, ...]
    needs_short_tmpdir: bool = False


@dataclass(frozen=True)
class GateResult:
    name: str
    command: tuple[str, ...]
    status: str
    exit_code: int
    duration_seconds: float

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "command": list(self.command),
            "status": self.status,
            "exit_code": self.exit_code,
            "duration_seconds": round(self.duration_seconds, 3),
        }


def build_pytest_env(
    env: Mapping[str, str] | None = None,
    *,
    platform: str | None = None,
) -> dict[str, str]:
    """Return an environment dict safe for Linux AF_UNIX socket paths."""
    resolved = dict(os.environ if env is None else env)
    target_platform = sys.platform if platform is None else platform
    if target_platform.startswith("linux"):
        current_tmpdir = (
            resolved.get("TMPDIR")
            or resolved.get("TEMP")
            or resolved.get("TMP")
            or ""
        )
        if len(current_tmpdir) > MAX_UNIX_TMPDIR_LEN:
            resolved["TMPDIR"] = SHORT_TMPDIR
    return resolved


def build_gates(
    *,
    ruff: bool = True,
    mypy: bool = True,
    coverage: bool = True,
    plugin: bool = True,
    python_executable: str | None = None,
) -> list[GateSpec]:
    """Build the ordered list of enabled quality gates."""
    python = python_executable or sys.executable
    gates: list[GateSpec] = []
    if ruff:
        gates.append(GateSpec(name="ruff", command=(python, "-m", "ruff", "check", ".")))
    if mypy:
        gates.append(GateSpec(name="mypy", command=(python, "-m", "mypy", "src/")))
    if coverage:
        gates.append(
            GateSpec(
                name="coverage",
                command=(
                    python,
                    "-m",
                    "pytest",
                    "tests/",
                    "--cov",
                    "--cov-report=term-missing",
                    "--cov-report=xml:coverage.xml",
                ),
                needs_short_tmpdir=True,
            )
        )
    if plugin:
        gates.append(
            GateSpec(
                name="plugin",
                command=(python, str(ROOT / "tools" / "package_plugin.py"), "check"),
            )
        )
    return gates


def run_gate(
    gate: GateSpec,
    *,
    capture_output: bool = False,
    cwd: Path = ROOT,
    env: Mapping[str, str] | None = None,
) -> GateResult:
    """Execute a single quality gate and measure its exit code and duration."""
    run_env = (
        build_pytest_env(env)
        if gate.needs_short_tmpdir
        else dict(os.environ if env is None else env)
    )
    started = time.monotonic()
    completed = subprocess.run(
        gate.command,
        cwd=cwd,
        env=run_env,
        capture_output=capture_output,
        text=True,
        check=False,
    )
    duration = time.monotonic() - started
    status = "passed" if completed.returncode == 0 else "failed"
    return GateResult(
        name=gate.name,
        command=gate.command,
        status=status,
        exit_code=completed.returncode,
        duration_seconds=duration,
    )


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--ruff",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Run ruff lint checks (default: enabled)",
    )
    parser.add_argument(
        "--mypy",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Run mypy static type checks (default: enabled)",
    )
    parser.add_argument(
        "--coverage",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Run pytest with coverage checks (default: enabled)",
    )
    parser.add_argument(
        "--plugin",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Run plugin packaging synchronization check (default: enabled)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit a structured JSON summary of all gates",
    )
    return parser.parse_args(argv)


def run_all(
    args: argparse.Namespace,
    *,
    cwd: Path = ROOT,
    env: Mapping[str, str] | None = None,
) -> tuple[int, dict[str, object]]:
    gates = build_gates(
        ruff=args.ruff,
        mypy=args.mypy,
        coverage=args.coverage,
        plugin=args.plugin,
    )
    results: list[GateResult] = []
    total_start = time.monotonic()
    for gate in gates:
        if not args.json_output:
            print(f"==> [{gate.name}] {' '.join(gate.command)}", flush=True)
        result = run_gate(
            gate,
            capture_output=args.json_output,
            cwd=cwd,
            env=env,
        )
        results.append(result)
        if not args.json_output:
            print(
                f"<== [{gate.name}] {result.status} "
                f"(exit={result.exit_code}, {result.duration_seconds:.2f}s)",
                flush=True,
            )

    total_duration = time.monotonic() - total_start
    all_passed = all(result.exit_code == 0 for result in results)
    summary: dict[str, object] = {
        "ok": all_passed,
        "gates": [result.to_dict() for result in results],
        "total_duration_seconds": round(total_duration, 3),
    }
    return (0 if all_passed else 1), summary


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    exit_code, summary = run_all(args)
    if args.json_output:
        print(json.dumps(summary, indent=2))
    else:
        overall = "PASSED" if summary["ok"] else "FAILED"
        print(f"Quality gates {overall} in {summary['total_duration_seconds']}s")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
