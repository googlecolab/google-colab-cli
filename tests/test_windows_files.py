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

import os
import shlex
import sys
from unittest.mock import MagicMock, patch

import click._termui_impl
import pytest
from typer.testing import CliRunner

from colab_cli.cli import app
from colab_cli.commands.files import _resolve_editor_for_click, _safe_local_basename

runner = CliRunner()


def _setup_session(mock_common_state):
    mock_common_state.resolve_session.return_value = "s1"
    mock_common_state.store.get.return_value = MagicMock()


@patch("colab_cli.commands.files.ContentsClient")
@patch("click.edit")
def test_edit_real_temp_file_download_modify_upload(
    mock_edit, mock_contents_class, mock_common_state, monkeypatch
):
    _setup_session(mock_common_state)
    monkeypatch.delenv("VISUAL", raising=False)
    monkeypatch.delenv("EDITOR", raising=False)

    captured = {}

    def fake_download(remote_path, local_path):
        captured["download_path"] = local_path
        with open(local_path, "wb") as f:
            f.write("print('merhaba 🌍')\n".encode("utf-8"))

    def fake_upload(local_path, remote_path):
        captured["upload_remote"] = remote_path
        with open(local_path, "rb") as f:
            captured["uploaded_bytes"] = f.read()

    mock_contents = mock_contents_class.return_value
    mock_contents.download.side_effect = fake_download
    mock_contents.upload.side_effect = fake_upload

    def fake_editor(filename, **kwargs):
        captured["edit_kwargs"] = kwargs
        captured["edit_filename"] = filename
        with open(filename, "ab") as f:
            f.write("print('updated ✓')\n".encode("utf-8"))

    mock_edit.side_effect = fake_editor

    result = runner.invoke(app, ["edit", "-s", "s1", "content/sub/script.py"])

    assert result.exit_code == 0, result.output
    assert os.path.basename(captured["edit_filename"]) == "script.py"
    assert captured["edit_kwargs"] == {}
    assert captured["upload_remote"] == "content/sub/script.py"
    assert captured[
        "uploaded_bytes"
    ] == "print('merhaba 🌍')\nprint('updated ✓')\n".encode("utf-8")
    assert not os.path.exists(os.path.dirname(captured["edit_filename"]))
    assert "Edited and uploaded 'content/sub/script.py'" in result.output


@patch("colab_cli.commands.files.ContentsClient")
@patch("click.edit")
def test_edit_supports_atomic_rename_editors(
    mock_edit, mock_contents_class, mock_common_state, monkeypatch
):
    _setup_session(mock_common_state)
    monkeypatch.delenv("VISUAL", raising=False)
    monkeypatch.delenv("EDITOR", raising=False)

    uploaded = {}

    def fake_download(remote_path, local_path):
        with open(local_path, "wb") as f:
            f.write(b"v1\n")

    def fake_upload(local_path, remote_path):
        with open(local_path, "rb") as f:
            uploaded["bytes"] = f.read()

    mock_contents = mock_contents_class.return_value
    mock_contents.download.side_effect = fake_download
    mock_contents.upload.side_effect = fake_upload

    temp_dirs = []

    def atomic_editor(filename, **kwargs):
        parent = os.path.dirname(filename)
        temp_dirs.append(parent)
        swap = os.path.join(parent, ".swap.tmp")
        with open(swap, "wb") as f:
            f.write(b"v2 atomic\n")
        os.replace(swap, filename)

    mock_edit.side_effect = atomic_editor

    result = runner.invoke(app, ["edit", "-s", "s1", "content/app.py"])

    assert result.exit_code == 0, result.output
    assert uploaded["bytes"] == b"v2 atomic\n"
    assert not os.path.exists(temp_dirs[0])


@patch("colab_cli.commands.files.ContentsClient")
@patch("click.edit")
def test_edit_missing_remote_file_creates_empty_closed_file(
    mock_edit, mock_contents_class, mock_common_state, monkeypatch
):
    _setup_session(mock_common_state)
    monkeypatch.delenv("VISUAL", raising=False)
    monkeypatch.delenv("EDITOR", raising=False)

    mock_contents = mock_contents_class.return_value
    mock_contents.download.side_effect = FileNotFoundError("not found")

    seen = {}

    def inspect_no_change(filename, **kwargs):
        seen["exists"] = os.path.exists(filename)
        with open(filename, "rb") as f:
            seen["initial"] = f.read()

    mock_edit.side_effect = inspect_no_change
    res_no_change = runner.invoke(app, ["edit", "-s", "s1", "content/new.txt"])

    assert res_no_change.exit_code == 0, res_no_change.output
    assert seen == {"exists": True, "initial": b""}
    mock_contents.upload.assert_not_called()
    assert "No changes made to 'content/new.txt'" in res_no_change.output

    uploaded = {}

    def fake_upload(local_path, remote_path):
        with open(local_path, "rb") as f:
            uploaded["bytes"] = f.read()

    def write_content(filename, **kwargs):
        with open(filename, "wb") as f:
            f.write(b"created")

    mock_contents.upload.side_effect = fake_upload
    mock_edit.side_effect = write_content
    res_created = runner.invoke(app, ["edit", "-s", "s1", "content/new.txt"])

    assert res_created.exit_code == 0, res_created.output
    assert uploaded["bytes"] == b"created"
    assert "Edited and uploaded 'content/new.txt'" in res_created.output


@pytest.mark.parametrize(
    "remote_path,expected",
    [
        ("remote.txt", "remote.txt"),
        ("content/dir/script.py", "script.py"),
        (r"content\dir\script.py", "script.py"),
        ("content/dir/", "dir"),
        ("", "colab_edit"),
        ("/", "colab_edit"),
        (".", "colab_edit"),
        ("..", "colab_edit"),
        ("content/foo:bar?.py", "foo_bar_.py"),
        ("content/CON.txt", "_CON.txt"),
        ("content/nul", "_nul"),
        ("content/.bashrc", ".bashrc"),
        ("content/trailing. ", "trailing"),
    ],
)
def test_safe_local_basename(remote_path, expected, tmp_path):
    name = _safe_local_basename(remote_path)
    assert name == expected
    target = tmp_path / name
    target.write_bytes(b"ok")
    assert target.read_bytes() == b"ok"


def test_resolve_editor_unset_uses_click_default_notepad(monkeypatch):
    monkeypatch.setattr("colab_cli.commands.files.sys.platform", "win32")
    monkeypatch.delenv("VISUAL", raising=False)
    monkeypatch.delenv("EDITOR", raising=False)

    assert _resolve_editor_for_click() is None
    if sys.platform == "win32":
        assert click._termui_impl.Editor().get_editor() == "notepad"

    monkeypatch.setenv("VISUAL", "   ")
    monkeypatch.setenv("EDITOR", "")
    assert _resolve_editor_for_click() is None


def test_resolve_editor_non_windows_returns_none(monkeypatch):
    monkeypatch.setattr("colab_cli.commands.files.sys.platform", "linux")
    monkeypatch.setenv("EDITOR", "vim")

    assert _resolve_editor_for_click() is None


def test_resolve_editor_unquoted_path_with_spaces(tmp_path, monkeypatch):
    monkeypatch.setattr("colab_cli.commands.files.sys.platform", "win32")
    monkeypatch.delenv("VISUAL", raising=False)

    editor_dir = tmp_path / "Program Files" / "Notepad++"
    editor_dir.mkdir(parents=True)
    editor_exe = editor_dir / "notepad++.exe"
    editor_exe.write_bytes(b"")

    monkeypatch.setenv("EDITOR", str(editor_exe))

    resolved = _resolve_editor_for_click()
    assert resolved is not None
    expected_exe = str(editor_exe).replace("\\", "/")
    assert shlex.split(resolved) == [expected_exe]


def test_resolve_editor_quoted_path_with_spaces_and_flags(monkeypatch):
    monkeypatch.setattr("colab_cli.commands.files.sys.platform", "win32")
    monkeypatch.delenv("VISUAL", raising=False)
    monkeypatch.setenv(
        "EDITOR",
        r'"C:\Program Files\Notepad++\notepad++.exe" -multiInst -nosession',
    )
    monkeypatch.setattr("colab_cli.commands.files.shutil.which", lambda _: None)

    resolved = _resolve_editor_for_click()
    assert resolved is not None
    assert shlex.split(resolved) == [
        "C:/Program Files/Notepad++/notepad++.exe",
        "-multiInst",
        "-nosession",
    ]


def test_resolve_editor_cmd_shim_and_visual_precedence(tmp_path, monkeypatch):
    monkeypatch.setattr("colab_cli.commands.files.sys.platform", "win32")
    bin_dir = tmp_path / "VS Code" / "bin"
    bin_dir.mkdir(parents=True)
    code_cmd = bin_dir / "code.cmd"
    code_cmd.write_text("@echo off\r\n", encoding="utf-8")

    monkeypatch.setattr(
        "colab_cli.commands.files.shutil.which",
        lambda cmd: str(code_cmd) if cmd == "code" else None,
    )
    monkeypatch.setenv("VISUAL", "code --wait")
    monkeypatch.setenv("EDITOR", "notepad")

    resolved = _resolve_editor_for_click()
    assert resolved is not None
    assert shlex.split(resolved) == [str(code_cmd).replace("\\", "/"), "--wait"]


@patch("colab_cli.commands.files.ContentsClient")
@patch("click.edit")
def test_edit_passes_resolved_editor_when_set(
    mock_edit, mock_contents_class, mock_common_state, tmp_path, monkeypatch
):
    _setup_session(mock_common_state)
    monkeypatch.setattr("colab_cli.commands.files.sys.platform", "win32")
    monkeypatch.delenv("VISUAL", raising=False)

    fake_cmd = tmp_path / "code.cmd"
    fake_cmd.write_text("@echo off\r\n", encoding="utf-8")
    monkeypatch.setattr(
        "colab_cli.commands.files.shutil.which",
        lambda cmd: str(fake_cmd) if cmd == "code" else None,
    )
    monkeypatch.setenv("EDITOR", "code --wait")

    result = runner.invoke(app, ["edit", "-s", "s1", "remote.txt"])

    assert result.exit_code == 0, result.output
    mock_edit.assert_called_once()
    kwargs = mock_edit.call_args.kwargs
    assert shlex.split(kwargs["editor"]) == [str(fake_cmd).replace("\\", "/"), "--wait"]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows real .cmd execution")
@patch("colab_cli.commands.files.ContentsClient")
def test_edit_executes_real_cmd_shim_and_unquoted_spaced_editor(
    mock_contents_class, mock_common_state, tmp_path, monkeypatch
):
    _setup_session(mock_common_state)
    monkeypatch.delenv("VISUAL", raising=False)

    uploaded = []

    def fake_download(remote_path, local_path):
        with open(local_path, "wb") as f:
            f.write(b"start\n")

    def fake_upload(local_path, remote_path):
        with open(local_path, "rb") as f:
            uploaded.append(f.read())

    mock_contents = mock_contents_class.return_value
    mock_contents.download.side_effect = fake_download
    mock_contents.upload.side_effect = fake_upload

    shim_dir = tmp_path / "bin"
    shim_dir.mkdir()
    shim_cmd = shim_dir / "fake_code.cmd"
    shim_cmd.write_text('@echo from-shim %1>> "%~2"\r\n', encoding="utf-8")
    monkeypatch.setenv("PATH", f"{shim_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("EDITOR", "fake_code --wait")

    res_shim = runner.invoke(app, ["edit", "-s", "s1", "content/a.txt"])
    assert res_shim.exit_code == 0, res_shim.output
    assert b"from-shim --wait" in uploaded[-1]

    spaced_dir = tmp_path / "My Tools"
    spaced_dir.mkdir()
    spaced_cmd = spaced_dir / "space editor.cmd"
    spaced_cmd.write_text('@echo from-spaced>> "%~1"\r\n', encoding="utf-8")
    monkeypatch.setenv("EDITOR", str(spaced_cmd))

    res_spaced = runner.invoke(app, ["edit", "-s", "s1", "content/b.txt"])
    assert res_spaced.exit_code == 0, res_spaced.output
    assert b"from-spaced" in uploaded[-1]
