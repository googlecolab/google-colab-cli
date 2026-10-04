#!/usr/bin/env bash
set -euo pipefail
uv run python integration/repro_controller_storage/stress.py
uv run python integration/repro_controller_storage/live.py
