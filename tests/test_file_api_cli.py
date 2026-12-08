import hashlib
import inspect
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests
from typer.testing import CliRunner

from better_colab import (
    BetterColabClient,
    BetterColabError,
    FileDeleteResult,
    FileListResult,
    FileStatResult,
    FileTransferResult,
)
from better_colab.cli import app
from better_colab.errors import ExitCode
from colab_cli.contents import ChecksumMismatchError


runner = CliRunner()


def _payload(result) -> dict:
    lines = result.stdout.splitlines()
    assert len(lines) == 1, result.stdout
    return json.loads(lines[0])


def _connection(name="trainer"):
    return SimpleNamespace(
        name=name,
        endpoint="ep-1",
        url="https://runtime.example",
        token="SECRET-TOKEN-CANARY",
        backend_url="https://runtime.example",
        runtime_token="SECRET-TOKEN-CANARY",
    )


def test_file_ls_is_bounded_cursor_paged_and_allowlisted(mocker):
    client = BetterColabClient()
    mocker.patch.object(client, "_session_connection", return_value=_connection())
    contents = mocker.Mock()
    contents.list_dir.return_value = {
        "type": "directory",
        "content": [
            {
                "name": "z.bin",
                "path": "content/z.bin",
                "type": "file",
                "size": 12,
                "last_modified": "2026-11-30T00:00:00Z",
                "extra_secret": "SECRET-TOKEN-CANARY",
            },
            {
                "name": "a_dir",
                "path": "content/a_dir",
                "type": "directory",
            },
            {
                "name": "a.py",
                "path": "content/a.py",
                "type": "file",
                "size": 5,
            },
        ],
    }
    mocker.patch("better_colab.client.ContentsClient", return_value=contents)

    page1 = client.file_ls("trainer", "content", limit=2)
    page2 = client.file_ls("trainer", "content", cursor=page1.next_cursor, limit=2)

    assert isinstance(page1, FileListResult)
    assert [item.name for item in page1.items] == ["a_dir", "a.py"]
    assert page1.next_cursor is not None
    assert [item.name for item in page2.items] == ["z.bin"]
    assert page2.next_cursor is None
    assert "SECRET-TOKEN-CANARY" not in json.dumps(page2.to_wire())


def test_file_stat_and_mkdir_return_typed_models(mocker):
    client = BetterColabClient()
    mocker.patch.object(client, "_session_connection", return_value=_connection())
    contents = mocker.Mock()
    contents.stat.side_effect = [
        {"name": "weights.pt", "path": "content/weights.pt", "type": "file", "size": 42},
        FileNotFoundError("missing"),
    ]
    contents.mkdir.return_value = {
        "name": "sub",
        "path": "content/sub",
        "type": "directory",
    }
    mocker.patch("better_colab.client.ContentsClient", return_value=contents)

    stat_result = client.file_stat("trainer", "content/weights.pt")
    mkdir_result = client.file_mkdir("trainer", "content/sub")

    assert isinstance(stat_result, FileStatResult)
    assert stat_result.size == 42
    assert isinstance(mkdir_result, FileStatResult)
    assert mkdir_result.type == "directory"
    contents.mkdir.assert_called_once_with("content/sub")


def test_file_upload_and_download_single_file_verify_sha(mocker, tmp_path):
    client = BetterColabClient()
    mocker.patch.object(client, "_session_connection", return_value=_connection())
    src = tmp_path / "src.bin"
    payload = b"hello-stream"
    src.write_bytes(payload)
    digest = f"sha256:{hashlib.sha256(payload).hexdigest()}"

    contents = mocker.Mock()
    contents.upload_with_metadata.return_value = {
        "byte_size": len(payload),
        "sha256": digest,
        "chunks": 1,
    }
    contents.stat.return_value = {"name": "src.bin", "type": "file", "size": len(payload)}
    contents.download_with_metadata.return_value = {
        "byte_size": len(payload),
        "sha256": digest,
    }
    mocker.patch("better_colab.client.ContentsClient", return_value=contents)

    up = client.file_upload("trainer", src, "content/src.bin")
    down = client.file_download(
        "trainer",
        "content/src.bin",
        tmp_path / "dest.bin",
        expected_sha256=digest,
    )

    assert isinstance(up, FileTransferResult)
    assert up.sha256 == digest
    assert up.chunks == 1
    assert up.files_transferred == 1
    assert isinstance(down, FileTransferResult)
    assert down.byte_size == len(payload)
    assert down.sha256 == digest


def test_file_recursive_upload_download_and_rm(mocker, tmp_path):
    client = BetterColabClient()
    mocker.patch.object(client, "_session_connection", return_value=_connection())
    local_dir = tmp_path / "pkg"
    (local_dir / "sub").mkdir(parents=True)
    (local_dir / "a.txt").write_bytes(b"aaa")
    (local_dir / "sub" / "b.txt").write_bytes(b"bbbbb")

    contents = mocker.Mock()
    contents.stat.side_effect = [
        FileNotFoundError("content/pkg"),
        FileNotFoundError("content/pkg/sub"),
        {"name": "pkg", "path": "content/pkg", "type": "directory"},
    ]
    contents.mkdir.side_effect = [
        {"name": "pkg", "path": "content/pkg", "type": "directory"},
        {"name": "sub", "path": "content/pkg/sub", "type": "directory"},
    ]
    contents.upload_with_metadata.side_effect = [
        {"byte_size": 3, "sha256": "sha256:1", "chunks": 1},
        {"byte_size": 5, "sha256": "sha256:2", "chunks": 1},
    ]
    contents.list_dir.side_effect = [
        {
            "type": "directory",
            "content": [
                {"name": "a.txt", "type": "file"},
                {"name": "sub", "type": "directory"},
            ],
        },
        {"type": "directory", "content": [{"name": "b.txt", "type": "file"}]},
        {
            "type": "directory",
            "content": [
                {"name": "a.txt", "type": "file"},
                {"name": "sub", "type": "directory"},
            ],
        },
        {"type": "directory", "content": [{"name": "b.txt", "type": "file"}]},
    ]
    contents.download_with_metadata.side_effect = [
        {"byte_size": 3, "sha256": "sha256:1"},
        {"byte_size": 5, "sha256": "sha256:2"},
    ]
    mocker.patch("better_colab.client.ContentsClient", return_value=contents)

    up = client.file_upload("trainer", local_dir, "content/pkg", recursive=True)
    assert up.files_transferred == 2
    assert up.byte_size == 8
    assert up.directories_created == 2

    out_dir = tmp_path / "out"
    down = client.file_download("trainer", "content/pkg", out_dir, recursive=True)
    assert down.files_transferred == 2
    assert down.byte_size == 8
    assert (out_dir / "sub").is_dir()

    deleted = client.file_rm("trainer", "content/pkg", recursive=True)
    assert isinstance(deleted, FileDeleteResult)
    assert deleted.deleted is True
    assert deleted.deleted_count == 4
    assert [call.args[0] for call in contents.rm.call_args_list] == [
        "content/pkg/a.txt",
        "content/pkg/sub/b.txt",
        "content/pkg/sub",
        "content/pkg",
    ]


def test_file_errors_sanitize_tokens_and_reject_unsafe_paths(mocker, tmp_path):
    client = BetterColabClient()
    mocker.patch.object(client, "_session_connection", return_value=_connection())
    contents = mocker.Mock()
    response = MagicMock(status_code=502)
    contents.stat.side_effect = requests.HTTPError(
        "https://runtime.example/api/contents/content/f?colab-runtime-proxy-token=SECRET-TOKEN-CANARY",
        response=response,
    )
    mocker.patch("better_colab.client.ContentsClient", return_value=contents)

    with pytest.raises(BetterColabError) as err:
        client.file_stat("trainer", "content/f")
    assert err.value.error.code == "FILE_OPERATION_FAILED"
    assert "HTTP 502" in err.value.error.message
    assert err.value.error.details is not None
    assert err.value.error.details["error_type"] == "HTTPError"
    assert err.value.error.details["status_code"] == 502
    assert isinstance(err.value.error.details["elapsed_s"], float)
    assert "SECRET-TOKEN-CANARY" not in err.value.error.message
    assert "runtime.example" not in err.value.error.message
    assert "SECRET-TOKEN-CANARY" not in json.dumps(err.value.error.to_wire())
    assert "runtime.example" not in json.dumps(err.value.error.to_wire())

    # Traversal entry name rejected during recursive download
    contents.stat.side_effect = None
    contents.stat.return_value = {"name": "dir", "type": "directory"}
    contents.list_dir.return_value = {
        "type": "directory",
        "content": [{"name": "../escape.txt", "type": "file"}],
    }
    with pytest.raises(BetterColabError) as unsafe:
        client.file_download("trainer", "content/dir", tmp_path / "out", recursive=True)
    assert unsafe.value.error.code == "UNSAFE_REMOTE_PATH"
    assert unsafe.value.exit_code == ExitCode.CONFLICT

    # Checksum mismatch mapped cleanly
    contents.stat.return_value = {"name": "f.bin", "type": "file", "size": 3}
    contents.download_with_metadata.side_effect = ChecksumMismatchError("aaa", "bbb")
    with pytest.raises(BetterColabError) as bad_sha:
        client.file_download("trainer", "content/f.bin", tmp_path / "f.bin")
    assert bad_sha.value.error.code == "CHECKSUM_MISMATCH"
    assert bad_sha.value.exit_code == ExitCode.CONFLICT


def test_file_cli_json_and_capabilities_parity(mocker, monkeypatch, tmp_path):
    setup_logging = mocker.patch("colab_cli.cli.setup_logging")
    mocker.patch(
        "better_colab.durable_commands.BetterColabClient.file_ls",
        return_value=FileListResult(session="trainer", path="content", type="directory", items=[]),
    )
    mocker.patch(
        "better_colab.durable_commands.BetterColabClient.file_rm",
        return_value=FileDeleteResult(session="trainer", path="content/x", deleted=True, deleted_count=1),
    )

    ls_res = runner.invoke(app, ["file", "ls", "--session", "trainer", "--format=json"])
    rm_res = runner.invoke(app, ["file", "rm", "content/x", "--session", "trainer", "--format=json"])
    cap_res = runner.invoke(app, ["capabilities", "file.download", "--format=json"])

    assert ls_res.exit_code == 0
    assert _payload(ls_res)["result"] == {
        "session": "trainer",
        "path": "content",
        "type": "directory",
        "items": [],
    }
    assert rm_res.exit_code == 0
    assert _payload(rm_res)["result"] == {
        "session": "trainer",
        "path": "content/x",
        "deleted": True,
        "deleted_count": 1,
    }
    assert cap_res.exit_code == 0
    assert _payload(cap_res)["result"]["commands"][0]["name"] == "file download"
    setup_logging.assert_not_called()


def test_file_cli_stat_mkdir_upload_download_forwarding(mocker, tmp_path):
    stat_mock = mocker.patch(
        "better_colab.durable_commands.BetterColabClient.file_stat",
        return_value=FileStatResult(
            session="trainer", path="content/a.txt", name="a.txt", type="file", size=10
        ),
    )
    mkdir_mock = mocker.patch(
        "better_colab.durable_commands.BetterColabClient.file_mkdir",
        return_value=FileStatResult(
            session="trainer", path="content/sub", name="sub", type="directory"
        ),
    )
    up_mock = mocker.patch(
        "better_colab.durable_commands.BetterColabClient.file_upload",
        return_value=FileTransferResult(
            session="trainer",
            operation="upload",
            local_path=str(tmp_path / "in.bin"),
            remote_path="content/in.bin",
            byte_size=4,
            files_transferred=1,
            sha256="sha256:" + "a" * 64,
            chunks=1,
        ),
    )
    down_mock = mocker.patch(
        "better_colab.durable_commands.BetterColabClient.file_download",
        return_value=FileTransferResult(
            session="trainer",
            operation="download",
            local_path=str(tmp_path / "out.bin"),
            remote_path="content/in.bin",
            byte_size=4,
            files_transferred=1,
            sha256="sha256:" + "a" * 64,
        ),
    )

    stat_res = runner.invoke(app, ["file", "stat", "content/a.txt", "-s", "trainer", "--format=json"])
    mkdir_res = runner.invoke(app, ["file", "mkdir", "content/sub", "-s", "trainer", "--format=json"])
    up_res = runner.invoke(
        app,
        ["file", "upload", str(tmp_path / "in.bin"), "content/in.bin", "-s", "trainer", "--recursive", "--format=json"],
    )
    down_res = runner.invoke(
        app,
        [
            "file",
            "download",
            "content/in.bin",
            str(tmp_path / "out.bin"),
            "-s",
            "trainer",
            "--expected-sha256",
            "sha256:" + "a" * 64,
            "--format=json",
        ],
    )

    assert stat_res.exit_code == 0 and _payload(stat_res)["result"]["size"] == 10
    assert mkdir_res.exit_code == 0 and _payload(mkdir_res)["result"]["type"] == "directory"
    assert up_res.exit_code == 0 and _payload(up_res)["result"]["operation"] == "upload"
    assert down_res.exit_code == 0 and _payload(down_res)["result"]["operation"] == "download"
    stat_mock.assert_called_once_with("trainer", "content/a.txt")
    mkdir_mock.assert_called_once_with("trainer", "content/sub")
    up_mock.assert_called_once_with("trainer", tmp_path / "in.bin", "content/in.bin", recursive=True)
    down_mock.assert_called_once_with(
        "trainer",
        "content/in.bin",
        tmp_path / "out.bin",
        recursive=False,
        expected_sha256="sha256:" + "a" * 64,
    )


def test_file_upload_rejects_local_symlink_and_mkdir_creates_parents(mocker, tmp_path):
    client = BetterColabClient()
    mocker.patch.object(client, "_session_connection", return_value=_connection())
    contents = mocker.Mock()
    mocker.patch("better_colab.client.ContentsClient", return_value=contents)

    root_dir = tmp_path / "tree"
    root_dir.mkdir()
    real_file = tmp_path / "outside.txt"
    real_file.write_text("outside")
    (root_dir / "link.txt").symlink_to(real_file)

    contents.stat.return_value = {"name": "tree", "type": "directory"}
    with pytest.raises(BetterColabError) as symlink_err:
        client.file_upload("trainer", root_dir, "content/tree", recursive=True)
    assert symlink_err.value.error.code == "UNSAFE_LOCAL_SYMLINK"

    # Nested mkdir creates missing parent top-down before leaf without triggering HTTP 500
    contents.stat.side_effect = [
        FileNotFoundError("content/p1/p2"),
        FileNotFoundError("content/p1"),
    ]
    contents.mkdir.side_effect = [
        {"name": "p1", "path": "content/p1", "type": "directory"},
        {"name": "p2", "path": "content/p1/p2", "type": "directory"},
    ]
    res = client.file_mkdir("trainer", "content/p1/p2")
    assert res.path == "content/p1/p2"
    assert [c.args[0] for c in contents.mkdir.call_args_list] == [
        "content/p1",
        "content/p1/p2",
    ]


def test_file_upload_skip_existing_concurrency_and_progress(mocker, tmp_path):
    client = BetterColabClient()
    mocker.patch.object(client, "_session_connection", return_value=_connection())
    local_dir = tmp_path / "dataset"
    local_dir.mkdir()
    (local_dir / "already.bin").write_bytes(b"12345")
    (local_dir / "changed.bin").write_bytes(b"1234567")
    (local_dir / "new.bin").write_bytes(b"123")

    contents = mocker.Mock()
    contents.stat.side_effect = [
        {"name": "already.bin", "type": "file", "size": 5},
        {"name": "dataset", "type": "directory"},
    ]
    contents.list_dir.return_value = {
        "type": "directory",
        "content": [
            {"name": "already.bin", "type": "file", "size": 5},
            {"name": "changed.bin", "type": "file", "size": 2},
        ],
    }

    def fake_upload_with_metadata(local_file, remote_file, *, progress=None, file_index=1, files_total=1):
        with open(local_file, "rb") as handle:
            size = len(handle.read())
        return {
            "byte_size": size,
            "sha256": f"sha256:{size}",
            "chunks": 1,
        }

    contents.upload_with_metadata.side_effect = fake_upload_with_metadata
    mocker.patch("better_colab.client.ContentsClient", return_value=contents)

    single_skipped = client.file_upload(
        "trainer", local_dir / "already.bin", "content/already.bin", skip_existing=True
    )
    assert single_skipped.files_transferred == 0
    assert single_skipped.files_skipped == 1
    assert single_skipped.bytes_skipped == 5

    dir_res = client.file_upload(
        "trainer",
        local_dir,
        "content/dataset",
        recursive=True,
        skip_existing=True,
        concurrency=2,
    )
    assert dir_res.files_transferred == 2
    assert dir_res.byte_size == 10
    assert dir_res.files_skipped == 1
    assert dir_res.bytes_skipped == 5


def test_file_upload_compress_and_cli_progress_stderr_only(mocker, tmp_path):
    src = tmp_path / "src_dir"
    src.mkdir()
    (src / "a.txt").write_bytes(b"hello compress" * 10)

    client = BetterColabClient()
    mocker.patch.object(client, "_session_connection", return_value=_connection())
    contents = mocker.Mock()
    contents.upload_with_metadata.return_value = {
        "byte_size": 100,
        "sha256": "sha256:abc",
        "chunks": 1,
    }
    mocker.patch("better_colab.client.ContentsClient", return_value=contents)
    exec_mock = mocker.patch.object(
        client,
        "start_execution",
        return_value=SimpleNamespace(state="finished", error_name=None, error_value=None),
    )

    with pytest.raises(BetterColabError) as conflict:
        client.file_upload(
            "trainer", src, "content/dst", recursive=True, compress=True, skip_existing=True
        )
    assert conflict.value.error.code == "CONFLICTING_FLAGS"

    compressed = client.file_upload(
        "trainer", src, "content/dst", recursive=True, compress=True
    )
    assert compressed.operation == "upload"
    assert compressed.files_transferred == 1
    exec_mock.assert_called_once()
    bound = inspect.signature(BetterColabClient.start_execution).bind(
        client, *exec_mock.call_args.args, **exec_mock.call_args.kwargs
    )
    assert bound.arguments["session"] == "trainer"
    contents.rm.assert_called_once()

    # CLI --progress --format=json writes valid single-line JSON on stdout and progress on stderr
    from colab_cli.contents import TransferProgress

    def emit_progress(*_args, progress=None, **_kwargs):
        if progress is not None:
            progress(
                TransferProgress(
                    operation="upload",
                    remote_path="content/f.bin",
                    bytes_transferred=5 * 1024 * 1024,
                    total_bytes=10 * 1024 * 1024,
                    chunk_index=1,
                    chunks_total=2,
                    elapsed_s=2.0,
                )
            )
        return FileTransferResult(
            session="trainer",
            operation="upload",
            local_path=str(src / "a.txt"),
            remote_path="content/f.bin",
            byte_size=10 * 1024 * 1024,
            files_transferred=1,
        )

    mocker.patch("better_colab.durable_commands.BetterColabClient.file_upload", side_effect=emit_progress)
    res = runner.invoke(
        app,
        [
            "file",
            "upload",
            str(src / "a.txt"),
            "content/f.bin",
            "-s",
            "trainer",
            "--progress",
            "--format=json",
        ],
    )
    assert res.exit_code == 0
    assert _payload(res)["result"]["byte_size"] == 10 * 1024 * 1024
    assert "content/f.bin" in res.stderr
    assert "SECRET-TOKEN-CANARY" not in res.stderr

