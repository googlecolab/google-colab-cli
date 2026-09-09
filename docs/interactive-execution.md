---
title: Execution and interactive commands
version: 0.1.0
last_updated: 2026-07-18
---

# Execution and interactive commands (`repl`, `exec`, `console`)

## Overview
Execution involves sending Python code (or shell commands) to the Jupyter kernel running on the Colab VM and processing the stream of output messages.

## Better Colab flat wrappers

`better-colab exec` is start-plus-wait over the durable execution API. It
requires an existing durable session, captures local file/stdin bytes before
queueing, streams bounded output pages until exhausted, and exits 1 for
`error`, `interrupted`, `timed_out`, or `unknown`. Its `--timeout` is a remote
execution deadline beginning only after dispatch is confirmed.

Piped `better-colab repl` uses the same one-shot durable path, so kernel state
remains available to later processes. TTY REPL, console, VM authentication,
and compatibility-only Drive flows retain their specialized transports and
acquire an exclusive session lease. The controller refuses that lease while
durable work is active, closes its transport while leased, and reconnects with
a readiness probe after release.

For `.ipynb` input, flat exec selects all code cells as one durable batch and
continues after cell errors to preserve whole-notebook compatibility. The
source notebook is never mutated by default. `--write-output` first creates a
named `*_output.ipynb` copy; guarded writeback targets only that copy.

The optional `colab` executable keeps the upstream direct-kernel execution
path, except that notebook output copying is likewise explicit through
`--write-output`.

## Approach

### 1. REPL (`colab repl`)
- **Transport**: WebSockets (using `websockets` library if allowed, or a custom `http.client` based long-polling implementation if we're strictly stdlib).
- **Communication**: Jupyter Kernel Messaging Protocol.
    - `execute_request`: Send code string.
    - `execute_reply`: Get status.
    - `iopub.stream`: Capture `stdout` and `stderr`.
- **Interactive Mode**: Standard Python `cmd.Cmd` or `code.InteractiveConsole` for local input/output.
- **Piping Support**: Detect `sys.stdin.isatty()`. If not a TTY, read all input and send as a single execution request.

### 2. Execution (`colab exec`)
- **File Handling**:
    - If file path is local: Read content, send as code.
    - If file path is remote: Execute `!python <path>`.
- **Multi-Modal Output**: Handle `display_data` messages (e.g., `image/png`, `text/html`). For the CLI, we'll save images to temporary files and print their paths, or if the terminal supports it (e.g., iTerm2), inline them.
- **Timeout Configuration**: Exposes a `--timeout` flag (default 30s) to allow long-running silent tasks (like model compilation or data downloading) to execute without being prematurely killed.

### 3. Console (`colab console`)
- **Implementation**: Connects directly to the backend terminal endpoint (`/colab/tty`) via WebSockets using `websocket-client`.
- **Interactive**: Bypasses the Jupyter kernel entirely to provide a raw, PTY-backed bash session on the Colab VM.
- **Terminal Management**: Configures `sys.stdin` to raw mode using `termios` and `tty`, passing single characters to the socket and writing raw ANSI escape sequences directly to `sys.stdout.buffer`. Hooks into `SIGWINCH` to communicate local terminal dimensions (`cols`/`rows`) to the remote bash environment so output rendering works perfectly during resizing.
- **Piped stdin**: Detected via `sys.stdin.isatty()`. When piped, the input characters are forwarded one at a time to the remote pty, and on EOF the client sends `exit\n` and then closes the websocket itself after `PIPED_EOF_GRACE_SECONDS` (0.5s) so the user's shell goodbye text drains back. The remote `/colab/tty` endpoint wraps bash in tmux, which intercepts a bare `\x04` as a literal character — that is why we send `exit\n` rather than Ctrl-D.

## Implementation Details
- **Kernel Management**: `ColabRuntime` (from `colab-agent`) already handles message signing and message types.
- **Output Streaming**: Continuous polling or asynchronous message handling to provide real-time output.
- **Piping Example**: `cat script.py | colab exec -s my-session`.
