---
log:
2026-12-15: `colab init-gcp-project-for-public-api` no longer passes `--billing-project` to the final `gcloud auth application-default login`; the re-login now runs before `gcloud auth application-default set-quota-project`, which therefore has the last word on the ADC quota project.
2026-12-15: `colab test-public-api` is no longer hidden and now prints Public API setup steps (tunnel API turn-down notice linking https://github.com/googlecolab/google-colab-cli/issues/289, `colab init-gcp-project-for-public-api`, verify, opt in) when the Public API probe fails or no quota project is saved. `State.client` runs the same report on stderr for every command that talks to Colab while `Settings.quota_project` is unset. Expanded the `colab init-gcp-project-for-public-api` help text and added a "Colab Public API Setup" section to `README.md` and `SKILL.md`.
2026-12-15: `colab init-gcp-project-for-public-api` no longer takes a positional `PROJECT_NAME` or `--project`. It takes at most one of `--existing-project` (exit 1 if `gcloud projects describe` fails) or `--new-project-name` (exit 1 if the project already exists, otherwise `gcloud projects create`); with neither, it creates `colab-cli-public-api-<8 random hex digits>` instead of the old fixed `colab-cli-public-api-project`. Blank values count as unset; passing both flags with values exits 2. Without `gcloud`, `--new-project-name` prints manual setup steps and exits 1, while `--existing-project` saves the project unchecked.
2026-12-08: `colab init-gcp-project-for-public-api` now probes existing GCP ADC credentials via `gcloud auth application-default print-access-token` (with stdout/stderr suppressed) before step 1 and skips the initial `gcloud auth application-default login` when it exits 0.
2026-12-07: Updated `colab init-gcp-project-for-public-api` to accept an optional positional `PROJECT_NAME` (alongside `--project`, rejecting empty or conflicting values with exit code 2). When `gcloud` is missing, omitting `PROJECT_NAME` prints manual Cloud Console setup instructions (project creation with no billing required, enabling `colaboratory.googleapis.com`, and re-running with `<PROJECT_NAME>`) and exits 1; passing `PROJECT_NAME` saves `Settings.quota_project`, resets `state._client`, and runs `whoami()` and `test_public_api()` without invoking `gcloud`. Both `whoami` and `test-public-api` now display the `quota_project` persisted in `settings.json` (or `<none>`). Moved `with_quota_project(...)` scoping out of `auth.get_credentials()` into a lazily cached `Client._public_api_session` and gated both `with_quota_project` and lowercase `x-goog-user-project` strictly on requests targeting `colab_public_api`. Documented Public API caveats on `-c/--client-oauth-config` and added `logger.warning` logs in `auth.py` when loading or starting the remote copy-paste flow with a non-bundled OAuth client ID.
2026-12-07: Added visible `colab init-gcp-project-for-public-api` subcommand (suppressed from auto-update banners) accepting `--project` (default `colab-cli-public-api-project`). It checks for `gcloud`, runs `gcloud auth application-default login` with shared `ADC_SCOPES` (from `auth.py`), skips `gcloud projects create` when `gcloud projects describe` exits 0, enables `colaboratory.googleapis.com`, sets the ADC quota project, re-runs scoped `gcloud auth application-default login --billing-project=<project>`, saves `quota_project` in `~/.config/colab-cli/settings.json`, clears any cached `State._client`, and invokes `whoami()` followed by `test_public_api()` under the caller's active `--auth` provider. `State.client` now passes saved `Settings.quota_project` into both `auth.get_credentials(..., quota_project=...)` (calling `with_quota_project` when supported) and `Client(..., quota_project=...)` (sending lowercase `x-goog-user-project` when callers have not supplied one).
2026-12-07: `run_automation` in `commands/automation.py` now propagates non-zero kernel exit statuses via `_exit_code_from_outputs` (matching `colab exec` and `colab run`) so failed `colab install`, `colab drivemount`, and `colab auth` invocations exit non-zero after cleaning up session state. `drivefs_hook` also verifies `data.get("success")` on the post-consent `dryrun="false"` response before reporting `"Credentials propagated"`, and `install`/`drivemount` embed user-supplied package specs and mount paths via `repr()`.
2026-11-30: `_run_with_timeout` in `auth.py` now sets a `cancel_event` on timeout so keyring worker threads that unblock from `_check_linux_keyring_locked` after timing out skip stale lock warnings and abort before calling `get_password`/`set_password`/`delete_password`. Unit tests now enforce `keyring.backends.null.Keyring` (and `PYTHON_KEYRING_BACKEND`) for the entire pytest process via `pytest_configure` in `tests/conftest.py` instead of restoring the host OS keyring between tests, and timeout tests in `tests/test_auth.py` join spawned daemon threads before fixture teardown.
2026-11-23: Added standalone version-gated update notices fetched from a movable GitHub tag (`notices_url`, defaulting to `https://raw.githubusercontent.com/googlecolab/google-colab-cli/refs/tags/notices/notices.json`) and cached as `update_notices` in `Settings`. Matching PEP 440 `affects` rules display via `announce_notices` independently of whether PyPI reports a newer version, HTTP 404 silently clears retracted notices without warning, transient errors preserve cached notices, and ANSI/control sequences are stripped.
2026-11-19: Added `colab logout` to clear stored OAuth2 credentials across all chained OS keyring backends (disambiguating missing entries from real keychain/KWallet failures and warning on `NoKeyringError`) and legacy `~/.config/colab-cli/token.json` without revoking Google Cloud SDK's shared OAuth client grant. Under `--auth=adc`, prints `gcloud auth application-default revoke`. Also invalidates cached runtime proxy tokens in `sessions.json` (warning if local sessions remain), resets cached API capability flags in `settings.json`, and suppresses the daily auto-update banner.
2026-11-13: `_get_adc_credentials` in `auth.py` now catches `DefaultCredentialsError` from `google.auth.default()` so missing local ADC prints the 4-scope `gcloud auth application-default login` command and exits 1 instead of surfacing `google-auth`'s stock unscoped setup message. Updated scope documentation to clarify that both `colaboratory` and `userinfo.email` are required by `colab.research.google.com`.
2026-11-07: Optimized `_get_adc_credentials` in `auth.py` to stub `google.auth._cloud_sdk.get_project_id` around `google.auth.default()`. When ADC user credentials lack a `quota_project_id`, `google-auth` otherwise spawns `gcloud config get-value project` on every CLI invocation to resolve a `project_id` that `_get_adc_credentials` immediately discards (`_`).
2026-11-04: `colab drivemount` now opens the Drive consent URL in the system browser (`utils.open_url_in_browser`, also used by `colab pay`/`colab url --open`) instead of only printing it. The URL is still printed first, and a missing browser opener (SSH, containers, CI) is treated as normal: the flow keeps waiting for the user exactly as before. The prompt moved into `commands/automation.py::show_drive_auth_url` so it can be unit-tested.
2026-11-04: `colab drivemount` now handles credentials-propagation failures instead of dumping the HTTP body. Responses are parsed defensively (HTML/empty bodies no longer raise out of the websocket hook), an authentication prompt is only shown when the server actually returns an `unauthorized_redirect_uri`, and failures print the status plus the multi-account guidance (select the account from `colab whoami`) while logging the raw body to history. The intercepted kernel request is answered on failure too, so the command exits promptly instead of hanging until its 600s timeout.
2026-11-02: Added `_check_linux_keyring_locked` in `auth.py` to inspect the active Linux `SecretService` collection via `secretstorage` before `get_password`/`set_password`, warning immediately when the keyring is locked so users know why the CLI is waiting on an unlock prompt (and suggesting `--auth=adc`).
2026-10-29: Session history files are created readable only by the owner (0600), and existing ones are tightened to 0600 whenever the history logger starts.
2026-10-22: Added hidden `colab test-public-api` subcommand and `Client.check_api_access()` to probe both `colaboratory.googleapis.com/v1beta/runtimes` and `colab.research.google.com/tun/m/assignments`, caching `public_api_supported` and `tunnel_api_supported` in `Settings` for targeted HTTP 401/403 error hints.
2026-10-21: Migrated OAuth2 token persistence in `auth.py` from `~/.config/colab-cli/token.json` to the OS native password storage via the `keyring` library (`KEYRING_SERVICE_NAME = "google-colab-cli"`, `KEYRING_USERNAME = "oauth_token"`). When the keyring is empty, locked, or inaccessible, `_run_remote_flow` is invoked; keyring read/write failures print a warning to stderr without failing the command. An existing `~/.config/colab-cli/token.json` (`LEGACY_TOKEN_PATH`) is used when the keyring has no token, copied into the keyring, and deleted only after the keyring write succeeds; it is also deleted when the keyring already holds a token.
2026-09-25: Cleaned up references to keep-alive background daemon and pre-flight pings. VM liveness is automatically maintained by the Colab backend based on active kernel activity.
2026-08-10: Added `colab usage` for account-level compute-unit rate/balance via `GET /tun/m/ccu-info` on the session backend (same bearer token as `colab new`).
2026-06-11: Replaced the `oauth2` provider's `run_local_server()` (localhost redirect) with a remote copy-paste flow (`_run_remote_flow` in `auth.py`). The CLI now prints an authorization URL built with `redirect_uri=https://sdk.cloud.google.com/applicationdefaultauthcode.html` and `token_usage=remote`, then reads the pasted authorization code via `input()` and exchanges it with `flow.fetch_token(code=...)`. This is the same flow `gcloud auth application-default login` uses and works identically in local and remote/headless/container environments, removing the heuristic of whether to auto-open a browser. Confirmed server-side acceptance with a live GET-only check against the bundled cloud-SDK client (`764086051850-...`); the OOB redirect and a non-bundled client id were both verified to be rejected (`OOB flow has been blocked` / `redirect_uri_mismatch`). Unit tests in `tests/test_auth.py` assert no localhost server is started, the redirect URI + `token_usage=remote` are set, and the pasted code is exchanged.
2026-06-01: Enabled `colab update --install` self-update on macOS in addition to Linux. Refactored platform check logic to keep the implementation DRY and updated both tests and documentation. Also, on these platforms, an additional message is shown recommending `colab update --install` to upgrade in place, positioned above the standard `pip`/`uv` installation command.
2026-05-29: Added default OAuth2 client config (`oauth_config.json`) as a bundled package resource and restored fallback loading logic in `get_credentials()`. The CLI now falls back to using these default credentials when no explicit local config is found. Added `integration/repro_bundled_oauth` integration test.
2026-05-27: Refactored `colab README` and `colab AGENT` to bundle `README.md` and `AGENTS.md` via Hatchling's `force-include` and read them using `importlib.resources` instead of `importlib.metadata`. `colab AGENT` now correctly prints `AGENTS.md`.
2026-05-27: Extended `colab update --install` to detect if the CLI was installed via `uv tool install` (by checking if `sys.executable` contains `/uv/`) and if so, use `uv tool install -U google-colab-cli` to upgrade.
2026-05-27: Updated auto-update upgrade hint to recommend `pip install --upgrade google-colab-cli` instead of `colab`, aligning with the PyPI package name.
2026-05-27: `colab url` now emits BOTH the `?dbu=<urlencoded path>` query parameter (existing) AND a new `#datalabBackendUrl=<full URL>` hash fragment (new). Format: `https://<host>/notebooks/empty.ipynb?dbu=%2Ftun%2Fm%2F<endpoint>#datalabBackendUrl=<host>/tun/m/<endpoint>`. Why both: some Colab frontend code paths consult the hash fragment first and ignore `dbu` entirely, so the previously-emitted query-only form failed silently for those users (the frontend fell through to allocating a fresh VM via `/tun/m/assign`). The fragment value is a FULL URL with scheme + host (NOT just the path) and is emitted RAW (no URL encoding) because browsers don't decode the fragment before passing `location.hash` to page JS — Colab's parser calls `new URL(rawString)` directly. The fragment host always matches `--host` so Colab's same-origin enforcement on embedded backend URLs doesn't block the connection, and sandbox/dev users (`--host https://colab.sandbox.google.com`) get a sandbox fragment automatically. Three new test cases in `tests/test_url.py` cover the raw-encoding requirement (`%3A`/`%2F` must NOT appear in the fragment), the both-signals-present invariant, and `--open` propagating the fragment to `webbrowser.open()`. Integration-verified live against synthetic session state with three host shapes (default, sandbox, trailing-slash); all produced correctly-shaped URLs with no `//` artifacts.
2026-05-07: Added a developer-only `colab whoami` subcommand (hidden from `colab --help`). Mints an access token via the same `auth.get_credentials(...)` path the rest of the CLI uses (honoring the global `--auth=...` flag), refreshes the credentials, then queries `https://oauth2.googleapis.com/tokeninfo` to print the email, scopes, audience, and expiry of whatever the CLI is about to send. Built specifically to short-circuit the "why is my call to colab.pa.googleapis.com 403-ing" debugging loop — the answer is almost always "missing scope" or "wrong identity", both of which `whoami` makes immediately visible. Hidden via `app.command(hidden=True)`; reachable via `colab whoami` or `colab whoami --help`. Suppressed from the daily-update banner check (added to `_AUTO_UPDATE_SUPPRESSED` in `cli.py`) so the banner doesn't obscure the auth output.
2026-05-11: Removed the local-file update source (`update_file_path` setting and `_fetch_local` helper); `colab update` now consults PyPI only. Switched the default `update_url` to the canonical PyPI JSON API (`https://pypi.org/pypi/google-colab-cli/json`), which already exposes the `info.version` schema the auto-update subsystem expects. Re-added `colab update --install` as a public self-install path that runs `pip install -U google-colab-cli` against the current `sys.executable`; Linux-only (other platforms exit non-zero with an explanatory message), and a silent no-op when the cached `latest_version` is already at or below the current install.
2026-05-12: Added an optional `timeout=` parameter to `ColabRuntime.execute_code` that flows through to both the `execute()` and `execute_interactive()` branches. `colab auth` and `colab drivemount` now pass `timeout=600` (10 min) via a shared `INTERACTIVE_AUTOMATION_TIMEOUT_SEC` constant in `commands/automation.py`. Background: `jupyter_kernel_client` defaults to a 10s wall-clock timeout that is consumed even when the kernel is idle waiting on `input_request`. With the drivefs hook intercepting that request and prompting the user to OAuth in their browser, any user that takes >10s to click through (essentially everyone) hit `TimeoutError` and saw "drivemount failed" even though the mount had actually succeeded server-side. The fix is scoped narrowly to the two human-in-the-loop subcommands; non-interactive paths (`colab exec`, `colab run`, `colab install`, `colab repl --pipe`, `colab console --pipe`) keep the upstream default since they receive continuous iopub traffic that resets the practical inactivity ceiling.
---

# Design: Automation and Utility (`auth`, `install`, `log`, `pay`, `usage`, `version`, `update`, `whoami`)

## Overview

These subcommands are implemented by executing Python code on the Colab VM,
managing local state, or inspecting the environment.

## Authentication Strategies (CLI Backend)

The CLI supports two authentication strategies for talking to the Colab
backend, selected via the global `--auth=<provider>` flag:

1.  **`oauth2`** (default): Public `InstalledAppFlow` via
    `google-auth-oauthlib`, but run with a **remote copy-paste flow** rather
    than a localhost server. The CLI prints an authorization URL (with
    `token_usage=remote`) using the registered HTTPS landing page
    `https://sdk.cloud.google.com/applicationdefaultauthcode.html`; the user
    signs in, copies the code Google displays, and pastes it back at the
    prompt. The refresh token is cached in the OS native keyring via the
    `keyring` library (`service_name="google-colab-cli"`, `username="oauth_token"`),
    falling back to running `_run_remote_flow` if the keyring is not accessible
    or locked. On Linux, `_check_linux_keyring_locked` inspects the active
    `SecretService` collection via `secretstorage` before reading or writing
    and prints an immediate warning if the collection is locked while waiting
    on the unlock prompt. Keyring read/write failures are printed to stderr, since a
    failed write means the user is prompted again on every command. A token
    left at the pre-keyring path `~/.config/colab-cli/token.json` is migrated
    into the keyring on first use and the file is deleted once the keyring
    write succeeds (it is kept if the write fails). If the keyring already
    holds a token, the legacy file is deleted.
    This is the same mechanism `gcloud auth application-default login` uses,
    and it behaves identically on local, remote, headless, and container
    hosts (no auto-opened browser, no bound port). We deliberately do **not**
    use `run_local_server()` (environment-dependent) or the out-of-band (OOB)
    redirect `urn:ietf:wg:oauth:2.0:oob` (blocked by Google in 2022 — see
    `_run_remote_flow` / `REMOTE_REDIRECT_URI` in `auth.py`). The
    `sdk.cloud.google.com` redirect is registered to the cloud-SDK OAuth
    client (`764086051850-...`), which is also the client shipped in the
    bundled `oauth_config.json`; reusing it with any other client id yields
    `redirect_uri_mismatch`. If no local config is provided via
    `-c/--client-oauth-config` or found at `~/.colab-cli-oauth-config.json`,
    it falls back to that bundled `oauth_config.json`.
2.  **`adc`**: Application Default Credentials via `google.auth.default()`.
    Honors the standard ADC discovery chain
    (`GOOGLE_APPLICATION_CREDENTIALS`, `gcloud auth application-default
    login`, GCE/GKE metadata server). Useful when running the CLI from
    environments that already have ambient Google credentials.

The choices are encoded as the `AuthProvider` string-enum in `auth.py`. The
`get_credentials(config_path, provider)` entry point dispatches on this enum,
allowing the core `Client` to remain authentication-agnostic — it only sees a
`requests.AuthorizedSession`.

### Required Scopes

The CLI talks to the Colab session backend at `colab.research.google.com`
for assignment, unassignment, CCU info, and the contents API. Both the
`colaboratory` and `userinfo.email` scopes are required for this host.

How each provider supplies the scopes:

-   **`oauth2`**: `PUBLIC_SCOPES` includes both `colaboratory` and
    `userinfo.email`, so the InstalledAppFlow consent screen lists them.
    Existing cached tokens in the keyring that were minted before a scope
    change must be cleared to trigger a fresh consent flow.
-   **`adc`**: `google.auth.default(scopes=PUBLIC_SCOPES)` is called, and for
    credential subclasses that support `with_scopes` (service accounts,
    GCE/GKE metadata, impersonated) we re-apply via `creds.with_scopes(...)`.
    User credentials from `gcloud auth application-default login` ignore the
    `scopes=` kwarg AND raise `NotImplementedError` on `with_scopes`; those
    users must explicitly re-authenticate:

    ```bash
    gcloud auth application-default login \
        --scopes=openid,https://www.googleapis.com/auth/cloud-platform,https://www.googleapis.com/auth/userinfo.email,https://www.googleapis.com/auth/colaboratory
    ```

    `colaboratory` and `userinfo.email` are required for the session backend at
    `colab.research.google.com` (otherwise assign/unassign/sessions return HTTP
    401); `openid` and `cloud-platform` are mandated by `gcloud` itself
    (`gcloud auth application-default login` rejects scope lists that omit
    `cloud-platform` with `Invalid value for [--scopes]`).

## Approach

### 1. Authentication (`colab auth`)

-   **Action**: Execute code on the VM to trigger user-interactive
    authentication using the classic Gcloud fallback.
-   **Code**: `python import os os.environ['USE_AUTH_EPHEM'] = '0' from
    google.colab import auth auth.authenticate_user()`
-   **Handling**: Setting `USE_AUTH_EPHEM` to `'0'` forces the kernel to print a
    standard `gcloud` verification URL and trigger an `input_request` message on
    the `iopub` channel. The CLI intercepts this via a `stdin_hook` and prompts
    the user locally, returning the code to unlock the kernel.

### 2. Package Installation (`colab install`)

-   **Action**: Execute `uv pip install --system` (falling back to `pip`) on the VM.
-   **Code**: Embeds package arguments safely via `repr()` so PEP 508 environment markers containing quotes execute cleanly, and exits non-zero when remote installation raises an exception.
-   **Requirements File**: Upload `requirements.txt` if provided with `-r` and
    then run `pip install -r`.

### 3. Drive Mounting (`colab drivemount`)

-   **Action**: Execute `drive.mount()` and transparently proxy Colab's
    proprietary credential propagation flow.
-   **Code**: `python from google.colab import drive
    drive.mount('/content/drive')` (mount path embedded via `repr()`).
-   **Handling**: Because `drivefs` enforces the ephemeral side-channel
    propagation (`colab_request` over websocket), the CLI intercepts these
    messages using `ColabRuntime.colab_request_hook`. When intercepted, the CLI
    automatically interacts with the Colab backend
    (`/tun/m/credentials-propagation/`), prompts the user with the Google OAuth
    consent URL if needed, verifies both HTTP 200 and `"success": true` on the
    final propagation response, and dispatches the required `colab_reply` message
    to the `stdin` channel to unlock the kernel thread. The consent URL is also
    passed to `webbrowser.open` (see `utils.open_url_in_browser`); when no
    browser opener is available (SSH, containers, CI) the URL stays on screen
    and the flow continues to wait for the user, unchanged.
-   **Timeout**: The kernel is silent (no iopub traffic) the entire time the
    user is OAuthing in their browser. To avoid the upstream 10s
    `jupyter_kernel_client` default raising `TimeoutError` mid-flow, this
    subcommand passes `timeout=INTERACTIVE_AUTOMATION_TIMEOUT_SEC` (600s) to
    `ColabRuntime.execute_code`. Same applies to `colab auth`.
-   **Multi-account browsers**: Drive propagation is attributed to the Google
    account that approves the consent page, which may not be the account the
    CLI authenticated as. If the browser shows an account chooser, select the
    account reported by `colab whoami`; approving with another account fails
    with HTTP 400 even though the consent itself succeeded. A private window
    only helps if it is already signed in to that account.
-   **Failure reporting**: errors from the propagation endpoint (including HTTP
    200 payloads where `"success"` is not true) never echo the raw response body
    (often HTML). The CLI prints the status, points at `colab whoami`, logs the
    body to the history file, and answers the waiting kernel request so
    `drivemount` exits non-zero instead of hanging until its timeout.

### 4. Logging and Notebook Capture (`colab log`)

-   **Action**: Capture the session's command history and outputs.
-   **Storage**: Maintain a local JSON-L file of all major operations,
    executions, and stdin interactions in
    `~/.config/colab-cli/history/<session_name>.jsonl`, readable only by the
    owner (mode 0600).
-   **Viewing**: `colab log list` and `colab log show <session>`.
-   **Conversion (Planned)**: Future expansion to convert history logs to
    `.ipynb` or `.html`.

### 5. Compute-Unit Usage (`colab usage`)

-   **Action**: Print account-level compute-unit (CU) usage rate and balance.
-   **Data source**: `GET https://colab.research.google.com/tun/m/ccu-info`
    (balance, hourly rate, assignment count). Same bearer token and session
    backend as `colab new`.
-   **Output**: `Current balance: … compute units`, `Usage rate: {rate}/hr`
    (aggregate CU/hour across assigned VMs), `Active assignments: N`.

### 6. Subscription Management (`colab pay`)

-   **Action**: Open the Colab signup page in the user's browser.
-   **Implementation**: Uses
    `webbrowser.open("https://colab.research.google.com/signup")`.

### 7. Version Information (`colab version`)

-   **Action**: Show the current version of the Colab CLI.
-   **Implementation**:
    -   Attempts to retrieve the version using
        `importlib.metadata.version("colab")`.
    -   If not installed (e.g., running from source), it falls back to the short
        Git commit hash using `git rev-parse --short HEAD`.
    -   Dynamic versioning is supported in the build system via `hatch-vcs`.

### 8. Auto-Update & Standalone Notices (`colab update`)

-   **Action**: Check if a new version of the Colab CLI or any standalone
    version-gated advisory notice is available.
-   **Auto-check**: The CLI automatically fetches PyPI and the standalone
    notices feed once every 24 hours during the execution of any non-suppressed
    command. Independently, the cached `latest_version` and `update_notices`
    are consulted on **every** invocation so upgrade and standalone notice
    banners remain visible between fetches without requiring a network
    round-trip.
-   **Suppressed subcommands**: To keep machine-parseable output clean, the
    daily fetch and the cached banners are suppressed for subcommands listed in
    `_AUTO_UPDATE_SUPPRESSED` (and non-TTY `ssh`) in the global Typer callback
    in `cli.py`.
-   **Manual-check**: `colab update` forces a check and prints the status plus
    any matching standalone notices.
-   **Implementation**:
    -   Fetches a PyPI-style JSON document from a configurable `update_url`
        (default: `https://pypi.org/pypi/google-colab-cli/json`).
    -   Selects latest stable public releases (`_parse_stable_version`) from
        `releases` with fallback to `info`.
    -   Compares the candidate with the current CLI version.
    -   Independently fetches standalone notices from `notices_url` (default:
        `https://raw.githubusercontent.com/googlecolab/google-colab-cli/refs/tags/notices/notices.json`;
        managed via `tools/notices.py`, see [07_update_notices.md](07_update_notices.md)).
    -   Notice payload schema: a JSON array `[{"affects": "<1.0.0", "message": "..."}]`
        (or `{"notices": [...]}`). Each entry's `affects` is evaluated against
        the installed version with `packaging.specifiers.SpecifierSet(..., prereleases=True)`.
        ANSI escape codes and control characters are stripped, messages are
        truncated to 500 characters, and at most 3 deduplicated notices are
        printed.
    -   Persists the following fields in `~/.config/colab-cli/settings.json`:
        -   `update_url`: PyPI JSON source configuration.
        -   `notices_url`: standalone notices JSON source configuration.
        -   `last_check`: timestamp of the last fetch (drives the daily
            throttle).
        -   `enable_update_check`: master switch for both the daily fetch and
            cached upgrade/notice banners.
        -   `latest_version`: highest stable version observed during the most
            recent successful check. Updated whenever a strictly-newer stable
            version is observed (never downgraded), preserved across failed
            checks when valid, and self-healed (cleared or replaced) if a stale
            prerelease or invalid string is present.
        -   `update_notices`: list of `{affects, message}` entries from the
            most recent successful notices fetch. Overwritten on HTTP 200 or
            cleared to `[]` on HTTP 404 (absent/deleted `notices` tag, with no
            warning printed), and preserved across transient network failures.
            `affects` is re-evaluated on every invocation so cached notices
            stop appearing immediately once the user upgrades past the range.
-   **Notification**:
    -   If a new stable version is found, a non-intrusive banner is printed with a
        `Run 'pip install --upgrade google-colab-cli' to update.` (or `uv tool
        install -U`) hint, plus `You can run 'colab update --install' to upgrade
        in place.` on Linux and macOS. Cached banners between fetches use the
        generic `Run 'colab update' to update.` hint.
    -   Any matching standalone notices are printed via `announce_notices` as
        `[colab] Notice: <message>`, **even when the CLI is already on the
        latest PyPI version**. When both an upgrade banner and notices are
        shown unsolicited, the `"enable_update_check": false` silence hint is
        printed only once at the bottom.
-   **Self-install (`--install`)**: An opt-in `--install` flag (default
    `False`) makes `colab update` upgrade the CLI in place (**Linux and macOS**).
    It detects how the CLI was installed:
    - If `sys.executable` contains `/uv/tools/` (indicating it was installed via
      `uv tool install`), it runs `uv tool install -U google-colab-cli`.
    - Otherwise, runs `pip install -U google-colab-cli` using `sys.executable`
      to ensure the upgrade lands in the same interpreter.
    On other platforms, the command exits non-zero with an explanatory
    message. When the cached `latest_version` is already at or below the
    current install, the flag is a silent no-op so it is safe to wire into
    automation. If the upgrade command exits non-zero, `colab update --install`
    propagates the same exit code.

### 9. Identity Inspection (`colab whoami`) [developer-only]

-   **Action**: Resolve the active credentials, mint an access token, and
    print the email, audience, scopes, and expiry of that token.
-   **Visibility**: Registered with `hidden=True` so it does not appear in
    `colab --help`. Discoverable via source code, `colab whoami --help`, or
    word-of-mouth. The intent is to keep the public surface focused on
    end-user commands while still giving developers a one-shot debugging
    aid.
-   **Implementation**:
    -   Calls `auth.get_credentials(state.client_oauth_config,
        provider=state.auth_provider)` — the exact same code path the
        `Client` uses — so the token reflects what the rest of the CLI
        would actually send.
    -   Always calls `creds.refresh(Request())` before reading
        `creds.token`. Service-account, GCE/GKE-metadata, and some
        impersonated credentials lazy-mint the token; without an explicit
        refresh `creds.token` is `None` even for valid credentials.
    -   Hits `https://oauth2.googleapis.com/tokeninfo?access_token=<token>`
        via stdlib `urllib.request` rather than the already-authorized
        `requests.AuthorizedSession`. The tokeninfo endpoint accepts the
        token as a query parameter and does NOT want a `Bearer` header
        alongside it.
    -   Renders `expires_in` (seconds) as minutes for readability.
    -   On HTTP 4xx from tokeninfo (typical for revoked/expired tokens),
        the JSON error body is surfaced verbatim rather than being
        swallowed; the developer needs to see *why* the token was
        rejected.
-   **Output shape**:
    ```
    Auth provider: adc
    Email:         user@example.com
    Audience:      764086051850-...apps.googleusercontent.com
    Expires in:    47m
    Scopes:
      - email
      - https://www.googleapis.com/auth/cloud-platform
      - https://www.googleapis.com/auth/colaboratory
      - https://www.googleapis.com/auth/userinfo.email
      - openid
    ```

### 10. README and AGENT (`colab README`, `colab AGENT`)

-   **Action**: Print the bundled `README.md` or `AGENTS.md` file.
-   **Implementation**:
    -   Uses `importlib.resources.files("colab_cli").joinpath(...)` to read the
        bundled `README.md` (for `colab README`) or `AGENTS.md` (for `colab AGENT`)
        from the package resources.
    -   The files are bundled into the package via Hatchling's `force-include`
        configuration in `pyproject.toml`.
    -   If reading from resources fails (e.g. during development when not
        installed), it falls back to reading the files from the project root.
    -   Prints the content to stdout.

### 11. Public & Tunnel API Probe (`colab test-public-api`)

-   **Action**: Visible command (suppressed from the auto-update banner) that calls `common.report_public_api_access(state.client, quota_project)`, which runs `client.check_api_access()`.
-   **Implementation**:
    -   Issues read-only GET probes to `https://colaboratory.googleapis.com/v1beta/runtimes` and `https://colab.research.google.com/tun/m/assignments`.
    -   Persists `public_api_supported` and `tunnel_api_supported` booleans in `~/.config/colab-cli/settings.json` and prints the saved quota project plus `OK` or `FAILED` for each backend.
    -   When the Public API probe fails or no `quota_project` is saved, appends `PUBLIC_API_SETUP_STEPS`: a notice that the tunnel API is being turned down (linking https://github.com/googlecolab/google-colab-cli/issues/289), the `colab init-gcp-project-for-public-api` and `colab init-gcp-project-for-public-api --existing-project <PROJECT_ID>` invocations, and how to verify (`colab test-public-api`) and opt in (`--public-api` / `COLAB_CLI_PUBLIC_API=1`).
    -   **Automatic run**: `State.client` calls the same report on stderr right after constructing the client whenever `Settings.quota_project` is unset, so every command that talks to Colab shows it until `init-gcp-project-for-public-api` saves a project. `test-public-api` sets `state.check_public_api_setup = False` first so it reports once, on stdout.
    -   When `Client._issue_request` receives HTTP 401/403, it updates the failed backend's cached flag and appends a targeted remediation hint (`--no-public-api` or `--public-api`) if the alternate backend is cached as supported.

### 12. Sign Out (`colab logout`)

-   **Action**: Clear locally cached OAuth2 credentials and cached runtime proxy tokens so the user can sign out or switch accounts on the next command.
-   **Implementation**:
    -   Under `--auth=oauth2` (default), deletes `(google-colab-cli, oauth_token)` across all chained keyring backends (disambiguating missing entries from real keychain/KWallet errors and warning on stderr on `NoKeyringError`) and removes any leftover `~/.config/colab-cli/token.json`, attempting both stores even if one errors. Does not call Google's `/revoke` endpoint because the bundled OAuth client is shared with Google Cloud SDK.
    -   Under `--auth=adc`, leaves local ADC untouched and directs the user to `gcloud auth application-default revoke`.
    -   Blanks cached `token` and `token_expires_at` on local `sessions.json` entries (so `-s NAME` cannot bypass re-auth with stale proxy tokens), resets cached `public_api_supported`/`tunnel_api_supported` flags in `settings.json`, and warns on stderr if local sessions exist.
    -   Suppressed from the daily auto-update banner (`_AUTO_UPDATE_SUPPRESSED`).

### 13. Initialize GCP Project for Public API (`colab init-gcp-project-for-public-api [--existing-project ID | --new-project-name ID]`)

-   **Action**: Visible setup command (suppressed from `_AUTO_UPDATE_SUPPRESSED`) that configures a GCP quota project for `colaboratory.googleapis.com`, caches it in `settings.json`, and checks access via `whoami` and `test-public-api` (both of which print the stored `quota_project` from `settings.json`, or `<none>`).
-   **Arguments / Options**: No positional arguments. At most one of `--existing-project ID` (use a project that already exists) or `--new-project-name ID` (create the project). With neither, the command creates a project named `colab-cli-public-api-<8 random hex digits>` (`secrets.token_hex(4)`). Blank values count as unset. Passing both with values exits 2 before `gcloud` is invoked.
-   **Sequence**:
    1. Resolve `gcloud` via `shutil.which("gcloud")`. If absent:
        -   With `--new-project-name` or no flag, print manual Cloud Console instructions to stderr (create the project with no billing account required, enable `colaboratory.googleapis.com`, and re-run with `--existing-project <PROJECT_ID>`) and exit 1 without mutating settings.
        -   With `--existing-project`, skip the `gcloud` steps (the project's existence is not checked and it is assumed to already have `colaboratory.googleapis.com` enabled) and proceed directly to step 7.
    2. Probe existing GCP ADC credentials with `gcloud auth application-default print-access-token` (stdout/stderr suppressed); run `gcloud auth application-default login --scopes=<ADC_SCOPES>` (reusing `ADC_SCOPES` from `auth.py`: `openid`, `cloud-platform`, `userinfo.email`, `colaboratory`) only if the probe exits non-zero.
    3. Probe existence with `gcloud projects describe <project>` (stdout/stderr suppressed). With `--existing-project`, exit 1 if the project is not found (or not visible to the active `gcloud` account). With `--new-project-name` or the generated default, exit 1 if it already exists, otherwise run `gcloud projects create <project>`. Neither failure mutates settings.
    4. `gcloud services enable colaboratory.googleapis.com --project=<project>`.
    5. `gcloud auth application-default login --scopes=<ADC_SCOPES>` so ADC carries the requested scopes even when step 2 skipped the login.
    6. `gcloud auth application-default set-quota-project <project>`. This runs after the re-login because a login rewrites the ADC file and resets its quota project (to gcloud's `core/project` when the account may use it, otherwise to none); running it last avoids passing `--billing-project` to the login.
    7. Persist `Settings.quota_project = <project>` in `~/.config/colab-cli/settings.json` (preserving unrelated settings) and clear `state._client`. Any failing `gcloud` step aborts immediately with that step's exit code before writing settings or running verification.
    8. Run `whoami()` and `test_public_api()` keeping the caller's active `--auth` provider.
-   **Subsequent Requests**: `State.client` passes `Settings.quota_project` only to `Client(..., quota_project=...)`. Inside `Client._issue_request`, when targeting the `colab_public_api` host (`colaboratory.googleapis.com`) and no caller-supplied `x-goog-user-project` header is present, it injects lowercase `x-goog-user-project` and switches to a lazily cached `AuthorizedSession` built from `creds.with_quota_project(quota_project)` (tolerating errors such as `NotImplementedError`) so `google.auth` does not overwrite the header with a stale ADC `quota_project_id` while leaving non-Public-API requests (such as `colab.research.google.com`) untouched.
-   **Custom `-c/--client-oauth-config` Caveats**: Loading an on-disk OAuth config whose `client_id` differs from the bundled Google Cloud SDK client (`764086051850-6qr4p6gpi6hn506pt8ejuq83di341hur.apps.googleusercontent.com`) logs a warning in `colab.log` noting `colaboratory.googleapis.com` project-enablement and extra `PUBLIC_SCOPES` (`cloud-platform`, `drive.file`) caveats; entering `_run_remote_flow` with a non-bundled `client_id` logs a warning that `REMOTE_REDIRECT_URI` will be rejected with `redirect_uri_mismatch`.

## Implementation Details

-   **Code Injection**: Use a standard `run_code(session, code)` helper via
    `ColabRuntime`.
-   **History Management**: Use `HistoryLogger` class to append structured
    events to session-specific `.jsonl` files.
-   **Interactive Prompts**: Instrumented `stdin_hook` and `colab_request_hook`
    to record interactive user input and proprietary backend requests.

## Testing Strategy

TDD is mandatory for all automation features.

### 1. Mock Kernel Injection

-   **Test Case**: Verify `colab auth` correctly injects `from google.colab
    import auth; auth.authenticate_user()`.
-   **Test Case**: Verify `colab install` correctly injects `pip install` or `uv
    install` commands to the remote VM kernel.
-   **Test Case**: Verify `colab drivemount` correctly injects `drive.mount()`
    commands and registers the `colab_request_hook` to intercept credential
    propagation events.

### 2. History Capture

-   **Test Case**: Verify all code sent via `exec` is correctly appended to the
    JSON-L history file for that session.
-   **Test Case**: Verify `colab log` correctly generates an `.ipynb` from a
    populated history file.

### 3. `whoami` Identity Resolution

-   **Test Case**: Mock the credentials + `urllib.request.urlopen` to return a
    fake tokeninfo payload; verify the printed output contains the email, the
    active auth provider name, the scopes (one per line), and a human-readable
    expires-in (minutes, not raw seconds).
-   **Test Case**: When `urlopen` raises `HTTPError(400)` (revoked/expired
    token), `whoami` exits non-zero with a message identifying the failure
    rather than emitting an unhandled traceback.
-   **Test Case**: `colab --help` does NOT mention `whoami` (regression
    against accidental un-hiding) but `colab whoami --help` still shows the
    command's own help text.
-   **Test Case**: `creds.refresh()` is called before `creds.token` is read
    (regression against silently-`None` tokens for service-account /
    GCE-metadata creds).

### 4. `README` and `AGENT` Commands

-   **Test Case**: Verify `colab README` prints the expected content when package metadata is available.
-   **Test Case**: Verify `colab AGENT` prints the same content.
-   **Test Case**: Verify fallback to local `README.md` file when metadata is not available.
-   **Test Case**: Verify error exit when both metadata and local file are unavailable.

### 5. `logout` Account Sign-Out

-   **Test Case**: Verify `clear_oauth_token()` removes both keyring entries (including across `ChainerBackend` backends) and `LEGACY_TOKEN_PATH`, handles concurrent `FileNotFoundError` and macOS `NotFound` cleanly, and re-raises locked/denied/cancelled `PasswordDeleteError` and `OSError` without skipping the remaining store.
-   **Test Case**: Verify `colab logout` invalidates cached runtime tokens in `sessions.json`, resets cached capability flags in `settings.json`, suppresses auto-update checks, emits warnings/errors to stderr, and prints the `gcloud` hint under `--auth=adc`.

### 6. `init-gcp-project-for-public-api` Setup & Quota Project

-   **Test Case**: Verify `Settings.quota_project` defaults to `None` and round-trips through `SettingsStore`.
-   **Test Case**: Verify `Client._issue_request` injects lowercase `x-goog-user-project` and invokes/caches `creds.with_quota_project(...)` (tolerating `NotImplementedError`) only for `colab_public_api` requests, omits both for tunnel-host requests, preserves explicit `x-goog-user-project` headers, and that `State.client` forwards `Settings.quota_project` only to `Client` (not `auth.get_credentials`).
-   **Test Case**: Verify `colab init-gcp-project-for-public-api` suppresses auto-update checks, probes existing ADC via `gcloud auth application-default print-access-token` (skipping the initial login when it exits 0 and running it when non-zero), runs the `gcloud` steps in order for `--new-project-name` (including `create`) and `--existing-project` (no `create`), creates a differently named `colab-cli-public-api-<8 hex>` project on each run with no flags or blank flags, exits 2 before running `gcloud` for both flags, a positional argument, or the removed `--project`, exits 1 without mutating settings when `--existing-project` is not found or `--new-project-name` already exists, prints manual Cloud Console setup instructions and exits 1 when `gcloud` is missing and a project would be created, saves `quota_project` and verifies via `whoami()` then `test_public_api()` when `gcloud` is missing with `--existing-project`, and aborts with the failing step's exit code on `gcloud` failure.
-   **Test Case**: Verify `colab test-public-api` is listed in `colab --help`, prints the quota project and both API statuses, includes the setup steps and announcement link when the Public API probe fails or no quota project is saved and omits them otherwise, and that `State.client` runs the report once on stderr when `quota_project` is unset but not when it is set or `check_public_api_setup` is false.
-   **Test Case**: Verify `auth.py` logs warnings for non-bundled on-disk OAuth client configs and remote flow attempts while staying silent for `BUNDLED_OAUTH_CLIENT_ID`.
