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
import json
from unittest.mock import MagicMock, patch

import pytest
import requests
from requests import Response
from colab_cli.contents import REQUEST_TIMEOUT, ContentsClient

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
def test_download_file(mock_request, client, tmp_path):
    mock_resp = MagicMock(spec=Response)
    mock_resp.status_code = 200

    # Mocking a base64 encoded response
    content_bytes = b"Hello world!"
    b64_content = base64.b64encode(content_bytes).decode("ascii")

    mock_resp.json.return_value = {
        "name": "test.txt",
        "type": "file",
        "format": "base64",
        "content": b64_content,
    }
    mock_request.return_value = mock_resp

    local_file = tmp_path / "test.txt"
    client.download("content/test.txt", str(local_file))

    mock_request.assert_called_once_with(
        "GET",
        "https://fake-endpoint.colab.dev/api/contents/content/test.txt",
        params={
            "authuser": "0",
            "colab-runtime-proxy-token": "test-token",
            "content": "1",
        },
        json=None,
        timeout=REQUEST_TIMEOUT,
    )

    assert local_file.read_bytes() == content_bytes


@patch("colab_cli.contents.requests.request")
def test_download_notebook_json_format(mock_request, client, tmp_path):
    """Downloading a format=json payload serializes valid 2-space indented JSON."""
    notebook_doc = {
        "cells": [
            {"cell_type": "markdown", "metadata": {}, "source": ["# Demo"]},
            {
                "cell_type": "code",
                "execution_count": 1,
                "metadata": {},
                "outputs": [],
                "source": ["x = 42\n", "print(x)"],
            },
        ],
        "metadata": {"kernelspec": {"display_name": "Python 3", "name": "python3"}},
        "nbformat": 4,
        "nbformat_minor": 5,
    }
    mock_resp = MagicMock(spec=Response)
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "name": "demo.ipynb",
        "type": "notebook",
        "format": "json",
        "content": notebook_doc,
    }
    mock_request.return_value = mock_resp

    local_file = tmp_path / "demo.ipynb"
    client.download("content/demo.ipynb", str(local_file))

    raw = local_file.read_text(encoding="utf-8")
    assert json.loads(raw) == notebook_doc
    assert raw == json.dumps(notebook_doc, indent=2)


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


def test_upload_dir(client, tmp_path):
    (tmp_path / "sub" / "empty").mkdir(parents=True)
    (tmp_path / "a.txt").write_text("a")
    (tmp_path / "sub" / "b.txt").write_text("b")
    (tmp_path / "sub" / "linked_dir").symlink_to(tmp_path)

    with patch.object(client, "_request") as mock_request:
        client.upload_dir(str(tmp_path), "content/proj")

    puts = [
        (call.args[1], call.kwargs["json_data"]["type"])
        for call in mock_request.call_args_list
    ]
    assert puts == [
        ("content/proj", "directory"),
        ("content/proj/a.txt", "file"),
        ("content/proj/sub", "directory"),
        ("content/proj/sub/b.txt", "file"),
        ("content/proj/sub/empty", "directory"),
    ]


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
