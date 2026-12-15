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

from collections.abc import Callable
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
_DIRECTIVE_PATTERN = re.compile(r"\s*([A-Za-z]+)(?:\s*=\s*|\s+|$)(.*)")
_BEGIN = "# BEGIN colab-cli ssh --config {host}"
_END = "# END colab-cli ssh --config {host}"
_MATCH_FLAGS = ("all", "canonical", "final")
_MAX_INCLUDE_DEPTH = 16
_INCLUDE_ALIAS_TOKENS = frozenset("hnk")
_INCLUDE_PER_HOST_TOKENS = _INCLUDE_ALIAS_TOKENS | {"C"}
_INCLUDE_WILDCARD_TOKENS = frozenset("CiLlpru")


class ConflictError(Exception):
    """The config cannot be updated without touching user content."""


def is_valid_host(host: str) -> bool:
    """Returns whether ``host`` is a plain alias usable as a Host pattern.

    Args:
      host: The alias to check.

    Returns:
      True if ``host`` is letters, digits, ``.``, ``_`` and ``-``, not starting
      with ``-``, ``.`` or ``_``.
    """
    return _HOST_PATTERN.fullmatch(host) is not None


def is_msys_ssh(
    which: Optional[Callable[[str], Optional[str]]] = None,
    platform: Optional[str] = None,
) -> bool:
    """Returns whether ``ssh`` on PATH is an MSYS/Cygwin build on Windows.

    Args:
      which: Lookup callable like ``shutil.which``; defaults to ``shutil.which``.
      platform: Platform name like ``sys.platform``; defaults to ``sys.platform``.

    Returns:
      True when running on ``win32`` and ``msys-2.0.dll`` or ``cygwin1.dll``
      sits beside the resolved ``ssh`` binary.
    """
    if (platform or sys.platform) != "win32":
        return False
    lookup = shutil.which if which is None else which
    ssh_path = lookup("ssh")
    if not ssh_path:
        return False
    bin_dir = os.path.dirname(ssh_path)
    return any(
        os.path.exists(os.path.join(bin_dir, dll))
        for dll in ("msys-2.0.dll", "cygwin1.dll")
    )


def _check_config_value(value: str) -> None:
    """Raises ValueError if ``value`` could add or break an ssh_config line.

    OpenSSH splits these values itself and treats quotes, ``${`` and, outside
    Windows, backslashes specially, and a control character can end the line.
    Native Windows OpenSSH also rejects Windows shell metacharacters unless
    MSYS ``ssh`` is in use.
    """
    special = ['"', "'", "${"]
    if sys.platform != "win32":
        special.append("\\")
    elif not is_msys_ssh():
        special.extend(["$", "`", "&", ";", "|", "<", ">"])
    control = any(ord(c) < 32 or ord(c) == 127 for c in value)
    if control or any(s in value for s in special):
        raise ValueError(
            f"{value!r} cannot be written to ssh_config: it contains a control "
            "character, a quote, '${', a backslash, or a shell metacharacter."
        )


def ssh_null_device(
    which: Optional[Callable[[str], Optional[str]]] = None,
    platform: Optional[str] = None,
    devnull: Optional[str] = None,
) -> str:
    """Returns the null device path understood by the ``ssh`` on PATH.

    Native Windows OpenSSH expects ``nul``, while MSYS/Cygwin builds (Git for
    Windows' ``/usr/bin/ssh``) treat ``nul`` as a regular file and accept
    ``/dev/null``.

    Args:
      which: Lookup callable like ``shutil.which``; defaults to ``shutil.which``.
      platform: Platform name like ``sys.platform``; defaults to ``sys.platform``.
      devnull: Fallback null device path; defaults to ``os.devnull``.

    Returns:
      ``"/dev/null"`` for MSYS/Cygwin ``ssh`` on Windows, otherwise ``devnull``
      (or ``os.devnull``).
    """
    if is_msys_ssh(which=which, platform=platform):
        return "/dev/null"
    return os.devnull if devnull is None else devnull


def render_block(host: str, argv: list[str], identity: Optional[str]) -> list[str]:
    """Builds the managed Host block, including its marker lines.

    OpenSSH expands ``%`` tokens in ProxyCommand and IdentityFile, so ``%`` is
    written as ``%%``. The final ``Host *`` returns the rest of the file to
    all-hosts scope, so options that followed it still apply to every host.
    The alias is pinned as HostName and HostKeyAlias, with canonicalization
    off, so that ssh expands ``%h`` and ``%k`` in later Include lines to the
    alias, as the Include check in ``update`` assumes.

    Args:
      host: The Host alias.
      argv: The ProxyCommand argv.
      identity: Absolute path of the private key to pin, or None.

    Returns:
      The block's lines, without line endings.

    Raises:
      ValueError: If ``host``, an argv element or ``identity`` contains a
        control character, a quote, ``${``, a backslash (outside Windows), or
        (for native Windows OpenSSH) a shell metacharacter.
    """
    for value in [host, *argv, identity or ""]:
        _check_config_value(value)
    msys = is_msys_ssh()
    if sys.platform == "win32" and not msys:
        join = subprocess.list2cmdline
        proxy_argv = argv
    else:
        join = shlex.join
        proxy_argv = [a.replace("\\", "/") for a in argv] if msys else argv
    lines = [
        _BEGIN.format(host=host),
        f"Host {host}",
        f"  ProxyCommand {join(proxy_argv).replace('%', '%%')}",
        "  User root",
        "  StrictHostKeyChecking no",
        f"  UserKnownHostsFile {ssh_null_device()}",
        "  LogLevel ERROR",
        "  ControlMaster no",
        "  ControlPath none",
        f"  HostName {host}",
        f"  HostKeyAlias {host}",
        "  CanonicalizeHostname no",
    ]
    if identity:
        if sys.platform == "win32":
            identity = identity.replace("\\", "/")
        lines.append(f'  IdentityFile "{identity.replace("%", "%%")}"')
        lines.append("  IdentitiesOnly yes")
    lines.append("Host *")
    lines.append(_END.format(host=host))
    return lines


def _read_arg(text: str, start: int) -> tuple[str, int]:
    arg, quote = [], ""
    i = start
    while i < len(text):
        c, nxt = text[i], text[i + 1 : i + 2]
        if c == "\\" and (nxt in ("'", '"', "\\") or (nxt == " " and not quote)):
            arg.append(nxt)
            i += 1
        elif not quote and c in " \t":
            break
        elif not quote and c in "'\"":
            quote = c
        elif c == quote:
            quote = ""
        else:
            arg.append(c)
        i += 1
    return "".join(arg), i


def _split_args(text: str) -> list[str]:
    """Splits directive arguments the way OpenSSH's ``argv_split`` does.

    Single and double quotes group, adjacent quoted parts join one argument,
    a backslash escapes a quote, a backslash or an unquoted space, and a ``#``
    that starts an argument ends the line.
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

    The line ends at a NUL, as it does for OpenSSH.
    """
    match = _DIRECTIVE_PATTERN.match(line.split("\0", 1)[0])
    if not match:
        return "", []
    return match.group(1).lower(), _split_args(match.group(2))


def _names_alias(keyword: str, args: list[str], host: str) -> bool:
    """Returns whether a Host or Match line names ``host`` as OpenSSH reads it.

    A Match line counts when one of its ``host`` or ``originalhost`` lists,
    compared without case, contains ``host``, whatever its other criteria.
    """
    if keyword == "host":
        return host in args
    if keyword != "match":
        return False
    rest = iter(args)
    for criterion in rest:
        name, eq, value = criterion.partition("=")
        name = name.lower()
        if name.lstrip("!") in _MATCH_FLAGS:
            continue
        if not eq:
            value = next(rest, "")
        patterns = value.lower().split(",")
        if name in ("host", "originalhost") and host.lower() in patterns:
            return True
    return False


def _alias_conflict(where: str, keyword: str, host: str) -> ConflictError:
    """Returns the error for an unmanaged Host or Match line naming ``host``."""
    kind = "Host" if keyword == "host" else "Match host"
    return ConflictError(
        f"{where} already has a {kind} {host} that colab did not write; remove "
        "it or pick another alias."
    )


def _find_markers(lines: list[str], host: str) -> Optional[tuple[int, int]]:
    """Returns the ``(start, stop)`` line slice of ``host``'s block, or None.

    Raises:
      ConflictError: If the markers are unpaired, out of order or duplicated.
    """
    begins = [i for i, line in enumerate(lines) if line == _BEGIN.format(host=host)]
    ends = [i for i, line in enumerate(lines) if line == _END.format(host=host)]
    if not begins and not ends:
        return None
    if len(begins) > 1:
        bad = begins[1]
    elif len(ends) > 1:
        bad = ends[1]
    elif not ends:
        bad = begins[0]
    elif not begins or ends[0] < begins[0]:
        bad = ends[0]
    else:
        return begins[0], ends[0] + 1
    raise ConflictError(
        f"line {bad + 1} has an unpaired or duplicate {lines[bad]!r}; "
        "fix the markers by hand."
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
      ConflictError: If the markers for ``host`` are unpaired or duplicated, or
        an unmanaged Host or Match line names ``host``.
    """
    cr = "\r" if "\r\n" in text else ""
    lines = text.split("\n")
    stripped = [line.rstrip("\r") for line in lines]
    found = _find_markers(stripped, host)
    start, stop = (0, 0) if found is None else found
    for i, line in enumerate(stripped):
        keyword, args = _directive(line)
        if not start <= i < stop and _names_alias(keyword, args, host):
            raise _alias_conflict(f"line {i + 1}", keyword, host)
    new = [line + cr for line in block]
    if found is not None:
        lines[start:stop] = new
    elif text:
        lines[0:0] = new + [cr]
    else:
        lines[0:0] = new
    return "\n".join(lines)


def read(path: pathlib.Path) -> str:
    """Reads a config file so that any bytes survive a later ``write``.

    Args:
      path: The config file.

    Returns:
      The text, with undecodable bytes kept as surrogates, or "" if the file
      does not exist.
    """
    try:
        return path.read_bytes().decode("utf-8", "surrogateescape")
    except FileNotFoundError:
        return ""


def write(path: pathlib.Path, text: str) -> None:
    """Atomically replaces a config file, writing through symlinks.

    A new file is created with mode 0600 and an existing file keeps its mode.
    A missing parent directory is created with mode 0700.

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
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        if mode is not None and sys.platform != "win32":
            os.chmod(tmp, mode)
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _expand_include_token(token: str, host: str) -> Optional[str]:
    """Returns what an Include ``%`` token expands to, or None if ssh rejects it.

    ``%d`` is ``$HOME``, where the CLI writes the config, though ssh uses the
    passwd home. ``%j`` is empty because the block's ProxyCommand makes ssh
    ignore ProxyJump for the alias.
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
    end = arg.find("}", start + 2)
    if end < 0 or end == start + 2:
        return None
    name = arg[start + 2 : end]
    if name not in os.environ:
        return None
    return os.environ[name], end + 1


def _expand_include_arg(arg: str, host: str) -> Optional[tuple[str, bool]]:
    """Expands ``${NAME}`` and ``%`` tokens in an Include argument like OpenSSH.

    One left-to-right pass replaces each variable with its value and each
    token with ``_expand_include_token``'s result; a replacement is never
    scanned again. Tokens that depend on options or the local machine become
    ``*`` so that the glob covers every value they could take.

    Returns:
      The expanded argument and whether it used a per-host token, or None if
      ssh ignores the argument or rejects the config (an unset, unclosed or
      empty variable, or an unknown or trailing ``%`` token).
    """
    parts = []
    per_host = False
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
            per_host = per_host or token in _INCLUDE_PER_HOST_TOKENS
            parts.append(value)
            i += 2
        else:
            parts.append(arg[i])
            i += 1
    return "".join(parts), per_host


def _include_paths(arg: str, host: str) -> tuple[list[str], bool]:
    """Returns the paths an Include argument names and whether they are per-host."""
    expanded = _expand_include_arg(arg, host)
    if expanded is None:
        return [], False
    pattern, per_host = expanded
    if not (os.path.isabs(pattern) or pattern.startswith("~")):
        pattern = os.path.join("~", ".ssh", pattern)
    return sorted(glob.glob(os.path.expanduser(pattern))), per_host


def _alias_line(text: str, host: str) -> Optional[tuple[int, str]]:
    """Returns the number and keyword of the first line naming ``host``, if any."""
    for number, line in enumerate(text.split("\n"), start=1):
        keyword, args = _directive(line.rstrip("\r"))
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
    found = _alias_line(text, host)
    if found is not None:
        number, keyword = found
        raise _alias_conflict(f"{path} line {number}", keyword, host)
    _check_includes(text, host, seen, depth + 1, path)


def _check_include_arg(
    where: str, arg: str, host: str, seen: set[str], depth: int
) -> None:
    """Raises ConflictError if a file that one Include argument names sets ``host``.

    A per-host argument (one using ``%h``, ``%n``, ``%k`` or ``%C``) is refused
    as soon as it names a regular file, whatever that file holds, because ssh
    may read that file only for ``host``.
    """
    paths, per_host = _include_paths(arg, host)
    for path in paths:
        if not os.path.isfile(path):
            continue
        if per_host:
            raise ConflictError(
                f"{where} includes {path}, which ssh may read only for {host}; "
                "remove it or pick another alias."
            )
        if path not in seen:
            seen.add(path)
            _check_included_file(path, host, seen, depth)


def _check_includes(
    text: str, host: str, seen: set[str], depth: int = 1, path: Optional[str] = None
) -> None:
    """Raises ConflictError if a file that config ``text`` includes sets ``host``.

    It follows Include as OpenSSH does for a user config: variables and
    ``%`` tokens are expanded, a relative path is under ``~/.ssh``, ``~`` is
    expanded and the result globbed. Anything but a regular file is skipped,
    as is an unreadable one, and nesting stops after 16 levels. Included
    files are only read, each once.

    Args:
      text: The config text.
      host: The alias to look for.
      seen: Paths of included files already checked; updated in place.
      depth: How many Include levels deep ``text`` is.
      path: The included file that holds ``text``, or None for the config
        itself, whose messages name only the line.

    Raises:
      ConflictError: If an included file names ``host``, or an Include reads
        a file only for ``host``.
    """
    if depth > _MAX_INCLUDE_DEPTH:
        return
    prefix = "" if path is None else f"{path} "
    for number, line in enumerate(text.split("\n"), start=1):
        keyword, args = _directive(line.rstrip("\r"))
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
        content, or a file it includes configures ``host``.
      OSError: If the file cannot be read or written.
    """
    text = read(path)
    _check_includes(text, host, set())
    merged = merge(text, host, block)
    if merged == text:
        return False
    write(path, merged)
    return True
