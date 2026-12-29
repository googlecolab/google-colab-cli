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

import base64
from unittest.mock import MagicMock, patch

import pytest
from rich.markdown import Markdown
from rich.text import Text

from colab_cli.utils import (
    handle_image,
    is_terminal_error,
    open_url_in_browser,
    print_kitty,
    render_display_data,
)


@patch("colab_cli.utils.sys.stdout.isatty", return_value=True)
def test_print_kitty_emits_escape_sequence_on_tty(_mock_isatty, capsys):
    print_kitty(b"fake-png-bytes")
    captured = capsys.readouterr()
    assert "_Ga=T,f=100;" in captured.out
    b64 = base64.b64encode(b"fake-png-bytes").decode("ascii")
    assert b64 in captured.out


@patch("colab_cli.utils.sys.stdout.isatty", return_value=False)
def test_print_kitty_silent_when_stdout_not_tty(_mock_isatty, capsys):
    """Kitty graphics escape sequences are useless and visually corrupt the
    output when stdout is redirected (e.g. `colab exec ... > log.txt`,
    `colab exec ... | grep ...`, or any non-Kitty terminal). When stdout is
    not a TTY, print_kitty must not emit anything.
    """
    print_kitty(b"fake-png-bytes")
    captured = capsys.readouterr()
    assert captured.out == "", (
        f"Expected no output when stdout is not a TTY, got: {captured.out!r}"
    )


@patch("colab_cli.utils.tempfile.NamedTemporaryFile")
@patch("colab_cli.utils.print_kitty")
def test_handle_image(mock_print_kitty, mock_tempfile, capsys):
    mock_tmp = MagicMock()
    mock_tmp.name = "/tmp/fake.png"
    mock_tempfile.return_value = mock_tmp

    handle_image(base64.b64encode(b"test").decode("ascii"), "image/png")

    mock_print_kitty.assert_called_once_with(b"test")
    mock_tmp.write.assert_called_once_with(b"test")
    mock_tmp.close.assert_called_once()

    captured = capsys.readouterr()
    assert "/tmp/fake.png" in captured.out


@pytest.mark.parametrize(
    "data, expected_markup",
    [
        ({"text/markdown": "**md**"}, "**md**"),
        ({"text/html": "<b>hi</b>"}, "**hi**\n\n"),
        ({"text/markdown": "**md**", "text/html": "<b>hi</b>"}, "**md**"),
        ({"text/html": "<b>hi</b>", "text/plain": "plain"}, "**hi**\n\n"),
    ],
)
def test_render_display_data_markdown(data, expected_markup):
    result = render_display_data(data)
    assert isinstance(result, Markdown)
    assert result.markup == expected_markup


def test_render_display_data_plain():
    result = render_display_data({"text/plain": "plain"})
    assert isinstance(result, Text)
    assert result.plain == "plain"


def test_render_display_data_none():
    assert render_display_data({"image/png": "..."}) is None


@patch("colab_cli.utils.webbrowser.open", return_value=True)
def test_open_url_in_browser_reports_success(mock_open):
    assert open_url_in_browser("https://example.com/auth") is True
    mock_open.assert_called_once_with("https://example.com/auth")


@patch("colab_cli.utils.webbrowser.open", return_value=False)
def test_open_url_in_browser_headless_returns_false(mock_open):
    """No browser opener (SSH, containers, CI) must not raise."""
    assert open_url_in_browser("https://example.com/auth") is False


@patch("colab_cli.utils.webbrowser.open", side_effect=OSError("no opener"))
def test_open_url_in_browser_swallows_opener_errors(mock_open):
    assert open_url_in_browser("https://example.com/auth") is False


@pytest.mark.parametrize(
    "exc",
    [
        Exception("404 Not Found"),
        Exception("401 Unauthorized"),
        Exception("404 Client Error: Not Found for url: https://colab.dev/api"),
        Exception("Handshake status 401 Unauthorized"),
        Exception("Server returned HTTP 404"),
        Exception("Unexpected status code: 401"),
    ],
)
def test_is_terminal_error_matches_real_http_401_404(exc):
    assert is_terminal_error(exc) is True


@pytest.mark.parametrize(
    "exc",
    [
        RuntimeError("Connection timed out on port 4040"),
        RuntimeError("Session abc-4012-def failed to connect"),
        RuntimeError("Kernel failed on line 404"),
        RuntimeError("Timed out after 401ms"),
    ],
)
def test_is_terminal_error_ignores_incidental_substrings(exc):
    assert is_terminal_error(exc) is False
