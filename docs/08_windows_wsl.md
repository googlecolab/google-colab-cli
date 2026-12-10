---
log:
2026-12-09: Initial design and implementation of the Windows WSL 2 integration (`windows/`). Adds a PowerShell bootstrapper that runs the published `google-colab-cli` package inside an existing WSL 2 distribution, with distribution detection and explicit selection, isolated `uv`/Python install under `$XDG_DATA_HOME/colab-cli-win`, Windows→WSL path translation, stdio/exit-code forwarding, `--windows install|update|doctor|distro|uninstall` lifecycle commands, and PowerShell plus shell test suites.
2026-12-09: Address review findings. Invoke WSL with `--exec` so arguments are not shell-expanded, forward PowerShell pipeline input and redirected stdin to the CLI, launch the live process with an explicit argv serializer for Windows PowerShell 5.1, preserve expandable user PATH entries and their registry value kind, keep uninstall retryable when WSL cleanup fails and delete only integration-owned files, make a saved distribution selection outrank `COLAB_WSL_DISTRO`, pass `install.ps1 -Distro` through to the installer, and keep `uv` tool/Python links inside the integration directory.
2026-12-09: Second review pass. Prefer the native call operator when PowerShell passes arguments unchanged so CLI output still flows to pipelines, falling back to the argv serializer when stdin is forwarded or an argument is unsafe, where the child's output is captured and re-emitted to the PowerShell pipeline; broadcast `WM_SETTINGCHANGE` after PATH edits; report unreadable settings, a failed CLI probe, and locked Windows files as failures; publish the launcher only after WSL setup succeeds; unblock only the files setup copied; ignore WSL 1 distributions in fallback selection; keep empty argument values; and scope uninstall docs to the WSL directory that is removed in full.
2026-12-09: Pin the checkout action to a commit SHA so the upstream zizmor policy accepts the workflow.
---

# Design: Windows Integration via WSL 2

## Motivation

`google-colab-cli` is a Linux/macOS Python package. Windows users are a large
share of Colab's audience, and the common workaround is to open a WSL shell and
manage a Python toolchain by hand. That is error-prone: the wrong Python version,
a global `uv tool install` colliding with other tools, no path translation, and
no way to diagnose why `colab` is not found.

This integration keeps the official CLI as the single implementation and adds a
small Windows-side launcher around it:

- No fork or modified copy of the CLI. The launcher installs the published
  `google-colab-cli` package from PyPI into WSL and forwards commands to it.
- No system mutation. Existing WSL distributions are reused as-is; nothing is
  installed, converted, or registered without the user asking.
- No global packages. The CLI lives in an integration-owned `uv` tool directory,
  separate from any user `uv` or Python installation.

Native Windows support is out of scope here and is tracked separately upstream.
This directory is explicitly a WSL 2 integration.

## Layout

```
windows/
  install.ps1          installer/copy step + optional WSL setup
  colab.cmd            cmd.exe entry point; prefers pwsh.exe, falls back to powershell.exe
  colab.ps1            PowerShell entry point
  ColabWin.psm1        detection, selection, path translation, invocation, lifecycle
  wsl/colab-win.sh     WSL-side install/update/doctor/uninstall/run helper
  tests/               PowerShell suite + shell suite + fake wsl/uv harnesses
```

Installed Windows files live in `%LOCALAPPDATA%\colab-cli-win`
(`COLAB_WIN_HOME` overrides this for tests). Only the per-user PATH is modified,
never the machine PATH.

The WSL environment lives in `${XDG_DATA_HOME:-$HOME/.local/share}/colab-cli-win`:

```
colab-cli-win/
  bin/uv                 bootstrapped uv when none was found
  bin/                   uv tool and managed-Python executable links
  uv-python/             managed Python 3.12 (UV_PYTHON_INSTALL_DIR)
  uv-tools/              managed tool environment (UV_TOOL_DIR)
  uv-cache/              uv cache (UV_CACHE_DIR)
```

`uv` is used when already available (`COLAB_WIN_UV`, then the integration copy,
then `PATH`); otherwise the official installer is downloaded into `bin/uv`.
`UV_TOOL_BIN_DIR` and `UV_PYTHON_BIN_DIR` point at `bin/`, so executable links
stay inside the integration directory instead of `~/.local/bin`.
`curl`/`wget` are the only external prerequisites for that first step.

## Distribution detection and selection

Distributions are read with `wsl.exe --list --verbose`, which emits UTF-16LE on
some Windows builds; the launcher decodes both UTF-16LE (with or without a BOM)
and UTF-8. Headers and install hints are ignored.

Selection precedence:

1. Explicit request: `install.ps1 -Distro` or `colab --windows distro <NAME>`.
2. Saved `settings.json` (`distro` key) in the Windows integration directory.
3. `COLAB_WSL_DISTRO`.
4. The WSL default distribution.

A saved selection outranks `COLAB_WSL_DISTRO` so that an explicit
`colab --windows distro <NAME>` takes effect for later commands.
`colab --windows distro --default` clears the saved selection and lets the
environment variable apply again.

Rules:

- `docker-desktop` and `docker-desktop-data` are excluded from automatic
  selection; they cannot host a normal Python CLI environment.
- When the default is unusable and exactly one usable distribution exists, that
  distribution is selected. When several exist, selection fails with the list
  and asks for an explicit choice rather than guessing.
- A WSL 1 distribution is rejected with the `wsl --set-version <name> 2` hint.
- Missing `wsl.exe`, no distributions, or an unknown explicit name produce
  actionable errors listing the available names.
- Selection never installs or converts a distribution.

`colab --windows distro` prints names, states, WSL versions, default marker, and
the saved selection. `colab --windows distro --default` clears the saved
selection.

## Invocation model

Every non-`--windows` command becomes:

```
wsl.exe -d <distro> --cd <windows cwd> --exec bash <script> run <translated args...>
```

- `<script>` is the WSL-side helper, streamed from its `/mnt/<drive>/...` path.
- `--cd` keeps the working directory equivalent to the Windows shell's directory.
- `--exec` runs the helper directly instead of through the default Linux shell,
  so values such as `price$USD` reach the CLI unchanged.
- `bash ... run` ends in `exec "$TOOL_BIN" "$@"`, so the CLI inherits the TTY,
  stdin, stdout, stderr, signals, and exit status directly. Ctrl+C, interactive
  OAuth prompts, `colab ssh`, and interactive `colab repl` therefore work as they
  do on Linux.
- The helper refuses to run commands until the environment reports installed,
  and tells the user to run `colab --windows install`.

Arguments are passed as an array to `wsl.exe`, not re-quoted into a shell
string. When no stdin is being forwarded and every argument is safe to pass
through unchanged (no embedded quotes, trailing backslashes, or empty
elements), the launcher uses the native call operator, so the CLI's output
still flows to PowerShell pipelines such as `colab version | Select-String`
and interactive terminal commands keep their console handles. Otherwise it
starts `wsl.exe` with an explicit argv serializer so Windows PowerShell 5.1
preserves embedded quotes, spaces, Unicode, `$`, and trailing backslashes,
captures the child's output, and re-emits it to the PowerShell pipeline. When
PowerShell pipeline input or redirected stdin must be forwarded, stdin is
connected to the child as raw UTF-8 and closed at EOF.


## Path translation

The launcher translates Windows paths in path-taking positions to their WSL
mount paths. Drive roots are resolved per distribution with
`wslpath -u <drive>:\` and cached per distribution and drive, so custom automount
roots (`/mnt`, `/windows`, etc.) work.

| Kind | Behavior |
| --- | --- |
| `C:\x\y`, `C:/x/y` | translated to `<mountroot>/c/x/y` |
| relative (`.\x`, `..\x`) | resolved against the Windows CWD, then translated |
| `/content/x`, `~/x` | passed through unchanged |
| UNC (`\\server\share`) | rejected with a clear error before invoking WSL |
| spaces, Unicode | preserved |
| empty option value | passed through unchanged |

Translated positions:

| Command | Path positions |
| --- | --- |
| global | `-c/--client-oauth-config`, `--config` (before the subcommand) |
| `exec` | `-f/--file`, `--output-image` |
| `repl` | `--output-image` |
| `upload` | first positional (local source only) |
| `download` | second positional (local destination only) |
| `run` | first positional script; later arguments are left untouched |
| `ssh` | `-i/--identity` |
| `install` | `-r/--requirement` |
| `log` | `-o/--output` |

Unknown commands and unknown options pass through unchanged for forward
compatibility, and `--` stops translation.

## Lifecycle commands

```
colab --windows install
colab --windows update
colab --windows doctor
colab --windows distro [NAME]
colab --windows distro --default
colab --windows uninstall
colab --windows help
```

- `install` is idempotent. It reuses an installed CLI, reports its version, and
  points at `update`; otherwise it bootstraps `uv`, Python 3.12, and the package.
  The `uv` bootstrap sets `UV_NO_MODIFY_PATH=1`, so no shell profile is edited.
  A failed WSL setup exits before the Windows launcher is published, so it can be retried.
  Install/update verify that `colab version` succeeds before reporting success.
- `update` force-reinstalls the package in the same environment and reports the
  previous and new versions. Use it to repair an environment whose `version`
  command fails.
- `doctor` checks, on the Windows side, PowerShell, `wsl.exe`, distributions,
  selection, the integration directory, and user PATH; on the WSL side it checks
  the WSL 2 kernel, the environment root, `uv`, Python, the CLI, and the keyring
  backend. Required failures exit non-zero; keyring problems are warnings.
- `uninstall` removes the integration-owned Windows files, its PATH entry, and
  the integration-owned WSL environment. The WSL environment directory
  `~/.local/share/colab-cli-win` is deleted in full, including any files you
  placed inside it, so back up anything you keep there first. On the Windows
  side it only deletes files it created and leaves a shared directory in place.
  It refuses unexpected roots (empty/root data directory), never deletes a
  distribution, and leaves `~/.config/colab-cli` credentials and session state
  untouched. Uninstall targets the currently selected distribution; run it once
  per distribution if you installed the environment in more than one. If WSL
  cleanup fails or exits non-zero, uninstall returns failure and keeps the
  Windows launcher and saved selection so it can be retried; `--windows-only`
  removes just the Windows side explicitly. A locked integration file also
  makes uninstall return failure and name the file. The user PATH is read from
  the raw registry value and written back with its original value kind, so
  expandable entries such as `%TOOLS_HOME%\bin` stay expandable, and Windows is
  notified of the change so new shells see the updated PATH.

## Environment variables

| Variable | Purpose |
| --- | --- |
| `COLAB_WSL_DISTRO` | Distribution used when no saved selection exists |
| `COLAB_WIN_HOME` | Override the Windows integration directory (tests) |
| `COLAB_WIN_NO_PATH` | `1` skips user PATH changes |
| `COLAB_WIN_WSL` | Override the `wsl.exe` executable (tests) |
| `COLAB_WIN_PYTHON` | Python version to install (default `3.12`) |
| `COLAB_WIN_PACKAGE_SPEC` | Package or spec to install (default `google-colab-cli`) |
| `COLAB_WIN_UV` | Use a specific `uv` binary |
| `COLAB_WIN_SKIP_WSL2_CHECK` | `1` skips the kernel check (tests) |

## Testing

- `windows/tests/Run-Tests.ps1` runs a dependency-free PowerShell suite (Pester
  3.4 is too old for the required features). It covers native quoting, WSL
  output decoding, path translation and caching, argument translation,
  `--exec` invocation construction, distro parsing/selection (including saved
  selection precedence), settings, shim install, lifecycle actions, doctor,
  command forwarding, pipeline output and stdin, exit codes, user PATH
  updates, environment-change notification, uninstall retry/safety, and the
  `colab.cmd` wrapper.
- WSL is mocked with `fake-wsl.ps1`/`fake-wsl.cmd`, so Windows CI needs no real
  distribution. A real-WSL check covers the argument case the fake cannot:
  `price$USD` reaches the helper unchanged.
- `windows/tests/shell/test-colab-win.sh` runs the real WSL helper against a fake
  `uv`/tool and covers install idempotency, isolated `uv` link directories,
  update, doctor, uninstall safety, run argument/stdin/exit forwarding, missing
  installs, failure/retry, and spaces/Unicode paths.
- No test allocates compute or starts OAuth.
- `.github/workflows/windows-integration.yml` runs the PowerShell suite on
  Windows and the shell suite on Ubuntu.

## Known limitations

- WSL 2 only; WSL 1 is rejected.
- An existing distribution is required.
- `/mnt/<drive>` access is slower than native Linux filesystems.
- The launcher requires PowerShell 5.1+.
- The integration does not manage `colab` installed by other means inside the
  same distribution; it only owns its isolated environment.
- Native Windows support remains a separate upstream effort.
