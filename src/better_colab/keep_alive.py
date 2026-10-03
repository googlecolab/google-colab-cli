"""Detached RPC scheduling keep-alive process for Better Colab sessions."""

from __future__ import annotations

import argparse
import signal
import threading
from pathlib import Path

from better_colab.controller_client import ControllerClient
from better_colab.storage import ProfileSpec, StatePaths


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="better-colab-keep-alive")
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--runtime-dir", required=True)
    parser.add_argument("--config", required=True)
    parser.add_argument("--auth", choices=("oauth2", "adc"), required=True)
    parser.add_argument("--oauth-config", required=True)
    parser.add_argument("--session", required=True)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--generation", required=True)
    parser.add_argument("--interval", type=float, default=60)
    return parser.parse_args(argv)


def run(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    paths = StatePaths(
        state_dir=Path(args.state_dir),
        runtime_dir=Path(args.runtime_dir),
    )
    profile = ProfileSpec.from_values(
        config_path=args.config,
        auth_provider=args.auth,
        oauth_config_path=args.oauth_config,
    )
    stop = threading.Event()
    for signal_name in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signal_name, lambda *_args: stop.set())
    client = ControllerClient(paths=paths)
    failures = 0
    while not stop.is_set():
        try:
            params = client._profile_params(profile)
            params.update(
                name=args.session, endpoint=args.endpoint, generation=args.generation
            )
            # Intentionally no autostart or SQLite fallback.
            result = client.request("session.keep_alive", params, timeout=20)
            if not result["continue"]:
                return 0
            failures = 0
        except Exception:
            failures += 1
            if failures >= 3:
                return 1
        stop.wait(max(1, args.interval))
    return 0


def main() -> None:
    raise SystemExit(run())


if __name__ == "__main__":
    main()
