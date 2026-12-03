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
from dataclasses import dataclass
import hashlib
import math
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Any, Callable
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter

from colab_cli.state import SessionState
from colab_cli.utils import get_status_code

UPLOAD_CHUNK_BYTES = 8 * 1024 * 1024
DOWNLOAD_CHUNK_BYTES = 1024 * 1024
DEFAULT_TIMEOUT: tuple[float, float] = (15.0, 120.0)
DEFAULT_RETRIES = 3
RETRY_BACKOFF_BASE_SECONDS = 1.0
MAX_RETRY_BACKOFF_SECONDS = 30.0
_RETRYABLE_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})
_AUTH_STATUS_CODES = frozenset({401, 403})
_SENSITIVE_REASON_MARKERS = (
    "://",
    "?",
    "token",
    "auth",
    "cookie",
    "bearer",
    "secret",
    "key=",
)


@dataclass(frozen=True)
class TransferProgress:
    """Progress snapshot emitted during upload or download."""

    operation: str
    remote_path: str
    bytes_transferred: int
    total_bytes: int
    chunk_index: int
    chunks_total: int
    elapsed_s: float
    file_index: int = 1
    files_total: int = 1
    skipped: bool = False


class ChecksumMismatchError(ValueError):
    """Raised when a downloaded file's SHA-256 does not match expectations."""

    def __init__(self, expected: str, actual: str):
        super().__init__(f"Checksum mismatch: expected {expected}, got {actual}")
        self.expected = expected
        self.actual = actual


def _quote_remote_path(path: str) -> str:
    """Validate and URL-quote a remote path without allowing traversal."""
    if not isinstance(path, str) or "\x00" in path or "\\" in path:
        raise ValueError("Remote path contains unsupported characters")
    segments = [segment for segment in path.strip("/").split("/") if segment]
    if any(segment in {".", ".."} for segment in segments):
        raise ValueError("Remote path must not contain '.' or '..' segments")
    return quote("/".join(segments), safe="/")


def _clean_reason(reason: Any) -> str | None:
    if not isinstance(reason, str):
        return None
    cleaned = reason.strip()[:120]
    if not cleaned:
        return None
    lower = cleaned.lower()
    if any(marker in lower for marker in _SENSITIVE_REASON_MARKERS):
        return None
    if any(ord(ch) < 32 or ord(ch) > 126 for ch in cleaned):
        return None
    return cleaned


def _build_diagnostic_details(
    error: BaseException,
    *,
    elapsed_s: float | None = None,
    chunk_index: int | None = None,
    bytes_transferred: int | None = None,
    attempts: int | None = None,
) -> dict[str, Any]:
    """Return a non-secret, redacted diagnostic dict for a failed file operation."""
    details: dict[str, Any] = {}
    existing = getattr(error, "diagnostic_details", None)
    if isinstance(existing, dict):
        for key in (
            "error_type",
            "status_code",
            "reason",
            "elapsed_s",
            "chunk_index",
            "bytes_transferred",
            "attempts",
        ):
            val = existing.get(key)
            if val is not None:
                details[key] = val
    details["error_type"] = type(error).__name__
    if isinstance(error, Exception):
        status = get_status_code(error)
        if isinstance(status, int) and 100 <= status <= 599:
            details["status_code"] = status
    response = getattr(error, "response", None)
    reason = _clean_reason(getattr(response, "reason", None))
    if reason is not None:
        details["reason"] = reason
    if elapsed_s is not None:
        details["elapsed_s"] = round(max(0.0, float(elapsed_s)), 3)
    if chunk_index is not None:
        details["chunk_index"] = int(chunk_index)
    if bytes_transferred is not None:
        details["bytes_transferred"] = int(bytes_transferred)
    if attempts is not None:
        details["attempts"] = int(attempts)
    return details


def _sanitize_request_error(
    error: requests.RequestException,
    **diag: Any,
) -> requests.RequestException:
    """Strip URLs and query credentials while keeping exception class and response."""
    response = getattr(error, "response", None)
    status = get_status_code(error)
    if isinstance(status, int) and 100 <= status <= 599:
        message = f"Remote Contents request failed (HTTP {status})"
    else:
        message = f"Remote Contents request failed ({type(error).__name__})"
    try:
        sanitized = type(error)(message, response=response)
    except TypeError:
        try:
            sanitized = type(error)(message)
            if response is not None:
                sanitized.response = response
        except TypeError:
            sanitized = requests.RequestException(message, response=response)
    sanitized.diagnostic_details = _build_diagnostic_details(error, **diag)
    return sanitized


def _is_retryable_request_error(error: requests.RequestException) -> bool:
    status = get_status_code(error)
    if isinstance(status, int):
        return status in _RETRYABLE_STATUS_CODES
    return isinstance(
        error,
        (
            requests.exceptions.Timeout,
            requests.exceptions.ConnectionError,
            requests.exceptions.ChunkedEncodingError,
            requests.exceptions.SSLError,
        ),
    )


def _normalize_timeout(
    timeout: float | tuple[float, float],
) -> float | tuple[float, float]:
    if isinstance(timeout, tuple):
        if (
            len(timeout) != 2
            or not all(
                isinstance(v, (int, float))
                and not isinstance(v, bool)
                and math.isfinite(v)
                and v > 0
                for v in timeout
            )
        ):
            raise ValueError("timeout tuple must contain two positive finite numbers")
        return (float(timeout[0]), float(timeout[1]))
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or timeout <= 0
    ):
        raise ValueError("timeout must be a positive finite number")
    value = float(timeout)
    return (min(15.0, value), value)


class ContentsClient:
    def __init__(
        self,
        session_state: SessionState,
        *,
        timeout: float | tuple[float, float] = DEFAULT_TIMEOUT,
        retries: int = DEFAULT_RETRIES,
        chunk_bytes: int | None = None,
        refresh_auth: Callable[[], Any] | None = None,
        http_session: requests.Session | None = None,
        pool_maxsize: int = 4,
        sleep: Callable[[float], None] = time.sleep,
    ):
        if isinstance(retries, bool) or not isinstance(retries, int) or retries < 0:
            raise ValueError("retries must be a non-negative integer")
        if chunk_bytes is not None and (
            isinstance(chunk_bytes, bool)
            or not isinstance(chunk_bytes, int)
            or chunk_bytes <= 0
        ):
            raise ValueError("chunk_bytes must be a positive integer")
        self.base_url = session_state.url.rstrip("/")
        self.token = session_state.token
        self.timeout = _normalize_timeout(timeout)
        self.retries = retries
        self.chunk_bytes = chunk_bytes
        self._refresh_auth = refresh_auth
        self._sleep = sleep
        self._auth_lock = threading.Lock()
        self._auth_generation = 0
        self._retry_state = threading.local()
        self._owns_session = http_session is None
        if http_session is not None:
            self._session = http_session
        else:
            session = requests.Session()
            pool = max(4, int(pool_maxsize))
            adapter = HTTPAdapter(pool_connections=pool, pool_maxsize=pool)
            session.mount("https://", adapter)
            session.mount("http://", adapter)
            self._session = session

    def close(self) -> None:
        if self._owns_session:
            self._session.close()

    def __enter__(self) -> "ContentsClient":
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()

    def _auth_snapshot(self) -> tuple[str, str, int]:
        with self._auth_lock:
            return self.base_url, self.token, self._auth_generation

    def _auth_params(
        self, params: dict[str, Any] | None = None, *, token: str | None = None
    ) -> dict[str, Any]:
        active_token = self.token if token is None else token
        req_params: dict[str, Any] = {
            "authuser": "0",
            "colab-runtime-proxy-token": active_token,
        }
        if params:
            req_params.update(params)
        return req_params

    def _try_refresh_auth(self, seen_generation: int) -> bool:
        with self._auth_lock:
            if self._auth_generation != seen_generation:
                return True
            if self._refresh_auth is None:
                return False
            refreshed = self._refresh_auth()
            if refreshed is None:
                return False
            new_url: str | None = None
            new_token: str | None = None
            if isinstance(refreshed, tuple) and len(refreshed) == 2:
                new_url, new_token = refreshed
            else:
                new_url = getattr(refreshed, "backend_url", None) or getattr(
                    refreshed, "url", None
                )
                new_token = getattr(refreshed, "runtime_token", None) or getattr(
                    refreshed, "token", None
                )
            if not new_token:
                return False
            self.token = str(new_token)
            if new_url:
                self.base_url = str(new_url).rstrip("/")
            self._auth_generation += 1
            return True

    @staticmethod
    def _backoff(retry_index: int) -> float:
        return min(RETRY_BACKOFF_BASE_SECONDS * (2**retry_index), MAX_RETRY_BACKOFF_SECONDS)

    def _raw_request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        json_data: dict[str, Any] | None = None,
        *,
        blind_retries: int | None = None,
        allow_auth_retry: bool = True,
    ):
        # Quote the path, but don't encode slashes so directory paths stay intact
        quoted_path = _quote_remote_path(path)
        max_retries = self.retries if blind_retries is None else blind_retries
        started = time.monotonic()
        attempts = 0
        transient_used = 0
        auth_refreshed = False

        while True:
            attempts += 1
            base_url, token, auth_gen = self._auth_snapshot()
            url = f"{base_url}/api/contents/{quoted_path}"
            req_params = self._auth_params(params, token=token)
            redirect_error: requests.HTTPError | None = None
            try:
                response = self._session.request(
                    method,
                    url,
                    params=req_params,
                    json=json_data,
                    allow_redirects=False,
                    timeout=self.timeout,
                )
                status = get_status_code(response)
                if status == 404:
                    raise FileNotFoundError(f"File or directory not found: {path}")
                if isinstance(status, int) and 300 <= status < 400:
                    redirect_error = requests.HTTPError(
                        f"Unexpected redirect during Contents request (HTTP {status})",
                        response=response,
                    )
                    redirect_error.diagnostic_details = _build_diagnostic_details(
                        redirect_error,
                        elapsed_s=time.monotonic() - started,
                        attempts=attempts,
                    )
                else:
                    response.raise_for_status()
            except requests.RequestException as error:
                status = get_status_code(error)
                if (
                    allow_auth_retry
                    and status in _AUTH_STATUS_CODES
                    and not auth_refreshed
                    and self._refresh_auth is not None
                    and self._try_refresh_auth(auth_gen)
                ):
                    auth_refreshed = True
                    continue
                if transient_used < max_retries and _is_retryable_request_error(error):
                    self._sleep(self._backoff(transient_used))
                    transient_used += 1
                    continue
                raise _sanitize_request_error(
                    error,
                    elapsed_s=time.monotonic() - started,
                    attempts=attempts,
                ) from None

            if redirect_error is not None:
                raise redirect_error
            if method == "DELETE":
                return None
            return response.json()

    def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        json_data: dict[str, Any] | None = None,
    ):
        blind_retries = getattr(self._retry_state, "blind_retries", None)
        allow_auth_retry = getattr(self._retry_state, "allow_auth_retry", True)
        return self._raw_request(
            method,
            path,
            params=params,
            json_data=json_data,
            blind_retries=blind_retries,
            allow_auth_retry=allow_auth_retry,
        )

    def _call_put_single_attempt(
        self,
        remote_path: str,
        payload: dict[str, Any],
    ):
        prev_blind = getattr(self._retry_state, "blind_retries", None)
        prev_auth = getattr(self._retry_state, "allow_auth_retry", True)
        self._retry_state.blind_retries = 0
        self._retry_state.allow_auth_retry = False
        try:
            return self._request("PUT", remote_path, json_data=payload)
        finally:
            self._retry_state.blind_retries = prev_blind
            self._retry_state.allow_auth_retry = prev_auth

    def list_dir(self, path: str):
        return self._request("GET", path)

    def stat(self, path: str) -> dict:
        return self._request("GET", path, params={"content": "0"})

    def mkdir(self, path: str) -> dict:
        return self._request("PUT", path, json_data={"type": "directory"})

    def _send_chunk_safely(
        self,
        *,
        remote_path: str,
        filename: str,
        chunk_bytes: bytes,
        chunk_num: int,
        chunk_ordinal: int,
        offset_before: int,
        started: float,
        file_restarts_used: int,
    ) -> tuple[Any, int, bool]:
        payload = {
            "name": filename,
            "path": remote_path,
            "type": "file",
            "format": "base64",
            "content": base64.b64encode(chunk_bytes).decode("ascii"),
            "chunk": chunk_num,
        }
        # First/single chunk overwrites on Jupyter ("wb"), so normal retries are safe.
        if chunk_num == 1:
            try:
                response = self._request("PUT", remote_path, json_data=payload)
                return response, 1, False
            except requests.RequestException as error:
                error.diagnostic_details = _build_diagnostic_details(
                    error,
                    elapsed_s=time.monotonic() - started,
                    chunk_index=chunk_ordinal,
                    bytes_transferred=offset_before,
                )
                raise

        attempts = 0
        transient_used = 0
        auth_refreshed = False
        while True:
            attempts += 1
            _, _, auth_gen = self._auth_snapshot()
            try:
                response = self._call_put_single_attempt(remote_path, payload)
                return response, attempts, False
            except requests.RequestException as error:
                status = get_status_code(error)
                if (
                    status in _AUTH_STATUS_CODES
                    and not auth_refreshed
                    and self._refresh_auth is not None
                    and self._try_refresh_auth(auth_gen)
                ):
                    auth_refreshed = True
                elif transient_used < self.retries and _is_retryable_request_error(
                    error
                ):
                    self._sleep(self._backoff(transient_used))
                    transient_used += 1
                else:
                    error.diagnostic_details = _build_diagnostic_details(
                        error,
                        elapsed_s=time.monotonic() - started,
                        chunk_index=chunk_ordinal,
                        bytes_transferred=offset_before,
                        attempts=attempts,
                    )
                    raise

                # Before retrying an append chunk, inspect remote size to avoid
                # corrupting the file with duplicate appends.
                try:
                    remote_meta = self.stat(remote_path)
                    remote_size = remote_meta.get("size")
                except FileNotFoundError:
                    remote_size = None
                except requests.RequestException as stat_error:
                    stat_error.diagnostic_details = _build_diagnostic_details(
                        stat_error,
                        elapsed_s=time.monotonic() - started,
                        chunk_index=chunk_ordinal,
                        bytes_transferred=offset_before,
                        attempts=attempts,
                    )
                    raise

                if remote_size == offset_before:
                    continue
                if remote_size == offset_before + len(chunk_bytes):
                    return remote_meta, attempts, False
                if file_restarts_used < max(1, self.retries) and self.retries > 0:
                    return None, attempts, True
                error.diagnostic_details = _build_diagnostic_details(
                    error,
                    elapsed_s=time.monotonic() - started,
                    chunk_index=chunk_ordinal,
                    bytes_transferred=offset_before,
                    attempts=attempts,
                )
                raise

    def _upload_stream(
        self,
        local_path: str,
        remote_path: str,
        *,
        progress: Callable[[TransferProgress], None] | None = None,
        file_index: int = 1,
        files_total: int = 1,
    ) -> tuple[object, dict]:
        filename = remote_path.split("/")[-1]
        chunk_size = self.chunk_bytes if self.chunk_bytes is not None else UPLOAD_CHUNK_BYTES
        total_bytes = os.path.getsize(local_path)
        chunks_total = (
            1 if total_bytes <= chunk_size else math.ceil(total_bytes / chunk_size)
        )
        started = time.monotonic()
        file_restarts = 0

        while True:
            hasher = hashlib.sha256()
            byte_size = 0
            chunks = 0
            restart_file = False
            with open(local_path, "rb") as f:
                chunk_ordinal = 1
                content = f.read(chunk_size)
                while True:
                    following = (
                        f.read(chunk_size) if len(content) == chunk_size else b""
                    )
                    if chunk_ordinal == 1 and not following:
                        chunk_num = 1
                    elif following:
                        chunk_num = chunk_ordinal
                    else:
                        chunk_num = -1
                    offset_before = byte_size
                    response, _attempts, chunk_restart = self._send_chunk_safely(
                        remote_path=remote_path,
                        filename=filename,
                        chunk_bytes=content,
                        chunk_num=chunk_num,
                        chunk_ordinal=chunk_ordinal,
                        offset_before=offset_before,
                        started=started,
                        file_restarts_used=file_restarts,
                    )
                    if chunk_restart:
                        file_restarts += 1
                        restart_file = True
                        break
                    hasher.update(content)
                    byte_size += len(content)
                    chunks += 1
                    if progress is not None:
                        progress(
                            TransferProgress(
                                operation="upload",
                                remote_path=remote_path,
                                bytes_transferred=byte_size,
                                total_bytes=total_bytes,
                                chunk_index=chunk_ordinal,
                                chunks_total=chunks_total,
                                elapsed_s=time.monotonic() - started,
                                file_index=file_index,
                                files_total=files_total,
                            )
                        )
                    if not following:
                        return response, {
                            "byte_size": byte_size,
                            "sha256": f"sha256:{hasher.hexdigest()}",
                            "chunks": chunks,
                        }
                    content = following
                    chunk_ordinal += 1
            if not restart_file:
                break

    def upload(self, local_path: str, remote_path: str, **kwargs: Any):
        response, _meta = self._upload_stream(local_path, remote_path, **kwargs)
        return response

    def upload_with_metadata(
        self, local_path: str, remote_path: str, **kwargs: Any
    ) -> dict:
        _response, meta = self._upload_stream(local_path, remote_path, **kwargs)
        return meta

    def download_with_metadata(
        self,
        remote_path: str,
        local_path: str,
        *,
        expected_sha256: str | None = None,
        progress: Callable[[TransferProgress], None] | None = None,
        file_index: int = 1,
        files_total: int = 1,
    ) -> dict:
        started = time.monotonic()
        attempts = 0
        transient_used = 0
        auth_refreshed_stream = False

        while True:
            attempts += 1
            bytes_transferred = 0
            try:
                meta = self._raw_request(
                    "GET",
                    remote_path,
                    params={"content": "0"},
                    blind_retries=0,
                    allow_auth_retry=True,
                )
            except requests.RequestException as error:
                if transient_used < self.retries and _is_retryable_request_error(
                    error
                ):
                    self._sleep(self._backoff(transient_used))
                    transient_used += 1
                    continue
                error.diagnostic_details = _build_diagnostic_details(
                    error,
                    elapsed_s=time.monotonic() - started,
                    bytes_transferred=0,
                    attempts=attempts,
                )
                raise

            if meta.get("type") == "directory":
                raise IsADirectoryError(f"Cannot download a directory: {remote_path}")
            dest = Path(local_path)
            if dest.is_dir():
                raise IsADirectoryError(f"Local destination is a directory: {local_path}")

            expected_size = meta.get("size")
            total_bytes = expected_size if isinstance(expected_size, int) else 0
            quoted_path = _quote_remote_path(remote_path)
            base_url, token, auth_gen = self._auth_snapshot()
            files_url = f"{base_url}/files/{quoted_path}"
            req_params = self._auth_params({"download": "1"}, token=token)

            try:
                response = self._session.request(
                    "GET",
                    files_url,
                    params=req_params,
                    stream=True,
                    allow_redirects=False,
                    timeout=self.timeout,
                )
            except requests.RequestException as error:
                if transient_used < self.retries and _is_retryable_request_error(
                    error
                ):
                    self._sleep(self._backoff(transient_used))
                    transient_used += 1
                    continue
                raise _sanitize_request_error(
                    error,
                    elapsed_s=time.monotonic() - started,
                    bytes_transferred=0,
                    attempts=attempts,
                ) from None

            tmp_path: str | None = None
            retry_loop = False
            try:
                status = get_status_code(response)
                if status == 404:
                    raise FileNotFoundError(
                        f"File or directory not found: {remote_path}"
                    )
                if (
                    status in _AUTH_STATUS_CODES
                    and not auth_refreshed_stream
                    and self._refresh_auth is not None
                    and self._try_refresh_auth(auth_gen)
                ):
                    auth_refreshed_stream = True
                    retry_loop = True
                    continue
                if isinstance(status, int) and 300 <= status < 400:
                    err = requests.HTTPError(
                        f"Unexpected redirect during file download (HTTP {status})",
                        response=response,
                    )
                    err.diagnostic_details = _build_diagnostic_details(
                        err,
                        elapsed_s=time.monotonic() - started,
                        bytes_transferred=0,
                        attempts=attempts,
                    )
                    raise err
                try:
                    response.raise_for_status()
                except requests.HTTPError as error:
                    if transient_used < self.retries and _is_retryable_request_error(
                        error
                    ):
                        self._sleep(self._backoff(transient_used))
                        transient_used += 1
                        retry_loop = True
                        continue
                    raise _sanitize_request_error(
                        error,
                        elapsed_s=time.monotonic() - started,
                        bytes_transferred=0,
                        attempts=attempts,
                    ) from None

                with tempfile.NamedTemporaryFile(
                    dir=dest.parent,
                    prefix=".bc-download-",
                    delete=False,
                ) as tmp:
                    tmp_path = tmp.name
                    hasher = hashlib.sha256()
                    byte_size = 0
                    chunks_seen = 0
                    last_reported = 0
                    try:
                        for chunk in response.iter_content(
                            chunk_size=DOWNLOAD_CHUNK_BYTES
                        ):
                            if not chunk:
                                continue
                            tmp.write(chunk)
                            hasher.update(chunk)
                            byte_size += len(chunk)
                            bytes_transferred = byte_size
                            chunks_seen += 1
                            if progress is not None and (
                                byte_size - last_reported >= 4 * DOWNLOAD_CHUNK_BYTES
                            ):
                                last_reported = byte_size
                                progress(
                                    TransferProgress(
                                        operation="download",
                                        remote_path=remote_path,
                                        bytes_transferred=byte_size,
                                        total_bytes=total_bytes,
                                        chunk_index=chunks_seen,
                                        chunks_total=0,
                                        elapsed_s=time.monotonic() - started,
                                        file_index=file_index,
                                        files_total=files_total,
                                    )
                                )
                    except requests.RequestException as error:
                        if (
                            transient_used < self.retries
                            and _is_retryable_request_error(error)
                        ):
                            self._sleep(self._backoff(transient_used))
                            transient_used += 1
                            retry_loop = True
                            continue
                        raise _sanitize_request_error(
                            error,
                            elapsed_s=time.monotonic() - started,
                            bytes_transferred=bytes_transferred,
                            attempts=attempts,
                        ) from None
                    tmp.flush()
                    os.fsync(tmp.fileno())

                if isinstance(expected_size, int) and byte_size != expected_size:
                    raise OSError(
                        f"Downloaded size mismatch for {remote_path}: "
                        f"expected {expected_size}, got {byte_size}"
                    )
                digest = hasher.hexdigest()
                if expected_sha256 is not None:
                    expected_hex = expected_sha256.removeprefix("sha256:").lower()
                    if digest.lower() != expected_hex:
                        raise ChecksumMismatchError(expected_hex, digest)

                os.replace(tmp_path, dest)
                tmp_path = None
                if progress is not None:
                    progress(
                        TransferProgress(
                            operation="download",
                            remote_path=remote_path,
                            bytes_transferred=byte_size,
                            total_bytes=total_bytes or byte_size,
                            chunk_index=max(1, chunks_seen),
                            chunks_total=max(1, chunks_seen),
                            elapsed_s=time.monotonic() - started,
                            file_index=file_index,
                            files_total=files_total,
                        )
                    )
                return {"byte_size": byte_size, "sha256": f"sha256:{digest}"}
            finally:
                close = getattr(response, "close", None)
                if callable(close):
                    close()
                if tmp_path is not None:
                    try:
                        os.unlink(tmp_path)
                    except FileNotFoundError:
                        pass
            if not retry_loop:
                break

    def download(self, remote_path: str, local_path: str, **kwargs: Any):
        self.download_with_metadata(remote_path, local_path, **kwargs)

    def rm(self, remote_path: str):
        self._request("DELETE", remote_path)
