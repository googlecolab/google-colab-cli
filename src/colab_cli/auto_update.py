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

"""Auto-update and standalone notices subsystem.

Owns version detection, the PyPI-style update probe, standalone version-gated
notices fetched from a movable GitHub tag (`notices_url`), the on-disk
`Settings` cache, and the upgrade / notice banners. The CLI's global callback
(`cli.py`) calls `check_for_updates` once per day and
`maybe_show_cached_banner` on every other invocation; the `colab update` Typer
command (`commands/utility.py`) delegates to `check_for_updates`.
"""

import json
import logging
import platform
import re
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version as installed_version
from typing import Optional

import typer
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from colab_cli.common import state
from colab_cli.state import Settings, UpdateNotice

PYPI_PACKAGE_NAME = "google-colab-cli"
MAX_NOTICES = 3
MAX_NOTICE_LENGTH = 500
_DISABLE_HINT = (
    '[colab] To silence this check, set "enable_update_check": false in '
    "~/.config/colab-cli/settings.json"
)
_ANSI_ESCAPE_RE = re.compile(
    r"\x1b(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))"
)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")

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
    logger.debug("Request: GET %s", url)
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            payload = json.loads(response.read().decode("utf-8"))
            if isinstance(payload, dict):
                logger.debug("Response: %s", payload.get("info", {}).get("version"))
            return payload
    except Exception as e:
        logger.warning("Failed to fetch update info from %s: %s", url, e)
        if not quiet:
            typer.echo(f"[colab] Warning: Failed to fetch update info: {e}")
        return None


def _parse_notices(payload: object) -> Optional[list[UpdateNotice]]:
    """Parse a JSON array (or ``{"notices": [...]}`` object) into valid notices."""
    if isinstance(payload, dict):
        raw_items = payload.get("notices")
    elif isinstance(payload, list):
        raw_items = payload
    else:
        return None
    if not isinstance(raw_items, list):
        return None

    notices: list[UpdateNotice] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        try:
            notice = UpdateNotice.model_validate(item)
        except Exception:
            continue
        if notice.affects.strip() and notice.message.strip():
            notices.append(notice)
    return notices


def _fetch_notices(url: str, quiet: bool) -> Optional[list[UpdateNotice]]:
    """Fetch remote standalone notices from ``url``.

    HTTP 404 returns ``[]`` without warning so an absent or deleted ``notices``
    tag cleanly clears stale cached notices; transient errors return ``None``
    so the caller preserves its cached notices.
    """
    if not url:
        return []
    logger.debug("Request: GET %s", url)
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            payload = json.loads(response.read().decode("utf-8"))
        notices = _parse_notices(payload)
        logger.debug("Response: %s", notices)
        return notices
    except urllib.error.HTTPError as e:
        if e.code == 404:
            logger.debug("Response: %s %s", e.code, e.reason)
            return []
        logger.warning("Failed to fetch update notices from %s: %s", url, e)
        if not quiet:
            typer.echo(f"[colab] Warning: Failed to fetch update notices: {e}")
        return None
    except Exception as e:
        logger.warning("Failed to fetch update notices from %s: %s", url, e)
        if not quiet:
            typer.echo(f"[colab] Warning: Failed to fetch update notices: {e}")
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


def _sanitize_notice(text: str) -> str:
    cleaned = _ANSI_ESCAPE_RE.sub("", text)
    cleaned = _CONTROL_CHARS_RE.sub(" ", cleaned).strip()
    return cleaned[:MAX_NOTICE_LENGTH]


def matching_notices(notices: list[UpdateNotice], current: str) -> list[str]:
    """Return sanitized messages from ``notices`` whose PEP 440 specifier matches ``current``."""
    try:
        current_ver = Version(current)
    except InvalidVersion:
        return []

    matched: list[str] = []
    for notice in notices:
        spec_text = notice.affects.strip()
        if not spec_text:
            continue
        try:
            spec = SpecifierSet(spec_text)
        except InvalidSpecifier:
            continue
        if not spec.contains(current_ver, prereleases=True):
            continue
        msg = _sanitize_notice(notice.message)
        if msg and msg not in matched:
            matched.append(msg)
        if len(matched) >= MAX_NOTICES:
            break
    return matched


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
        typer.echo(_DISABLE_HINT)
    typer.echo("")


def announce_notices(
    messages: list[str],
    *,
    show_disable_hint: bool = False,
) -> None:
    """Print standalone notices matching the installed CLI version."""
    if not messages:
        return
    typer.echo(f"\n[colab] Notice: {messages[0]}")
    for msg in messages[1:]:
        typer.echo(f"[colab] Notice: {msg}")
    if show_disable_hint:
        typer.echo(_DISABLE_HINT)
    typer.echo("")


def _is_uv_tool_install() -> bool:
    """Return True if sys.executable is inside a uv tools directory."""
    return "/uv/tools/" in (sys.executable or "").replace("\\", "/").lower()


def _get_install_command() -> str:
    """Return the recommended installation command based on the environment."""
    if _is_uv_tool_install():
        return f"uv tool install -U {PYPI_PACKAGE_NAME}"
    return f"pip install --upgrade {PYPI_PACKAGE_NAME}"


def check_for_updates(quiet: bool = False) -> Optional[str]:
    """Check PyPI and standalone notices, printing applicable banners and caching state.

    Returns the latest stable version observed from PyPI, or None if the check
    failed or no stable version was found. The disable-hint is appended only
    when ``quiet`` is True (the daily background fetch); explicit ``colab update``
    invocations (``quiet=False``) omit it because the user asked for the check.
    """
    try:
        settings = state.settings_store.load()
        current = get_app_version()
        pypi = _fetch_pypi(settings.update_url, quiet)
        pypi_v = _parse_version(pypi)
        fetched_notices = _fetch_notices(settings.notices_url, quiet)
        if fetched_notices is not None:
            settings.update_notices = fetched_notices

        has_upgrade = _is_newer(pypi_v, current)
        matched = matching_notices(settings.update_notices, current)

        if has_upgrade:
            announce_upgrade(
                pypi_v,
                current,
                _get_install_command(),
                show_disable_hint=quiet and not matched,
            )
        elif not quiet:
            suffix = f", latest: {pypi_v}" if pypi_v else ""
            typer.echo(f"[colab] Colab CLI is up to date (version: {current}{suffix}).")

        if matched:
            announce_notices(matched, show_disable_hint=quiet)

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
        logger.warning("Failed to check for updates: %s", e)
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
    """Print cached upgrade and/or standalone notice banners when throttled.

    Called from the global CLI callback when the daily fetch is throttled.
    Both banners are evaluated independently so standalone notices still appear
    when the user is already on the latest PyPI version.
    """
    current = get_app_version()
    cached = _parse_stable_version(settings.latest_version)
    latest = str(cached) if cached is not None else None
    has_upgrade = latest is not None and _is_newer(latest, current)
    matched = matching_notices(settings.update_notices, current)
    if has_upgrade:
        announce_upgrade(
            latest,
            current,
            "colab update",
            show_disable_hint=not matched,
        )
    if matched:
        announce_notices(matched, show_disable_hint=True)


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

    if _is_uv_tool_install():
        cmd = ["uv", "tool", "install", "-U", PYPI_PACKAGE_NAME]
    else:
        cmd = [sys.executable, "-m", "pip", "install", "-U", PYPI_PACKAGE_NAME]

    typer.echo(f"[colab] Running: {' '.join(cmd)}")
    result = subprocess.run(cmd)
    if result.returncode != 0:
        raise typer.Exit(code=result.returncode)
