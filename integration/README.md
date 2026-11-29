# Integration tests

End-to-end tests that run against a **live Colab backend** (unlike the mocked unit tests under `tests/`).

## Prerequisites
- Google account with Colab access.
- `uv` installed.
- Working auth — verify with `colab sessions`.

## Scenarios

| Directory | What it covers |
| --- | --- |
| `repro_plot_redirection/` | `colab exec` of a matplotlib script with `--output-image` redirection. |
| `repro_run_command/` | `colab run <script.py>` runs a local script on a fresh VM and cleans up; `--keep` leaves the session alive. |
| `repro_variable_persistence/` | Variables persist across `colab exec` calls in the same session. |
| `repro_bundled_oauth/` | Fast smoke test (~5s): verifies that the fallback OAuth configuration is loaded and starts the OAuth flow with the default client ID when local config is missing. |
| `repro_legacy_token_migration/` | Fast smoke test (~5s, no VM): a pre-keyring `~/.config/colab-cli/token.json` is migrated into the keyring and deleted, deleted when the keyring already has a token, and kept (with a stderr warning) when the keyring is inaccessible. Uses a throwaway HOME and file-backed test keyring. |
| `repro_ssh/` | Fast smoke test (~5s): `--help` advertises the flags and an unknown session exits. Slow soak test (~95s): Live e2e allocates a CPU VM, runs a real remote command over `colab ssh --proxy-mode` |
| `repro_windows_smoke/` | Fast cross-platform offline smoke test (~5s, no VM, no Bash/WSL): runs in native PowerShell or POSIX shells with isolated `HOME`/`USERPROFILE` and test keyrings, covering CLI entrypoint, `--help`, `version`, `readme`, `skill` under `PYTHONUTF8=0`, bundled OAuth fallback, and legacy `token.json` migration. |
| `repro_windows_ssh/` | Native Windows live CPU test: Windows OpenSSH launches the generated ProxyCommand, executes a remote marker command, and releases the recorded runtime. Requires OAuth2 credentials cached in the OS keyring; exits 77 if prerequisites are missing. |


## Running
```bash
uv run bash integration/repro_run_command/test.sh
```
`uv run` ensures the local `colab` entry point is on `PATH`.

For the offline cross-platform smoke test (no Colab credentials, Bash, or WSL required):

```powershell
uv run python integration/repro_windows_smoke/test.py
```

For the native Windows SSH check, run in PowerShell from the repository:

```powershell
uv run python integration/repro_windows_ssh/test.py
```

Authenticate first with `uv run colab --auth=oauth2 sessions`. The Windows test
uses no Bash or WSL, and preserves unrelated active sessions.

## Adding a scenario
1. Create `repro_<short_description>/`.
2. Add a script (`.sh` or `.py`) that demonstrates or verifies the issue.
3. Add a row to the table above noting whether it's fast (smoke) or slow (soak).
