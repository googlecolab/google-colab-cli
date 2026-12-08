---
title: Automation and utility commands
version: 0.1.0
last_updated: 2026-12-08
---

# Automation and utility commands (`auth`, `install`, `log`, `pay`, `version`, `update`, `whoami`)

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
    prompt. The refresh token is cached at `~/.config/colab-cli/token.json`.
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
    it falls back to that bundled `oauth_config.json`. The cached token and its
    stable lock file are mode `0600`, leaf symlinks and other unsafe file types
    fail closed, and refresh/new-token updates use same-directory atomic
    replacement while holding the write lock.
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
for assignment, unassignment, the contents API, **and keep-alive** (the TFE
tunnel ping — see `sessions.md`). The `userinfo.email` scope is
sufficient for this host.

> Historical note: keep-alive previously used the `RuntimeService`
> (`KeepAliveAssignment`) at `colab.pa.googleapis.com`, which required the
> `https://www.googleapis.com/auth/colaboratory` scope **and** the caller to
> be a `serviceusage` consumer of Colab's internal project `1014160490159`.
> The latter is impossible for ordinary user accounts, which made keep-alive
> fail with HTTP 403 `USER_PROJECT_DENIED` for all external users (issue #14).
> Keep-alive no longer touches `colab.pa.googleapis.com`.

How each provider supplies the scope:

-   **`oauth2`**: `PUBLIC_SCOPES` already includes `colaboratory`, so the
    InstalledAppFlow consent screen lists it. Existing cached tokens at
    `~/.config/colab-cli/token.json` that were minted before this change must
    be deleted to trigger a fresh consent flow.
-   **`adc`**: `google.auth.default(scopes=PUBLIC_SCOPES)` is called, and for
    credential subclasses that support `with_scopes` (service accounts,
    GCE/GKE metadata, impersonated) we re-apply via `creds.with_scopes(...)`.
    User credentials from `gcloud auth application-default login` ignore the
    `scopes=` kwarg AND raise `NotImplementedError` on `with_scopes`; those
    users must explicitly re-authenticate:

    ```
    gcloud auth application-default login \
        --scopes=openid,\
    https://www.googleapis.com/auth/cloud-platform,\
    https://www.googleapis.com/auth/userinfo.email,\
    https://www.googleapis.com/auth/colaboratory
    ```

    `userinfo.email` is required for the session backend at
    `colab.research.google.com` (otherwise assign/unassign/sessions/keep-alive
    return HTTP 401); `colaboratory` is retained for forward compatibility and
    other Colab features; `openid` and `cloud-platform` are mandated by
    `gcloud` itself (`gcloud auth application-default login` rejects scope
    lists that omit `cloud-platform` with `Invalid value for [--scopes]`).

`colab new` performs a one-shot keep-alive pre-flight after `assign`
succeeds so missing-scope failures surface immediately (with per-provider
remediation guidance) rather than silently after ~1 minute via the daemon.

## Exact-scope Drive runtime credentials

The Colab control-plane credential above and a credential used by code inside
the runtime are separate authorities. A successful `better-colab session
ensure`, classic `colab auth`, or DriveFS mount does not prove that workload
code has the one permitted Drive scope. The core CLI therefore provides a
separate provider:

```bash
better-colab drive-auth authorize SESSION
better-colab drive-auth status SESSION --format json
better-colab drive-auth revoke SESSION --confirm
better-colab drive-auth clear SESSION --confirm
```

The compatibility spelling is `colab auth --drive-read-only -s SESSION`.
Classic `colab auth` remains the broader gcloud-fallback flow and is unchanged.

Authorization uses an installed-desktop OAuth client, PKCE S256, a random
state value, and a random path on a loopback listener bound only to
`127.0.0.1`. It requests exactly
`https://www.googleapis.com/auth/drive.readonly`, disables incremental scope
inclusion, and never uses the blocked OOB copy/paste redirect. The host receives
the authorization code but does not exchange it. One static runtime program
requests a single password-marked Jupyter stdin payload and exchanges the code
inside the assigned kernel. The provider runtime has no history sink, and
public errors discard remote tracebacks and values.

The token endpoint must return `token_type=Bearer` and a space-delimited scope
set equal to the one allowed scope on both the authorization-code exchange and
an immediate refresh. Missing scope evidence and combined grants are rejected
before any credential is written. This matters because Google grants can be
combined at the API-project level. On success the runtime stores only the
authorized-user refresh material at
`/dev/shm/better-colab/credentials/google-drive-readonly.json`; managed
directories are mode `0700`, the file is atomically replaced at mode `0600`,
and access tokens are not persisted. The same kernel sets
`GOOGLE_APPLICATION_CREDENTIALS` to that path. Because notebook source executes
at module scope, every token response, payload, credential object, byte buffer,
and revocation request reference is explicitly cleared after the redacted
result is emitted; namespace-canary tests enforce that negative property.

Every operation first probes the durable session for execution readiness and
holds its exclusive controller lease through the complete runtime interaction.
Stored kernel and Jupyter session IDs are reused. When reconnect creates a new
kernel, the old Jupyter session ID is cleared and the replacement pair is
persisted together. `status` performs a real refresh and reports only presence,
kernel binding, exact scope, config fingerprint, provider mode, and production
authority. It does not return client IDs, client secrets, codes, verifiers,
access tokens, or refresh tokens.

`revoke --confirm` calls Google's revocation endpoint and deletes the local
credential only after HTTP 200. `clear --confirm` is a distinct local deletion
operation and never claims remote revocation. Google documents that revocation
can invalidate the combined grant for the OAuth project, so production should
use the dedicated reviewed project rather than an unrelated shared client.

### Production activation boundary

`--oauth-config PATH` is deliberately development-only. Even if its bytes have
the same digest as a future production client, results retain
`provider_mode=development` and `production_authorized=false`. Production mode
can be enabled only by both of these checked-in changes after external review:

1. package the exact approved desktop-client bytes as
   `better_colab/drive_readonly_oauth_config.json`; and
2. set `PRODUCTION_OAUTH_CONFIG_SHA256` to the SHA-256 of those exact bytes.

The loader rejects a missing, malformed, or digest-mismatched resource before
probing or leasing a session. The digest is over the original bytes, including
line endings; it is not a digest of reparsed or normalized JSON. The runtime
program independently rejects a production payload whose fingerprint does not
match the compiled value.

As of 2026-08-28 neither artifact is present, so production authorization fails
with `PRODUCTION_OAUTH_UNAVAILABLE` without touching a runtime. Google's
current Drive scope table classifies `drive.readonly` as restricted. A public
app therefore needs restricted-scope verification, and Google's verification
requirements call for an annual security assessment for restricted scopes.
Development/testing configuration may exercise this mechanism, but cannot be
used as project authorization or converted into a production receipt.

DriveFS mounting remains a separate compatibility protocol. `colab drivemount
--read-only` constrains the mount request, but it does not consume or prove the
provider's ADC identity. A workflow that needs both must independently verify
same-account identity and read-only mount state inside the same tracked kernel.
`production_authorized=true` proves only the pinned provider mode and exact
scope checks; it does not prove account identity, storage rights, or any
project-specific gate.

## Approach

### 1. Authentication (`colab auth`)

-   **Action**: Execute code on the VM to trigger user-interactive
    authentication using the classic Gcloud fallback.
-   **Code**: `python import os os.environ['USE_AUTH_EPHEM'] = '0' from
    google.colab import auth auth.authenticate_user()`
-   **Handling**: Setting `USE_AUTH_EPHEM` to `'0'` forces the kernel to print a
    standard `gcloud` verification URL and trigger an `input_request` message on
    the `stdin` channel. The CLI's synchronous hook receives the full Jupyter message,
    prompts locally, and explicitly sends the resulting `input_reply` through
    the kernel client. Ordinary hook return values are not replies and are
    ignored by current `jupyter_client`. Before sending, the hook checks for a
    newer stdin or shell message so a slow user cannot answer an obsolete
    prompt. Verification codes and other interactive replies are always logged
    as `<redacted>` rather than plaintext.
-   **Kernel affinity**: Every compatibility automation command constructs its
    runtime with the session's stored kernel and Jupyter session IDs. Runtime
    discovery callbacks persist either ID as soon as it becomes available, so
    later automation observes the same process-local environment as ordinary
    execution and the identity survives success, failure, and final cleanup.
    Shared VM filesystem state alone is not treated as proof of kernel
    continuity.
-   **Exact Drive branch**: `colab auth --drive-read-only` delegates to the
    provider above. It never changes the classic command's scopes or copies the
    host control-plane token into the runtime. When only a durable session
    exists, both classic auth and read-only mounting construct an in-memory
    compatibility adapter from the probed durable record and retain the
    controller lease for the interactive operation.

### 2. Package Installation (`colab install`)

-   **Action**: Execute `pip` on the VM.
-   **Code**: `python import sys, subprocess
    subprocess.check_call([sys.executable, "-m", "pip", "install", "..."])`
-   **Requirements File**: Upload `requirements.txt` if provided with `-r` and
    then run `pip install -r`.

On the primary surface, `better-colab install` resolves an existing durable
session and submits the installer as a normal controller execution. It never
uses the legacy Contents API: requirement bytes are base64-embedded in the
mode-`0600` queued source, decoded to a digest-named `/tmp` file on the VM,
and removed in a `finally` block. `uv pip install --system` is attempted first,
then ordinary `pip` is the fallback. Text mode renders bounded output pages.
JSON mode emits one schema-v1 result and maps a proven kernel error to
`INSTALL_FAILED` with exit 1.

### 3. Drive Mounting (`colab drivemount`)

-   **Action**: Execute `drive.mount()` and transparently proxy Colab's
    proprietary credential propagation flow.
-   **Code**: `python from google.colab import drive
    drive.mount('/content/drive')`
-   **Read-only mode**: `colab drivemount --read-only` generates
    `drive.mount('/content/drive', readonly=True)`. The compatibility default
    remains read-write.
-   **Handling**: Because `drivefs` enforces the ephemeral side-channel
    propagation (`colab_request` over websocket), the CLI intercepts these
    messages using `ColabRuntime.colab_request_hook`. The websocket callback
    only validates and queues Drive requests; a daemon coordinator performs
    the bounded HTTP sequence against `/tun/m/credentials-propagation/` so the
    callback never blocks on network or terminal input. It validates 2xx JSON
    responses, a 1 MiB parser limit, per-request timeouts, exact Drive auth
    type, string-or-integer correlation IDs, and an HTTPS
    `accounts.google.com/o/oauth2/` consent origin. The exact ID value and wire
    type are preserved in the reply, but history records only the ID type.
    Each propagation attempt obtains its own XSRF token with a GET and follows
    it with a bodyless POST carrying `Accept: application/json`,
    `X-Colab-Client-Agent: colab-cli`, bearer authentication, and the XSRF
    header. The first attempt is one dry run. When authorization is required,
    the validated URL is emitted once and the coordinator waits on `/dev/tty`
    for one Enter after the browser shows its close-window page. That Continue
    authorizes a fresh final attempt; it is not treated as evidence of consent,
    and only final `success: true` is accepted. There is no dry-run polling,
    XSRF-token reuse, multipart body, or VS Code impersonation. Duplicate IDs
    are de-duplicated, queue-drain races are serialized, and every accepted
    request receives exactly one correlated `colab_reply`, including sanitized
    failure, cancellation, TTY-unavailable, EOF, and deadline paths. HTTP
    history retains only phase, method, status, byte count, `success`, and
    `has_redirect`.
-   **Timeout**: `INTERACTIVE_AUTOMATION_TIMEOUT_SEC` is 600 seconds for both
    `colab auth` and `colab drivemount`. `ColabRuntime` enforces it as a real
    POSIX wall-clock deadline around the complete synchronous call rather than
    relying on upstream activity-based socket timeouts. Timeout and Ctrl-C
    trigger a bounded best-effort remote-kernel interrupt before the original
    exception is re-raised; finite deadlines fail explicitly off the main
    thread or on platforms without POSIX interval timers.
-   **Historical live diagnostic (2026-08-18)**: A source-checkout wheel using the
    released kernel dependency executed a remote control probe in 3.5 seconds.
    A subsequent Drive request arrived with an integer correlation ID, emitted
    one validated consent URL, and persisted only the ID type plus a redacted
    URI. The then-current polling coordinator waited for the full bounded
    interval and raised `deadline_exceeded` because the browser close-window
    page has no notification path to the CLI. Both disposable CPU sessions and
    keep-alive processes were terminated. This is evidence of the removed
    protocol deadlock; it is not evidence that the new final propagation or
    Drive mounting succeeded.
-   **Corrected-flow live attempt (2026-08-18)**: One disposable CPU runtime
    passed a guarded nonce execution and emitted one validated consent URL.
    Human approval arrived after the command's 600-second deadline, so the
    coordinator had already cancelled before Continue and did not attempt
    final propagation. A retry was blocked locally because host ADC then
    required separate reauthentication. The exact runtime endpoint later
    returned HTTP 404, after which only its stale local keep-alive process and
    session record were removed. Expired ADC prevented a fresh account-wide
    session listing. This attempt verifies neither final propagation nor a
    Drive mount, and it supplies no basis for classifying an upstream failure.
-   **Corrected-flow live acceptance (2026-08-18)**: After refreshing ADC, a
    new disposable CPU runtime passed the guarded readiness probe. The
    coordinator recorded dry-run GET/POST followed, after one human Continue,
    by a fresh-token final GET and bodyless POST. Both POSTs returned HTTP 200;
    the dry run returned `success: false` with a redirect and final propagation
    returned `success: true`. History contains exactly one
    `drive_auth_success`, while scans found no persisted consent URL,
    Authorization header, or XSRF-header material. The generated read-only
    mount command completed. An exact-hash metadata-only execution observed one
    `fuse.drive` mount at `/content/drive` with `ro` and confirmed the fixed
    expected lake-root directory without listing names or reading file
    contents. It reported no Drive write and `training_authorized: false`.
    The CPU runtime was released, and a final account-wide session query
    returned an empty list. The separate exact-scope Drive identity observation
    was not produced by this CLI acceptance test.

### 4. Logging and Notebook Capture (`colab log`)

-   **Action**: Capture the session's command history and outputs.
-   **Storage**: Maintain a local JSON-L file of all major operations,
    executions, and stdin interactions in
    `~/.config/colab-cli/history/<session_name>.jsonl`.
-   **Sensitive input**: Record that an input reply occurred, but persist only
    `<redacted>`. If execution advances while the user is responding, record an
    `input_reply_skipped` event and do not send the stale value.
-   **HTTP diagnostics**: Persist only method, query-free endpoint, status,
    reason, and response byte count. Request parameters, headers, response
    headers, bodies, authorization URLs, cookies, and stdin values are not log
    inputs. The rotating 5 MiB file sink keeps three mode-`0600` backups and
    applies credential-pattern redaction as defense in depth.
-   **Legacy cleanup**: `scrub_legacy_history()` removes known historical
    response-body fields and redacts old Drive URI/stdin fields using atomic
    replacement under the same per-session lock as normal appends. Malformed
    files abort unchanged rather than being partially rewritten.
-   **Viewing**: `colab log list` and `colab log show <session>`.
-   **Conversion (Planned)**: Future expansion to convert history logs to
    `.ipynb` or `.html`.

### 5. Subscription Management (`colab pay`)

-   **Action**: Open the Colab signup page in the user's browser.
-   **Implementation**: Uses
    `webbrowser.open("https://colab.research.google.com/signup")`.

### 6. Version Information (`colab version`)

-   **Action**: Show the current version of the Colab CLI.
-   **Implementation**:
    -   Attempts to retrieve the version using
        `importlib.metadata.version("colab")`.
    -   If not installed (e.g., running from source), it falls back to the short
        Git commit hash using `git rev-parse --short HEAD`.
    -   Dynamic versioning is supported in the build system via `hatch-vcs`.

### 7. Auto-Update (`colab update`)

-   **Action**: Check if a new version of the Colab CLI is available.
-   **Auto-check**: The CLI automatically checks for updates once every 24 hours
    during the execution of any command. Independently, the cached
    `latest_version` (see below) is consulted on **every** invocation so the
    upgrade banner remains visible between fetches without requiring a network
    round-trip.
-   **Suppressed subcommands**: To keep machine-parseable output clean, the
    daily fetch and the cached banner are suppressed for `update` (which
    runs its own check), `version`, `log`, `pay`, `url`, `help`, and
    `whoami`. The list lives as `_AUTO_UPDATE_SUPPRESSED` in the global
    Typer callback in `cli.py`.
-   **Manual-check**: `colab update` forces a check and prints the status.
-   **Implementation**:
    -   Fetches a PyPI-style JSON document from a configurable `update_url`
        (default: `https://pypi.org/pypi/google-colab-cli/json`) and reads
        `info.version`.
    -   Compares the fetched version with the current CLI version using
        PEP 440 / semantic versioning, falling back to string equality when a
        version is unparseable.
    -   Persists the following fields in `~/.config/colab-cli/settings.json`:
        -   `update_url`: source configuration.
        -   `last_check`: timestamp of the last fetch (drives the daily
            throttle).
        -   `enable_update_check`: master switch for both the daily fetch and
            the cached banner.
        -   `latest_version`: highest version observed during the most
            recent successful check. Updated whenever a strictly-newer
            version is observed (never downgraded), and preserved verbatim
            across failed checks so transient network issues do not erase
            the cache.
-   **Notification**: If a new version is found, a non-intrusive message is
    printed to the console with a `Run 'pip install --upgrade google-colab-cli' to
    update.` hint. On Linux and macOS platforms where `--install` self-update is supported,
    an additional hint `You can run 'colab update --install' to upgrade in place.`
    is displayed above the pip/uv install command. The cached banner shown between
    fetches uses the generic `Run 'colab update' to update.` hint.
-   **Self-install (`--install`)**: An opt-in `--install` flag (default
    `False`) makes `colab update` upgrade the CLI in place (**Linux and macOS**).
    It detects how the CLI was installed:
    - If `sys.executable` contains `/uv/tools` (indicating it was installed via
      `uv tool install`), it runs `uv tool install -U google-colab-cli`.
    - Otherwise, runs `pip install -U google-colab-cli` using `sys.executable`
      to ensure the upgrade lands in the same interpreter.
    On other platforms, the command exits non-zero with an explanatory
    message. When the cached `latest_version` is already at or below the
    current install, the flag is a silent no-op so it is safe to wire into
    automation. If the upgrade command exits non-zero, `colab update --install`
    propagates the same exit code.

### 8. Identity Inspection (`colab whoami`) [developer-only]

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

### 9. README (`colab README`)

-   **Action**: Print the bundled `README.md` file.
-   **Implementation**:
    -   Uses `importlib.resources.files("colab_cli").joinpath(...)` to read the
        bundled `README.md` from the package resources.
    -   The file is bundled into the package via Hatchling's `force-include`
        configuration in `pyproject.toml`.
    -   If reading from resources fails (e.g. during development when not
        installed), it falls back to reading the file from the project root.
    -   Prints the content to stdout.
    -   The upstream `colab AGENT` and `colab skill` commands are not part of
        either Better Colab executable; the agent guide is the portable skill
        under `.agents/skills/better-colab/`.

## Implementation Details

-   **Code Injection**: Use a standard `run_code(session, code)` helper via
    `ColabRuntime`.
-   **History Management**: Use `HistoryLogger` class to append structured
    events to session-specific `.jsonl` files.
-   **Interactive Prompts**: Instrumented `stdin_hook` and `colab_request_hook`
    to record redacted interaction metadata and proprietary backend requests.
    The stdin hook follows the message-shaped `jupyter_client` contract and
    explicitly transmits replies.
-   **Generated Source**: User-controlled Drive paths and package arguments are
    emitted with `repr()` as single Python literals. The installer fallback
    catches only process/OS launch errors; it does not turn arbitrary program
    failures into a second execution path.

Durable Drive runtime lookup and kernel identity persistence use private
controller RPCs. Connection updates include the expected endpoint/generation;
a stale operation cannot rewrite a replacement runtime's kernel identity.
The controller retains sole ownership of SQLite throughout the human flow.

## Compute-unit usage, multi-account profiles, SSH, and headless DriveFS

- **Compute-unit usage (`better-colab usage [--all]` / `colab usage`)**: Queries
  the Colab consumption endpoint (`ConsumptionUserInfo`) to report
  `paid_compute_units_balance`, `consumption_rate_hourly`, `assignments_count`,
  and `estimated_hours_remaining`. `--all` fans out across all registered
  account profiles, returning per-account `ok: false` entries with sanitized
  errors when any account fails authentication (never empty success).
- **Multi-account profiles (`better-colab account add|list|current|use|rename|remove`)**:
  Maintains a mode-`0600` locked `accounts.json` registry (overridable via
  `COLAB_CLI_ACCOUNTS_DIR`) where each account owns isolated `sessions.json` and
  `token.json` paths. Select an account per invocation with global `-a/--account`
  or `BETTER_COLAB_ACCOUNT` / `COLAB_ACCOUNT`.
- **SSH over `/colab/ssh` (`better-colab ssh run|proxy|forward`, `colab ssh`)**:
  Bridges OpenSSH stdio over the runtime proxy WebSocket using `ed25519` or
  `ecdsa` keys (rejecting unsupported RSA keys). `ssh run` executes bounded
  one-shot commands and propagates exact exit codes; `ssh forward` forwards a
  loopback TCP port (`127.0.0.1:LOCAL -> 127.0.0.1:REMOTE`).
- **Opt-in headless DriveFS (`better-colab drive-mount consent-status|status|mount|umount|clear`)**:
  Uses a dedicated private `0600` credential file (`BETTER_COLAB_DRIVEFS_CREDENTIALS`
  or `~/.config/better-colab/drivefs_credentials.json`), strictly separated from
  both control-plane auth and exact-scope `drive-auth`. Mounts are read-only by
  default; `--writable` is rejected with `DRIVE_MOUNT_CONFIRMATION_REQUIRED`
  unless `--confirm-full-drive` is also supplied. VM-side snippets clean all
  transient credential symbols from notebook `globals()` and never list Drive
  files during status checks.
