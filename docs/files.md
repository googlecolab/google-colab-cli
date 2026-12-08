---
title: File management
version: 0.1.0
last_updated: 2026-12-08
---

# File management (`file`, `ls`, `rm`, `upload`, `download`, `edit`)

Better Colab provides a first-class typed `better-colab file` command group and
corresponding `BetterColabClient.file_*` methods alongside the retained flat
adapters (`ls`, `rm`, `upload`, `download`, `edit`). Every file command resolves
one private, profile-scoped controller connection RPC. Text and JSON select the
same durable session, including automatic selection when exactly one session
exists. No command reads the durable database or falls back to legacy JSON. The
compatibility `colab` executable retains its separate legacy namespace.

The private connection contains the backend URL and runtime proxy token.
Neither enters public results, representations, history, diagnostic logs, or
exception messages. Malformed private responses and transport failures produce
sanitized errors. File transfers run in the foreground outside the controller's
database and session-lifecycle locks.

## First-class `file` commands and Python API

`RemoteFileService` (`better_colab.files`) exposes typed, terminal-independent
operations over `ContentsClient`:

| Command / Method | Behaviour |
| --- | --- |
| `file ls [PATH]` / `file_ls` | List directory entries or file metadata, sorted directories-first, with opaque `--cursor` and bounded `--limit` (1–100). |
| `file stat PATH` / `file_stat` | Inspect allowlisted metadata (`type`, `size`, `last_modified`) via `content=0` without transferring file bodies. |
| `file mkdir PATH` / `file_mkdir` | Create a remote directory and any missing parent directories via `PUT {"type": "directory"}`. |
| `file upload LOCAL REMOTE` / `file_upload` | Upload one file (returning `byte_size`, `sha256`, `chunks`) or recursively upload a local directory (`--recursive`), rejecting local symlinks and skipping sensitive/cache paths by default (`.git`, `.env`, `.env.*`, `*.pem`, `*.key`, `*.p12`, `*.pfx`, `__pycache__`, `node_modules`, `.venv`, tool caches). Override with `--include-ignored` or add repeatable `--ignore GLOB`. Supports `--retries`, `--timeout`, `--chunk-mb`, `--skip-existing`, `--concurrency`, `--compress` (`.tar.gz` upload + kernel extraction), and stderr `--progress`. |
| `file download REMOTE LOCAL` / `file_download` | Stream-download one file (with optional `--expected-sha256` verification) or recursively download a remote directory (`--recursive`), validating entry names against path traversal and enforcing local free-space margin (`--min-free-mb`, default 512 MiB; `0` disables; fails with `INSUFFICIENT_LOCAL_DISK`). Supports `--retries`, `--timeout`, `--skip-existing`, and stderr `--progress`. |
| `file rm PATH` / `file_rm` | Delete a remote file or empty directory, or recursively delete a directory tree depth-first with `--recursive`. |

## Contents API, pooling, retries & streaming downloads

- **Metadata and directories:** `ContentsClient.stat` queries
  `/api/contents/<path>?content=0` and `ContentsClient.mkdir` sends `PUT` with
  `{"type": "directory"}` (excluding `content`). All Contents requests validate
  remote paths against traversal (`.`, `..`, backslashes, null bytes) and
  set `allow_redirects=False` (treating 3xx responses as sanitized errors so
  proxy-token query credentials cannot be redirected). All Contents and Colab control
  requests enforce bounded HTTP timeouts (`(15.0, 120.0)` seconds default for Contents,
  `(15.0, 60.0)` default for control-plane RPCs, `10` seconds for keep-alive) and
  reuse a persistent pooled `requests.Session` (HTTP keep-alive across chunks).
- **Safe chunked uploads, retries & token refresh:** Uploads read at most two
  chunks at once (default 8 MiB; `--chunk-mb 1..64`) and compute SHA-256 and total
  bytes in a single pass. Multi-chunk files use Jupyter's large-file Contents
  protocol (`chunk=1`, subsequent positive indexes, and `chunk=-1` to commit). On
  HTTP 401/403, `ContentsClient` refreshes the controller runtime token once and
  retries; on transient network/5xx errors (`--retries`, default 3, exponential
  backoff), append-chunk recovery queries `stat` (`content=0`) so it retries in
  place only when the chunk did not land, advances if already committed, or
  restarts cleanly from `chunk=1` on partial mismatch. `--progress` emits
  chunk/rate status solely to stderr, keeping `--format json` stdout clean.
- **Compressed archive mode (`--compress`):** Packs local non-symlink files into
  a temporary `.tar.gz` (applying the same default/custom ignore filters as
  standard recursive uploads unless `--include-ignored` is set), uploads it once
  via `ContentsClient`, extracts safely via the session's execution worker
  (guarding tar member types and paths), and removes the remote staging archive
  cleanly even on extraction errors. Incompatible with `--skip-existing`.
- **Streaming atomic downloads:** `ContentsClient.download` and
  `download_with_metadata` first `stat` the target (`content=0`), reject
  non-recursive directories, then stream raw bytes from
  `/files/<path>?authuser=0&colab-runtime-proxy-token=<token>&download=1` with
  `allow_redirects=False` in 1 MiB chunks (`DOWNLOAD_CHUNK_BYTES`) into a
  same-directory temporary file with bounded retries and auth-refresh on 401/403.
  After `fsync`, the downloader verifies exact byte size against metadata and optional
  `--expected-sha256` before calling `os.replace`. Redirects, HTTP errors, size
  mismatches, or checksum mismatches unlink the temporary file and preserve any
  existing local destination.
- **Redacted diagnostics & unified flat wrappers:** Failed operations attach
  non-secret `details` (`error_type`, `status_code`, cleaned `reason`, `elapsed_s`,
  `chunk_index`, `bytes_transferred`, `attempts`) to `FILE_OPERATION_FAILED`,
  `UPLOAD_FAILED`, and `DOWNLOAD_FAILED` without exposing URLs or tokens. Flat
  `better-colab ls|rm|upload|download|edit` delegate directly to `RemoteFileService`
  while preserving their JSON/text contracts; `colab` compat mode retains direct
  `ContentsClient` execution.
