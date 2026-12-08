"""Safe local secrets loading, kernel env injection, and multi-sink scrubbing."""

from __future__ import annotations

import ast
import base64
import errno
import json
import os
import re
import stat
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus

from better_colab.errors import ExitCode, api_error

DEFAULT_SECRETS_FILE_ENV = "BETTER_COLAB_SECRETS_FILE"
VALID_SECRET_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
REDACTED_PLACEHOLDER = "<redacted>"
MAX_SECRETS_FILE_BYTES = 1024 * 1024

_WRAPPER_MARKER = "# better-colab:secret-wrapper"
_WRAPPER_COMPILE_RE = re.compile(
    r'^\s*exec\(compile\((?P<src>.+), "<better-colab-cell>", "exec"\), _ns\)\s*$',
    re.MULTILINE,
)
_WRAPPER_B64_RE = re.compile(r'_b64\.b64decode\("[^"]*"\)')
_DOUBLE_QUOTE_ESCAPES: dict[str, str] = {
    "n": "\n",
    "r": "\r",
    "t": "\t",
    '"': '"',
    "\\": "\\",
    "$": "$",
}


def validate_secret_names(names: Sequence[str]) -> list[str]:
    """Validate secret identifier names and reject duplicates without echoing values."""
    validated: list[str] = []
    seen: set[str] = set()
    for name in names:
        if not isinstance(name, str) or not VALID_SECRET_NAME_RE.match(name):
            raise api_error(
                "INVALID_SECRET_NAME",
                (
                    "Invalid secret name: names must match "
                    "^[A-Za-z_][A-Za-z0-9_]*$ and must not include values"
                ),
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="pass_unique_valid_secret_names",
            )
        if name in seen:
            raise api_error(
                "INVALID_SECRET_NAME",
                f"Duplicate secret name: {name}",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="pass_unique_valid_secret_names",
            )
        seen.add(name)
        validated.append(name)
    return validated


def resolve_secrets_file(secrets_file: Path | str | None = None) -> Path:
    """Resolve the secrets file path from explicit arg, env var, or default config path."""
    if secrets_file is not None:
        return Path(secrets_file).expanduser()
    env_override = os.environ.get(DEFAULT_SECRETS_FILE_ENV, "").strip()
    if env_override:
        return Path(env_override).expanduser()
    return Path.home() / ".config" / "better-colab" / "secrets.env"


def _parse_double_quoted(raw_val: str, lineno: int) -> str:
    chars: list[str] = []
    idx = 1
    length = len(raw_val)
    while idx < length:
        ch = raw_val[idx]
        if ch == "\\":
            if idx + 1 >= length:
                raise api_error(
                    "INVALID_SECRETS_FILE",
                    f"Unterminated escape sequence on line {lineno} of secrets file",
                    exit_code=ExitCode.USAGE,
                    retryable=False,
                    suggested_action="fix_secrets_file_syntax",
                )
            nxt = raw_val[idx + 1]
            if nxt in _DOUBLE_QUOTE_ESCAPES:
                chars.append(_DOUBLE_QUOTE_ESCAPES[nxt])
            else:
                chars.append("\\" + nxt)
            idx += 2
            continue
        if ch == '"':
            rest = raw_val[idx + 1 :].lstrip(" \t")
            if rest and not rest.startswith("#"):
                raise api_error(
                    "INVALID_SECRETS_FILE",
                    f"Unexpected trailing characters on line {lineno} of secrets file",
                    exit_code=ExitCode.USAGE,
                    retryable=False,
                    suggested_action="fix_secrets_file_syntax",
                )
            return "".join(chars)
        chars.append(ch)
        idx += 1
    raise api_error(
        "INVALID_SECRETS_FILE",
        f"Unterminated double-quoted value on line {lineno} of secrets file",
        exit_code=ExitCode.USAGE,
        retryable=False,
        suggested_action="fix_secrets_file_syntax",
    )


def _parse_single_quoted(raw_val: str, lineno: int) -> str:
    closing = raw_val.find("'", 1)
    if closing == -1:
        raise api_error(
            "INVALID_SECRETS_FILE",
            f"Unterminated single-quoted value on line {lineno} of secrets file",
            exit_code=ExitCode.USAGE,
            retryable=False,
            suggested_action="fix_secrets_file_syntax",
        )
    rest = raw_val[closing + 1 :].lstrip(" \t")
    if rest and not rest.startswith("#"):
        raise api_error(
            "INVALID_SECRETS_FILE",
            f"Unexpected trailing characters on line {lineno} of secrets file",
            exit_code=ExitCode.USAGE,
            retryable=False,
            suggested_action="fix_secrets_file_syntax",
        )
    return raw_val[1:closing]


def _parse_unquoted(raw_val: str) -> str:
    # Only treat '#' preceded by horizontal whitespace as an inline comment so
    # passwords/tokens containing '#' remain intact.
    match = re.search(r"[ \t]#", raw_val)
    if match is not None:
        raw_val = raw_val[: match.start()]
    return raw_val.rstrip(" \t")


def parse_env_file(
    path: Path | str,
    *,
    allow_insecure_permissions: bool = False,
) -> dict[str, str]:
    """Safely read and parse a private KEY=VALUE `.env` secrets file."""
    file_path = Path(path).expanduser()
    if file_path.is_symlink():
        raise api_error(
            "UNSAFE_SECRETS_FILE",
            "Secrets file must be a regular file, not a symbolic link",
            exit_code=ExitCode.USAGE,
            retryable=False,
            suggested_action="use_regular_private_secrets_file",
        )

    flags = (
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        fd = os.open(file_path, flags)
    except FileNotFoundError as error:
        raise api_error(
            "SECRETS_FILE_NOT_FOUND",
            f"Secrets file not found: {file_path}",
            exit_code=ExitCode.NOT_FOUND,
            retryable=False,
            suggested_action="create_secrets_file_or_set_path",
        ) from error
    except IsADirectoryError as error:
        raise api_error(
            "UNSAFE_SECRETS_FILE",
            "Secrets file path is a directory, not a regular file",
            exit_code=ExitCode.USAGE,
            retryable=False,
            suggested_action="use_regular_private_secrets_file",
        ) from error
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise api_error(
                "UNSAFE_SECRETS_FILE",
                "Secrets file must be a regular file, not a symbolic link",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="use_regular_private_secrets_file",
            ) from error
        raise api_error(
            "UNSAFE_SECRETS_FILE",
            "Unable to open secrets file safely",
            exit_code=ExitCode.USAGE,
            retryable=False,
            suggested_action="check_secrets_file_permissions",
        ) from error

    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise api_error(
                "UNSAFE_SECRETS_FILE",
                "Secrets file must be a regular file",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="use_regular_private_secrets_file",
            )
        if os.name != "nt":
            mode = stat.S_IMODE(info.st_mode)
            get_euid = getattr(os, "geteuid", None)
            if (
                not allow_insecure_permissions
                and get_euid is not None
                and info.st_uid != get_euid()
            ):
                raise api_error(
                    "INSECURE_SECRETS_FILE",
                    "Secrets file is not owned by the current user",
                    exit_code=ExitCode.USAGE,
                    retryable=False,
                    suggested_action="chmod_600_secrets_file",
                )
            if not allow_insecure_permissions and (mode & 0o077) != 0:
                raise api_error(
                    "INSECURE_SECRETS_FILE",
                    (
                        f"Secrets file permissions are too open (mode {mode:04o}); "
                        "expected owner-only (0600)"
                    ),
                    exit_code=ExitCode.USAGE,
                    retryable=False,
                    suggested_action="chmod_600_secrets_file",
                    details={"mode": f"{mode:04o}"},
                )
        if info.st_size > MAX_SECRETS_FILE_BYTES:
            raise api_error(
                "INVALID_SECRETS_FILE",
                f"Secrets file exceeds maximum size of {MAX_SECRETS_FILE_BYTES} bytes",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="reduce_secrets_file_size",
            )
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 64 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_SECRETS_FILE_BYTES:
                raise api_error(
                    "INVALID_SECRETS_FILE",
                    f"Secrets file exceeds maximum size of {MAX_SECRETS_FILE_BYTES} bytes",
                    exit_code=ExitCode.USAGE,
                    retryable=False,
                    suggested_action="reduce_secrets_file_size",
                )
            chunks.append(chunk)
        raw_bytes = b"".join(chunks)
    finally:
        os.close(fd)

    try:
        content = raw_bytes.decode("utf-8").removeprefix("\ufeff")
    except UnicodeDecodeError as error:
        raise api_error(
            "INVALID_SECRETS_FILE",
            "Secrets file is not valid UTF-8",
            exit_code=ExitCode.USAGE,
            retryable=False,
            suggested_action="fix_secrets_file_encoding",
        ) from error

    values: dict[str, str] = {}
    for lineno, raw_line in enumerate(content.splitlines(), start=1):
        stripped = raw_line.lstrip(" \t")
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export ") or stripped.startswith("export\t"):
            stripped = stripped[6:].lstrip(" \t")
        if "=" not in stripped:
            raise api_error(
                "INVALID_SECRETS_FILE",
                f"Malformed entry on line {lineno} of secrets file",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="fix_secrets_file_syntax",
            )
        raw_key, raw_val = stripped.split("=", 1)
        key = raw_key.strip()
        if not VALID_SECRET_NAME_RE.match(key):
            raise api_error(
                "INVALID_SECRETS_FILE",
                f"Invalid secret key name on line {lineno} of secrets file",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="fix_secrets_file_syntax",
            )
        val_part = raw_val.lstrip(" \t")
        if val_part.startswith('"'):
            parsed_val = _parse_double_quoted(val_part, lineno)
        elif val_part.startswith("'"):
            parsed_val = _parse_single_quoted(val_part, lineno)
        else:
            parsed_val = _parse_unquoted(val_part)
        values[key] = parsed_val

    return values


def load_named_secrets(
    names: Sequence[str],
    *,
    secrets_file: Path | str | None = None,
    allow_insecure_permissions: bool = False,
) -> dict[str, str]:
    """Load only the requested secret keys from the configured private `.env` file."""
    validated = validate_secret_names(names)
    if not validated:
        return {}
    target_path = resolve_secrets_file(secrets_file)
    parsed = parse_env_file(
        target_path,
        allow_insecure_permissions=allow_insecure_permissions,
    )
    missing = [name for name in validated if name not in parsed]
    if missing:
        raise api_error(
            "SECRET_NOT_FOUND",
            f"Requested secret(s) not found: {', '.join(missing)}",
            exit_code=ExitCode.NOT_FOUND,
            retryable=False,
            suggested_action="add_secret_to_secrets_file",
            details={"missing": missing},
        )
    return {name: parsed[name] for name in validated}


def build_secret_injected_source(
    source: str,
    secrets: Mapping[str, str],
    *,
    restore_env: bool = True,
) -> str:
    """Wrap Python cell source so secrets are injected into `os.environ` without polluting globals."""
    if not secrets:
        return source
    keys = validate_secret_names(list(secrets.keys()))
    payload: dict[str, str] = {}
    for key in keys:
        val = secrets[key]
        if not isinstance(val, str):
            raise api_error(
                "INVALID_SECRET_VALUE",
                f"Secret value for {key} must be a string",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="provide_string_secret_values",
            )
        payload[key] = val

    encoded_payload = base64.b64encode(
        json.dumps(payload, separators=(",", ":")).encode("utf-8")
    ).decode("ascii")
    source_literal = repr(source)

    if restore_env:
        return (
            f"{_WRAPPER_MARKER}\n"
            "def __bc_sec_run(_ns):\n"
            "    import base64 as _b64\n"
            "    import json as _json\n"
            "    import os as _os\n"
            "\n"
            "    def _apply():\n"
            f'        _payload = _json.loads(_b64.b64decode("{encoded_payload}").decode("utf-8"))\n'
            "        _prev = {}\n"
            "        for _k, _v in _payload.items():\n"
            "            _prev[_k] = _os.environ.get(_k)\n"
            "            _os.environ[_k] = _v\n"
            "        _payload.clear()\n"
            "        return _prev\n"
            "\n"
            "    _prev = _apply()\n"
            "    del _apply, _b64, _json\n"
            "    try:\n"
            f'        exec(compile({source_literal}, "<better-colab-cell>", "exec"), _ns)\n'
            "    finally:\n"
            "        for _rk, _rv in _prev.items():\n"
            "            if _rv is None:\n"
            "                _os.environ.pop(_rk, None)\n"
            "            else:\n"
            "                _os.environ[_rk] = _rv\n"
            "        _prev.clear()\n"
            "        del _prev, _os, _ns\n"
            "\n"
            'globals().pop("__bc_sec_run")(globals())\n'
        )

    return (
        f"{_WRAPPER_MARKER}\n"
        "def __bc_sec_run(_ns):\n"
        "    import base64 as _b64\n"
        "    import json as _json\n"
        "    import os as _os\n"
        "\n"
        "    def _apply():\n"
        f'        _payload = _json.loads(_b64.b64decode("{encoded_payload}").decode("utf-8"))\n'
        "        for _k, _v in _payload.items():\n"
        "            _os.environ[_k] = _v\n"
        "        _payload.clear()\n"
        "\n"
        "    _apply()\n"
        "    del _apply, _b64, _json, _os\n"
        f'    exec(compile({source_literal}, "<better-colab-cell>", "exec"), _ns)\n'
        "\n"
        'globals().pop("__bc_sec_run")(globals())\n'
    )


def _expand_secret_needles(
    secret_values: Iterable[str],
    *,
    min_length: int,
) -> list[str]:
    needles: set[str] = set()
    for raw in secret_values:
        if not isinstance(raw, str) or len(raw) < min_length:
            continue
        needles.add(raw)

        json_escaped = json.dumps(raw)[1:-1]
        if len(json_escaped) >= min_length:
            needles.add(json_escaped)

        repr_escaped = repr(raw)[1:-1]
        if len(repr_escaped) >= min_length:
            needles.add(repr_escaped)

        raw_bytes = raw.encode("utf-8")
        if len(raw_bytes) >= 6:
            for candidate in (
                quote(raw, safe=""),
                quote_plus(raw),
                base64.b64encode(raw_bytes).decode("ascii"),
                base64.urlsafe_b64encode(raw_bytes).decode("ascii"),
            ):
                if len(candidate) >= min_length:
                    needles.add(candidate)
                unpadded = candidate.rstrip("=")
                if len(unpadded) >= 6:
                    needles.add(unpadded)

    return sorted(needles, key=len, reverse=True)


def _strip_secret_wrapper(source: str) -> str:
    if _WRAPPER_MARKER not in source:
        return source
    if source.startswith(_WRAPPER_MARKER):
        match = _WRAPPER_COMPILE_RE.search(source)
        if match is not None:
            try:
                extracted = ast.literal_eval(match.group("src"))
            except (SyntaxError, ValueError):
                extracted = None
            if isinstance(extracted, str):
                return extracted
    return _WRAPPER_B64_RE.sub(f'_b64.b64decode("{REDACTED_PLACEHOLDER}")', source)


class SecretScrubber:
    """Dynamic multi-encoding scrubber for text, bytes, nested mappings, and stored source."""

    def __init__(
        self,
        secret_values: Iterable[str] = (),
        *,
        min_length: int = 4,
        replacement: str = REDACTED_PLACEHOLDER,
    ) -> None:
        self._replacement = replacement
        self._replacement_bytes = replacement.encode("utf-8")
        needles = _expand_secret_needles(secret_values, min_length=min_length)
        self._needles: tuple[str, ...] = tuple(needles)
        if needles:
            self._pattern: re.Pattern[str] | None = re.compile(
                "|".join(re.escape(needle) for needle in needles)
            )
            byte_needles = sorted(
                {needle.encode("utf-8") for needle in needles},
                key=len,
                reverse=True,
            )
            self._bytes_pattern: re.Pattern[bytes] | None = re.compile(
                b"|".join(re.escape(needle) for needle in byte_needles)
            )
        else:
            self._pattern = None
            self._bytes_pattern = None

    @classmethod
    def from_mapping(
        cls,
        secrets: Mapping[str, str],
        *,
        min_length: int = 4,
        replacement: str = REDACTED_PLACEHOLDER,
    ) -> SecretScrubber:
        """Construct a scrubber from the values of a secret name->value mapping."""
        return cls(secrets.values(), min_length=min_length, replacement=replacement)

    def __bool__(self) -> bool:
        return self._pattern is not None

    def scrub_text(self, text: str) -> str:
        """Replace all registered secret variants in `text` with `<redacted>`."""
        if not text or self._pattern is None:
            return text
        replacement = self._replacement
        return self._pattern.sub(lambda _match: replacement, text)

    def scrub_bytes(self, data: bytes) -> bytes:
        """Replace all registered secret byte variants safely without corrupting binary data."""
        if not data or self._bytes_pattern is None:
            return data
        replacement = self._replacement_bytes
        return self._bytes_pattern.sub(lambda _match: replacement, data)

    def scrub_mapping(self, obj: Any) -> Any:
        """Recursively scrub strings and bytes inside nested JSON-like structures."""
        if isinstance(obj, str):
            return self.scrub_text(obj)
        if isinstance(obj, bytes):
            return self.scrub_bytes(obj)
        if isinstance(obj, dict):
            return {
                self.scrub_mapping(key): self.scrub_mapping(value)
                for key, value in obj.items()
            }
        if isinstance(obj, list):
            return [self.scrub_mapping(item) for item in obj]
        if isinstance(obj, tuple):
            return tuple(self.scrub_mapping(item) for item in obj)
        if isinstance(obj, set):
            return {self.scrub_mapping(item) for item in obj}
        return obj

    def redact_source_for_storage(self, source: str) -> str:
        """Return clean, secret-free source suitable for durable storage snapshots."""
        unwrapped = _strip_secret_wrapper(source)
        return self.scrub_text(unwrapped)


def redact_source_for_storage(
    source: str,
    secrets: Iterable[str] | SecretScrubber | None = None,
) -> str:
    """Module-level helper to ensure stored source snapshots never contain secret payloads."""
    if isinstance(secrets, SecretScrubber):
        return secrets.redact_source_for_storage(source)
    scrubber = SecretScrubber(secrets or ())
    return scrubber.redact_source_for_storage(source)
