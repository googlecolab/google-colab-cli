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
import hashlib
from unittest.mock import MagicMock, patch

import pytest
import requests
from colab_cli.contents import (
    DEFAULT_TIMEOUT,
    ChecksumMismatchError,
    ContentsClient,
)
from requests import Response

from colab_cli.state import SessionState


@pytest.fixture
def session():
    return SessionState(
        name="test-session",
        token="test-token",
        url="https://fake-endpoint.colab.dev",
        endpoint="endpoint",
    )


@pytest.fixture
def client(session):
    return ContentsClient(session, retries=0, sleep=lambda _s: None)


@patch("requests.Session.request")
def test_list_dir(mock_request, client):
    mock_resp = MagicMock(spec=Response)
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "name": "content",
        "type": "directory",
        "content": [
            {"name": "file.txt", "type": "file"},
            {"name": "dir", "type": "directory"},
        ],
    }
    mock_request.return_value = mock_resp

    res = client.list_dir("content")

    mock_request.assert_called_once_with(
        "GET",
        "https://fake-endpoint.colab.dev/api/contents/content",
        params={"authuser": "0", "colab-runtime-proxy-token": "test-token"},
        json=None,
        allow_redirects=False,
        timeout=DEFAULT_TIMEOUT,
    )
    assert res["type"] == "directory"
    assert len(res["content"]) == 2


@patch("requests.Session.request")
def test_rm_file(mock_request, client):
    mock_resp = MagicMock(spec=Response)
    mock_resp.status_code = 204
    mock_request.return_value = mock_resp

    client.rm("content/file.txt")

    mock_request.assert_called_once_with(
        "DELETE",
        "https://fake-endpoint.colab.dev/api/contents/content/file.txt",
        params={"authuser": "0", "colab-runtime-proxy-token": "test-token"},
        json=None,
        allow_redirects=False,
        timeout=DEFAULT_TIMEOUT,
    )


@patch("requests.Session.request")
def test_404_error(mock_request, client):
    mock_resp = MagicMock(spec=Response)
    mock_resp.status_code = 404
    mock_request.return_value = mock_resp

    with pytest.raises(FileNotFoundError):
        client.list_dir("nonexistent")


@patch("requests.Session.request")
def test_download_file(mock_request, client, tmp_path):
    content_bytes = b"Hello world!"
    stat_resp = MagicMock(spec=Response)
    stat_resp.status_code = 200
    stat_resp.json.return_value = {
        "name": "test.txt",
        "type": "file",
        "size": len(content_bytes),
    }

    stream_resp = MagicMock(spec=Response)
    stream_resp.status_code = 200
    stream_resp.iter_content.return_value = [b"Hello ", b"", b"world!"]

    mock_request.side_effect = [stat_resp, stream_resp]

    local_file = tmp_path / "test.txt"
    client.download("content/test.txt", str(local_file))

    assert mock_request.call_count == 2
    assert mock_request.call_args_list[0].args == (
        "GET",
        "https://fake-endpoint.colab.dev/api/contents/content/test.txt",
    )
    assert mock_request.call_args_list[0].kwargs == {
        "params": {
            "authuser": "0",
            "colab-runtime-proxy-token": "test-token",
            "content": "0",
        },
        "json": None,
        "allow_redirects": False,
        "timeout": DEFAULT_TIMEOUT,
    }
    assert mock_request.call_args_list[1].args == (
        "GET",
        "https://fake-endpoint.colab.dev/files/content/test.txt",
    )
    assert mock_request.call_args_list[1].kwargs == {
        "params": {
            "authuser": "0",
            "colab-runtime-proxy-token": "test-token",
            "download": "1",
        },
        "stream": True,
        "allow_redirects": False,
        "timeout": DEFAULT_TIMEOUT,
    }
    stream_resp.close.assert_called_once()
    assert local_file.read_bytes() == content_bytes


@patch("requests.Session.request")
def test_upload_file(mock_request, client, tmp_path):
    mock_resp = MagicMock(spec=Response)
    mock_resp.status_code = 200
    mock_request.return_value = mock_resp

    local_file = tmp_path / "test.txt"
    content_bytes = b"Hello upload!"
    local_file.write_bytes(content_bytes)

    client.upload(str(local_file), "content/test.txt")

    expected_b64 = base64.b64encode(content_bytes).decode("ascii")

    mock_request.assert_called_once_with(
        "PUT",
        "https://fake-endpoint.colab.dev/api/contents/content/test.txt",
        params={"authuser": "0", "colab-runtime-proxy-token": "test-token"},
        json={
            "name": "test.txt",
            "path": "content/test.txt",
            "type": "file",
            "format": "base64",
            "content": expected_b64,
            "chunk": 1,
        },
        allow_redirects=False,
        timeout=DEFAULT_TIMEOUT,
    )


@pytest.mark.parametrize("data", [b"123456789", b"12345678"])
def test_large_upload_bounds_requests_and_finishes_chunk_protocol(
    client, tmp_path, monkeypatch, data
):
    monkeypatch.setattr("colab_cli.contents.UPLOAD_CHUNK_BYTES", 4, raising=False)
    local = tmp_path / "large.bin"
    local.write_bytes(data)
    calls = []
    monkeypatch.setattr(
        client,
        "_request",
        lambda method, path, **kwargs: calls.append(kwargs["json_data"]),
    )
    client.upload(str(local), "content/large.bin")
    assert len(calls) >= 2
    assert calls[0]["chunk"] == 1
    assert calls[-1]["chunk"] == -1
    pieces = [base64.b64decode(call["content"]) for call in calls]
    assert b"".join(pieces) == data
    assert max(map(len, pieces)) <= 4


@patch("requests.Session.request")
def test_stat_and_mkdir_requests(mock_request, client):
    stat_resp = MagicMock(spec=Response)
    stat_resp.status_code = 200
    stat_resp.json.return_value = {"name": "a.txt", "type": "file", "size": 5}
    mkdir_resp = MagicMock(spec=Response)
    mkdir_resp.status_code = 201
    mkdir_resp.json.return_value = {"name": "sub", "type": "directory"}
    mock_request.side_effect = [stat_resp, mkdir_resp]

    assert client.stat("content/a.txt")["size"] == 5
    assert client.mkdir("content/sub")["type"] == "directory"

    assert mock_request.call_args_list[0].kwargs["params"]["content"] == "0"
    assert mock_request.call_args_list[1].args[0] == "PUT"
    assert mock_request.call_args_list[1].kwargs["json"] == {"type": "directory"}


@pytest.mark.parametrize("data", [b"", b"small", b"12345678", b"123456789"])
def test_upload_with_metadata_computes_exact_sha_size_and_chunks(
    client, tmp_path, monkeypatch, data
):
    monkeypatch.setattr("colab_cli.contents.UPLOAD_CHUNK_BYTES", 4, raising=False)
    local = tmp_path / "data.bin"
    local.write_bytes(data)
    monkeypatch.setattr(client, "_request", lambda *args, **kwargs: {"ok": True})

    meta = client.upload_with_metadata(str(local), "content/data.bin")

    expected_chunks = 1 if len(data) <= 4 else (len(data) + 3) // 4
    assert meta == {
        "byte_size": len(data),
        "sha256": f"sha256:{hashlib.sha256(data).hexdigest()}",
        "chunks": expected_chunks,
    }


@patch("requests.Session.request")
def test_download_directory_raises_without_streaming_files_endpoint(
    mock_request, client, tmp_path
):
    stat_resp = MagicMock(spec=Response)
    stat_resp.status_code = 200
    stat_resp.json.return_value = {"name": "dir", "type": "directory"}
    mock_request.return_value = stat_resp

    with pytest.raises(IsADirectoryError):
        client.download("content/dir", str(tmp_path / "dir"))

    assert mock_request.call_count == 1


@patch("requests.Session.request")
def test_download_streaming_verifies_sha_and_writes_atomically(
    mock_request, client, tmp_path, monkeypatch
):
    monkeypatch.setattr("colab_cli.contents.DOWNLOAD_CHUNK_BYTES", 3, raising=False)
    payload = b"streaming-payload-bytes"
    digest = hashlib.sha256(payload).hexdigest()

    stat_resp = MagicMock(spec=Response)
    stat_resp.status_code = 200
    stat_resp.json.return_value = {"name": "f.bin", "type": "file", "size": len(payload)}

    stream_resp = MagicMock(spec=Response)
    stream_resp.status_code = 200
    stream_resp.iter_content.return_value = [
        payload[i : i + 3] for i in range(0, len(payload), 3)
    ]

    mock_request.side_effect = [stat_resp, stream_resp]
    dest = tmp_path / "f.bin"
    dest.write_bytes(b"existing-data")

    meta = client.download_with_metadata(
        "content/f.bin",
        str(dest),
        expected_sha256=f"sha256:{digest}",
    )

    assert meta == {"byte_size": len(payload), "sha256": f"sha256:{digest}"}
    assert dest.read_bytes() == payload
    stream_resp.iter_content.assert_called_once_with(chunk_size=3)
    assert list(tmp_path.iterdir()) == [dest]


@pytest.mark.parametrize(
    "scenario",
    ["size_mismatch", "checksum_mismatch", "redirect", "stream_error"],
)
@patch("requests.Session.request")
def test_download_failures_preserve_existing_file_and_clean_tempfiles(
    mock_request, client, tmp_path, scenario
):
    payload = b"remote-bytes"
    stat_resp = MagicMock(spec=Response)
    stat_resp.status_code = 200
    stat_resp.json.return_value = {
        "name": "f.bin",
        "type": "file",
        "size": 999 if scenario == "size_mismatch" else len(payload),
    }

    stream_resp = MagicMock(spec=Response)
    if scenario == "redirect":
        stream_resp.status_code = 302
        expected_exc = requests.HTTPError
    elif scenario == "stream_error":
        stream_resp.status_code = 200

        def broken_iter(chunk_size=1):
            yield b"partial"
            raise requests.ConnectionError("https://vm/files/f?colab-runtime-proxy-token=test-token")

        stream_resp.iter_content.side_effect = broken_iter
        expected_exc = requests.RequestException
    elif scenario == "size_mismatch":
        stream_resp.status_code = 200
        stream_resp.iter_content.return_value = [payload]
        expected_exc = OSError
    else:
        stream_resp.status_code = 200
        stream_resp.iter_content.return_value = [payload]
        expected_exc = ChecksumMismatchError

    mock_request.side_effect = [stat_resp, stream_resp]
    dest = tmp_path / "f.bin"
    dest.write_bytes(b"keep-original")

    with pytest.raises(expected_exc) as exc_info:
        client.download_with_metadata(
            "content/f.bin",
            str(dest),
            expected_sha256=("0" * 64) if scenario == "checksum_mismatch" else None,
        )

    assert "test-token" not in str(exc_info.value)
    assert dest.read_bytes() == b"keep-original"
    assert list(tmp_path.iterdir()) == [dest]
    stream_resp.close.assert_called_once()


def test_contents_client_reuses_session_and_refreshes_on_401(session):
    http_session = MagicMock(spec=requests.Session)
    expired_resp = MagicMock(spec=Response, status_code=401, reason="Unauthorized")
    expired_resp.raise_for_status.side_effect = requests.HTTPError(
        "401 Unauthorized", response=expired_resp
    )
    ok_resp = MagicMock(spec=Response, status_code=200, reason="OK")
    ok_resp.json.return_value = {"name": "content", "type": "directory", "content": []}
    http_session.request.side_effect = [expired_resp, ok_resp]

    refresh_calls = 0

    def refresh_auth():
        nonlocal refresh_calls
        refresh_calls += 1
        return SimpleNamespace_url_token(
            "https://refreshed-endpoint.colab.dev", "refreshed-token"
        )

    def SimpleNamespace_url_token(url, token):
        from types import SimpleNamespace

        return SimpleNamespace(backend_url=url, runtime_token=token)

    with ContentsClient(
        session,
        retries=0,
        http_session=http_session,
        refresh_auth=refresh_auth,
    ) as pooled:
        result = pooled.list_dir("content")

    assert result["type"] == "directory"
    assert refresh_calls == 1
    assert pooled.token == "refreshed-token"
    assert pooled.base_url == "https://refreshed-endpoint.colab.dev"
    first_call, second_call = http_session.request.call_args_list
    assert first_call.kwargs["params"]["colab-runtime-proxy-token"] == "test-token"
    assert second_call.kwargs["params"]["colab-runtime-proxy-token"] == "refreshed-token"


@pytest.mark.parametrize("mode", ["not_committed", "already_committed", "mismatch_restart"])
def test_upload_retries_chunk_safely_with_stat_verification(
    session, tmp_path, mode
):
    payload = b"AAAA" + b"BBBB" + b"CCCC"
    local = tmp_path / "chunked.bin"
    local.write_bytes(payload)

    http_session = MagicMock(spec=requests.Session)
    remote_written = bytearray()

    def fake_request(method, url, params=None, json=None, timeout=None, **_kwargs):
        resp = MagicMock(spec=Response)
        if method == "GET":
            assert params.get("content") == "0"
            if len(remote_written) == 0 and mode == "mismatch_restart":
                resp.status_code = 200
                resp.json.return_value = {"type": "file", "size": 999}
                return resp
            resp.status_code = 200
            resp.json.return_value = {"type": "file", "size": len(remote_written)}
            return resp
        assert method == "PUT"
        chunk_num = json["chunk"]
        raw = base64.b64decode(json["content"])
        if chunk_num == 1:
            remote_written[:] = raw
            resp.status_code = 200
            resp.json.return_value = {"size": len(remote_written)}
            return resp
        if chunk_num == 2 and not getattr(fake_request, "failed_once", False):
            fake_request.failed_once = True
            if mode == "already_committed":
                remote_written.extend(raw)
                raise requests.ReadTimeout("timeout after commit")
            if mode == "not_committed":
                raise requests.ReadTimeout("timeout before commit")
            # mismatch_restart: simulate unexpected partial write before error
            remote_written.extend(raw[:1])
            raise requests.ConnectionError("broken mid-chunk")
        remote_written.extend(raw)
        resp.status_code = 200
        resp.json.return_value = {"size": len(remote_written)}
        return resp

    if mode == "mismatch_restart":
        # On stat during recovery after corrupt write return wrong size, then rebuild on chunk=1
        original_fake = fake_request

        def mismatch_request(method, url, params=None, json=None, timeout=None, **_kwargs):
            return original_fake(method, url, params=params, json=json, timeout=timeout)

        http_session.request.side_effect = mismatch_request
    else:
        http_session.request.side_effect = fake_request

    progress_events = []
    client = ContentsClient(
        session,
        retries=2,
        chunk_bytes=4,
        http_session=http_session,
        sleep=lambda _s: None,
    )
    meta = client.upload_with_metadata(
        str(local),
        "content/chunked.bin",
        progress=progress_events.append,
    )

    assert meta["byte_size"] == len(payload)
    assert bytes(remote_written) == payload
    assert progress_events[-1].bytes_transferred == len(payload)
    assert progress_events[-1].total_bytes == len(payload)
    assert progress_events[-1].chunks_total == 3


def test_upload_failure_sets_redacted_diagnostic_details(session, tmp_path):
    payload = b"AAAA" + b"BBBB"
    local = tmp_path / "fail.bin"
    local.write_bytes(payload)
    canary_url = "https://secret-canary.colab.dev/api/contents"
    canary_tok = "CANARY-PROXY-SECRET-123"
    reason_canary = f"Bad Proxy token={canary_tok}"

    http_session = MagicMock(spec=requests.Session)
    put_ok = MagicMock(spec=Response, status_code=200, reason="OK")
    put_ok.json.return_value = {"size": 4}
    put_fail_resp = MagicMock(spec=Response, status_code=502, reason=reason_canary)
    put_fail_resp.raise_for_status.side_effect = requests.HTTPError(
        f"{canary_url}?colab-runtime-proxy-token={canary_tok}",
        response=put_fail_resp,
    )
    http_session.request.side_effect = [put_ok, put_fail_resp]

    client = ContentsClient(
        session,
        retries=0,
        chunk_bytes=4,
        http_session=http_session,
        sleep=lambda _s: None,
    )
    with pytest.raises(requests.HTTPError) as raised:
        client.upload_with_metadata(str(local), "content/fail.bin")

    diag = raised.value.diagnostic_details
    assert diag["error_type"] == "HTTPError"
    assert diag["status_code"] == 502
    assert diag["chunk_index"] == 2
    assert diag["bytes_transferred"] == 4
    assert diag["attempts"] == 1
    assert isinstance(diag["elapsed_s"], float)
    assert "reason" not in diag  # stripped because reason contained token/secret
    assert canary_tok not in str(raised.value)
    assert canary_tok not in repr(diag)
    assert canary_url not in repr(diag)


def test_download_retries_transient_error_and_refreshes_401(session, tmp_path):
    payload = b"download-retry-payload"
    http_session = MagicMock(spec=requests.Session)

    stat_401 = MagicMock(spec=Response, status_code=401, reason="Unauthorized")
    stat_401.raise_for_status.side_effect = requests.HTTPError(
        "401", response=stat_401
    )
    stat_ok = MagicMock(spec=Response, status_code=200, reason="OK")
    stat_ok.json.return_value = {
        "name": "d.bin",
        "type": "file",
        "size": len(payload),
    }
    stream_ok = MagicMock(spec=Response, status_code=200, reason="OK")
    stream_ok.iter_content.return_value = [payload]

    http_session.request.side_effect = [
        stat_401,
        stat_ok,
        requests.ReadTimeout("blip"),
        stat_ok,
        stream_ok,
    ]
    from types import SimpleNamespace

    client = ContentsClient(
        session,
        retries=1,
        http_session=http_session,
        refresh_auth=lambda: SimpleNamespace(
            backend_url=session.url, runtime_token="new-dl-token"
        ),
        sleep=lambda _s: None,
    )
    dest = tmp_path / "d.bin"
    events = []
    meta = client.download_with_metadata(
        "content/d.bin",
        str(dest),
        expected_sha256=f"sha256:{hashlib.sha256(payload).hexdigest()}",
        progress=events.append,
    )

    assert dest.read_bytes() == payload
    assert meta["byte_size"] == len(payload)
    assert events and events[-1].bytes_transferred == len(payload)


def test_raw_request_rejects_redirect_without_token_leak(session):
    http_session = MagicMock(spec=requests.Session)
    redirect_resp = MagicMock(
        spec=Response,
        status_code=302,
        reason="Redirect to https://evil.example/?leak=1",
        headers={"Location": "https://evil.example/?leak=1"},
    )
    http_session.request.return_value = redirect_resp

    client = ContentsClient(
        session,
        retries=2,
        http_session=http_session,
        sleep=lambda _s: None,
    )
    with pytest.raises(requests.HTTPError) as raised:
        client.list_dir("content")

    http_session.request.assert_called_once()
    diag = raised.value.diagnostic_details
    assert diag["status_code"] == 302
    assert "reason" not in diag
    assert "test-token" not in str(raised.value)
    assert "evil.example" not in str(raised.value)
    assert "evil.example" not in repr(diag)


def test_contents_client_rejects_unsafe_remote_paths(session, tmp_path):
    http_session = MagicMock(spec=requests.Session)
    local = tmp_path / "payload.bin"
    local.write_bytes(b"abc")
    client = ContentsClient(session, retries=0, http_session=http_session)

    with pytest.raises(ValueError):
        client.list_dir("../etc/passwd")
    with pytest.raises(ValueError):
        client.stat("a/./b")
    with pytest.raises(ValueError):
        client.upload(str(local), "a\\b")
    with pytest.raises(ValueError):
        client.download("a\x00b", str(tmp_path / "out.bin"))

    http_session.request.assert_not_called()
