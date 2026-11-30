# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Auto-update subsystem.

Owns version detection, the PyPI-style update probe, the on-disk
``latest_version`` cache, and the upgrade-banner UX. The CLI's global
callback (``cli.py``) calls ``check_for_updates`` once per day and
``maybe_show_cached_banner`` on every other invocation; the
``colab update`` Typer command (``commands/utility.py``) delegates to
``check_for_updates``.
"""

import json
import logging
import platform
import subprocess
import sys
import urllib.request
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version as installed_version
from typing import Optional

import typer
from packaging.version import InvalidVersion, Version

from colab_cli.common import state
from colab_cli.state import Settings

# PyPI distribution name (different from the importable package name `colab`).
PYPI_PACKAGE_NAME = "google-colab-cli"

logger = logging.getLogger(__name__)


def is_self_install_supported() -> bool:
    """Return True if self-install (--install) is supported on the current platform."""
    return platform.system() in ("Linux", "Darwin")


def get_app_version() -> str:
    """Return the installed package version, falling back to the git short hash."""
    try:
        return installed_version(PYPI_PACKAGE_NAME)
    except (PackageNotFoundError, InvalidVersion):
        pass

    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            stderr=subprocess.DEVNULL,
            encoding="utf-8",
        ).strip()
    except Exception:
        return "unknown"


def _parse_stable_version(version: object) -> Optional[Version]:
    """Parse ``version`` as a stable public PEP 440 release, or return None.

    Rejects prereleases (a/b/rc/c/pre/preview), dev releases, local versions,
    and unparseable strings so callers can never propose or cache them.
    """
    if not isinstance(version, str):
        return None
    try:
        parsed = Version(version)
    except InvalidVersion:
        return None
    if parsed.is_prerelease or parsed.is_devrelease or parsed.local is not None:
        return None
    return parsed


def _is_not_yanked(files: object) -> bool:
    if not isinstance(files, list) or not files:
        return False
    return any(isinstance(f, dict) and not f.get("yanked", False) for f in files)


def _parse_version(payload: Optional[dict]) -> Optional[str]:
    """Return the latest stable, non-yanked PEP 440 version from a PyPI payload."""
    if not isinstance(payload, dict):
        return None

    if "releases" in payload and payload["releases"] is not None:
        releases = payload["releases"]
        if not isinstance(releases, dict):
            return None
        stable = [
            parsed
            for version_str, files in releases.items()
            if (parsed := _parse_stable_version(version_str)) is not None
            and _is_not_yanked(files)
        ]
        return str(max(stable)) if stable else None

    info = payload.get("info")
    if not isinstance(info, dict) or info.get("yanked", False):
        return None
    parsed = _parse_stable_version(info.get("version"))
    return str(parsed) if parsed is not None else None


def _fetch_pypi(url: str, quiet: bool) -> Optional[dict]:
    """Fetches and parses the PyPI-style JSON document at ``url``."""
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            return json.loads(response.read().decode("utf-8"))
    except Exception as e:
        if not quiet:
            typer.echo(f"[colab] Warning: Failed to fetch update info: {e}")
        return None


def _is_newer(candidate: Optional[str], current: str) -> bool:
    """True when ``candidate`` is a stable PEP 440 release strictly newer than ``current``."""
    cand_v = _parse_stable_version(candidate)
    if cand_v is None or not isinstance(current, str):
        return False
    try:
        curr_v = Version(current)
    except InvalidVersion:
        return False
    return cand_v > curr_v


def announce_upgrade(
    latest: str,
    current: str,
    install_cmd: str,
    *,
    show_disable_hint: bool = False,
) -> None:
    """Print the upgrade banner.

    ``show_disable_hint`` controls whether the trailing line that explains
    how to silence the auto-check is included. It is only added when the
    banner is shown unsolicited (the daily background fetch and the cached
    banner on subsequent invocations); explicit ``colab update`` calls
    omit it because the user already opted in to seeing the result.
    """
    typer.echo(
        f"\n[colab] A new version of Colab CLI is available: {latest} (current: {current})"
    )
    if is_self_install_supported() and ("pip" in install_cmd or "uv" in install_cmd):
        typer.echo("[colab] You can run 'colab update --install' to upgrade in place.")
    typer.echo(f"[colab] Run '{install_cmd}' to update.")
    if show_disable_hint:
        typer.echo(
            "[colab] To silence this check, set "
            '"enable_update_check": false in '
            "~/.config/colab-cli/settings.json"
        )
    typer.echo("")


def _get_install_command() -> str:
    """Return the recommended installation command based on the environment."""
    if is_self_install_supported() and "/uv/tools/" in (sys.executable or ""):
        return f"uv tool install -U {PYPI_PACKAGE_NAME}"
    return f"pip install --upgrade {PYPI_PACKAGE_NAME}"


def check_for_updates(quiet: bool = False) -> Optional[str]:
    """Check PyPI for updates and print a message if a new stable version is available.

    Returns the latest stable version observed from PyPI, or None if the check
    failed or no stable version was found. The disable-hint is appended to the
    banner only when ``quiet`` is True (the daily background fetch); explicit
    ``colab update`` invocations (``quiet=False``) omit it because the user
    asked for the check.
    """
    try:
        settings = state.settings_store.load()
        current = get_app_version()
        pypi = _fetch_pypi(settings.update_url, quiet)
        pypi_v = _parse_version(pypi)

        if _is_newer(pypi_v, current):
            announce_upgrade(
                pypi_v,
                current,
                _get_install_command(),
                show_disable_hint=quiet,
            )
        elif not quiet:
            suffix = f", latest: {pypi_v}" if pypi_v else ""
            typer.echo(f"[colab] Colab CLI is up to date (version: {current}{suffix}).")

        cached_v = _parse_stable_version(settings.latest_version)
        settings.latest_version = str(cached_v) if cached_v is not None else None
        if pypi_v is not None and (
            cached_v is None or _is_newer(pypi_v, str(cached_v))
        ):
            settings.latest_version = pypi_v

        settings.last_check = datetime.now(timezone.utc)
        try:
            state.settings_store.save(settings)
        except Exception:
            logger.debug("Failed to persist update check settings", exc_info=True)
        return pypi_v

    except Exception as e:
        if not quiet:
            typer.echo(f"[colab] Failed to check for updates: {e}")
        return None


def _is_throttled(settings: Settings, *, now: Optional[datetime] = None) -> bool:
    """True if the once-per-day fetch should be skipped."""
    if settings.last_check is None:
        return False
    now = now or datetime.now(timezone.utc)
    return (now - settings.last_check).days < 1


def maybe_show_cached_banner(settings: Settings) -> None:
    """Print the cached upgrade banner if the cache reports a newer version.

    Called from the global CLI callback when the daily fetch is throttled.
    The banner uses a generic ``colab update`` install hint because the
    cache does not record which source supplied the version; the disable
    hint is shown because this is unsolicited output.
    """
    cached = _parse_stable_version(settings.latest_version)
    if cached is None:
        return
    latest = str(cached)
    current = get_app_version()
    if not _is_newer(latest, current):
        return
    announce_upgrade(
        latest,
        current,
        "colab update",
        show_disable_hint=True,
    )


def run_background_check() -> None:
    """Entry point for the global CLI callback.

    Performs either the daily fetch (which writes the cache) or, if
    throttled, surfaces the cached banner. Honors the
    ``enable_update_check`` master switch.
    """
    settings = state.settings_store.load()
    if not settings.enable_update_check:
        return
    if _is_throttled(settings):
        maybe_show_cached_banner(settings)
    else:
        check_for_updates(quiet=True)


def self_install() -> None:
    """Upgrade the CLI in place, detecting uv vs pip."""

    # If the executable path contains "/uv/", we assume it was installed via
    # `uv tool install` and use `uv` to upgrade it.
    if "/uv/tools/" in sys.executable:
        cmd = ["uv", "tool", "install", "-U", PYPI_PACKAGE_NAME]
    else:
        cmd = [sys.executable, "-m", "pip", "install", "-U", PYPI_PACKAGE_NAME]

    typer.echo(f"[colab] Running: {' '.join(cmd)}")
    result = subprocess.run(cmd)
    if result.returncode != 0:
        raise typer.Exit(code=result.returncode)
