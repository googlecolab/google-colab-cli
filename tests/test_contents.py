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
import requests
from requests import Response
from colab_cli.contents import DOWNLOAD_CHUNK_BYTES, REQUEST_TIMEOUT, ContentsClient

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
    return ContentsClient(session)


@patch("colab_cli.contents.requests.request")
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
        timeout=REQUEST_TIMEOUT,
    )
    assert res["type"] == "directory"
    assert len(res["content"]) == 2


@patch("colab_cli.contents.requests.request")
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
        timeout=REQUEST_TIMEOUT,
    )


@patch("colab_cli.contents.requests.request")
def test_404_error(mock_request, client):
    mock_resp = MagicMock(spec=Response)
    mock_resp.status_code = 404
    mock_request.return_value = mock_resp

    with pytest.raises(FileNotFoundError):
        client.list_dir("nonexistent")


@patch("colab_cli.contents.requests.request")
def test_download_file_streams_via_files_endpoint(mock_request, client, tmp_path):
    meta_resp = MagicMock(spec=Response)
    meta_resp.status_code = 200
    meta_resp.json.return_value = {"name": "test.bin", "type": "file"}

    stream_resp = MagicMock(spec=Response)
    stream_resp.status_code = 200
    stream_resp.__enter__.return_value = stream_resp
    stream_resp.__exit__.return_value = False
    stream_resp.iter_content.return_value = iter([b"Hello ", b"", b"world!"])

    mock_request.side_effect = [meta_resp, stream_resp]

    local_file = tmp_path / "test.bin"
    client.download("content/test.bin", str(local_file))

    assert mock_request.call_count == 2
    assert mock_request.call_args_list[0].args == (
        "GET",
        "https://fake-endpoint.colab.dev/api/contents/content/test.bin",
    )
    assert mock_request.call_args_list[0].kwargs["params"]["content"] == "0"
    assert mock_request.call_args_list[1].args == (
        "GET",
        "https://fake-endpoint.colab.dev/files/content/test.bin",
    )
    stream_kwargs = mock_request.call_args_list[1].kwargs
    assert stream_kwargs["stream"] is True
    assert stream_kwargs["headers"]["X-Colab-Runtime-Proxy-Token"] == "test-token"
    assert "colab-runtime-proxy-token" not in stream_kwargs["params"]
    stream_resp.iter_content.assert_called_once_with(chunk_size=DOWNLOAD_CHUNK_BYTES)
    assert local_file.read_bytes() == b"Hello world!"


@patch("colab_cli.contents.requests.request")
def test_download_rejects_directory_without_streaming(mock_request, client, tmp_path):
    meta_resp = MagicMock(spec=Response)
    meta_resp.status_code = 200
    meta_resp.json.return_value = {"name": "folder", "type": "directory"}
    mock_request.return_value = meta_resp

    with pytest.raises(IsADirectoryError):
        client.download("content/folder", str(tmp_path / "folder"))

    assert mock_request.call_count == 1


@patch("colab_cli.contents.requests.request")
def test_download_cleans_up_part_file_on_mid_stream_error(
    mock_request, client, tmp_path
):
    meta_resp = MagicMock(spec=Response)
    meta_resp.status_code = 200
    meta_resp.json.return_value = {"name": "big.gguf", "type": "file"}

    def broken_chunks(chunk_size):
        yield b"partial-data"
        raise requests.ConnectionError("stream dropped with test-token")

    stream_resp = MagicMock(spec=Response)
    stream_resp.status_code = 200
    stream_resp.__enter__.return_value = stream_resp
    stream_resp.__exit__.return_value = False
    stream_resp.iter_content.side_effect = broken_chunks

    mock_request.side_effect = [meta_resp, stream_resp]

    local_file = tmp_path / "big.gguf"
    local_file.write_bytes(b"existing-good-copy")

    with pytest.raises(requests.ConnectionError) as exc_info:
        client.download("content/big.gguf", str(local_file))

    assert "test-token" not in str(exc_info.value)
    assert local_file.read_bytes() == b"existing-good-copy"
    assert [p.name for p in tmp_path.iterdir()] == ["big.gguf"]


@patch("colab_cli.contents.requests.request")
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
        timeout=REQUEST_TIMEOUT,
    )


def test_request_times_out_when_server_stops_responding(client, monkeypatch):
    # A server that accepts the connection but never answers (e.g. the network
    # dropped mid-transfer) must not make upload/download hang forever.
    import socket
    import threading

    import requests

    import colab_cli.contents as contents

    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    client.base_url = f"http://127.0.0.1:{server.getsockname()[1]}"
    monkeypatch.setattr(contents, "REQUEST_TIMEOUT", (0.01, 0.01))

    errors = []

    def call():
        try:
            client.list_dir("content")
        except Exception as e:
            errors.append(e)

    worker = threading.Thread(target=call, daemon=True)
    worker.start()
    worker.join(1)
    server.close()

    assert not worker.is_alive(), "request hung with no timeout"
    assert isinstance(errors[0], requests.exceptions.Timeout)


@patch("colab_cli.contents.requests.request")
def test_http_error_omits_proxy_token_url(mock_request, client):
    resp = Response()
    resp.status_code = 403
    resp.reason = "Forbidden"
    resp.url = (
        "https://fake-endpoint.colab.dev/api/contents/content/secret.txt"
        "?authuser=0&colab-runtime-proxy-token=test-token"
    )
    mock_request.return_value = resp

    with pytest.raises(requests.HTTPError) as exc_info:
        client.list_dir("content/secret.txt")

    err = exc_info.value
    assert err.response is resp
    assert err.__cause__ is None
    assert "403" in str(err)
    assert "Forbidden" in str(err)
    assert "content/secret.txt" in str(err)
    assert "test-token" not in str(err)
    assert "colab-runtime-proxy-token" not in str(err)


@patch("colab_cli.contents.requests.request")
def test_transport_error_omits_proxy_token_url(mock_request, client):
    req = requests.Request(
        "GET",
        "https://fake-endpoint.colab.dev/api/contents/content/secret.txt"
        "?authuser=0&colab-runtime-proxy-token=test-token",
    ).prepare()
    mock_request.side_effect = requests.ConnectionError(
        "HTTPSConnectionPool(host='fake-endpoint.colab.dev', port=443): "
        "Max retries exceeded with url: /api/contents/content/secret.txt"
        "?authuser=0&colab-runtime-proxy-token=test-token",
        request=req,
    )

    with pytest.raises(requests.ConnectionError) as exc_info:
        client.list_dir("content/secret.txt")

    err = exc_info.value
    assert err.request is req
    assert err.__cause__ is None
    assert "ConnectionError" in str(err)
    assert "content/secret.txt" in str(err)
    assert "test-token" not in str(err)
    assert "colab-runtime-proxy-token" not in str(err)
