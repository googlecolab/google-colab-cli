---
log:
2026-12-23: `colab ssh` now checks its key before resolving or creating a session (exiting 2 on an `--identity` that is empty, missing, a directory or a path it can't open; on an `--identity` or default `id_ecdsa` / `id_ed25519` key with no private key file and a blank, unreadable or non-UTF-8 `.pub`; or when it can't create the default key), accepting either `.pub` or private paths, prefers `~/.ssh/colab_cli_ecdsa` ahead of `id_ecdsa` and `id_ed25519`, and generates a 384-bit ECDSA key there on first use when no usable key exists (sharing one key across parallel runs, explaining why `id_rsa` is skipped, and noting the `IdentityFile` line for `~/.ssh/config` users).
2026-12-08: Upgraded default SSH key preference and keygen remediation from Ed25519 (`ssh-keygen -t ed25519`) to 384-bit ECDSA (`ssh-keygen -t ecdsa -b 384`, `ecdsa-sha2-nistp384`): `_KEY_TYPES` now checks `~/.ssh/id_ecdsa.pub` before `id_ed25519.pub`, error hints recommend `ssh-keygen -t ecdsa -b 384`, and live integration tests generate P-384 ECDSA keys. Verified live against Colab prod (`ecdsa-sha2-nistp{256,384,521}` and `ssh-ed25519` accepted; `ssh-rsa` rejected).
2026-12-05: `colab ssh` now passes `-o ControlMaster=no -o ControlPath=none` so `Host *` multiplexing in `~/.ssh/config` cannot route commands for one session to another session's runtime (discussion #247).
2026-12-04: `colab ssh` no longer sends an `Origin` header on the `/colab/ssh` upgrade (`suppress_origin=True`); the runtime rejects an upgrade that carries one with HTTP 403.
2026-11-27: Fixed `colab ssh` under Git for Windows' MSYS `ssh` (`/usr/bin/ssh` in Git Bash): ProxyCommand path arguments now use forward slashes on Windows (bash stripped the backslashes, failing with `D:Projects...python.exe: not found`), and `UserKnownHostsFile` is `/dev/null` when `ssh.exe` is an MSYS/Cygwin build (it wrote the host key to a `./nul` file). Native Windows OpenSSH keeps `nul`. Verified live from Git Bash and PowerShell (OpenSSH_for_Windows 9.5), and `integration/repro_windows_ssh/test.py` passed.
2026-11-23: Updated `integration/repro_windows_ssh/test.py` to check cached OAuth2 credentials via the OS `keyring` (`KEYRING_SERVICE_NAME` / `KEYRING_USERNAME`) instead of the removed `TOKEN_CONFIG_PATH`, and added portable import and prerequisite-skip regression tests in `tests/test_windows_ssh.py`.
2026-11-09: `--identity/-i` now accepts either a `.pub` public key or a private key path: `_resolve_pubkey` reads the `.pub` file directly when present before falling back to `_pubkey_from_identity` (`ssh-keygen -y -f`), and `_ssh_base_args` strips `.pub` for `ssh -i` when the sibling private key exists on disk.
2026-10-29: Removed the `colab console` subcommand, so `colab ssh` is the interactive shell on the runtime. Dropped console behavior from the Windows validation caveat.
2026-10-29: Added `colab ssh [-s NAME] -- CMD`, which runs one command on an existing session and exits with its status (a PTY only when stdin and stdout are terminals; neither it nor its ProxyCommand child creates a runtime). Its handshake carries `ssh-mode-cmd`, and the update banner is skipped for `ssh` when stdout is not a terminal. Added `tests/test_ssh_cmd.py`.
2026-10-29: HTTP 429 now shows the server's SSH session limit ("N of N SSH sessions in use") when the body carries one.
2026-10-29: The ProxyCommand that `colab ssh` starts now keeps a non-default global `--auth` and `--config` (as an absolute path), so `colab --config ALT ssh -s S` bridges S from ALT instead of the default sessions file.
2026-10-29: Every `/colab/ssh` handshake now sends `X-Colab-Client-Agent: colab-cli` and the two `colab-client-agent` query values `colab-cli` and `ssh-mode-<mode>`. The mode is `interactive` for plain `colab ssh`, `cmd` for `colab ssh -- CMD` (both pass it to their ProxyCommand re-invocation through a hidden `--colab-internal-mode` option), and `proxy` otherwise.
2026-10-20: Fixed Windows SSH ProxyCommand quoting, local null-device selection, and cleanup signal registration. Added native Windows regression and live integration tests; verified the SSH suite on Windows, Linux, and macOS, plus live Windows remote execution and runtime cleanup.
2026-09-25: Cleaned up keep-alive daemon references in session creation and teardown documentation.
2026-08-09: Added `--high-mem` passthrough when `colab ssh` auto-creates a runtime (forwards to `colab new --high-mem`).
2026-07-17: Initial design and implementation of `colab ssh` — client side of SSH-over-WebSocket runtime access. Adds three modes (interactive shell, `-s SESSION`, and `--proxy-mode` OpenSSH ProxyCommand bridge), `--identity/-i` key selection, and per-HTTP-status handshake error messages. Server side is out of scope for this repo; the subcommand is a no-op against runtimes that do not expose the `/colab/ssh` endpoint (surfaces an actionable HTTP 404 message).
2026-07-22: Bare `colab ssh` now auto-creates a runtime (via `colab new`) when you have no active session, with `--gpu/--tpu` passthrough and `--rm` to stop an auto-created runtime on exit. Fixed two client bugs: the dead 403 branch (feature-off returns 404, not 403) and the RSA guidance (all `ssh-rsa` keys are server-rejected, so `id_rsa` is no longer auto-scanned and the 400 message no longer advertises `rsa-sha2`). Added `tests/test_ssh_wire_contract.py` (real loopback-server wire assertions) and `tests/test_ssh_autocreate.py`.
2026-07-22: Interactive `colab ssh` now starts in `/content` (Colab's working dir) instead of `/root`, via a forced PTY (`-t`) plus a remote `cd /content 2>/dev/null; exec $SHELL -l`. A missing `/content` falls back to the login home. Added `tests/test_ssh_workdir.py`.
2026-07-22: `--proxy-mode` now honors every `colab ssh` flag: with `-s NAME` it creates the session if missing (creation output routed to stderr so stdout stays the clean ssh byte stream), `--gpu/--tpu` set the accelerator, and `--rm` stops the bridged session on disconnect — so `~/.ssh/config` hosts work on first connect and can be made ephemeral. Removed the `--drive` subfeature entirely (code + tests).
2026-07-22: Fixed `--proxy-mode --rm` not tearing down on disconnect. OpenSSH sends the ProxyCommand SIGHUP (verified empirically) when the session ends — not just stdin EOF — and Python's default SIGHUP action terminated the process before the teardown `finally` ran, leaking the runtime + keep-alive daemon. Now `--rm` installs SIGHUP/SIGTERM/SIGINT handlers that run the stop (idempotent with the `finally`).
2026-07-23: Applied go/pystyle readability to the ssh code (80-col reflow, Args/Returns/Raises docstrings) and upgraded the integration test from a `--help` smoke into a real end-to-end: it drives a live remote command over `colab ssh --proxy-mode` used as an OpenSSH ProxyCommand (handshake + pubkey-header auth + bridge + remote exec), asserts the RSA-key rejection, and verifies no orphan VM — plus an always-on offline check (help flags + unknown-session exit 2). The live part now auto-runs when auth is present instead of being `RUN_LIVE`-gated.
2026-07-24: Refactored `ssh()` into intent-named helpers (`_select_proxy_session`, `_select_interactive_session`, `_run_proxy_bridge`, `_run_interactive_shell`, `_install_rm_signal_handlers`, `_warn_accelerator_ignored`) — behavior-preserving — and unified the two `--gpu/--tpu ignored` messages into one. Added `tests/test_ssh_lifecycle.py` pinning lifecycle guarantees: `--rm` teardown survives an exception (try/finally), ssh/bridge exit-code propagation, `--proxy-mode` stdout cleanliness (create/`--rm` chatter stays on stderr), auto-create failure aborts before connect, `--gpu`+`--tpu` both forwarded to `colab new`, `--rm` idempotency across the signal + finally paths, and reused-session `--rm` teardown. Trimmed prose in this doc + the integration README.
---

# Design: `colab ssh` — SSH-over-WebSocket Runtime Access

## Motivation
Users want a real shell on their Colab runtime and, more importantly, IDE
remote-development (VS Code Remote-SSH, JetBrains Gateway, plain `ssh`). `colab ssh` is
the client that allows sshing into Colab, reusing the CLI's existing session resolution and
runtime-proxy token so no separate credential handling is needed.

## User Surface

```
colab ssh [OPTIONS] [-- CMD [ARGS]...]
```

| Flag | Type | Default | Purpose |
|---|---|---|---|
| `-s`, `--session` | str | auto | Session to connect to. If omitted, uses your only active session, auto-creates one when you have none (not with `-- CMD`), or errors when you have several. |
| `--proxy-mode` | bool | False | Act as an OpenSSH `ProxyCommand`-compatible WebSocket↔stdio bridge (reads stdin, writes stdout) for `~/.ssh/config`. Every other flag still applies. |
| `-i`, `--identity` | str | auto | SSH key (`.pub` public key or private key path) for the public key sent to Colab. Default: first of `~/.ssh/colab_cli_ecdsa`, `id_ecdsa`, `id_ed25519` that has a `.pub` file (else a 384-bit ECDSA key is generated at `~/.ssh/colab_cli_ecdsa`). |
| `--gpu` | str | None | GPU accelerator for a runtime this command creates (T4, L4, G4, H100, A100). |
| `--tpu` | str | None | TPU accelerator for a runtime this command creates (v5e1, v6e1). |
| `--high-mem` | bool | False | Request high-RAM when this command auto-creates a runtime (ignored when connecting to an existing session). |
| `--rm` | bool | False | Stop the runtime when the session ends. Interactive: only a runtime `colab ssh` auto-created (a reused session is never removed). `--proxy-mode`: the bridged session, on disconnect. Ignored with `-- CMD`. |

### `~/.ssh/config` usage
`--proxy-mode` turns `colab ssh` into a transport any SSH-based tool can drive:

```
Host <alias>
  ProxyCommand <abs-path-to>/colab ssh --proxy-mode -s <name> [--gpu T4] [--rm]
  User root
  StrictHostKeyChecking no
  UserKnownHostsFile /dev/null
```

Because every flag applies in `--proxy-mode`, `-s <name>` creates the session on
first connect, `--gpu/--tpu` size it, and `--rm` makes the host ephemeral. Use an
**absolute** `colab` path: `ssh` runs the `ProxyCommand` in a non-login shell
where a bare `colab` may not be on `PATH`. External SSH tools run their own
remote command, so to also land in `/content` add `RequestTTY yes` and
`RemoteCommand cd /content 2>/dev/null; exec bash -l`.

If `colab ssh` created `~/.ssh/colab_cli_ecdsa` (384-bit ECDSA) for you, also
add `IdentityFile ~/.ssh/colab_cli_ecdsa`. A config `IdentityFile` works even on
the first connect, when the ProxyCommand creates the key; `ssh -i` with a
missing file does not. `--proxy-mode` prints this line when it picks that key;
adding `--identity ~/.ssh/colab_cli_ecdsa` to the ProxyCommand silences it.

### Remote command
`colab ssh [-s NAME] -- CMD [ARGS]...` runs CMD in `/content` on an existing
session (never creating one); every word from CMD on goes to CMD, flags too.

- One argument is a shell command line (`-- 'ls / | wc -l'`); several are an
  exact argv, so `*`, `~` and `$VAR` in separate arguments are not expanded.
  Scripts can also pipe in: `echo cmd | colab ssh -s NAME -- bash`.
- `-t` only when stdin and stdout are terminals; otherwise no PTY, so piped
  output is byte-exact. The exit status is CMD's; 255 means an ssh error or a
  remote command killed by a signal (e.g. SIGPIPE from `| head`).
- A runtime accepts a limited number of concurrent SSH connections; past it
  the server answers 429 and `colab ssh` prints its message.
- With a terminal on both ends, Ctrl-C reaches the remote command and ssh
  exits 255. Piped, Ctrl-C stops only `colab ssh` (exit 130) and the remote
  command may keep running: stop it with a pattern that cannot match its own
  shell, e.g. `colab ssh -s NAME -- pkill -f '[s]leep 300'`, or `colab stop`.
- SSH sessions use a minimal environment: Python, pip and `nvidia-smi` work;
  tools such as `gcloud` or `node` may need their directories added to `PATH`.

## Behavior

1. **Session resolution / auto-create**: With `-s NAME`, resolves that session
   (via `state.resolve_session`, the same helper the other commands use). Bare
   `colab ssh` uses your only active session; with **no** session it auto-creates
   one (mirrors `colab new`: assign → persist `SessionState`; never with
   `-- CMD`); with **multiple** it errors and asks you to pick one with `-s`.
   Before that, it checks the key, and exits 2 before any session is resolved or
   created if `--identity` is empty or names a missing file, a directory or a
   path that can't be opened; if `--identity`, `id_ecdsa` or `id_ed25519` has no
   private key file and a blank, unreadable or non-UTF-8 `.pub`; or if the
   default key can't be used or created (such as a stray path or missing
   `ssh-keygen`). With a private key beside such a `.pub`, the public key is
   derived from the private key.
2. **Connect**: Opens the WebSocket to `wss://<netloc>/colab/ssh?colab-runtime-proxy-token=<token>`
   and sends the resolved public key verbatim in the `X-Colab-Ssh-Pubkey` header
   (no transformation -- the bytes the user controls are exactly what the server
   receives). Only `ecdsa-sha2-nistp{256,384,521}` / `ssh-ed25519` keys are
   accepted (with `ssh-keygen -t ecdsa -b 384` recommended). It also sends
   `X-Colab-Client-Agent: colab-cli` and appends
   `&colab-client-agent=colab-cli&colab-client-agent=ssh-mode-<mode>`: `interactive`
   for plain `colab ssh`, `cmd` for `colab ssh -- CMD`, `proxy` for a
   user-written `ProxyCommand` or an IDE.
   Without `--identity`, the key is `~/.ssh/colab_cli_ecdsa` if it and its
   `.pub` exist, then `id_ecdsa`, then `id_ed25519`, for which the `.pub` alone
   is enough (the private key may be in an agent). The first is passed to `ssh`
   as `-i`; the other two leave `ssh` its own key choice. With none of
   them, `colab ssh` generates a 384-bit ECDSA key at `~/.ssh/colab_cli_ecdsa`;
   parallel first runs share one key.
3. **Interactive shell**: Spawns the system `ssh` binary with the CLI re-invoked
   as its own `ProxyCommand` (`python -m colab_cli.cli ssh --proxy-mode --colab-internal-mode interactive`), so the
   WebSocket bridge and the interactive shell share one code path. It forces a
   PTY (`-t`) and runs `cd /content 2>/dev/null; exec $SHELL -l` so you land in
   `/content` (Colab's working dir) rather than root's home; a missing `/content`
   falls back to the login home.
   On native Windows, the ProxyCommand uses `subprocess.list2cmdline` for
   CreateProcessW argument parsing; POSIX systems continue to use `shlex.join`.
   Path arguments (the interpreter, `--config`, `--identity`) are emitted with
   forward slashes on Windows: Git for Windows' MSYS `ssh` (`/usr/bin/ssh` in
   Git Bash) runs ProxyCommand as `bash -c "exec <cmd>"`, which strips unquoted
   backslashes, while CreateProcessW and Python accept `D:/...` unchanged.
   The local `UserKnownHostsFile` uses `os.devnull` (`nul` on Windows), except
   when the `ssh` on PATH is an MSYS/Cygwin build (`msys-2.0.dll` or
   `cygwin1.dll` beside `ssh.exe`): those treat `nul` as a regular file and
   write the host key to `./nul`, so they get `/dev/null`.
4. **`--proxy-mode` bridge**: Bridges the WebSocket ↔ stdin/stdout for use as an
   OpenSSH `ProxyCommand`. Honors every flag: `-s NAME` creates the session if
   missing (creation output routed to stderr so stdout stays the clean ssh byte
   stream); bare `--proxy-mode` with no `-s` just resolves an existing session.
5. **`--rm` teardown**: Stops the runtime when the session ends. In `--proxy-mode`
   this must survive how OpenSSH ends a `ProxyCommand`: on disconnect it sends
   **SIGHUP** (verified), not just stdin EOF, and Python's default SIGHUP action
    would terminate the process before the teardown `finally` ran — leaking the
    runtime. `--rm` therefore installs
   handlers for the available SIGHUP/SIGTERM/SIGINT signals that run the stop,
   idempotent with the `finally`. `SIGKILL` cannot be intercepted, so a `kill -9`/hard crash can
   still leak; a normal disconnect is SIGHUP and is handled.
   Windows has no SIGHUP, so registration skips it and retains SIGTERM/SIGINT.
   Forced process termination on Windows can also bypass cleanup; this change
   does not guarantee teardown after a killed process.
6. **Error handling**: The WebSocket upgrade maps each common HTTP status to an
   actionable message:

   | Status | Meaning surfaced to the user |
   | --- | --- |
   | 400 | Bad/unsupported/missing pubkey, with remediation (`ssh-keygen -t ecdsa -b 384`) |
   | 401 | Token invalid/expired — try `colab new` |
   | 403 | Forbidden — token lacks permission for this action (feature-off returns 404, not 403) |
   | 404 | SSH not exposed on this runtime — SSH is baked in at creation, so run `colab new` |
   | 429 | Session limit reached: "N of N SSH sessions in use", and the limit depends on the Colab plan; without a usable limit in the body, another `colab ssh` is connected: disconnect it first |
   | 502 | Runtime `sshd` unreachable — runtime may be unhealthy |
   | other / none | Raw status or a network-check hint |

7. **Remote command**: `-- CMD` resolves an existing session and runs CMD as
   described under Remote command. Its ProxyCommand child (mode `cmd`) only
   resolves the session too, so neither process creates a runtime.

## Testing Strategy (TDD)

### Unit tests (`tests/test_ssh.py`)
1. WebSocket URL construction (`wss` for https, `ws` for http; token query param).
2. Pubkey resolution & key setup — `--identity` (reads the matching `.pub` file
   first, whether passed with or without `.pub`, before falling back to
   `ssh-keygen -y -f`), `resolve_default_identity()` (`~/.ssh/colab_cli_ecdsa`
   -> `id_ecdsa` -> `id_ed25519`), automatic generation and reuse of
   `~/.ssh/colab_cli_ecdsa` (384-bit ECDSA, with RSA notice, `IdentityFile`
   hint, write-error cleanup, and parallel first-run sharing), and
   missing-identity early exits.
3. The full status→message map (400/401/403/404/429/502/other/none).
4. Shell quoting for the `ProxyCommand` string.
5. Session resolution (existing vs missing).
6. End-to-end dispatch: interactive vs `--proxy-mode`, including a
   verbatim-pubkey pass-through assertion and the actionable-400 message.

### Wire-contract tests (`tests/test_ssh_wire_contract.py`)
Stands up a loopback WebSocket server and drives the real connect path (no mock)
to assert the request path, the `colab-runtime-proxy-token` query param, the
`X-Colab-Ssh-Pubkey` header, the `X-Colab-Client-Agent` header and the two
`colab-client-agent` query values reach the wire verbatim. Includes mutation tests
that fail if `_SSH_PATH`/`_PUBKEY_HEADER`, the client-agent header or a mode value
drift, real HTTP 400/429 mapping (including a 429 body with a limit) via a genuine
`WebSocketBadStatusException`, and real CLI child processes for plain `colab ssh`
(`interactive`) and a user `ProxyCommand` (`proxy`).

### Auto-create & proxy-mode tests (`tests/test_ssh_autocreate.py`)
Bare `colab ssh` create vs reuse vs ambiguous; `--gpu/--tpu` passthrough; `--rm`
stop-on-exit; and the `--proxy-mode` matrix — create-if-missing with `-s NAME`,
reuse of an existing session, `--gpu` passthrough, `--rm` teardown, and the
SIGHUP cleanup handler being installed only under `--rm`.

### Working-directory tests (`tests/test_ssh_workdir.py`)
Interactive `ssh` forces a PTY (`-t`) and runs a `cd /content` remote command
(host before the command, `2>/dev/null` tolerance for a missing directory).

### Remote-command tests (`tests/test_ssh_cmd.py`)
`-- CMD` forwarding and quoting, the `-t`/`-T` rule, exit status, no
auto-create in the parent or its ProxyCommand child, `ssh-mode-cmd` at
`websocket.WebSocket.connect`, closed stdio, and the update-banner gate.

### Integration test (`integration/repro_ssh/`)
Two parts. An offline smoke that always runs (no VM): ``--help`` advertises the
documented flags, and an unknown session exits 2 with an actionable message. A
live end-to-end that runs when auth is present (allocates a CPU VM): it uses
``colab ssh --proxy-mode`` as an OpenSSH ProxyCommand to run a real remote
command over the WebSocket bridge -- exercising the same connect ->
pubkey-header auth -> handshake -> bridge -> remote-exec path as the interactive
shell, minus the TTY -- asserts the RSA-key rejection, and verifies ``colab
stop`` leaves no orphan VM.

### Windows regression tests (`tests/test_windows_ssh.py`)
Real Windows child processes run the generated ProxyCommand using a Python
interpreter installed under a path with spaces. Assertions check exact argv
preservation for spaces, quotes, shell punctuation, backslashes, Unicode, and
identity paths. A separate test launches the real Windows OpenSSH client with
a local stub ProxyCommand and verifies its argv, without contacting Colab.
When Git for Windows is installed, the ProxyCommand is also run through its
`bash -c "exec ..."` (how MSYS `ssh` launches it) with interpreters under
paths with and without spaces. The null-device choice is checked for native
OpenSSH and for MSYS/Cygwin `ssh.exe` layouts.
Portable tests also check registration without SIGHUP, the local null
device, and `integration/repro_windows_ssh/test.py` import and prerequisite
skip paths across platforms. Existing POSIX shell quoting and teardown tests
remain in the suite.

These and the existing SSH tests passed on Windows, Linux, and macOS with
Python 3.12. This covers SSH compatibility only; local file editing and
self-update require separate platform validation.

`uv run python integration/repro_windows_ssh/test.py` provides a native Windows
live test using OAuth2 credentials cached in the OS keyring. It creates a CPU
runtime, executes a remote command through the generated ProxyCommand with a key
path containing spaces, exercises `--rm`, and cleans up the recorded endpoint on
failure. Exit 77 is a prerequisite skip, not a successful live validation.

The native Windows live test passed on 2026-10-20 with Python 3.12.14 and the
Windows OpenSSH client. This validates remote command execution and cleanup
for this SSH path, not overall native Windows feature parity.
