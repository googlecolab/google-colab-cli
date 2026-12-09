# Google Colab CLI on Windows (WSL 2 integration)

This directory contains a thin Windows bootstrapper that runs the **official
`google-colab-cli` package** inside an existing WSL 2 distribution. It does not
reimplement the CLI and does not ship a modified copy of it: `colab` on Windows
forwards every command to the real CLI installed from PyPI inside WSL.

> [!IMPORTANT]
> This is a WSL 2 integration, not native Windows support. The CLI itself still
> runs on Linux; Windows only provides the `colab` launcher, path translation,
> and lifecycle commands. WSL 1 is not supported.

## Prerequisites

- Windows 10 version 2004+ or Windows 11.
- WSL 2 with at least one existing Linux distribution (`wsl --list --verbose`).
- PowerShell 5.1 or PowerShell 7+.
- `curl` or `wget` inside the selected distribution (only needed the first time,
  to download `uv`).

The integration never installs a distribution, never converts WSL versions, and
never installs packages into the system Python. Everything it owns lives under
`~/.local/share/colab-cli-win` (or `$XDG_DATA_HOME/colab-cli-win`) inside WSL,
and bootstrapping `uv` does not edit your shell profiles.

## Install

From a checkout of this repository:

```powershell
git clone https://github.com/malcommathela/google-colab-cli.git
cd google-colab-cli
.\windows\install.ps1
```

Optional parameters:

```powershell
# Select a distribution while installing
.\windows\install.ps1 -Distro Ubuntu

# Copy the launcher but do not touch the WSL environment yet
.\windows\install.ps1 -SkipWslSetup

# Do not modify the user PATH
.\windows\install.ps1 -NoPath
```

`install.ps1` copies `ColabWin.psm1`, `colab.ps1`, `colab.cmd`, and the WSL
helper into `%LOCALAPPDATA%\colab-cli-win`, adds that directory to the **user**
PATH, and bootstraps `uv`, Python, and `google-colab-cli` inside the selected
distribution.

Open a new PowerShell window after installing so the PATH change is visible.

## Distribution selection

The integration picks a distribution in this order:

1. `-Distro` on `install.ps1`, or `colab --windows distro <NAME>`.
2. The saved selection in `%LOCALAPPDATA%\colab-cli-win\settings.json`.
3. The `COLAB_WSL_DISTRO` environment variable.
4. The WSL default distribution.

A saved selection takes precedence over `COLAB_WSL_DISTRO`, so an explicit
`colab --windows distro <NAME>` takes effect for later commands. Run
`colab --windows distro --default` to clear the saved selection and let
`COLAB_WSL_DISTRO` apply again.

`docker-desktop` is never auto-selected. If the WSL default is unusable and more
than one other usable WSL 2 distribution exists, the integration stops and asks
for an explicit choice instead of guessing. WSL 1 distributions are ignored when
choosing a fallback; an explicitly selected WSL 1 distribution is rejected with
a conversion hint.

```powershell
colab --windows distro            # list distributions, defaults, and selection
colab --windows distro Ubuntu     # select explicitly
colab --windows distro --default  # clear the saved selection
```

## Authentication

Authentication happens inside the WSL distribution exactly as it does on Linux.
OAuth credentials are stored by the CLI's keyring backend inside WSL and are
never copied to Windows. Runtime session proxy tokens are stored separately in
`~/.config/colab-cli/sessions.json` inside WSL. On first use of a command that
talks to Colab, follow the printed OAuth instructions:

```powershell
colab sessions   # starts the OAuth flow on first run
```

If the distribution has no usable keyring backend, `colab --windows doctor`
reports a warning. The CLI may then ask you to authenticate more often.

## Usage

After installation, `colab` behaves like the Linux CLI:

```powershell
colab --help
colab version
colab new --gpu T4
colab exec -f .\script.py
colab run .\train.py --epochs 10
colab upload .\data.csv /content/data.csv
colab download /content/results.zip .\results.zip
colab ssh -s my-session
colab stop
```

Windows paths passed to path-taking options are translated to their WSL mount
paths. Spaces and Unicode are supported. Paths on other drives, relative paths,
and forward-slash Windows paths are handled. Linux paths such as `/content/x`
and `~/x` pass through unchanged. UNC paths (`\\server\share`) are rejected.

Interactive commands (`colab ssh`, interactive `colab repl`, OAuth prompts) run
through the WSL TTY, so keyboard input, Ctrl+C, and terminal output behave as
they do in a normal Linux shell. Piped input is forwarded to the CLI's stdin, so
`'print(42)' | colab exec` and `Get-Content script.py | colab exec` behave like
their Linux equivalents. CLI output can be piped or captured like any native
command, for example `colab version | Select-String 0.`.

## Updating

```powershell
colab --windows update            # upgrade or force-reinstall the CLI inside WSL
colab --windows install           # set up the environment if it is missing
```

`install` is idempotent: when `colab version` already succeeds it reports the
installed version and does not reinstall. To repair a broken environment, run
`colab --windows update`, which force-reinstalls the package in the same
environment. If the environment is still unusable, run
`colab --windows uninstall` and then `.\windows\install.ps1` again.

The update uses the same isolated `uv` tool environment, so it does not touch
system packages or other Python installations.

## Diagnostics

```powershell
colab --windows doctor
```

The doctor checks the WSL executable, installed distributions, WSL version,
distribution selection, the Windows integration directory, the user PATH, and
the WSL-side kernel, `uv`, Python, CLI, and keyring backend. It exits non-zero
when a required check fails.

## Uninstall

```powershell
colab --windows uninstall
```

This removes the integration-owned Windows files, removes their entry from the
user PATH, and deletes the integration-owned WSL environment in the currently
selected distribution. The WSL environment directory
`~/.local/share/colab-cli-win` is deleted **in full**, including any unrelated
files you placed inside it, so back it up first. On the Windows side it only
deletes files it created and leaves the directory in place if it also contains
files you added. It does **not** remove the WSL distribution, and it does
**not** delete credentials or session state stored under `~/.config/colab-cli`
([OAuth credentials live in the WSL keyring](#authentication), and runtime
session tokens live in `~/.config/colab-cli/sessions.json`), so reinstalling
keeps your login.

If you installed the environment in more than one WSL distribution, uninstall
only cleans the currently selected one. Before the final uninstall, select each
other distribution and run `colab --windows uninstall`, then select the one you
want to keep and finish with the command above. The launcher and saved
selection are removed by that last run.

If the WSL distribution is unavailable, uninstall keeps the Windows launcher and
saved selection so you can retry. To remove only the Windows side anyway:

```powershell
colab --windows uninstall --windows-only
```

If a Windows file is locked, uninstall reports which file it could not remove
and returns a non-zero status.

## Known limitations

- Requires WSL 2; WSL 1 distributions are rejected with a conversion hint.
- Requires an existing distribution. It will not install one for you.
- `docker-desktop` cannot host the CLI and is excluded from selection.
- Windows drive access goes through `/mnt/<drive>` and is slower than Linux
  filesystems. Keep large workloads in the Linux home directory.
- The launcher is a PowerShell script plus a `colab.cmd` wrapper, so `colab`
  runs through either `pwsh.exe` when available or `powershell.exe`.
- Native Windows support is tracked separately in upstream PRs; this directory
  is only the WSL integration.

## Layout

| Path | Purpose |
| --- | --- |
| `install.ps1` | Copies the launcher files and optionally sets up WSL |
| `colab.cmd` | `cmd.exe` entry point |
| `colab.ps1` | PowerShell entry point |
| `ColabWin.psm1` | Detection, selection, path translation, invocation, lifecycle |
| `wsl/colab-win.sh` | WSL-side install/update/doctor/uninstall/run helper |
| `tests/` | PowerShell and shell test suites |
