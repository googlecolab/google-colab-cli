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

"""Reads and updates colab-managed Host blocks in an OpenSSH client config.

Each block sits between BEGIN and END marker lines naming its host, so writing
it again replaces only those lines and every other byte of the file is kept.
"""

from collections.abc import Iterator, Sequence
import contextlib
import glob
import os
import pathlib
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from typing import Optional

_HOST_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_DIRECTIVE_PATTERN = re.compile(
    r'[ \t\r]*(?:"(?P<qkw>[A-Za-z]+)"(?=[ \t\r]|$)|(?P<kw>[A-Za-z]+))'
    r"(?:[ \t\r]*=[ \t\r]*|[ \t\r]+|$)(?P<args>.*)"
)
_BEGIN = "# BEGIN colab-cli ssh --config {host}"
_END = "# END colab-cli ssh --config {host}"
_MATCH_FLAGS = frozenset({"all", "canonical", "final"})
_MAX_INCLUDE_DEPTH = 16
_INCLUDE_ALIAS_TOKENS = frozenset("hnk")
_INCLUDE_PER_HOST_TOKENS = _INCLUDE_ALIAS_TOKENS | {"C"}
_INCLUDE_WILDCARD_TOKENS = frozenset("CiLlpru")


class ConflictError(Exception):
    """Raised when the config already covers the alias or its markers are damaged."""


def is_valid_host(host: str) -> bool:
    """Returns whether ``host`` is a plain alias usable as a Host pattern.

    Args:
      host: The alias to check.

    Returns:
      True if ``host`` is non-empty, starts with an ASCII letter or digit, and
      contains only ASCII letters, digits, ``.``, ``_`` and ``-``.
    """
    return _HOST_PATTERN.fullmatch(host) is not None


def is_msys_ssh() -> bool:
    """Returns whether ``ssh`` on PATH is an MSYS/Cygwin build on Windows.

    Returns:
      True when running on ``win32`` and ``msys-2.0.dll`` or ``cygwin1.dll``
      sits beside the resolved ``ssh`` binary.
    """
    if sys.platform != "win32":
        return False
    ssh_path = shutil.which("ssh")
    if not ssh_path:
        return False
    bin_dir = pathlib.Path(ssh_path).parent
    return any((bin_dir / dll).is_file() for dll in ("msys-2.0.dll", "cygwin1.dll"))


def _check_config_value(value: str, *, is_msys: bool) -> None:
    """Raises ValueError if ``value`` could add or break an ssh_config line.

    Conservatively rejects ASCII control characters, quotes, ``${``, backslashes
    outside Windows (on Windows, ``render_block`` rewrites ``\\`` to ``/`` where
    needed), and — for native Windows OpenSSH — shell metacharacters that
    ``subprocess.list2cmdline`` does not quote.
    """
    bad = next((c for c in value if c.isascii() and not c.isprintable()), None)
    if bad is None:
        special = ['"', "'", "${"]
        if sys.platform != "win32":
            special.append("\\")
        elif not is_msys:
            special.extend(["$", "`", "&", ";", "|", "<", ">"])
        bad = next((token for token in special if token in value), None)
    if bad is not None:
        raise ValueError(
            f"{value!r} cannot be written to ssh_config: it contains {bad!r}."
        )


def ssh_null_device() -> str:
    """Returns the null device path understood by the ``ssh`` on PATH.

    Native Windows OpenSSH expects ``nul``, while MSYS/Cygwin builds (Git for
    Windows' ``/usr/bin/ssh``) treat ``nul`` as a regular file and accept
    ``/dev/null``.

    Returns:
      ``"/dev/null"`` for MSYS/Cygwin ``ssh`` on Windows, otherwise
      ``os.devnull``.
    """
    return "/dev/null" if is_msys_ssh() else os.devnull


def host_options(*, is_msys: Optional[bool] = None) -> tuple[tuple[str, str], ...]:
    """Returns the shared OpenSSH hardening options as ``(key, value)`` pairs.

    Args:
      is_msys: Pre-computed result of ``is_msys_ssh()``, or None to probe now.

    Returns:
      A tuple of ``(option_name, value)`` pairs in stable order.
    """
    msys = is_msys_ssh() if is_msys is None else is_msys
    null_dev = "/dev/null" if msys else os.devnull
    return (
        ("StrictHostKeyChecking", "no"),
        ("UserKnownHostsFile", null_dev),
        ("ControlMaster", "no"),
        ("ControlPath", "none"),
        ("LogLevel", "ERROR"),
    )


def render_block(
    host: str, argv: Sequence[str], identities: Sequence[str] = ()
) -> list[str]:
    """Builds the managed Host block, including its marker lines.

    OpenSSH expands ``%`` tokens in ProxyCommand and IdentityFile, so ``%`` is
    written as ``%%``. On Windows, backslashes are converted to ``/`` in
    ``argv`` for MSYS ``ssh`` and in every ``identities`` path on all Windows
    builds. The final ``Host *`` returns the rest of the file to all-hosts
    scope, so options that followed it still apply to every host. The alias is
    pinned as HostName and HostKeyAlias, with canonicalization off, so that ssh
    expands ``%h`` and ``%k`` in later Include lines to the alias, as the
    Include check in ``update`` assumes.

    Args:
      host: The Host alias (must satisfy ``is_valid_host``).
      argv: The ProxyCommand argv.
      identities: Sequence of key paths to pin as ``IdentityFile`` in order (a
        ``.pub`` path for an agent-backed key), or empty to omit
        ``IdentityFile`` and ``IdentitiesOnly``.

    Returns:
      The block's lines, without line endings.

    Raises:
      ValueError: If ``host`` fails ``is_valid_host``, an identity is empty, or
        ``host``, an argv element or an identity contains a control character,
        a quote, ``${``, a backslash (outside Windows), or (for native Windows
        OpenSSH) a shell metacharacter.
    """
    is_msys = is_msys_ssh()
    _check_config_value(host, is_msys=is_msys)
    if not is_valid_host(host):
        raise ValueError(
            f"{host!r} cannot be written to ssh_config: invalid host alias."
        )
    for value in (*argv, *identities):
        _check_config_value(value, is_msys=is_msys)
    for identity in identities:
        if not identity:
            raise ValueError(
                f"{identity!r} cannot be written to ssh_config: empty identity path."
            )
    if sys.platform == "win32" and not is_msys:
        join = subprocess.list2cmdline
        proxy_argv = argv
    else:
        join = shlex.join
        proxy_argv = [a.replace("\\", "/") for a in argv] if is_msys else argv
    lines = [
        _BEGIN.format(host=host),
        f"Host {host}",
        f"  ProxyCommand {join(proxy_argv).replace('%', '%%')}",
        "  User root",
        *(f"  {key} {val}" for key, val in host_options(is_msys=is_msys)),
        f"  HostName {host}",
        f"  HostKeyAlias {host}",
        "  CanonicalizeHostname no",
    ]
    if identities:
        for identity in identities:
            key = identity.replace("\\", "/") if sys.platform == "win32" else identity
            lines.append(f'  IdentityFile "{key.replace("%", "%%")}"')
        lines.append("  IdentitiesOnly yes")
    lines.append("Host *")
    lines.append(_END.format(host=host))
    return lines


def _read_arg(text: str, start: int) -> tuple[str, int]:
    """Reads one ``argv_split``-style argument starting at ``text[start]``.

    Args:
      text: The argument text after a directive keyword.
      start: Index of the first character of the argument.

    Returns:
      A ``(arg, next_index)`` tuple where ``next_index`` is the index after the
      parsed argument.
    """
    chars, quote = [], ""
    i = start
    while i < len(text):
        c, next_char = text[i], text[i + 1 : i + 2]
        if c == "\\" and (
            next_char in ("'", '"', "\\") or (next_char == " " and not quote)
        ):
            chars.append(next_char)
            i += 1
        elif not quote and c in " \t":
            break
        elif not quote and c in "'\"":
            quote = c
        elif c == quote:
            quote = ""
        else:
            chars.append(c)
        i += 1
    return "".join(chars), i


def _split_args(text: str) -> list[str]:
    """Splits directive arguments the way OpenSSH's ``argv_split`` does.

    Single and double quotes group, adjacent quoted parts join one argument,
    a backslash escapes a quote, a backslash or an unquoted space, and a ``#``
    that starts an argument ends the line. An unclosed quote, which OpenSSH
    rejects, runs to the end of the line.
    """
    args = []
    i = 0
    while i < len(text):
        if text[i] in " \t":
            i += 1
            continue
        if text[i] == "#":
            break
        arg, i = _read_arg(text, i)
        args.append(arg)
    return args


def _directive(line: str) -> tuple[str, list[str]]:
    """Splits a config line into its lowercased keyword and arguments.

    The line ends at a NUL, as it does for OpenSSH. Lines without a keyword
    return ``("", [])``.
    """
    match = _DIRECTIVE_PATTERN.fullmatch(line.split("\0", 1)[0])
    if not match:
        return "", []
    keyword = (match.group("qkw") or match.group("kw")).lower()
    return keyword, _split_args(match.group("args"))


def _directives(text: str) -> Iterator[tuple[int, str, list[str]]]:
    """Yields ``(line_number, keyword, args)`` for each line in ``text``."""
    for number, line in enumerate(text.split("\n"), start=1):
        keyword, args = _directive(line.rstrip("\r"))
        yield number, keyword, args


def _names_alias(keyword: str, args: list[str], host: str) -> bool:
    """Returns whether a Host or Match line names ``host`` as OpenSSH reads it.

    ``Host`` matching is exact and case-sensitive; ``Match`` compares ``host``
    and ``originalhost`` pattern lists without case, skipping argumentless
    flags (``all``, ``canonical``, ``final``, and ``!``-prefixed forms).
    Negated ``!host``/``!originalhost`` criteria return False, whereas lines
    containing both ``host`` and ``!host`` conservatively return True. Any
    other keyword returns False.
    """
    if keyword == "host":
        return host in args
    if keyword != "match":
        return False
    rest = iter(args)
    for criterion in rest:
        name, has_equals, raw_value = criterion.lower().partition("=")
        if name.lstrip("!") in _MATCH_FLAGS:
            continue
        value = raw_value if has_equals else next(rest, "").lower()
        patterns = value.split(",")
        if name in ("host", "originalhost") and host.lower() in patterns:
            return True
    return False


def _alias_conflict(where: str, keyword: str, host: str) -> ConflictError:
    """Returns the error for an unmanaged Host or Match line naming ``host``."""
    return ConflictError(
        f"{where} already names {host} in a {keyword.capitalize()} line that "
        "colab did not write; change or remove it, or pick another alias."
    )


def _find_markers(lines: list[str], host: str) -> Optional[tuple[int, int]]:
    """Returns the 0-based ``[start, stop)`` line slice of ``host``, or None.

    Raises:
      ConflictError: If the markers are unpaired, out of order or duplicated.
    """
    begin = _BEGIN.format(host=host)
    end = _END.format(host=host)
    begins = [i for i, line in enumerate(lines) if line == begin]
    ends = [i for i, line in enumerate(lines) if line == end]
    if not begins and not ends:
        return None
    if len(begins) > 1:
        bad, kind = begins[1], "a duplicate"
    elif len(ends) > 1:
        bad, kind = ends[1], "a duplicate"
    elif not ends:
        bad, kind = begins[0], "an unpaired"
    elif not begins:
        bad, kind = ends[0], "an unpaired"
    elif ends[0] < begins[0]:
        bad, kind = ends[0], "an out-of-order"
    else:
        return begins[0], ends[0] + 1
    raise ConflictError(
        f"line {bad + 1} has {kind} {lines[bad]!r}; "
        "delete that block and all of its markers, then retry."
    )


def merge(text: str, host: str, block: list[str]) -> str:
    """Adds or replaces the managed block for ``host`` in config text.

    An existing block is replaced in place, and a new block goes at the top of
    the file so that options there cannot override it, because ssh uses the
    first value it reads. Other lines keep their exact bytes, and the block uses
    the file's newline style.

    Args:
      text: The current config text.
      host: The Host alias the block is for.
      block: The block from ``render_block``.

    Returns:
      The updated config text.

    Raises:
      ConflictError: If the markers for ``host`` are unpaired, out of order or
        duplicated, or an unmanaged Host or Match line names ``host``.
    """
    cr = "\r" if "\r\n" in text else ""
    lines = text.split("\n")
    stripped = [line.rstrip("\r") for line in lines]
    span = _find_markers(stripped, host)
    start, stop = (0, 0) if span is None else span
    for number, keyword, args in _directives(text):
        if not start < number <= stop and _names_alias(keyword, args, host):
            raise _alias_conflict(f"line {number}", keyword, host)
    new = [line + cr for line in block]
    if span is None and text:
        new.append(cr)
    lines[start:stop] = new
    return "\n".join(lines)


def read(path: pathlib.Path) -> str:
    """Reads a config file so that any bytes survive a later ``write``.

    Args:
      path: The config file.

    Returns:
      The text, with undecodable bytes kept as surrogates, or "" if the file
      does not exist.

    Raises:
      OSError: If the file exists (or its parent is invalid) and cannot be read.
    """
    try:
        return path.read_bytes().decode("utf-8", "surrogateescape")
    except FileNotFoundError:
        return ""


def write(path: pathlib.Path, text: str) -> None:
    """Atomically replaces a config file, writing through symlinks.

    On POSIX, a new file is created with mode 0600, an existing file keeps its
    mode, and a missing parent directory is created with mode 0700. On Windows,
    POSIX modes are ignored and the file takes the directory's default
    permissions.

    Args:
      path: The config file, or a symlink to it.
      text: The text from ``read`` or ``merge``.

    Raises:
      OSError: If the file cannot be written; the file is left unchanged.
    """
    data = text.encode("utf-8", "surrogateescape")
    target = path.resolve()
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        mode = stat.S_IMODE(target.stat().st_mode)
    except FileNotFoundError:
        mode = None
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
    try:
        try:
            f = os.fdopen(fd, "wb")
        except BaseException:
            os.close(fd)
            raise
        with f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if mode is not None and sys.platform != "win32":
            os.chmod(tmp, mode)
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _expand_include_token(token: str, host: str) -> Optional[str]:
    """Returns a glob fragment for an Include ``%`` token, or None if rejected.

    ``%d`` expands to ``$HOME`` on POSIX or ``%USERPROFILE%`` on Windows (where
    the CLI writes the config, though ssh uses the passwd home on POSIX).
    ``%j`` is empty when the managed block precedes any ``ProxyJump``, because
    the block's ProxyCommand makes ssh ignore ProxyJump for the alias.
    """
    if token == "%":
        return "%"
    if token in _INCLUDE_ALIAS_TOKENS:
        return host
    if token == "d":
        return os.path.expanduser("~")
    if token == "j":
        return ""
    if token in _INCLUDE_WILDCARD_TOKENS:
        return "*"
    return None


def _expand_include_var(arg: str, start: int) -> Optional[tuple[str, int]]:
    """Expands a ``${NAME}`` variable starting at ``arg[start]``.

    Returns:
      A ``(value, next_index)`` tuple, or None when unclosed, empty, or unset.
    """
    end = arg.find("}", start + 2)
    if end <= start + 2:
        return None
    name = arg[start + 2 : end]
    value = os.environ.get(name)
    if value is None:
        return None
    return value, end + 1


def _expand_include_arg(arg: str, host: str) -> Optional[tuple[str, bool]]:
    """Expands ``${NAME}`` and ``%`` tokens in an Include argument.

    Matches newer OpenSSH versions that expand environment variables and ``%``
    tokens in Include arguments. One left-to-right pass replaces each variable
    with its value and each token with ``_expand_include_token``'s result; a
    replacement is never scanned again. Tokens that depend on options or the
    local machine become ``*`` so that the glob covers every value they could
    take.

    Returns:
      A ``(pattern, is_per_host)`` tuple, or None if ssh ignores the argument
      or rejects the config (an unset, unclosed or empty variable, or an
      unknown or trailing ``%`` token).
    """
    parts = []
    is_per_host = False
    i = 0
    while i < len(arg):
        if arg.startswith("${", i):
            expanded = _expand_include_var(arg, i)
            if expanded is None:
                return None
            value, i = expanded
            parts.append(value)
        elif arg[i] == "%":
            token = arg[i + 1 : i + 2]
            value = _expand_include_token(token, host)
            if value is None:
                return None
            is_per_host = is_per_host or token in _INCLUDE_PER_HOST_TOKENS
            parts.append(value)
            i += 2
        else:
            parts.append(arg[i])
            i += 1
    return "".join(parts), is_per_host


def _translate_posix_glob_escapes(pattern: str) -> str:
    """Translates POSIX ``glob(3)`` backslash escapes for Python's ``glob``."""
    parts = []
    i = 0
    while i < len(pattern):
        if pattern[i] == "\\" and i + 1 < len(pattern):
            nxt = pattern[i + 1]
            parts.append(f"[{nxt}]" if nxt in "*?[]" else nxt)
            i += 2
        else:
            parts.append(pattern[i])
            i += 1
    return "".join(parts)


def _include_paths(arg: str, host: str) -> tuple[list[str], bool]:
    """Returns a ``(paths, is_per_host)`` tuple for one Include argument."""
    expanded = _expand_include_arg(arg, host)
    if expanded is None:
        return [], False
    raw_pattern, is_per_host = expanded
    is_relative = not (os.path.isabs(raw_pattern) or raw_pattern.startswith("~"))
    translated = (
        raw_pattern
        if sys.platform == "win32"
        else _translate_posix_glob_escapes(raw_pattern)
    )
    pattern = os.path.join("~", ".ssh", translated) if is_relative else translated
    return sorted(glob.glob(os.path.expanduser(pattern))), is_per_host


def _alias_line(text: str, host: str) -> Optional[tuple[int, str]]:
    """Returns ``(line_number, keyword)`` for the first line naming ``host``."""
    for number, keyword, args in _directives(text):
        if _names_alias(keyword, args, host):
            return number, keyword
    return None


def _check_included_file(path: str, host: str, seen: set[str], depth: int) -> None:
    """Raises ConflictError if the included file at ``path`` names ``host``.

    It then checks the files that this file includes, one level deeper.
    """
    try:
        text = read(pathlib.Path(path))
    except OSError:
        return
    conflict = _alias_line(text, host)
    if conflict is not None:
        number, keyword = conflict
        raise _alias_conflict(f"{path} line {number}", keyword, host)
    _check_includes(text, host, seen, depth + 1, path)


def _check_include_arg(
    where: str, arg: str, host: str, seen: set[str], depth: int
) -> None:
    """Raises ConflictError if an Include argument names ``host`` or is per-host.

    A per-host argument (one using ``%h``, ``%n``, ``%k`` or ``%C``) is refused
    as soon as it names a regular file, whatever that file holds, because ssh
    may read that file only for ``host``.
    """
    paths, is_per_host = _include_paths(arg, host)
    for path in paths:
        if not os.path.isfile(path):
            continue
        if is_per_host:
            raise ConflictError(
                f"{where} includes {path}, which ssh may read only for {host}; "
                "change that Include, or pick another alias if it uses %h, %n or %k."
            )
        real = os.path.realpath(path)
        if real not in seen:
            seen.add(real)
            _check_included_file(path, host, seen, depth)


def _check_includes(
    text: str, host: str, seen: set[str], depth: int = 1, path: Optional[str] = None
) -> None:
    """Raises ConflictError if a file included by ``text`` names ``host``.

    Follows every ``Include`` unconditionally (ignoring enclosing ``Host`` or
    ``Match`` stanzas) as newer OpenSSH does for a user config: variables and
    ``%`` tokens are expanded, a relative path is under ``~/.ssh``, ``~`` is
    expanded and the result globbed. Anything but a regular file is skipped,
    as is an unreadable one, and nesting stops after 16 levels. Included
    files are only read, each once. A per-host ``Include`` is refused on any
    matching regular file regardless of content.

    Args:
      text: The config text.
      host: The alias to look for.
      seen: Real paths of included files already checked; updated in place.
      depth: 1-based depth of files included by ``text`` (1 for the config
        itself).
      path: The included file that holds ``text``, or None for the config
        itself, whose messages name only the line.

    Raises:
      ConflictError: If an included file names ``host``, or an Include reads
        a file only for ``host``.
    """
    if depth > _MAX_INCLUDE_DEPTH:
        return
    prefix = "" if path is None else f"{path} "
    for number, keyword, args in _directives(text):
        if keyword != "include":
            continue
        for arg in args:
            _check_include_arg(f"{prefix}line {number}", arg, host, seen, depth)


def update(path: pathlib.Path, host: str, block: list[str]) -> bool:
    """Writes the managed block for ``host`` into a config file if it changed.

    Args:
      path: The config file, or a symlink to it.
      host: The Host alias the block is for.
      block: The block from ``render_block``.

    Returns:
      True if the file was written, False if it already held this block.

    Raises:
      ConflictError: If the file cannot be updated without touching user
        content, a file it includes names ``host``, or a per-host Include
        matches a regular file.
      OSError: If the file cannot be read or written.
    """
    text = read(path)
    _check_includes(text, host, {os.path.realpath(path)})
    merged = merge(text, host, block)
    if merged == text:
        return False
    write(path, merged)
    return True
