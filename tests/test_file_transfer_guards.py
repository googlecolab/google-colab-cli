"""Unit tests for safe recursive upload ignores and download disk-space guards."""

from __future__ import annotations

import shutil
from collections import namedtuple
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from better_colab.errors import BetterColabError, ExitCode
from better_colab.files import (
    DEFAULT_DOWNLOAD_MIN_FREE_MB,
    DEFAULT_UPLOAD_IGNORE_PATTERNS,
    RemoteFileService,
    _check_local_disk_space,
    _matches_ignore_pattern,
)

_DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])


def _make_contents_mock() -> MagicMock:
    contents = MagicMock()
    contents.stat.side_effect = FileNotFoundError("not found")
    contents.mkdir.side_effect = lambda p: {
        "name": p.rsplit("/", 1)[-1],
        "path": p,
        "type": "directory",
    }

    def fake_upload(local_file: str, remote_file: str, **_kwargs):
        data = Path(local_file).read_bytes()
        return {
            "byte_size": len(data),
            "sha256": f"sha256:{len(data)}",
            "chunks": 1,
        }

    contents.upload_with_metadata.side_effect = fake_upload
    return contents


def test_default_ignore_patterns_and_matcher():
    expected = {
        ".git",
        "__pycache__",
        ".env",
        ".env.*",
        "*.pem",
        "*.key",
        "*.p12",
        "*.pfx",
        "node_modules",
        ".venv",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
    }
    assert expected.issubset(set(DEFAULT_UPLOAD_IGNORE_PATTERNS))

    assert _matches_ignore_pattern(".git", ".git", DEFAULT_UPLOAD_IGNORE_PATTERNS)
    assert _matches_ignore_pattern(
        ".git/config", "config", DEFAULT_UPLOAD_IGNORE_PATTERNS
    )
    assert _matches_ignore_pattern("sub/.env", ".env", DEFAULT_UPLOAD_IGNORE_PATTERNS)
    assert _matches_ignore_pattern(
        ".env.production", ".env.production", DEFAULT_UPLOAD_IGNORE_PATTERNS
    )
    assert _matches_ignore_pattern(
        "certs/server.key", "server.key", DEFAULT_UPLOAD_IGNORE_PATTERNS
    )
    assert _matches_ignore_pattern(
        "certs/ca.pem", "ca.pem", DEFAULT_UPLOAD_IGNORE_PATTERNS
    )
    assert _matches_ignore_pattern(
        "certs/keystore.p12", "keystore.p12", DEFAULT_UPLOAD_IGNORE_PATTERNS
    )
    assert _matches_ignore_pattern(
        "certs/client.pfx", "client.pfx", DEFAULT_UPLOAD_IGNORE_PATTERNS
    )
    assert _matches_ignore_pattern(
        "pkg/__pycache__/mod.cpython-312.pyc",
        "mod.cpython-312.pyc",
        DEFAULT_UPLOAD_IGNORE_PATTERNS,
    )
    assert _matches_ignore_pattern(
        "web/node_modules/pkg/index.js",
        "index.js",
        DEFAULT_UPLOAD_IGNORE_PATTERNS,
    )
    assert _matches_ignore_pattern(
        ".venv/bin/python", "python", DEFAULT_UPLOAD_IGNORE_PATTERNS
    )
    assert not _matches_ignore_pattern(
        "src/train.py", "train.py", DEFAULT_UPLOAD_IGNORE_PATTERNS
    )
    assert not _matches_ignore_pattern(
        "configs/env_sample.yaml", "env_sample.yaml", DEFAULT_UPLOAD_IGNORE_PATTERNS
    )


def test_recursive_upload_ignores_sensitive_and_cache_paths_by_default(tmp_path: Path):
    project = tmp_path / "project"
    (project / "src").mkdir(parents=True)
    (project / "certs").mkdir()
    (project / ".git").mkdir()
    (project / "__pycache__").mkdir()
    (project / "node_modules" / "dep").mkdir(parents=True)
    (project / ".venv" / "bin").mkdir(parents=True)
    (project / ".mypy_cache").mkdir()
    (project / ".pytest_cache").mkdir()
    (project / ".ruff_cache").mkdir()

    canary_env = "CANARY_DOTENV_SECRET_123456"
    canary_key = "CANARY_PRIVATE_KEY_654321"

    (project / "README.md").write_text("hello\n", encoding="utf-8")
    (project / "src" / "train.py").write_text("print('ok')\n", encoding="utf-8")
    (project / ".env").write_text(f"TOKEN={canary_env}\n", encoding="utf-8")
    (project / "src" / ".env.local").write_text(
        f"TOKEN={canary_env}\n", encoding="utf-8"
    )
    (project / "certs" / "server.key").write_text(canary_key, encoding="utf-8")
    (project / "certs" / "ca.pem").write_text("pem-data", encoding="utf-8")
    (project / "certs" / "id.p12").write_bytes(b"p12")
    (project / "certs" / "id.pfx").write_bytes(b"pfx")
    (project / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    (project / "__pycache__" / "train.pyc").write_bytes(b"\x00\x01")
    (project / "node_modules" / "dep" / "index.js").write_text("module.exports={}")
    # Even a symlink inside ignored .venv must be pruned cleanly, not fail upload!
    (project / ".venv" / "bin" / "python").symlink_to("/usr/bin/python3")
    (project / ".mypy_cache" / "meta.json").write_text("{}")
    (project / ".pytest_cache" / "v").write_text("1")
    (project / ".ruff_cache" / "r").write_text("1")

    contents = _make_contents_mock()
    service = RemoteFileService("trainer", contents)
    res = service.upload(project, "content/project", recursive=True)

    uploaded_remotes = [
        call.args[1] for call in contents.upload_with_metadata.call_args_list
    ]
    created_dirs = [call.args[0] for call in contents.mkdir.call_args_list]

    assert sorted(uploaded_remotes) == [
        "content/project/README.md",
        "content/project/src/train.py",
    ]
    assert res.files_transferred == 2
    assert service.last_upload_ignored_count > 0

    for forbidden_dir in (
        ".git",
        "__pycache__",
        "node_modules",
        ".venv",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
    ):
        assert all(forbidden_dir not in d for d in created_dirs)

    # Verify ignored secret file contents were never touched/passed
    all_calls_repr = repr(contents.mock_calls)
    assert canary_env not in all_calls_repr
    assert canary_key not in all_calls_repr
    assert ".env" not in all_calls_repr
    assert "server.key" not in all_calls_repr


def test_recursive_upload_include_ignored_and_custom_patterns_and_single_file(
    tmp_path: Path,
):
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "app.py").write_text("x = 1\n", encoding="utf-8")
    (tree / ".env").write_text("FOO=bar\n", encoding="utf-8")
    (tree / "scratch.tmp").write_text("temp\n", encoding="utf-8")

    # Custom ignore_patterns extends defaults when include_ignored=False
    contents1 = _make_contents_mock()
    service1 = RemoteFileService("trainer", contents1)
    service1.upload(
        tree,
        "content/tree",
        recursive=True,
        ignore_patterns=["*.tmp"],
    )
    assert [c.args[1] for c in contents1.upload_with_metadata.call_args_list] == [
        "content/tree/app.py"
    ]

    # include_ignored=True disables default ignores
    contents2 = _make_contents_mock()
    service2 = RemoteFileService("trainer", contents2)
    service2.upload(
        tree,
        "content/tree",
        recursive=True,
        include_ignored=True,
    )
    assert sorted(
        c.args[1] for c in contents2.upload_with_metadata.call_args_list
    ) == [
        "content/tree/.env",
        "content/tree/app.py",
        "content/tree/scratch.tmp",
    ]

    # include_ignored=True with custom ignore_patterns applies ONLY custom patterns
    contents3 = _make_contents_mock()
    service3 = RemoteFileService("trainer", contents3)
    service3.upload(
        tree,
        "content/tree",
        recursive=True,
        include_ignored=True,
        ignore_patterns=["*.tmp"],
    )
    assert sorted(
        c.args[1] for c in contents3.upload_with_metadata.call_args_list
    ) == [
        "content/tree/.env",
        "content/tree/app.py",
    ]

    # Single-file upload of an explicitly named .env STILL uploads it directly
    contents4 = _make_contents_mock()
    service4 = RemoteFileService("trainer", contents4)
    single_res = service4.upload(tree / ".env", "content/.env")
    assert single_res.files_transferred == 1
    assert [c.args[1] for c in contents4.upload_with_metadata.call_args_list] == [
        "content/.env"
    ]


def test_download_disk_space_guard_single_file_and_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    assert DEFAULT_DOWNLOAD_MIN_FREE_MB == 512

    contents = MagicMock()
    service = RemoteFileService("trainer", contents)

    # Invalid min_free_mb values rejected before remote stat
    for bad_val in (-1, -100, True):
        with pytest.raises(BetterColabError) as err:
            service.download(
                "content/model.bin",
                tmp_path / "model.bin",
                min_free_mb=bad_val,  # type: ignore[arg-type]
            )
        assert err.value.error.code == "INVALID_MIN_FREE_MB"
        assert err.value.exit_code == ExitCode.USAGE
    contents.stat.assert_not_called()

    # Single file download rejected when free - required < min_free_mb * MiB
    file_size = 100 * 1024 * 1024  # 100 MiB
    contents.stat.return_value = {
        "name": "model.bin",
        "path": "content/model.bin",
        "type": "file",
        "size": file_size,
    }
    monkeypatch.setattr(
        shutil,
        "disk_usage",
        lambda _p: _DiskUsage(
            total=10 * 1024**3,
            used=9 * 1024**3,
            free=550 * 1024 * 1024,  # 550 - 100 = 450 < 512 MiB
        ),
    )

    with pytest.raises(BetterColabError) as disk_err:
        service.download("content/model.bin", tmp_path / "model.bin")
    assert disk_err.value.error.code == "INSUFFICIENT_LOCAL_DISK"
    assert disk_err.value.exit_code == ExitCode.CONFLICT
    assert disk_err.value.error.retryable is False
    assert (
        disk_err.value.error.suggested_action
        == "free_local_disk_space_or_lower_min_free_mb"
    )
    assert disk_err.value.error.details == {
        "available_bytes": 550 * 1024 * 1024,
        "required_bytes": file_size,
        "min_free_bytes": 512 * 1024 * 1024,
    }
    contents.download_with_metadata.assert_not_called()

    # min_free_mb=0 disables the guard even with 0 free bytes
    monkeypatch.setattr(
        shutil,
        "disk_usage",
        lambda _p: _DiskUsage(total=100, used=100, free=0),
    )
    contents.download_with_metadata.return_value = {
        "byte_size": file_size,
        "sha256": "sha256:abc",
    }
    ok_res = service.download(
        "content/model.bin", tmp_path / "model.bin", min_free_mb=0
    )
    assert ok_res.files_transferred == 1
    assert ok_res.byte_size == file_size

    # Lower min_free_mb succeeds when margin is met
    monkeypatch.setattr(
        shutil,
        "disk_usage",
        lambda _p: _DiskUsage(
            total=10 * 1024**3,
            used=9 * 1024**3,
            free=200 * 1024 * 1024,  # 200 - 100 = 100 >= 64 MiB
        ),
    )
    ok_res2 = service.download(
        "content/model.bin", tmp_path / "model2.bin", min_free_mb=64
    )
    assert ok_res2.files_transferred == 1


def test_download_disk_space_guard_recursive_sums_sizes_before_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    contents = MagicMock()
    contents.stat.return_value = {
        "name": "weights",
        "path": "content/weights",
        "type": "directory",
    }
    size_a = 30 * 1024 * 1024
    size_b = 40 * 1024 * 1024
    contents.list_dir.side_effect = [
        {
            "type": "directory",
            "content": [
                {"name": "a.bin", "type": "file", "size": size_a},
                {"name": "sub", "type": "directory"},
            ],
        },
        {
            "type": "directory",
            "content": [
                {"name": "b.bin", "type": "file", "size": size_b},
            ],
        },
    ]

    seen_usage_paths: list[Path] = []

    def fake_disk_usage(path: Path):
        seen_usage_paths.append(Path(path))
        return _DiskUsage(
            total=10 * 1024**3,
            used=9 * 1024**3,
            free=550 * 1024 * 1024,  # 550 - 70 = 480 < 512 MiB
        )

    monkeypatch.setattr(shutil, "disk_usage", fake_disk_usage)

    service = RemoteFileService("trainer", contents)
    target_dir = tmp_path / "not_created_yet" / "weights"
    with pytest.raises(BetterColabError) as disk_err:
        service.download("content/weights", target_dir, recursive=True)

    assert disk_err.value.error.code == "INSUFFICIENT_LOCAL_DISK"
    assert disk_err.value.exit_code == ExitCode.CONFLICT
    assert disk_err.value.error.details == {
        "available_bytes": 550 * 1024 * 1024,
        "required_bytes": size_a + size_b,
        "min_free_bytes": 512 * 1024 * 1024,
    }
    # Pre-flight check must run on an existing ancestor before creating destination dirs
    assert len(seen_usage_paths) == 1
    assert seen_usage_paths[0].exists()
    assert not target_dir.exists()
    contents.download_with_metadata.assert_not_called()

    # Direct helper check for nonexistent deeply nested destination
    _check_local_disk_space(
        tmp_path / "a" / "b" / "c" / "file.bin",
        required_bytes=10 * 1024 * 1024,
        min_free_mb=100,
    )

    # Recursive download with skip_existing excludes already-present files from required_bytes
    existing_dir = tmp_path / "resume_dir"
    existing_dir.mkdir()
    (existing_dir / "a.bin").write_bytes(b"x" * 1024)
    contents_resume = MagicMock()
    contents_resume.stat.return_value = {
        "name": "weights",
        "path": "content/weights",
        "type": "directory",
    }
    contents_resume.list_dir.return_value = {
        "type": "directory",
        "content": [
            {"name": "a.bin", "type": "file", "size": 1024},
            {"name": "b.bin", "type": "file", "size": 20 * 1024 * 1024},
        ],
    }
    contents_resume.download_with_metadata.return_value = {
        "byte_size": 20 * 1024 * 1024,
        "sha256": "sha256:b",
    }
    monkeypatch.setattr(
        shutil,
        "disk_usage",
        lambda _p: _DiskUsage(
            total=10 * 1024**3,
            used=9 * 1024**3,
            free=532 * 1024 * 1024,  # 532 - 20 = 512 >= 512 (would fail if a.bin counted!)
        ),
    )
    resume_service = RemoteFileService("trainer", contents_resume)
    resume_res = resume_service.download(
        "content/weights", existing_dir, recursive=True, skip_existing=True
    )
    assert resume_res.files_skipped == 1
    assert resume_res.files_transferred == 1
