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
import io
import json
from urllib.parse import quote

import requests

from colab_cli.state import SessionState
from colab_cli.utils import get_status_code

# (connect, read) seconds. The read timeout bounds each wait for response
# bytes. urllib3 applies the connect timeout to the socket writes of the
# request body, so _request sends a body as a file object, which goes out in
# small writes with a timeout each; a body passed as bytes is written in one
# call that would have to finish within the connect timeout. Neither timeout
# bounds a whole transfer, so large uploads/downloads still finish, while a
# dropped connection fails instead of hanging forever.
REQUEST_TIMEOUT = (30, 300)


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

        body = None
        headers = None
        if json_data is not None:
            body = io.BytesIO(json.dumps(json_data, allow_nan=False).encode())
            headers = {"Content-Type": "application/json"}

        try:
            response = requests.request(
                method,
                url,
                params=req_params,
                data=body,
                headers=headers,
                timeout=REQUEST_TIMEOUT,
            )
        except requests.RequestException as e:
            msg = f"Request failed ({type(e).__name__}) for {method} {path}"
            try:
                raise type(e)(msg, request=e.request, response=e.response) from None
            except TypeError:
                raise requests.RequestException(
                    msg, request=e.request, response=e.response
                ) from None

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
        data = self._request("GET", remote_path, params={"content": "1"})

        if data.get("type") == "directory":
            raise IsADirectoryError(f"Cannot download a directory: {remote_path}")

        content = data.get("content", "")
        fmt = data.get("format")

        if fmt == "base64":
            content_bytes = base64.b64decode(content)
        elif fmt == "json":
            content_bytes = json.dumps(content, indent=2).encode("utf-8")
        else:
            # Assume text if it's not base64 explicitly encoded
            content_bytes = str(content).encode("utf-8")

        with open(local_path, "wb") as f:
            f.write(content_bytes)

    def rm(self, remote_path: str):
        self._request("DELETE", remote_path)
