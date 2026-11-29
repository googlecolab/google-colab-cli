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
from colab_cli.contents import REQUEST_TIMEOUT, ContentsClient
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
def test_win32_list_dir_normalizes_backslashes(mock_request, client, monkeypatch):
    monkeypatch.setattr("colab_cli.contents.sys.platform", "win32")
    mock_resp = MagicMock(spec=Response)
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"name": "dir", "type": "directory", "content": []}
    mock_request.return_value = mock_resp

    client.list_dir(r"content\sub\dir")

    mock_request.assert_called_once_with(
        "GET",
        "https://fake-endpoint.colab.dev/api/contents/content/sub/dir",
        params={"authuser": "0", "colab-runtime-proxy-token": "test-token"},
        json=None,
        timeout=REQUEST_TIMEOUT,
    )


@patch("colab_cli.contents.requests.request")
def test_win32_upload_normalizes_backslashes(
    mock_request, client, tmp_path, monkeypatch
):
    monkeypatch.setattr("colab_cli.contents.sys.platform", "win32")
    mock_resp = MagicMock(spec=Response)
    mock_resp.status_code = 200
    mock_request.return_value = mock_resp

    local_file = tmp_path / "script.py"
    content_bytes = b"print('hi')\n"
    local_file.write_bytes(content_bytes)

    client.upload(str(local_file), r"content\dir\script.py")

    expected_b64 = base64.b64encode(content_bytes).decode("ascii")
    mock_request.assert_called_once_with(
        "PUT",
        "https://fake-endpoint.colab.dev/api/contents/content/dir/script.py",
        params={"authuser": "0", "colab-runtime-proxy-token": "test-token"},
        json={
            "name": "script.py",
            "path": "content/dir/script.py",
            "type": "file",
            "format": "base64",
            "content": expected_b64,
            "chunk": 1,
        },
        timeout=REQUEST_TIMEOUT,
    )


@patch("colab_cli.contents.requests.request")
def test_win32_download_and_rm_normalize_backslashes(
    mock_request, client, tmp_path, monkeypatch
):
    monkeypatch.setattr("colab_cli.contents.sys.platform", "win32")
    download_resp = MagicMock(spec=Response)
    download_resp.status_code = 200
    download_resp.json.return_value = {
        "name": "test.txt",
        "type": "file",
        "format": "base64",
        "content": base64.b64encode(b"data").decode("ascii"),
    }
    rm_resp = MagicMock(spec=Response)
    rm_resp.status_code = 204
    mock_request.side_effect = [download_resp, rm_resp]

    local_file = tmp_path / "test.txt"
    client.download(r"content\dir\test.txt", str(local_file))
    client.rm(r"content\dir\test.txt")

    assert local_file.read_bytes() == b"data"
    assert (
        mock_request.call_args_list[0].args[1]
        == "https://fake-endpoint.colab.dev/api/contents/content/dir/test.txt"
    )
    assert (
        mock_request.call_args_list[1].args[1]
        == "https://fake-endpoint.colab.dev/api/contents/content/dir/test.txt"
    )


@patch("colab_cli.contents.requests.request")
def test_posix_preserves_backslashes_in_remote_path(
    mock_request, client, tmp_path, monkeypatch
):
    monkeypatch.setattr("colab_cli.contents.sys.platform", "linux")
    list_resp = MagicMock(spec=Response)
    list_resp.status_code = 200
    list_resp.json.return_value = {"name": r"content\weird", "type": "file"}
    upload_resp = MagicMock(spec=Response)
    upload_resp.status_code = 200
    mock_request.side_effect = [list_resp, upload_resp]

    client.list_dir(r"content\weird")

    local_file = tmp_path / "f.txt"
    local_file.write_bytes(b"abc")
    client.upload(str(local_file), r"content/a\b.txt")

    assert (
        mock_request.call_args_list[0].args[1]
        == "https://fake-endpoint.colab.dev/api/contents/content%5Cweird"
    )
    upload_call = mock_request.call_args_list[1]
    assert (
        upload_call.args[1]
        == "https://fake-endpoint.colab.dev/api/contents/content/a%5Cb.txt"
    )
    assert upload_call.kwargs["json"]["name"] == r"a\b.txt"
    assert upload_call.kwargs["json"]["path"] == r"content/a\b.txt"
