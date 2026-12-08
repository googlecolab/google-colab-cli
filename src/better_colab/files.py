"""Terminal-independent remote file operations over Jupyter Contents."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
import fnmatch
import hashlib
import os
from pathlib import Path
import shutil
import time
from typing import Any

from colab_cli.contents import (
    ChecksumMismatchError,
    ContentsClient,
    TransferProgress,
    _build_diagnostic_details,
)
from colab_cli.utils import get_status_code

from better_colab.errors import BetterColabError, ExitCode, api_error
from better_colab.models import (
    FileDeleteResult,
    FileEntry,
    FileListResult,
    FileStatResult,
    FileTransferResult,
)
from better_colab.protocol import (
    DEFAULT_NOTEBOOK_CELL_LIMIT,
    MAX_COLLECTION_LIMIT,
    page_items,
)


DEFAULT_UPLOAD_IGNORE_PATTERNS: tuple[str, ...] = (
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
)
DEFAULT_DOWNLOAD_MIN_FREE_MB = 512


def _matches_ignore_pattern(
    rel_posix: str,
    name: str,
    patterns: Sequence[str],
) -> bool:
    """Return True if a relative POSIX path, basename, or any path segment matches."""
    if not patterns:
        return False
    segments = [seg for seg in rel_posix.split("/") if seg]
    for pattern in patterns:
        if (
            fnmatch.fnmatch(name, pattern)
            or fnmatch.fnmatch(rel_posix, pattern)
            or any(fnmatch.fnmatch(segment, pattern) for segment in segments)
        ):
            return True
    return False


def _effective_upload_ignore_patterns(
    *,
    include_ignored: bool,
    ignore_patterns: Sequence[str] | None,
) -> tuple[str, ...]:
    extra = tuple(ignore_patterns) if ignore_patterns is not None else ()
    if include_ignored:
        return extra
    if not extra:
        return DEFAULT_UPLOAD_IGNORE_PATTERNS
    return DEFAULT_UPLOAD_IGNORE_PATTERNS + extra


def _resolve_min_free_mb(min_free_mb: int | None) -> int:
    if min_free_mb is None:
        return DEFAULT_DOWNLOAD_MIN_FREE_MB
    if isinstance(min_free_mb, bool) or not isinstance(min_free_mb, int) or min_free_mb < 0:
        raise api_error(
            "INVALID_MIN_FREE_MB",
            "min_free_mb must be a non-negative integer",
            exit_code=ExitCode.USAGE,
            retryable=False,
            suggested_action="use_a_non_negative_min_free_mb",
        )
    return min_free_mb


def _existing_ancestor(path: Path) -> Path:
    candidate = path.resolve(strict=False)
    while not candidate.exists():
        parent = candidate.parent
        if parent == candidate:
            break
        candidate = parent
    return candidate


def _check_local_disk_space(
    destination: Path,
    *,
    required_bytes: int,
    min_free_mb: int,
) -> None:
    """Verify sufficient local disk space remains after a planned download."""
    if min_free_mb == 0:
        return
    ancestor = _existing_ancestor(destination)
    usage = shutil.disk_usage(ancestor)
    available_bytes = int(usage.free)
    req_bytes = max(0, int(required_bytes))
    min_free_bytes = int(min_free_mb) * 1024 * 1024
    if available_bytes - req_bytes < min_free_bytes:
        raise api_error(
            "INSUFFICIENT_LOCAL_DISK",
            (
                "Insufficient local disk space for download: "
                f"{available_bytes} bytes available, requires {req_bytes} bytes "
                f"plus {min_free_bytes} bytes minimum free margin"
            ),
            exit_code=ExitCode.CONFLICT,
            retryable=False,
            suggested_action="free_local_disk_space_or_lower_min_free_mb",
            details={
                "available_bytes": available_bytes,
                "required_bytes": req_bytes,
                "min_free_bytes": min_free_bytes,
            },
        )


def normalize_remote_path(path: str) -> str:
    """Normalize a remote Colab path and reject traversal or null bytes."""
    if not isinstance(path, str) or "\x00" in path or "\\" in path:
        raise api_error(
            "UNSAFE_REMOTE_PATH",
            "Remote path contains unsupported characters",
            exit_code=ExitCode.CONFLICT,
            retryable=False,
            suggested_action="use_a_valid_remote_path",
        )
    stripped = path.strip("/")
    if not stripped:
        return "content"
    segments = [segment for segment in stripped.split("/") if segment]
    if any(segment in {".", ".."} for segment in segments):
        raise api_error(
            "UNSAFE_REMOTE_PATH",
            "Remote path must not contain '.' or '..' segments",
            exit_code=ExitCode.CONFLICT,
            retryable=False,
            suggested_action="use_a_normalized_remote_path",
        )
    return "/".join(segments)


def _validate_remote_entry_name(name: Any) -> str:
    if (
        not isinstance(name, str)
        or not name
        or name in {".", ".."}
        or "/" in name
        or "\\" in name
        or "\x00" in name
    ):
        raise api_error(
            "UNSAFE_REMOTE_PATH",
            "Remote directory listing contained an unsafe entry name",
            exit_code=ExitCode.CONFLICT,
            retryable=False,
            suggested_action="inspect_remote_directory",
        )
    return name


def _sanitized_failure_message(error: Exception) -> str:
    status = get_status_code(error)
    if isinstance(status, int) and 100 <= status <= 599:
        return f"Remote file operation failed (HTTP {status})"
    return f"Remote file operation failed ({type(error).__name__})"


def file_error_details(
    error: BaseException, *, elapsed_s: float | None = None
) -> dict[str, Any]:
    """Build non-secret diagnostic details for any failed file operation."""
    return _build_diagnostic_details(error, elapsed_s=elapsed_s)


def _stat_model(session_name: str, path: str, data: dict[str, Any]) -> FileStatResult:
    fallback_name = path.rsplit("/", 1)[-1]
    size = data.get("size")
    last_modified = data.get("last_modified")
    return FileStatResult(
        session=session_name,
        path=str(data.get("path") or path),
        name=str(data.get("name") or fallback_name),
        type=str(data.get("type") or "file"),
        size=size if isinstance(size, int) and not isinstance(size, bool) else None,
        last_modified=last_modified if isinstance(last_modified, str) else None,
    )


def _local_sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(1024 * 1024):
            hasher.update(chunk)
    return hasher.hexdigest()


class RemoteFileService:
    """Typed, allowlisted remote file service scoped to one session."""

    def __init__(self, session_name: str, contents: ContentsClient):
        self.session_name = session_name
        self.contents = contents
        self.last_upload_ignored_count: int = 0

    def _call(self, fn, *args, **kwargs):
        started = time.monotonic()
        try:
            return fn(*args, **kwargs)
        except BetterColabError:
            raise
        except FileNotFoundError as error:
            raise api_error(
                "REMOTE_FILE_NOT_FOUND",
                "Remote file or directory not found",
                exit_code=ExitCode.NOT_FOUND,
                retryable=False,
                suggested_action="check_remote_path",
            ) from error
        except IsADirectoryError as error:
            raise api_error(
                "DIRECTORY_REQUIRES_RECURSIVE",
                "Target is a directory; pass --recursive",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="retry_with_recursive",
            ) from error
        except ChecksumMismatchError as error:
            raise api_error(
                "CHECKSUM_MISMATCH",
                str(error),
                exit_code=ExitCode.CONFLICT,
                retryable=False,
                suggested_action="retry_download_or_verify_source",
                details={"expected": error.expected, "actual": error.actual},
            ) from error
        except Exception as error:
            elapsed = time.monotonic() - started
            existing_diag = getattr(error, "diagnostic_details", None)
            effective_elapsed = (
                None
                if isinstance(existing_diag, dict)
                and "elapsed_s" in existing_diag
                else elapsed
            )
            raise api_error(
                "FILE_OPERATION_FAILED",
                _sanitized_failure_message(error),
                exit_code=ExitCode.UNAVAILABLE,
                retryable=True,
                suggested_action="retry_file_operation",
                details=file_error_details(error, elapsed_s=effective_elapsed),
            ) from None

    def ls(
        self,
        path: str = "content",
        *,
        cursor: str | None = None,
        limit: int = DEFAULT_NOTEBOOK_CELL_LIMIT,
    ) -> FileListResult:
        if limit < 1 or limit > MAX_COLLECTION_LIMIT:
            raise api_error(
                "INVALID_LIMIT",
                f"limit must be between 1 and {MAX_COLLECTION_LIMIT}",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="use_a_supported_limit",
            )
        normalized = normalize_remote_path(path)
        data = self._call(self.contents.list_dir, normalized)
        entry_type = str(data.get("type") or "file")
        if entry_type == "directory":
            raw_items = data.get("content") or []
            sorted_items = sorted(
                raw_items,
                key=lambda item: (
                    item.get("type") != "directory",
                    str(item.get("name") or ""),
                ),
            )
            entries = [
                FileEntry(
                    name=str(item.get("name") or ""),
                    path=str(
                        item.get("path")
                        or f"{normalized}/{str(item.get('name') or '')}"
                    ),
                    type=str(item.get("type") or "file"),
                    size=(
                        item.get("size")
                        if isinstance(item.get("size"), int)
                        and not isinstance(item.get("size"), bool)
                        else None
                    ),
                    last_modified=(
                        item.get("last_modified")
                        if isinstance(item.get("last_modified"), str)
                        else None
                    ),
                )
                for item in sorted_items
            ]
        else:
            name = str(data.get("name") or normalized.rsplit("/", 1)[-1])
            entries = [
                FileEntry(
                    name=name,
                    path=str(data.get("path") or normalized),
                    type=entry_type,
                    size=(
                        data.get("size")
                        if isinstance(data.get("size"), int)
                        and not isinstance(data.get("size"), bool)
                        else None
                    ),
                    last_modified=(
                        data.get("last_modified")
                        if isinstance(data.get("last_modified"), str)
                        else None
                    ),
                )
            ]
        try:
            page, next_cursor = page_items(entries, cursor=cursor, limit=limit)
        except ValueError as error:
            raise api_error(
                "INVALID_CURSOR",
                str(error),
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="restart_pagination",
            ) from error
        return FileListResult(
            session=self.session_name,
            path=normalized,
            type=entry_type,
            items=page,
            next_cursor=next_cursor,
        )

    def stat(self, path: str) -> FileStatResult:
        normalized = normalize_remote_path(path)
        data = self._call(self.contents.stat, normalized)
        return _stat_model(self.session_name, normalized, data)

    def _ensure_remote_dir(
        self,
        normalized: str,
        *,
        ensured: set[str] | None = None,
    ) -> tuple[dict[str, Any], int]:
        if ensured is not None and normalized in ensured:
            return {"path": normalized, "type": "directory"}, 0
        try:
            existing = self._call(self.contents.stat, normalized)
        except BetterColabError as error:
            if error.error.code != "REMOTE_FILE_NOT_FOUND":
                raise
            created = 0
            if "/" in normalized:
                parent, _ = normalized.rsplit("/", 1)
                if parent and parent != "content":
                    _, parent_created = self._ensure_remote_dir(
                        parent, ensured=ensured
                    )
                    created += parent_created
            data = self._call(self.contents.mkdir, normalized)
            if ensured is not None:
                ensured.add(normalized)
            return data, created + 1

        if existing.get("type") != "directory":
            raise api_error(
                "REMOTE_PATH_CONFLICT",
                f"Remote path exists and is not a directory: {normalized}",
                exit_code=ExitCode.CONFLICT,
                retryable=False,
                suggested_action="choose_another_remote_path",
            )
        if ensured is not None:
            ensured.add(normalized)
        return existing, 0

    def mkdir(self, path: str) -> FileStatResult:
        normalized = normalize_remote_path(path)
        data, _created = self._ensure_remote_dir(normalized)
        return _stat_model(self.session_name, normalized, data)

    def _upload_file_call(
        self,
        local: Path,
        remote_path: str,
        *,
        progress: Callable[[TransferProgress], None] | None = None,
        file_index: int = 1,
        files_total: int = 1,
    ) -> dict[str, Any]:
        if progress is not None:
            return self._call(
                self.contents.upload_with_metadata,
                str(local),
                remote_path,
                progress=progress,
                file_index=file_index,
                files_total=files_total,
            )
        return self._call(
            self.contents.upload_with_metadata,
            str(local),
            remote_path,
        )

    def upload(
        self,
        local_path: str | os.PathLike[str],
        remote_path: str,
        *,
        recursive: bool = False,
        skip_existing: bool = False,
        concurrency: int = 1,
        progress: Callable[[TransferProgress], None] | None = None,
        include_ignored: bool = False,
        ignore_patterns: Sequence[str] | None = None,
    ) -> FileTransferResult:
        self.last_upload_ignored_count = 0
        if isinstance(concurrency, bool) or not isinstance(concurrency, int) or concurrency < 1:
            raise api_error(
                "INVALID_CONCURRENCY",
                "concurrency must be a positive integer",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="use_a_supported_concurrency",
            )
        local = Path(local_path)
        normalized = normalize_remote_path(remote_path)
        if local.is_symlink() and local.is_dir():
            raise api_error(
                "UNSAFE_LOCAL_SYMLINK",
                f"Refusing to traverse symlinked directory: {local}",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="pass_a_regular_directory",
            )
        if not local.exists():
            raise api_error(
                "LOCAL_FILE_NOT_FOUND",
                f"Local path not found: {local}",
                exit_code=ExitCode.NOT_FOUND,
                retryable=False,
                suggested_action="check_local_path",
            )
        if local.is_dir():
            if not recursive:
                raise api_error(
                    "DIRECTORY_REQUIRES_RECURSIVE",
                    f"Local path is a directory; pass --recursive: {local}",
                    exit_code=ExitCode.USAGE,
                    retryable=False,
                    suggested_action="retry_with_recursive",
                )
            return self._upload_dir(
                local,
                normalized,
                skip_existing=skip_existing,
                concurrency=concurrency,
                progress=progress,
                include_ignored=include_ignored,
                ignore_patterns=ignore_patterns,
            )
        if not local.is_file():
            raise api_error(
                "LOCAL_FILE_NOT_FOUND",
                f"Local file not found: {local}",
                exit_code=ExitCode.NOT_FOUND,
                retryable=False,
                suggested_action="check_local_path",
            )

        local_size = local.stat().st_size
        if skip_existing:
            try:
                existing = self._call(self.contents.stat, normalized)
            except BetterColabError as error:
                if error.error.code != "REMOTE_FILE_NOT_FOUND":
                    raise
            else:
                if (
                    existing.get("type") == "file"
                    and existing.get("size") == local_size
                ):
                    if progress is not None:
                        progress(
                            TransferProgress(
                                operation="upload",
                                remote_path=normalized,
                                bytes_transferred=local_size,
                                total_bytes=local_size,
                                chunk_index=0,
                                chunks_total=0,
                                elapsed_s=0.0,
                                skipped=True,
                            )
                        )
                    return FileTransferResult(
                        session=self.session_name,
                        operation="upload",
                        local_path=str(local),
                        remote_path=normalized,
                        byte_size=0,
                        files_transferred=0,
                        files_skipped=1,
                        bytes_skipped=local_size,
                    )

        meta = self._upload_file_call(local, normalized, progress=progress)
        return FileTransferResult(
            session=self.session_name,
            operation="upload",
            local_path=str(local),
            remote_path=normalized,
            byte_size=int(meta["byte_size"]),
            files_transferred=1,
            sha256=str(meta["sha256"]),
            chunks=int(meta["chunks"]),
        )

    def _upload_dir(
        self,
        local_root: Path,
        remote_root: str,
        *,
        skip_existing: bool = False,
        concurrency: int = 1,
        progress: Callable[[TransferProgress], None] | None = None,
        include_ignored: bool = False,
        ignore_patterns: Sequence[str] | None = None,
    ) -> FileTransferResult:
        patterns = _effective_upload_ignore_patterns(
            include_ignored=include_ignored,
            ignore_patterns=ignore_patterns,
        )
        ignored_count = 0
        ensured_dirs: set[str] = set()
        preexisting_dirs: set[str] = set()
        root_before = len(ensured_dirs)
        _, dirs_created = self._ensure_remote_dir(remote_root, ensured=ensured_dirs)
        if dirs_created == 0 and len(ensured_dirs) > root_before:
            preexisting_dirs.add(remote_root)

        file_tasks: list[tuple[Path, str, str, int]] = []
        for current_root, dirnames, filenames in os.walk(local_root, followlinks=False):
            current = Path(current_root)
            dirnames.sort()
            filenames.sort()
            rel_dir = current.relative_to(local_root).as_posix()
            parent_remote = remote_root if rel_dir == "." else f"{remote_root}/{rel_dir}"

            kept_dirnames: list[str] = []
            for dirname in dirnames:
                candidate = current / dirname
                rel_child = candidate.relative_to(local_root).as_posix()
                if patterns and _matches_ignore_pattern(rel_child, dirname, patterns):
                    ignored_count += 1
                    continue
                if candidate.is_symlink():
                    raise api_error(
                        "UNSAFE_LOCAL_SYMLINK",
                        f"Refusing to traverse local symlink: {candidate}",
                        exit_code=ExitCode.USAGE,
                        retryable=False,
                        suggested_action="remove_symlinks_from_upload_tree",
                    )
                child_remote = f"{remote_root}/{rel_child}"
                _, created = self._ensure_remote_dir(
                    child_remote, ensured=ensured_dirs
                )
                if created == 0:
                    preexisting_dirs.add(child_remote)
                dirs_created += created
                kept_dirnames.append(dirname)
            dirnames[:] = kept_dirnames

            for filename in filenames:
                candidate = current / filename
                rel = candidate.relative_to(local_root).as_posix()
                if patterns and _matches_ignore_pattern(rel, filename, patterns):
                    ignored_count += 1
                    continue
                if candidate.is_symlink():
                    raise api_error(
                        "UNSAFE_LOCAL_SYMLINK",
                        f"Refusing to upload local symlink: {candidate}",
                        exit_code=ExitCode.USAGE,
                        retryable=False,
                        suggested_action="remove_symlinks_from_upload_tree",
                    )
                file_tasks.append(
                    (
                        candidate,
                        f"{remote_root}/{rel}",
                        parent_remote,
                        candidate.stat().st_size,
                    )
                )

        self.last_upload_ignored_count = ignored_count

        remote_listings: dict[str, dict[str, dict[str, Any]]] = {}
        if skip_existing and preexisting_dirs:
            for remote_dir in sorted(preexisting_dirs):
                listing = self._call(self.contents.list_dir, remote_dir)
                entries = (
                    listing.get("content") or []
                    if listing.get("type") == "directory"
                    else []
                )
                remote_listings[remote_dir] = {
                    str(item.get("name") or ""): item for item in entries
                }

        to_upload: list[tuple[Path, str, int]] = []
        files_skipped = 0
        bytes_skipped = 0
        for candidate, child_remote, parent_remote, local_size in file_tasks:
            existing_entry = remote_listings.get(parent_remote, {}).get(candidate.name)
            if (
                skip_existing
                and existing_entry is not None
                and existing_entry.get("type") == "file"
                and existing_entry.get("size") == local_size
            ):
                files_skipped += 1
                bytes_skipped += local_size
                if progress is not None:
                    progress(
                        TransferProgress(
                            operation="upload",
                            remote_path=child_remote,
                            bytes_transferred=local_size,
                            total_bytes=local_size,
                            chunk_index=0,
                            chunks_total=0,
                            elapsed_s=0.0,
                            skipped=True,
                        )
                    )
            else:
                to_upload.append((candidate, child_remote, local_size))

        total_bytes = 0
        files_transferred = 0
        files_total = len(to_upload)
        if concurrency <= 1 or files_total <= 1:
            for idx, (candidate, child_remote, _local_size) in enumerate(to_upload, 1):
                meta = self._upload_file_call(
                    candidate,
                    child_remote,
                    progress=progress,
                    file_index=idx,
                    files_total=files_total,
                )
                total_bytes += int(meta["byte_size"])
                files_transferred += 1
        else:
            with ThreadPoolExecutor(max_workers=concurrency) as pool:
                futures = [
                    pool.submit(
                        self._upload_file_call,
                        candidate,
                        child_remote,
                        progress=progress,
                        file_index=idx,
                        files_total=files_total,
                    )
                    for idx, (candidate, child_remote, _local_size) in enumerate(
                        to_upload, 1
                    )
                ]
                for future in futures:
                    meta = future.result()
                    total_bytes += int(meta["byte_size"])
                    files_transferred += 1

        result_kwargs: dict[str, Any] = {
            "session": self.session_name,
            "operation": "upload",
            "local_path": str(local_root),
            "remote_path": remote_root,
            "byte_size": total_bytes,
            "files_transferred": files_transferred,
            "directories_created": dirs_created,
            "files_skipped": files_skipped,
            "bytes_skipped": bytes_skipped,
        }
        if "ignored_count" in FileTransferResult.model_fields:
            result_kwargs["ignored_count"] = ignored_count
        return FileTransferResult(**result_kwargs)

    def _download_file_call(
        self,
        remote_path: str,
        dest: Path,
        *,
        expected_sha256: str | None = None,
        progress: Callable[[TransferProgress], None] | None = None,
        file_index: int = 1,
        files_total: int = 1,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        if expected_sha256 is not None:
            kwargs["expected_sha256"] = expected_sha256
        if progress is not None:
            kwargs["progress"] = progress
            kwargs["file_index"] = file_index
            kwargs["files_total"] = files_total
        return self._call(
            self.contents.download_with_metadata,
            remote_path,
            str(dest),
            **kwargs,
        )

    @staticmethod
    def _local_matches_remote(
        dest: Path,
        *,
        remote_size: Any,
        expected_sha256: str | None = None,
    ) -> bool:
        if not dest.is_file() or not isinstance(remote_size, int):
            return False
        if dest.stat().st_size != remote_size:
            return False
        if expected_sha256 is not None:
            expected_hex = expected_sha256.removeprefix("sha256:").lower()
            if _local_sha256(dest).lower() != expected_hex:
                return False
        return True

    def download(
        self,
        remote_path: str,
        local_path: str | os.PathLike[str],
        *,
        recursive: bool = False,
        expected_sha256: str | None = None,
        skip_existing: bool = False,
        progress: Callable[[TransferProgress], None] | None = None,
        min_free_mb: int | None = None,
    ) -> FileTransferResult:
        effective_min_free_mb = _resolve_min_free_mb(min_free_mb)
        normalized = normalize_remote_path(remote_path)
        dest = Path(local_path)
        stat_data = self._call(self.contents.stat, normalized)
        if stat_data.get("type") == "directory":
            if not recursive:
                raise api_error(
                    "DIRECTORY_REQUIRES_RECURSIVE",
                    f"Remote path is a directory; pass --recursive: {normalized}",
                    exit_code=ExitCode.USAGE,
                    retryable=False,
                    suggested_action="retry_with_recursive",
                )
            if expected_sha256 is not None:
                raise api_error(
                    "CONFLICTING_FLAGS",
                    "--expected-sha256 applies only to single-file downloads",
                    exit_code=ExitCode.USAGE,
                    retryable=False,
                    suggested_action="omit_expected_sha256_for_recursive_download",
                )
            return self._download_dir(
                normalized,
                dest,
                skip_existing=skip_existing,
                progress=progress,
                min_free_mb=effective_min_free_mb,
            )

        if not dest.parent.is_dir():
            raise api_error(
                "LOCAL_PARENT_NOT_FOUND",
                f"Local parent directory does not exist: {dest.parent}",
                exit_code=ExitCode.NOT_FOUND,
                retryable=False,
                suggested_action="create_parent_directory",
            )
        if dest.exists() and dest.is_dir():
            raise api_error(
                "LOCAL_PATH_IS_DIRECTORY",
                f"Local destination is a directory: {dest}",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="specify_a_file_destination",
            )
        if skip_existing and self._local_matches_remote(
            dest,
            remote_size=stat_data.get("size"),
            expected_sha256=expected_sha256,
        ):
            size = int(stat_data["size"])
            if progress is not None:
                progress(
                    TransferProgress(
                        operation="download",
                        remote_path=normalized,
                        bytes_transferred=size,
                        total_bytes=size,
                        chunk_index=0,
                        chunks_total=0,
                        elapsed_s=0.0,
                        skipped=True,
                    )
                )
            return FileTransferResult(
                session=self.session_name,
                operation="download",
                local_path=str(dest),
                remote_path=normalized,
                byte_size=0,
                files_transferred=0,
                files_skipped=1,
                bytes_skipped=size,
            )
        raw_size = stat_data.get("size")
        required_bytes = (
            raw_size
            if isinstance(raw_size, int) and not isinstance(raw_size, bool) and raw_size > 0
            else 0
        )
        _check_local_disk_space(
            dest,
            required_bytes=required_bytes,
            min_free_mb=effective_min_free_mb,
        )
        meta = self._download_file_call(
            normalized,
            dest,
            expected_sha256=expected_sha256,
            progress=progress,
        )
        return FileTransferResult(
            session=self.session_name,
            operation="download",
            local_path=str(dest),
            remote_path=normalized,
            byte_size=int(meta["byte_size"]),
            files_transferred=1,
            sha256=str(meta["sha256"]),
        )

    def _download_dir(
        self,
        remote_root: str,
        local_root: Path,
        *,
        skip_existing: bool = False,
        progress: Callable[[TransferProgress], None] | None = None,
        min_free_mb: int = DEFAULT_DOWNLOAD_MIN_FREE_MB,
    ) -> FileTransferResult:
        if local_root.exists() and not local_root.is_dir():
            raise api_error(
                "LOCAL_PATH_CONFLICT",
                f"Local destination exists and is not a directory: {local_root}",
                exit_code=ExitCode.CONFLICT,
                retryable=False,
                suggested_action="choose_another_local_directory",
            )
        resolved_root = local_root.resolve(strict=False)
        planned_dirs: list[Path] = []
        planned_files: list[tuple[str, Path, Any]] = []

        def plan_remote(remote_dir: str, local_dir: Path) -> None:
            listing = self._call(self.contents.list_dir, remote_dir)
            items = sorted(
                listing.get("content") or [],
                key=lambda item: (
                    item.get("type") != "directory",
                    str(item.get("name") or ""),
                ),
            )
            for item in items:
                child_name = _validate_remote_entry_name(item.get("name"))
                target_local = (local_dir / child_name).resolve(strict=False)
                if not target_local.is_relative_to(resolved_root):
                    raise api_error(
                        "UNSAFE_REMOTE_PATH",
                        "Remote directory entry resolves outside destination directory",
                        exit_code=ExitCode.CONFLICT,
                        retryable=False,
                        suggested_action="inspect_remote_directory",
                    )
                child_remote = f"{remote_dir}/{child_name}"
                if item.get("type") == "directory":
                    if target_local.exists() and not target_local.is_dir():
                        raise api_error(
                            "LOCAL_PATH_CONFLICT",
                            f"Local path exists and is not a directory: {target_local}",
                            exit_code=ExitCode.CONFLICT,
                            retryable=False,
                            suggested_action="choose_another_local_directory",
                        )
                    planned_dirs.append(target_local)
                    plan_remote(child_remote, target_local)
                else:
                    planned_files.append((child_remote, target_local, item.get("size")))

        plan_remote(remote_root, resolved_root)

        to_download: list[tuple[str, Path]] = []
        skipped_entries: list[tuple[str, int]] = []
        required_bytes = 0
        for child_remote, target_local, remote_size in planned_files:
            if skip_existing and self._local_matches_remote(
                target_local, remote_size=remote_size
            ):
                skipped_entries.append((child_remote, int(remote_size)))
            else:
                to_download.append((child_remote, target_local))
                if (
                    isinstance(remote_size, int)
                    and not isinstance(remote_size, bool)
                    and remote_size > 0
                ):
                    required_bytes += remote_size

        _check_local_disk_space(
            local_root,
            required_bytes=required_bytes,
            min_free_mb=min_free_mb,
        )

        dirs_created = 0
        if not local_root.exists():
            local_root.mkdir(parents=True, exist_ok=True)
            dirs_created += 1
        for planned_dir in planned_dirs:
            if not planned_dir.exists():
                planned_dir.mkdir(parents=True, exist_ok=True)
                dirs_created += 1

        files_skipped = 0
        bytes_skipped = 0
        for child_remote, size in skipped_entries:
            files_skipped += 1
            bytes_skipped += size
            if progress is not None:
                progress(
                    TransferProgress(
                        operation="download",
                        remote_path=child_remote,
                        bytes_transferred=size,
                        total_bytes=size,
                        chunk_index=0,
                        chunks_total=0,
                        elapsed_s=0.0,
                        skipped=True,
                    )
                )

        total_bytes = 0
        files_transferred = 0
        for child_remote, target_local in to_download:
            meta = self._download_file_call(
                child_remote,
                target_local,
                progress=progress,
            )
            total_bytes += int(meta["byte_size"])
            files_transferred += 1

        return FileTransferResult(
            session=self.session_name,
            operation="download",
            local_path=str(local_root),
            remote_path=remote_root,
            byte_size=total_bytes,
            files_transferred=files_transferred,
            directories_created=dirs_created,
            files_skipped=files_skipped,
            bytes_skipped=bytes_skipped,
        )

    def rm(self, path: str, *, recursive: bool = False) -> FileDeleteResult:
        normalized = normalize_remote_path(path)
        if not recursive:
            self._call(self.contents.rm, normalized)
            return FileDeleteResult(
                session=self.session_name,
                path=normalized,
                deleted=True,
                deleted_count=1,
            )

        listing = self._call(self.contents.list_dir, normalized)
        if listing.get("type") != "directory":
            self._call(self.contents.rm, normalized)
            return FileDeleteResult(
                session=self.session_name,
                path=normalized,
                deleted=True,
                deleted_count=1,
            )

        def delete_dir(remote_dir: str, dir_listing: dict[str, Any]) -> int:
            deleted = 0
            items = sorted(
                dir_listing.get("content") or [],
                key=lambda item: (
                    item.get("type") == "directory",
                    str(item.get("name") or ""),
                ),
            )
            for item in items:
                child_name = _validate_remote_entry_name(item.get("name"))
                child_remote = f"{remote_dir}/{child_name}"
                if item.get("type") == "directory":
                    sub_listing = self._call(self.contents.list_dir, child_remote)
                    deleted += delete_dir(child_remote, sub_listing)
                else:
                    self._call(self.contents.rm, child_remote)
                    deleted += 1
            self._call(self.contents.rm, remote_dir)
            return deleted + 1

        total_deleted = delete_dir(normalized, listing)
        return FileDeleteResult(
            session=self.session_name,
            path=normalized,
            deleted=True,
            deleted_count=total_deleted,
        )
