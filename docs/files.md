---
title: File management
version: 0.1.0
last_updated: 2026-10-04
---

# File management (`ls`, `rm`, `upload`, `download`, `edit`)

Better Colab resolves every file command through one private, profile-scoped
controller connection RPC. Text and JSON select the same durable session,
including automatic selection when exactly one session exists. No command
reads the durable database or falls back to legacy JSON. The compatibility
`colab` executable retains its separate legacy namespace.

The private connection contains the backend URL and runtime proxy token.
Neither enters public results, representations, history, diagnostic logs, or
exception messages. Malformed private responses and transport failures produce
sanitized errors. File transfers run in the foreground through the Contents API,
outside the controller's database lock.

## Contents API

Requests use the assigned backend URL plus `/api/contents/<path>`, with
`authuser=0` and the private runtime proxy token. Paths are quoted while keeping
slash separators. The runtime's `/content` directory is addressed as `content`.

| Command | Request and behavior |
| --- | --- |
| `ls [PATH]` | GET; directory results list allowlisted name, type, and size fields. |
| `rm PATH` | DELETE. |
| `upload LOCAL REMOTE` | PUT file models with base64 content. |
| `download REMOTE LOCAL` | GET with `content=1`; decode text or base64 into the local file. |
| `edit REMOTE` | Download to a temporary file, open the local editor, compare SHA-256, and upload only changed contents. |

A confirmed 404 permits `edit` to start an empty file. Authentication or
transport failures abort before the editor opens. Upload failures also return
sanitized errors rather than exposing authenticated transport URLs.

## Bounded uploads

Uploads read at most two 8 MiB chunks at once. Multi-chunk files use Jupyter's
large-file Contents protocol: `chunk=1` starts/overwrites the file, positive
subsequent indexes append, and `chunk=-1` finishes the upload. A small file
retains the single-request `chunk=1` behavior. The protocol was checked against
[the Jupyter server implementation](https://github.com/jupyter-server/jupyter_server/blob/main/jupyter_server/services/contents/largefilemanager.py)
and a live Colab two-chunk round trip before implementing the larger transfer.

A failed transfer can leave a partial remote file. There is no automatic
resume or transactional rename; repeating the upload starts from chunk 1.
Downloads still consume the complete Contents response in memory.

The two-CPU integration scenario verifies a 230,000,000-byte upload by size and
SHA-256 inside the VM while another session executes and controller operations
remain usable. Timings and limitations are recorded in [testing.md](testing.md).
