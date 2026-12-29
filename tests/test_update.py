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

import io
import json
import urllib.error
from datetime import datetime, timedelta, timezone

import pytest
from typer.testing import CliRunner

from colab_cli import auto_update
from colab_cli.cli import app
from colab_cli.state import Settings, UpdateNotice

runner = CliRunner()


# ---------- Shared fixtures ----------------------------------------------


@pytest.fixture
def fake_settings(mocker):
    """Return a builder that mocks the SettingsStore with caller-provided overrides.

    The mocked ``load()`` returns a fresh copy of the seeded ``Settings`` on
    each call, mirroring real on-disk reads. Mutations made by
    ``check_for_updates`` to the loaded copy are captured via
    ``SettingsStore.save`` (also mocked) and re-applied to the seed so that
    subsequent ``load()`` calls reflect them — matching the persistence
    behavior end-to-end.
    """

    def _build(**overrides):
        kwargs = {
            "update_url": "https://test.url",
            "notices_url": "https://notices.url",
            "last_check": None,
            **overrides,
        }
        # Wrap the live object in a list so the inner closures can rebind it
        # while still letting tests read the latest state via ``current[0]``.
        current = [Settings(**kwargs)]

        def _load():
            return current[0].model_copy()

        def _save(updated):
            current[0] = updated.model_copy()

        mocker.patch("colab_cli.state.SettingsStore.load", side_effect=_load)
        mocker.patch("colab_cli.state.SettingsStore.save", side_effect=_save)

        # Expose a `.current` accessor returning the latest persisted state.
        # The returned proxy supports attribute access for convenience.
        class _Proxy:
            def __getattr__(self, name):
                return getattr(current[0], name)

        return _Proxy()

    return _build


@pytest.fixture
def mock_pypi(mocker):
    """Stub ``urllib.request.urlopen`` to return ``payload`` (or raise ``error``)."""

    def _mock(payload=None, *, error=None):
        if error is not None:
            mocker.patch("urllib.request.urlopen", side_effect=error)
            return
        m = mocker.patch("urllib.request.urlopen")
        m.return_value.__enter__.return_value.read.return_value = json.dumps(
            payload
        ).encode("utf-8")

    return _mock


@pytest.fixture
def app_version(mocker):
    """Pin the locally-installed CLI version to the requested value."""

    def _set(v):
        mocker.patch("colab_cli.auto_update.get_app_version", return_value=v)

    return _set


# ---------- PyPI source --------------------------------------------------


@pytest.mark.parametrize(
    "current, pypi_version, expected_message",
    [
        # Same version: up-to-date with latest = current.
        ("1.0.0", "1.0.0", "up to date (version: 1.0.0, latest: 1.0.0)"),
        # PyPI is older than installed: still up-to-date, latest reflects PyPI.
        ("1.1.0", "1.0.0", "up to date (version: 1.1.0, latest: 1.0.0)"),
    ],
)
def test_pypi_no_upgrade(
    app_version, fake_settings, mock_pypi, current, pypi_version, expected_message
):
    app_version(current)
    mock_pypi({"info": {"version": pypi_version}})
    fake_settings()

    result = runner.invoke(app, ["update"])
    assert result.exit_code == 0
    assert expected_message in result.output


def test_pypi_upgrade_uses_pip_hint(mocker, app_version, fake_settings, mock_pypi):
    app_version("1.0.0")
    mock_pypi({"info": {"version": "1.1.0"}})
    fake_settings()
    mocker.patch("sys.executable", "/usr/bin/python")
    mocker.patch("colab_cli.auto_update.platform.system", return_value="Linux")

    result = runner.invoke(app, ["update"])
    assert result.exit_code == 0
    assert "available: 1.1.0 (current: 1.0.0)" in result.output
    assert "You can run 'colab update --install' to upgrade in place." in result.output
    assert "Run 'pip install --upgrade google-colab-cli' to update." in result.output

    idx_install = result.output.find(
        "You can run 'colab update --install' to upgrade in place."
    )
    idx_pip = result.output.find(
        "Run 'pip install --upgrade google-colab-cli' to update."
    )
    assert idx_install < idx_pip


def test_pypi_upgrade_uses_uv_hint(mocker, app_version, fake_settings, mock_pypi):
    app_version("1.0.0")
    mock_pypi({"info": {"version": "1.1.0"}})
    fake_settings()
    mocker.patch(
        "sys.executable", "/home/user/.local/share/uv/tools/google-colab-cli/bin/python"
    )
    mocker.patch("colab_cli.auto_update.platform.system", return_value="Linux")

    result = runner.invoke(app, ["update"])
    assert result.exit_code == 0
    assert "available: 1.1.0 (current: 1.0.0)" in result.output
    assert "You can run 'colab update --install' to upgrade in place." in result.output
    assert "Run 'uv tool install -U google-colab-cli' to update." in result.output

    idx_install = result.output.find(
        "You can run 'colab update --install' to upgrade in place."
    )
    idx_uv = result.output.find("Run 'uv tool install -U google-colab-cli' to update.")
    assert idx_install < idx_uv


def test_pypi_upgrade_uses_pip_hint_macos(
    mocker, app_version, fake_settings, mock_pypi
):
    app_version("1.0.0")
    mock_pypi({"info": {"version": "1.1.0"}})
    fake_settings()
    mocker.patch("sys.executable", "/usr/bin/python")
    mocker.patch("colab_cli.auto_update.platform.system", return_value="Darwin")

    result = runner.invoke(app, ["update"])
    assert result.exit_code == 0
    assert "available: 1.1.0 (current: 1.0.0)" in result.output
    assert "You can run 'colab update --install' to upgrade in place." in result.output
    assert "Run 'pip install --upgrade google-colab-cli' to update." in result.output

    idx_install = result.output.find(
        "You can run 'colab update --install' to upgrade in place."
    )
    idx_pip = result.output.find(
        "Run 'pip install --upgrade google-colab-cli' to update."
    )
    assert idx_install < idx_pip


def test_pypi_upgrade_uses_pip_hint_windows(
    mocker, app_version, fake_settings, mock_pypi
):
    app_version("1.0.0")
    mock_pypi({"info": {"version": "1.1.0"}})
    fake_settings()
    mocker.patch("sys.executable", "/usr/bin/python")
    mocker.patch("colab_cli.auto_update.platform.system", return_value="Windows")

    result = runner.invoke(app, ["update"])
    assert result.exit_code == 0
    assert "available: 1.1.0 (current: 1.0.0)" in result.output
    assert (
        "You can run 'colab update --install' to upgrade in place." not in result.output
    )
    assert "Run 'pip install --upgrade google-colab-cli' to update." in result.output


def test_pypi_upgrade_uses_uv_hint_windows(
    mocker, app_version, fake_settings, mock_pypi
):
    app_version("1.0.0")
    mock_pypi({"info": {"version": "1.1.0"}})
    fake_settings()
    mocker.patch(
        "sys.executable",
        r"C:\Users\user\AppData\Roaming\uv\tools\google-colab-cli\Scripts\python.exe",
    )
    mocker.patch("colab_cli.auto_update.platform.system", return_value="Windows")

    result = runner.invoke(app, ["update"])
    assert result.exit_code == 0
    assert (
        "You can run 'colab update --install' to upgrade in place." not in result.output
    )
    assert "Run 'uv tool install -U google-colab-cli' to update." in result.output


def test_explicit_update_omits_disable_hint(app_version, fake_settings, mock_pypi):
    """`colab update` is explicit user opt-in; the 'how to silence' line
    should NOT appear (it would be condescending after the user just asked)."""
    app_version("1.0.0")
    mock_pypi({"info": {"version": "1.1.0"}})
    fake_settings()

    result = runner.invoke(app, ["update"])
    assert result.exit_code == 0
    assert "available: 1.1.0" in result.output
    assert "To silence this check" not in result.output
    assert "enable_update_check" not in result.output


def test_background_check_includes_disable_hint(app_version, fake_settings, mock_pypi):
    """The daily background fetch (triggered by any non-quiet command)
    DOES include the 'how to silence' line so users have an obvious opt-out."""
    app_version("1.0.0")
    mock_pypi({"info": {"version": "1.1.0"}})
    fake_settings(last_check=datetime.now(timezone.utc) - timedelta(days=2))

    result = runner.invoke(app, ["sessions"])
    assert result.exit_code == 0
    assert "available: 1.1.0" in result.output
    assert "To silence this check" in result.output
    assert '"enable_update_check": false' in result.output


def test_cached_banner_includes_disable_hint(mocker, app_version, fake_settings):
    """The cached banner shown between fetches is unsolicited; include the hint."""
    app_version("1.0.0")
    fake_settings(
        last_check=datetime.now(timezone.utc) - timedelta(hours=1),
        latest_version="1.2.0",
    )
    mocker.patch("colab_cli.auto_update.check_for_updates")

    result = runner.invoke(app, ["sessions"])
    assert result.exit_code == 0
    assert "available: 1.2.0" in result.output
    assert "To silence this check" in result.output


# ---------- Resilience --------------------------------------------------


def test_pypi_fetch_failure_omits_latest(app_version, fake_settings, mock_pypi):
    app_version("1.0.0")
    mock_pypi(error=OSError("network down"))
    fake_settings()

    result = runner.invoke(app, ["update"])
    assert result.exit_code == 0
    assert "Colab CLI is up to date (version: 1.0.0)" in result.output
    assert "latest:" not in result.output


# ---------- Auto-update wiring ------------------------------------------


def test_auto_update_runs_when_stale(app_version, fake_settings, mock_pypi):
    app_version("1.0.0")
    mock_pypi({"info": {"version": "1.1.0"}})
    fake_settings(last_check=datetime.now(timezone.utc) - timedelta(days=2))

    result = runner.invoke(app, ["sessions"])
    assert result.exit_code == 0
    assert "available: 1.1.0 (current: 1.0.0)" in result.output


def test_auto_update_skips_when_recent(mocker, fake_settings):
    fake_settings(last_check=datetime.now(timezone.utc) - timedelta(hours=1))
    mock_check = mocker.patch("colab_cli.auto_update.check_for_updates")

    runner.invoke(app, ["sessions"])
    assert mock_check.call_count == 0


def test_auto_update_runs_on_first_invocation(mocker, app_version, fake_settings):
    app_version("1.0.0")
    fake_settings()  # last_check=None
    mock_check = mocker.patch("colab_cli.auto_update.check_for_updates")

    result = runner.invoke(app, ["sessions"])
    assert result.exit_code == 0
    assert mock_check.call_count == 1


# ---------- `latest_version` cache --------------------------------------


def test_settings_default_latest_version_is_none():
    assert Settings().latest_version is None


def test_check_persists_latest_version_from_pypi(app_version, fake_settings, mock_pypi):
    app_version("1.0.0")
    mock_pypi({"info": {"version": "1.1.0"}})
    settings = fake_settings()

    result = runner.invoke(app, ["update"])
    assert result.exit_code == 0
    assert settings.latest_version == "1.1.0"


def test_check_preserves_latest_version_on_fetch_failure(
    app_version, fake_settings, mock_pypi
):
    """If the PyPI fetch fails, the cached `latest_version` must NOT be cleared."""
    app_version("1.0.0")
    mock_pypi(error=OSError("network down"))
    settings = fake_settings(latest_version="1.7.0")

    result = runner.invoke(app, ["update"])
    assert result.exit_code == 0
    assert settings.latest_version == "1.7.0"


def test_check_does_not_downgrade_latest_version(app_version, fake_settings, mock_pypi):
    """A subsequent fetch returning an older version must not overwrite the cache."""
    app_version("1.0.0")
    mock_pypi({"info": {"version": "1.1.0"}})
    settings = fake_settings(latest_version="2.0.0")

    result = runner.invoke(app, ["update"])
    assert result.exit_code == 0
    assert settings.latest_version == "2.0.0"


# ---------- Cached banner on every invocation ---------------------------


def test_cached_banner_shown_when_throttled(mocker, app_version, fake_settings):
    """When the daily fetch is skipped, a cached newer `latest_version` still
    triggers the upgrade banner — without re-fetching."""
    app_version("1.0.0")
    fake_settings(
        last_check=datetime.now(timezone.utc) - timedelta(hours=1),
        latest_version="1.2.0",
    )
    mock_check = mocker.patch("colab_cli.auto_update.check_for_updates")

    result = runner.invoke(app, ["sessions"])
    assert result.exit_code == 0
    assert mock_check.call_count == 0  # throttle still active
    assert "available: 1.2.0 (current: 1.0.0)" in result.output


def test_cached_banner_suppressed_when_up_to_date(mocker, app_version, fake_settings):
    """If the cached `latest_version` is not newer than the current install,
    no banner should appear."""
    app_version("1.2.0")
    fake_settings(
        last_check=datetime.now(timezone.utc) - timedelta(hours=1),
        latest_version="1.2.0",
    )
    mock_check = mocker.patch("colab_cli.auto_update.check_for_updates")

    result = runner.invoke(app, ["sessions"])
    assert result.exit_code == 0
    assert mock_check.call_count == 0
    assert "A new version" not in result.output


def test_cached_banner_skipped_for_update_subcommand(
    mocker, app_version, fake_settings
):
    """`colab update` does its own fetch + announce; the callback must not
    duplicate the banner from the cache."""
    app_version("1.0.0")
    fake_settings(
        last_check=datetime.now(timezone.utc) - timedelta(hours=1),
        latest_version="1.2.0",
    )
    # Stub check_for_updates so we can assert the callback didn't print twice.
    mock_check = mocker.patch(
        "colab_cli.auto_update.check_for_updates", return_value=None
    )

    result = runner.invoke(app, ["update"])
    assert result.exit_code == 0
    # The check ran (forced by `update`) but the cached banner from the
    # callback must NOT have fired.
    assert mock_check.call_count == 1
    assert result.output.count("A new version") == 0


def test_cached_banner_suppressed_when_update_check_disabled(
    mocker, app_version, fake_settings
):
    """`enable_update_check=False` is a global opt-out: no fetch AND no cached
    banner. The user has explicitly disabled the update-check subsystem."""
    app_version("1.0.0")
    fake_settings(
        enable_update_check=False,
        latest_version="1.2.0",
    )
    mock_check = mocker.patch("colab_cli.auto_update.check_for_updates")

    result = runner.invoke(app, ["sessions"])
    assert result.exit_code == 0
    assert mock_check.call_count == 0
    assert "A new version" not in result.output


# ---------- Quiet subcommands skip the auto-update banner ---------------


@pytest.mark.parametrize("subcommand", ["version", "log", "pay", "help"])
def test_background_check_skipped_for_quiet_subcommands(
    mocker, app_version, fake_settings, subcommand
):
    """`version`, `log`, `pay`, and `help` are short-lived informational
    commands. Their output should never be polluted by the upgrade banner —
    no daily fetch and no cached banner should fire from the global
    callback. (`colab update` is exempted separately because it runs its
    own check.)"""
    app_version("1.0.0")
    fake_settings(
        # Force the daily fetch to be DUE: if the callback runs at all, it
        # would call check_for_updates() and we'd see the assertion fail.
        last_check=datetime.now(timezone.utc) - timedelta(days=2),
        # Also seed a cached newer version so we'd see the cached banner if
        # the callback fell through to maybe_show_cached_banner instead.
        latest_version="1.2.0",
    )
    # Patch `webbrowser.open` to keep `colab pay` from launching a browser
    # in the test environment.
    mocker.patch("webbrowser.open")
    mock_check = mocker.patch("colab_cli.auto_update.check_for_updates")

    result = runner.invoke(app, [subcommand])
    assert result.exit_code == 0, result.output
    assert mock_check.call_count == 0, (
        f"`colab {subcommand}` should NOT trigger the daily update fetch."
    )
    assert "A new version" not in result.output, (
        f"`colab {subcommand}` should NOT print the cached upgrade banner."
    )


@pytest.mark.parametrize("args", [["usage"], ["usage", "--json"]])
def test_background_check_skipped_for_usage(
    mocker, app_version, fake_settings, mock_common_state, args
):
    from colab_cli.consumption import ConsumptionUserInfo

    app_version("1.0.0")
    fake_settings(
        last_check=datetime.now(timezone.utc) - timedelta(days=2),
        latest_version="1.2.0",
        update_notices=[UpdateNotice(affects="<=1.0.0", message="Cached notice")],
    )
    mock_common_state.client.get_consumption_user_info.return_value = (
        ConsumptionUserInfo(
            paid_compute_units_balance=50.0,
            consumption_rate_hourly=0.0,
            assignments_count=0,
            eligible_gpus=["T4"],
        )
    )
    mock_check = mocker.patch("colab_cli.auto_update.check_for_updates")

    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert mock_check.call_count == 0
    assert "A new version" not in result.output
    assert "Cached notice" not in result.output
    if "--json" in args:
        parsed = json.loads(result.stdout)
        assert parsed["eligible_gpus"] == ["T4"]


# ---------- `--install` self-install flag -------------------------------


def test_install_flag_default_does_not_install(
    mocker, app_version, fake_settings, mock_pypi
):
    """Without `--install`, no install command is invoked even when a newer
    version is available on PyPI."""
    app_version("1.0.0")
    mock_pypi({"info": {"version": "1.1.0"}})
    fake_settings()
    run = mocker.patch("colab_cli.auto_update.subprocess.run")

    result = runner.invoke(app, ["update"])
    assert result.exit_code == 0
    assert run.call_count == 0


def test_install_flag_runs_pip_install_upgrade(
    mocker, app_version, fake_settings, mock_pypi
):
    """`colab update --install` shells out to `pip install -U google-colab-cli`
    when PyPI reports a newer version."""
    app_version("1.0.0")
    mock_pypi({"info": {"version": "1.1.0"}})
    fake_settings()
    mocker.patch("colab_cli.auto_update.platform.system", return_value="Linux")
    mocker.patch("sys.executable", "/usr/bin/python")
    run = mocker.patch(
        "colab_cli.auto_update.subprocess.run",
        return_value=mocker.Mock(returncode=0),
    )

    result = runner.invoke(app, ["update", "--install"])
    assert result.exit_code == 0
    assert run.call_count == 1
    args, _ = run.call_args
    # Use sys.executable to avoid PATH ambiguity / virtualenv mixups.
    cmd = args[0]
    assert cmd == ["/usr/bin/python", "-m", "pip", "install", "-U", "google-colab-cli"]


def test_install_flag_runs_uv_tool_install(
    mocker, app_version, fake_settings, mock_pypi
):
    """`colab update --install` shells out to `uv tool install -U google-colab-cli`
    when sys.executable contains '/uv/'."""
    app_version("1.0.0")
    mock_pypi({"info": {"version": "1.1.0"}})
    fake_settings()
    mocker.patch("colab_cli.auto_update.platform.system", return_value="Linux")
    mocker.patch(
        "sys.executable", "/home/user/.local/share/uv/tools/google-colab-cli/bin/python"
    )
    run = mocker.patch(
        "colab_cli.auto_update.subprocess.run",
        return_value=mocker.Mock(returncode=0),
    )

    result = runner.invoke(app, ["update", "--install"])
    assert result.exit_code == 0
    assert run.call_count == 1
    args, _ = run.call_args
    cmd = args[0]
    assert cmd == ["uv", "tool", "install", "-U", "google-colab-cli"]


def test_self_install_runs_uv_tool_install_windows_separators(mocker):
    mocker.patch(
        "sys.executable",
        r"C:\Users\user\AppData\Roaming\UV\Tools\google-colab-cli\Scripts\python.exe",
    )
    run = mocker.patch(
        "colab_cli.auto_update.subprocess.run",
        return_value=mocker.Mock(returncode=0),
    )

    auto_update.self_install()
    run.assert_called_once_with(["uv", "tool", "install", "-U", "google-colab-cli"])


def test_install_flag_errors_on_unsupported_platform(
    mocker, app_version, fake_settings, mock_pypi
):
    """`--install` is gated to Linux and macOS; on other platforms the command must
    exit non-zero with an explanatory message and skip the pip subprocess."""
    app_version("1.0.0")
    mock_pypi({"info": {"version": "1.1.0"}})
    fake_settings()
    mocker.patch("colab_cli.auto_update.platform.system", return_value="Windows")
    run = mocker.patch("colab_cli.auto_update.subprocess.run")

    result = runner.invoke(app, ["update", "--install"])
    assert result.exit_code != 0
    assert run.call_count == 0
    assert "only supported on Linux and macOS" in result.output


def test_install_flag_runs_on_macos(mocker, app_version, fake_settings, mock_pypi):
    """`colab update --install` shells out to pip/uv when running on macOS."""
    app_version("1.0.0")
    mock_pypi({"info": {"version": "1.1.0"}})
    fake_settings()
    mocker.patch("colab_cli.auto_update.platform.system", return_value="Darwin")
    mocker.patch("sys.executable", "/usr/bin/python")
    run = mocker.patch(
        "colab_cli.auto_update.subprocess.run",
        return_value=mocker.Mock(returncode=0),
    )

    result = runner.invoke(app, ["update", "--install"])
    assert result.exit_code == 0
    assert run.call_count == 1
    args, _ = run.call_args
    cmd = args[0]
    assert cmd == ["/usr/bin/python", "-m", "pip", "install", "-U", "google-colab-cli"]


def test_install_flag_no_op_when_already_up_to_date(
    mocker, app_version, fake_settings, mock_pypi
):
    """`--install` should not invoke pip when the cached `latest_version`
    is not newer than the current install."""
    app_version("1.1.0")
    mock_pypi({"info": {"version": "1.1.0"}})
    fake_settings()
    mocker.patch("colab_cli.auto_update.platform.system", return_value="Linux")
    run = mocker.patch("colab_cli.auto_update.subprocess.run")

    result = runner.invoke(app, ["update", "--install"])
    assert result.exit_code == 0
    assert run.call_count == 0


def test_install_flag_propagates_pip_failure(
    mocker, app_version, fake_settings, mock_pypi
):
    """If `pip install -U` exits non-zero, `colab update --install` must too."""
    app_version("1.0.0")
    mock_pypi({"info": {"version": "1.1.0"}})
    fake_settings()
    mocker.patch("colab_cli.auto_update.platform.system", return_value="Linux")
    mocker.patch(
        "colab_cli.auto_update.subprocess.run",
        return_value=mocker.Mock(returncode=2),
    )

    result = runner.invoke(app, ["update", "--install"])
    assert result.exit_code == 2


@pytest.mark.parametrize(
    "prerelease",
    [
        "1.1.0rc1",
        "1.1.0c1",
        "1.1.0-rc.1",
        "1.1.0a1",
        "1.1.0b2",
        "1.1.0pre1",
        "1.1.0preview1",
        "1.1.0.dev1",
        "1.1.0a1.dev0",
        "1.1.0+local",
        "1.1.0-rc1-custom",
        "1.1.0\x1b[31mFAKE",
    ],
)
def test_prerelease_and_invalid_versions_never_proposed(
    app_version, fake_settings, mock_pypi, prerelease
):
    """Prereleases, RCs, dev, local, and invalid versions must never be proposed or cached."""
    app_version("1.0.0")
    mock_pypi({"info": {"version": prerelease}})
    settings = fake_settings()

    result = runner.invoke(app, ["update"])
    assert result.exit_code == 0
    assert "A new version" not in result.output
    assert "up to date (version: 1.0.0)" in result.output
    assert settings.latest_version is None


@pytest.mark.parametrize(
    "current, candidate, should_announce",
    [
        ("1.1.0rc1", "1.1.0rc2", False),
        ("1.1.0.dev1", "1.1.0rc1", False),
        ("1.1.0rc1", "1.1.0", True),
        ("1.1.0.dev1", "1.1.0", True),
        ("1.1.1.dev3+gabcdef", "1.1.0", False),
        ("1.0.0", "1.0.0.post1", True),
        ("unknown", "1.1.0", False),
        ("abc1234", "1.1.0", False),
    ],
)
def test_version_comparison_hardening(
    app_version, fake_settings, mock_pypi, current, candidate, should_announce
):
    """Upgrades target stable releases only and never trigger on unparseable local versions."""
    app_version(current)
    mock_pypi({"info": {"version": candidate}})
    fake_settings()

    result = runner.invoke(app, ["update"])
    assert result.exit_code == 0
    if should_announce:
        assert f"available: {candidate} (current: {current})" in result.output
    else:
        assert "A new version" not in result.output


def test_releases_selects_latest_stable_over_rc(app_version, fake_settings, mock_pypi):
    """When PyPI exposes a newer RC alongside stable releases, select the latest stable."""
    app_version("1.0.0")
    mock_pypi(
        {
            "info": {"version": "1.2.0rc1"},
            "releases": {
                "1.0.0": [{"yanked": False}],
                "1.1.0": [{"yanked": False}],
                "1.2.0rc1": [{"yanked": False}],
                "1.3.0.dev1": [{"yanked": False}],
            },
        }
    )
    settings = fake_settings()

    result = runner.invoke(app, ["update"])
    assert result.exit_code == 0
    assert "available: 1.1.0 (current: 1.0.0)" in result.output
    assert "1.2.0rc1" not in result.output
    assert settings.latest_version == "1.1.0"


def test_releases_skips_yanked(app_version, fake_settings, mock_pypi):
    """Skip fully-yanked and fileless releases in PyPI metadata."""
    app_version("1.0.0")
    mock_pypi(
        {
            "info": {"version": "1.4.0"},
            "releases": {
                "1.1.0": [{"yanked": False}],
                "1.2.0": [{"yanked": True}],
                "1.3.0": [],
            },
        }
    )
    settings = fake_settings()

    result = runner.invoke(app, ["update"])
    assert result.exit_code == 0
    assert "available: 1.1.0 (current: 1.0.0)" in result.output
    assert settings.latest_version == "1.1.0"


def test_releases_accepts_partially_yanked_release(
    app_version, fake_settings, mock_pypi
):
    """A release with at least one non-yanked file remains eligible."""
    app_version("1.0.0")
    mock_pypi(
        {
            "info": {"version": "1.2.0"},
            "releases": {
                "1.2.0": [{"yanked": True}, {"yanked": False}],
            },
        }
    )
    fake_settings()

    result = runner.invoke(app, ["update"])
    assert result.exit_code == 0
    assert "available: 1.2.0 (current: 1.0.0)" in result.output


def test_releases_only_prereleases_proposes_nothing(
    app_version, fake_settings, mock_pypi
):
    """If releases only contains prereleases, do not fall back to info.version."""
    app_version("1.0.0")
    mock_pypi(
        {
            "info": {"version": "1.2.0"},
            "releases": {
                "1.2.0rc1": [{"yanked": False}],
            },
        }
    )
    settings = fake_settings()

    result = runner.invoke(app, ["update"])
    assert result.exit_code == 0
    assert "A new version" not in result.output
    assert settings.latest_version is None


def test_info_yanked_skipped(app_version, fake_settings, mock_pypi):
    """Without a releases dict, respect info.yanked and info.requires_python."""
    app_version("1.0.0")
    mock_pypi({"info": {"version": "1.2.0", "yanked": True}})
    settings = fake_settings()

    result = runner.invoke(app, ["update"])
    assert result.exit_code == 0
    assert "A new version" not in result.output
    assert settings.latest_version is None


@pytest.mark.parametrize("cached", ["1.2.0rc1", "1.2.0a1", "1.2.0.dev0", "garbage"])
def test_cached_banner_suppresses_prerelease_or_invalid(
    mocker, app_version, fake_settings, cached
):
    """A pre-existing prerelease or malformed cached version must never trigger the banner."""
    app_version("1.0.0")
    fake_settings(
        last_check=datetime.now(timezone.utc) - timedelta(hours=1),
        latest_version=cached,
    )
    mocker.patch("colab_cli.auto_update.check_for_updates")

    result = runner.invoke(app, ["sessions"])
    assert result.exit_code == 0
    assert "A new version" not in result.output


def test_check_heals_poisoned_prerelease_cache(app_version, fake_settings, mock_pypi):
    """A cached prerelease must be replaced by a fetched stable release or cleared on error."""
    app_version("1.0.0")
    mock_pypi({"info": {"version": "1.1.0"}})
    settings = fake_settings(latest_version="1.2.0rc1")

    result = runner.invoke(app, ["update"])
    assert result.exit_code == 0
    assert "available: 1.1.0 (current: 1.0.0)" in result.output
    assert settings.latest_version == "1.1.0"

    mock_pypi(error=OSError("offline"))
    settings2 = fake_settings(latest_version="1.2.0rc1")
    result2 = runner.invoke(app, ["update"])
    assert result2.exit_code == 0
    assert settings2.latest_version is None


def test_version_string_is_canonicalized(app_version, fake_settings, mock_pypi):
    """Whitespace and leading 'v' are stripped via PEP 440 canonicalization."""
    app_version("1.0.0")
    mock_pypi({"info": {"version": " v1.2.0\n"}})
    settings = fake_settings()

    result = runner.invoke(app, ["update"])
    assert result.exit_code == 0
    assert "available: 1.2.0 (current: 1.0.0)" in result.output
    assert settings.latest_version == "1.2.0"


@pytest.mark.parametrize(
    "payload",
    [
        ["1.1.0"],
        "1.1.0",
        {"info": None},
        {"info": {"version": 123}},
        {"releases": {"1.1.0": "not-a-list"}},
        {"releases": {"1.1.0": ["not-a-dict"]}},
    ],
)
def test_malformed_payload_handled_gracefully(
    app_version, fake_settings, mock_pypi, payload
):
    """Unexpected JSON shapes must not crash update checks."""
    app_version("1.0.0")
    mock_pypi(payload)
    settings = fake_settings()

    result = runner.invoke(app, ["update"])
    assert result.exit_code == 0
    assert "A new version" not in result.output
    assert settings.latest_version is None


def test_install_flag_skips_on_fetch_failure_or_prerelease_only(
    mocker, app_version, fake_settings, mock_pypi
):
    """`colab update --install` must not run pip/uv when no newer stable version was fetched."""
    app_version("1.0.0")
    mocker.patch("colab_cli.auto_update.platform.system", return_value="Linux")
    run = mocker.patch("colab_cli.auto_update.subprocess.run")

    fake_settings()
    mock_pypi(error=OSError("network down"))
    assert runner.invoke(app, ["update", "--install"]).exit_code == 0
    assert run.call_count == 0

    fake_settings(latest_version="2.0.0")
    mock_pypi(error=OSError("network down"))
    assert runner.invoke(app, ["update", "--install"]).exit_code == 0
    assert run.call_count == 0

    fake_settings()
    mock_pypi({"info": {"version": "1.1.0rc1"}})
    assert runner.invoke(app, ["update", "--install"]).exit_code == 0
    assert run.call_count == 0


def test_install_flag_skips_for_unknown_current_version(
    mocker, app_version, fake_settings, mock_pypi
):
    """Do not self-install over an uninstalled or unknown version."""
    app_version("abc1234")
    mock_pypi({"info": {"version": "1.1.0"}})
    fake_settings()
    mocker.patch("colab_cli.auto_update.platform.system", return_value="Linux")
    run = mocker.patch("colab_cli.auto_update.subprocess.run")

    result = runner.invoke(app, ["update", "--install"])
    assert result.exit_code == 0
    assert run.call_count == 0


@pytest.mark.parametrize(
    "candidate, current, expected",
    [
        ("1.1.0", "1.0.0", True),
        ("1.1.0", "1.1.0rc1", True),
        ("1.1.0rc1", "1.0.0", False),
        ("1.1.0rc2", "1.1.0rc1", False),
        ("1.1.0a1", "1.0.0", False),
        ("1.1.0b1", "1.0.0", False),
        ("1.1.0.dev0", "1.0.0", False),
        ("1.1.0+local", "1.0.0", False),
        ("not-a-version", "1.0.0", False),
        ("1.1.0", "unknown", False),
        ("1.1.0", "abc1234", False),
        (None, "1.0.0", False),
    ],
)
def test_is_newer_rejects_prereleases_and_invalid(candidate, current, expected):
    """`_is_newer` enforces stable PEP 440 candidates and valid current versions directly."""
    from colab_cli.auto_update import _is_newer

    assert _is_newer(candidate, current) is expected


def test_update_install_succeeds_when_settings_save_fails(
    mocker, app_version, fake_settings, mock_pypi
):
    """A read-only settings store on save must not prevent `colab update --install`."""
    app_version("1.0.0")
    mock_pypi({"info": {"version": "1.1.0"}})
    fake_settings()
    mocker.patch(
        "colab_cli.state.SettingsStore.save", side_effect=PermissionError("read-only")
    )
    mocker.patch("colab_cli.auto_update.platform.system", return_value="Linux")
    mocker.patch("sys.executable", "/usr/bin/python")
    run = mocker.patch(
        "colab_cli.auto_update.subprocess.run",
        return_value=mocker.Mock(returncode=0),
    )

    result = runner.invoke(app, ["update", "--install"])
    assert result.exit_code == 0
    assert "Failed to check for updates" not in result.output
    assert run.call_count == 1


@pytest.fixture
def mock_update_sources(mocker):
    """Stub ``urllib.request.urlopen`` separately for PyPI and notices URLs."""

    def _http_404(url):
        return urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(b""))

    def _mock(*, pypi=None, notices="404"):
        def _urlopen(req, timeout=5):
            url = req.full_url if hasattr(req, "full_url") else req
            target = notices if "notices" in url else pypi
            if target == "404":
                raise _http_404(url)
            if isinstance(target, BaseException):
                raise target
            cm = mocker.MagicMock()
            cm.__enter__.return_value.read.return_value = json.dumps(target).encode(
                "utf-8"
            )
            return cm

        return mocker.patch("urllib.request.urlopen", side_effect=_urlopen)

    return _mock


def test_standalone_notice_shown_when_up_to_date_on_explicit_update(
    app_version, fake_settings, mock_update_sources
):
    app_version("1.0.0")
    mock_update_sources(
        pypi={"info": {"version": "1.0.0"}},
        notices=[
            {
                "affects": "<=1.0.0",
                "message": "Tunnel backend retires soon; enable --public-api.",
            }
        ],
    )
    fake_settings()

    result = runner.invoke(app, ["update"])
    assert result.exit_code == 0
    assert "up to date (version: 1.0.0, latest: 1.0.0)" in result.output
    assert (
        "[colab] Notice: Tunnel backend retires soon; enable --public-api."
        in result.output
    )
    assert "To silence this check" not in result.output


def test_standalone_notice_shown_when_up_to_date_in_background_check(
    app_version, fake_settings, mock_update_sources
):
    app_version("1.0.0")
    mock_update_sources(
        pypi={"info": {"version": "1.0.0"}},
        notices=[{"affects": "<1.1.0", "message": "Advisory for 1.0 users."}],
    )
    fake_settings(last_check=datetime.now(timezone.utc) - timedelta(days=2))

    result = runner.invoke(app, ["sessions"])
    assert result.exit_code == 0
    assert "A new version" not in result.output
    assert "[colab] Notice: Advisory for 1.0 users." in result.output
    assert result.output.count("To silence this check") == 1


def test_standalone_notice_shown_from_cache_when_throttled_and_up_to_date(
    mocker, app_version, fake_settings
):
    app_version("1.0.0")
    fake_settings(
        last_check=datetime.now(timezone.utc) - timedelta(hours=1),
        latest_version="1.0.0",
        update_notices=[
            UpdateNotice(affects="<=1.0.0", message="Cached standalone advisory.")
        ],
    )
    mock_check = mocker.patch("colab_cli.auto_update.check_for_updates")

    result = runner.invoke(app, ["sessions"])
    assert result.exit_code == 0
    assert mock_check.call_count == 0
    assert "A new version" not in result.output
    assert "[colab] Notice: Cached standalone advisory." in result.output
    assert result.output.count("To silence this check") == 1


def test_upgrade_and_notice_shown_together_without_duplicate_disable_hint(
    app_version, fake_settings, mock_update_sources
):
    app_version("0.8.0")
    mock_update_sources(
        pypi={"info": {"version": "1.0.0"}},
        notices=[
            {
                "affects": "<1.0.0",
                "message": "colab console was removed; use colab ssh instead.",
            }
        ],
    )
    fake_settings(last_check=datetime.now(timezone.utc) - timedelta(days=2))

    result = runner.invoke(app, ["sessions"])
    assert result.exit_code == 0
    assert "available: 1.0.0 (current: 0.8.0)" in result.output
    assert (
        "[colab] Notice: colab console was removed; use colab ssh instead."
        in result.output
    )
    assert result.output.count("To silence this check") == 1


@pytest.mark.parametrize(
    "installed,expected_present,expected_absent",
    [
        ("0.7.5", ["Security fix in 0.8.0", "Breaking in 1.0.0"], ["Only 2.x"]),
        ("0.8.0", ["Breaking in 1.0.0"], ["Security fix in 0.8.0", "Only 2.x"]),
        (
            "1.0.0",
            [],
            ["Security fix in 0.8.0", "Breaking in 1.0.0", "Only 2.x"],
        ),
    ],
)
def test_notice_specifier_filtering_across_skipped_versions(
    app_version,
    fake_settings,
    mock_update_sources,
    installed,
    expected_present,
    expected_absent,
):
    app_version(installed)
    mock_update_sources(
        pypi={"info": {"version": "1.0.0"}},
        notices={
            "notices": [
                {
                    "affects": "<0.8.0",
                    "message": "Security fix in 0.8.0",
                    "extra_field": "ignored",
                },
                {"affects": "<1.0.0", "message": "Breaking in 1.0.0"},
                {"affects": ">=2.0.0", "message": "Only 2.x"},
                {"affects": "", "message": "Empty specifier ignored"},
                {"affects": "not-a-specifier", "message": "Invalid specifier ignored"},
            ]
        },
    )
    fake_settings()

    result = runner.invoke(app, ["update"])
    assert result.exit_code == 0
    for msg in expected_present:
        assert f"[colab] Notice: {msg}" in result.output
    for msg in expected_absent:
        assert msg not in result.output
    assert "Empty specifier ignored" not in result.output
    assert "Invalid specifier ignored" not in result.output


def test_cached_notice_stops_showing_immediately_after_upgrade(
    mocker, app_version, fake_settings
):
    app_version("1.0.0")
    fake_settings(
        last_check=datetime.now(timezone.utc) - timedelta(hours=1),
        latest_version="1.0.0",
        update_notices=[UpdateNotice(affects="<1.0.0", message="Old notice")],
    )
    mocker.patch("colab_cli.auto_update.check_for_updates")

    result = runner.invoke(app, ["sessions"])
    assert result.exit_code == 0
    assert "Old notice" not in result.output


def test_notices_404_is_silent_and_clears_cached_notices(
    app_version, fake_settings, mock_update_sources
):
    app_version("1.0.0")
    mock_update_sources(pypi={"info": {"version": "1.0.0"}}, notices="404")
    settings = fake_settings(
        update_notices=[UpdateNotice(affects="<=1.0.0", message="Retracted notice")]
    )

    result = runner.invoke(app, ["update"])
    assert result.exit_code == 0
    assert "Warning" not in result.output
    assert "Retracted notice" not in result.output
    assert settings.update_notices == []


def test_notices_fetch_failure_preserves_cached_notices(
    app_version, fake_settings, mock_update_sources
):
    app_version("1.0.0")
    mock_update_sources(
        pypi={"info": {"version": "1.0.0"}},
        notices=OSError("github cdn unreachable"),
    )
    settings = fake_settings(
        update_notices=[UpdateNotice(affects="<=1.0.0", message="Cached notice")]
    )

    result = runner.invoke(app, ["update"])
    assert result.exit_code == 0
    assert len(settings.update_notices) == 1
    assert "[colab] Notice: Cached notice" in result.output


def test_notice_still_works_when_pypi_fails(
    app_version, fake_settings, mock_update_sources
):
    app_version("1.0.0")
    mock_update_sources(
        pypi=OSError("pypi unreachable"),
        notices=[{"affects": "<=1.0.0", "message": "Standalone GitHub notice"}],
    )
    fake_settings()

    result = runner.invoke(app, ["update"])
    assert result.exit_code == 0
    assert "[colab] Notice: Standalone GitHub notice" in result.output


def test_notice_sanitizes_ansi_and_caps_count_and_length(
    app_version, fake_settings, mock_update_sources
):
    app_version("1.0.0")
    long_msg = "x" * 700
    mock_update_sources(
        pypi={"info": {"version": "1.0.0"}},
        notices=[
            {
                "affects": "<=1.0.0",
                "message": "\x1b[31mRed\x1b[0m\rOverwrite\x07\nLine2",
            },
            {"affects": "<=1.0.0", "message": long_msg},
            {"affects": "<=1.0.0", "message": "Third notice"},
            {"affects": "<=1.0.0", "message": "Fourth notice dropped"},
        ],
    )
    fake_settings()

    result = runner.invoke(app, ["update"])
    assert result.exit_code == 0
    assert "\x1b" not in result.output
    assert "\x07" not in result.output
    assert "[colab] Notice: Red Overwrite Line2" in result.output
    assert "[colab] Notice: " + ("x" * 500) in result.output
    assert "x" * 501 not in result.output
    assert "[colab] Notice: Third notice" in result.output
    assert "Fourth notice dropped" not in result.output


def test_standalone_notice_suppressed_for_dev_git_sha_version(
    app_version, fake_settings, mock_update_sources
):
    app_version("0abf82d")
    mock_update_sources(
        pypi={"info": {"version": "1.0.0"}},
        notices=[{"affects": "<2.0.0", "message": "Should not crash dev version"}],
    )
    fake_settings()

    result = runner.invoke(app, ["update"])
    assert result.exit_code == 0
    assert "Should not crash dev version" not in result.output


def test_standalone_notice_suppressed_when_update_check_disabled(
    mocker, app_version, fake_settings
):
    app_version("1.0.0")
    fake_settings(
        enable_update_check=False,
        update_notices=[UpdateNotice(affects="<=1.0.0", message="Silenced notice")],
    )
    mocker.patch("colab_cli.auto_update.check_for_updates")

    result = runner.invoke(app, ["sessions"])
    assert result.exit_code == 0
    assert "Silenced notice" not in result.output
