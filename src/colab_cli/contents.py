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
import os
import tempfile
from urllib.parse import quote

import requests

from colab_cli.state import SessionState
from colab_cli.utils import get_status_code

# (connect, read) seconds. The read timeout bounds the wait between bytes, not
# the whole transfer, so large uploads/downloads still finish; a dropped
# connection fails instead of hanging forever.
REQUEST_TIMEOUT = (30, 300)
DOWNLOAD_CHUNK_BYTES = 1024 * 1024


def _raise_sanitized_request_error(
    e: requests.RequestException, method: str, path: str
) -> None:
    msg = f"Request failed ({type(e).__name__}) for {method} {path}"
    try:
        raise type(e)(msg, request=e.request, response=e.response) from None
    except TypeError:
        raise requests.RequestException(
            msg, request=e.request, response=e.response
        ) from None


def _check_response(response: requests.Response, method: str, path: str) -> None:
    if get_status_code(response) == 404:
        raise FileNotFoundError(f"File or directory not found: {path}")

    try:
        response.raise_for_status()
    except requests.HTTPError as e:
        status = get_status_code(response)
        reason = getattr(response, "reason", None)
        detail = f" {reason}" if isinstance(reason, str) and reason else ""
        raise requests.HTTPError(
            f"HTTP {status}{detail} for {method} {path}",
            request=e.request,
            response=e.response,
        ) from None


class ContentsClient:
    def __init__(self, session_state: SessionState):
        self.base_url = session_state.url.rstrip("/")
        self.token = session_state.token

    def _request(
        self, method: str, path: str, params: dict = None, json_data: dict = None
    ):
        # Quote the path, but don't encode slashes so directory paths stay intact
        quoted_path = quote(path.strip("/"), safe="/")
        url = f"{self.base_url}/api/contents/{quoted_path}"

        req_params = {"authuser": "0", "colab-runtime-proxy-token": self.token}
        if params:
            req_params.update(params)

        try:
            response = requests.request(
                method, url, params=req_params, json=json_data, timeout=REQUEST_TIMEOUT
            )
        except requests.RequestException as e:
            _raise_sanitized_request_error(e, method, path)

        _check_response(response, method, path)

        # DELETE doesn't return JSON
        if method == "DELETE":
            return None

        return response.json()

    def list_dir(self, path: str):
        return self._request("GET", path)

    def upload(self, local_path: str, remote_path: str):
        with open(local_path, "rb") as f:
            content = f.read()

        b64_content = base64.b64encode(content).decode("ascii")
        filename = remote_path.split("/")[-1]

        payload = {
            "name": filename,
            "path": remote_path,
            "type": "file",
            "format": "base64",
            "content": b64_content,
            "chunk": 1,
        }

        return self._request("PUT", remote_path, json_data=payload)

    def download(self, remote_path: str, local_path: str):
        meta = self._request("GET", remote_path, params={"content": "0"})
        if meta.get("type") == "directory":
            raise IsADirectoryError(f"Cannot download a directory: {remote_path}")

        quoted_path = quote(remote_path.strip("/"), safe="/")
        url = f"{self.base_url}/files/{quoted_path}"
        headers = {
            "X-Colab-Runtime-Proxy-Token": self.token,
            "X-Colab-Client-Agent": "colab-cli",
        }
        req_params = {"authuser": "0"}

        try:
            response = requests.request(
                "GET",
                url,
                headers=headers,
                params=req_params,
                stream=True,
                timeout=REQUEST_TIMEOUT,
            )
        except requests.RequestException as e:
            _raise_sanitized_request_error(e, "GET", remote_path)

        tmp_path = None
        try:
            with response:
                _check_response(response, "GET", remote_path)
                dest_dir = os.path.dirname(os.path.abspath(local_path)) or "."
                with tempfile.NamedTemporaryFile(
                    dir=dest_dir,
                    prefix=".colab-download-",
                    suffix=".part",
                    delete=False,
                ) as tmp_file:
                    tmp_path = tmp_file.name
                    for chunk in response.iter_content(chunk_size=DOWNLOAD_CHUNK_BYTES):
                        if chunk:
                            tmp_file.write(chunk)
            os.replace(tmp_path, local_path)
            tmp_path = None
        except requests.RequestException as e:
            _raise_sanitized_request_error(e, "GET", remote_path)
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def rm(self, remote_path: str):
        self._request("DELETE", remote_path)
