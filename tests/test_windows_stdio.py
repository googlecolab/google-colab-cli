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

"""Redirected stdio is UTF-8 on Windows, whose locale default is a legacy code page."""

import io
import os
import subprocess
import sys

from colab_cli import cli

TEXT = "ok \u2713 \u6d4b\u8bd5 \U0001f680"


class _Stream(io.TextIOWrapper):
    def __init__(self, tty: bool):
        super().__init__(io.BytesIO(), encoding="cp1252")
        self._tty = tty

    def isatty(self):
        return self._tty


def _redirect_stdio(monkeypatch):
    """Patched in the test body: pytest's capture swaps sys.stdout after fixtures."""
    streams = {name: _Stream(tty=False) for name in ("stdin", "stdout", "stderr")}
    for name, stream in streams.items():
        monkeypatch.setattr(sys, name, stream)
    return streams


def test_redirected_streams_become_utf8_on_windows(monkeypatch):
    stdio = _redirect_stdio(monkeypatch)
    monkeypatch.setattr(cli.sys, "platform", "win32")
    cli._use_utf8_for_redirected_stdio()
    for stream in stdio.values():
        assert stream.encoding == "utf-8"
    sys.stdout.write(TEXT)
    sys.stdout.flush()
    assert stdio["stdout"].buffer.getvalue() == TEXT.encode("utf-8")


def test_console_streams_are_left_alone(monkeypatch):
    stream = _Stream(tty=True)
    monkeypatch.setattr(sys, "stdout", stream)
    monkeypatch.setattr(cli.sys, "platform", "win32")
    cli._use_utf8_for_redirected_stdio()
    assert stream.encoding == "cp1252"


def test_other_platforms_are_left_alone(monkeypatch):
    stdio = _redirect_stdio(monkeypatch)
    monkeypatch.setattr(cli.sys, "platform", "linux")
    cli._use_utf8_for_redirected_stdio()
    assert stdio["stdout"].encoding == "cp1252"


def test_missing_streams_are_tolerated(monkeypatch):
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    monkeypatch.setattr(sys, "stdin", None)
    monkeypatch.setattr(cli.sys, "platform", "win32")
    cli._use_utf8_for_redirected_stdio()


def _offline_env(tmp_path):
    config = tmp_path / ".config" / "colab-cli"
    config.mkdir(parents=True)
    (config / "settings.json").write_text('{"enable_update_check": false}')
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path),
        "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring",
    }
    for name in ("PYTHONIOENCODING", "PYTHONUTF8"):
        env.pop(name, None)
    return env


def test_piped_output_of_the_real_entry_point_is_utf8(tmp_path):
    """`colab skill | ...` writes the bundled non-ASCII text instead of crashing."""
    result = subprocess.run(
        [sys.executable, "-m", "colab_cli.cli", "skill"],
        env=_offline_env(tmp_path),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    assert "\u2192" in result.stdout.decode("utf-8")


def test_display_output_through_a_pipe_is_utf8(tmp_path):
    """Kernel text reaches a piped stdout byte-exact (the `colab exec | ...` path)."""
    code = (
        "from colab_cli import cli; cli._use_utf8_for_redirected_stdio(); "
        "from colab_cli.commands.execution import display_output; "
        f"display_output({{'output_type': 'stream', 'name': 'stdout', 'text': {TEXT!r}}}); "
        f"display_output({{'output_type': 'stream', 'name': 'stderr', 'text': {TEXT!r}}}); "
        "import sys; print(sys.stdin.read(), end='')"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        env=_offline_env(tmp_path),
        input=TEXT.encode("utf-8"),
        capture_output=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    assert result.stdout.decode("utf-8") == TEXT + TEXT
    assert result.stderr.decode("utf-8") == TEXT
