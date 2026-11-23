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
| `repro_update_notices/` | Fast smoke test (~5s, no VM): verifies live PyPI + default GitHub `notices` tag 404 handling, standalone notice display when already up to date, throttled cache playback, suppression on pipeable commands, and 404 notice retraction in an isolated HOME. |
| `repro_ssh/` | Fast smoke test (~5s): `--help` advertises the flags and an unknown session exits. Slow soak test (~95s): Live e2e allocates a CPU VM, runs a real remote command over `colab ssh --proxy-mode` |
| `repro_large_upload/` | Slow soak test (a few minutes, depending on upload speed): allocates a CPU VM, uploads a 100 MiB file (too large for one Contents API request, so it goes in chunks) and checks its remote sha256, then replaces it with a 1 MiB upload to the same path and checks again. Stops only the session it created. |
| `repro_windows_ssh/` | Native Windows live CPU test: Windows OpenSSH launches the generated ProxyCommand, executes a remote marker command, and releases the recorded runtime. Requires OAuth2 credentials cached in the OS keyring; exits 77 if prerequisites are missing. |


## Running
```bash
uv run bash integration/repro_run_command/test.sh
```
`uv run` ensures the local `colab` entry point is on `PATH`.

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
