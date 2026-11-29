---
log:
2026-11-29: Made file operations and `colab edit` Windows-compatible: replaced `NamedTemporaryFile` with a closed file inside `TemporaryDirectory` using a Windows-safe sanitized basename (avoiding Windows file-locking errors and supporting atomic-rename editors), added `_resolve_editor_for_click()` on Windows to preserve backslash/spaced `$VISUAL`/`$EDITOR` paths and resolve `.cmd`/`.bat` shims while keeping Click's `notepad` default when unset, and added `_normalize_remote_path()` in `ContentsClient` to convert `\` to `/` on `win32`. Added regression tests in `tests/test_windows_files.py` and `tests/test_contents.py`.
---

# Design: File Management (`ls`, `rm`, `upload`, `download`, `edit`)

## Overview
File management on the Colab VM is implemented using the Jupyter Contents API.

## Approach

### 1. Listing Files (`colab ls`)
- **API**: `GET /api/contents/<path>` (as seen in HAR L68181).
- **Parameters**: 
    - `authuser`: 0
    - `colab-runtime-proxy-token`: <session_token>
- **Response**: JSON with `content` field containing an array of directory entries.
- **Display**: Pretty-print the list (similar to `ls -F` or a formatted table).

### 2. Uploading Files (`colab upload`)
- **API**: `PUT /api/contents/<remote_path>` (as seen in HAR).
- **Payload**: JSON body:
    ```json
    {
      "name": "filename.txt",
      "path": "path/filename.txt",
      "type": "file",
      "format": "base64",
      "content": "..."
    }
    ```
- **Base64 Encoding**: Uses `format: base64` for all uploads so binary and text files transfer identically across platforms.
- **Progress**: Implement a simple progress bar for large uploads by chunking or providing status updates.

### 3. Downloading Files (`colab download`)
- **API**: `GET /api/contents/<remote_path>?content=1` (as seen in HAR).
- **Response**: JSON with `content` field.
- **Handling**: Decodes content based on `format` (`base64`, `json`, or plain `text`) and saves it locally.
- **Timeouts**: Every Contents API request uses a `(connect, read)` timeout of `(30, 300)` seconds. The read timeout bounds the wait between bytes, not the whole transfer, so large files still finish while a dropped connection fails with an error instead of hanging `ls`, `rm`, `upload`, `download`, or `edit` forever.

### 4. Deleting Files (`colab rm`)
- **API**: `DELETE /api/contents/<remote_path>`.

### 5. Editing Files (`colab edit`)
- **Approach**: Combines downloading the remote file into a closed local path inside `tempfile.TemporaryDirectory()`, opening it in the user's `$VISUAL`/`$EDITOR` locally, and subsequently uploading the changed file if modifications were made.
- **Temp File & Windows Compatibility**: Using a closed file inside a `TemporaryDirectory` with a Windows-safe sanitized basename (`_safe_local_basename`) avoids Windows open-handle `PermissionError` locks during download, hashing, editing, and upload, and allows atomic save-via-rename editors (e.g. VS Code, Notepad++, vim) to replace the file cleanly before directory teardown.
- **Windows Editor Resolution**: On `win32`, `_resolve_editor_for_click()` resolves `$VISUAL`/`$EDITOR` before calling `click.edit`: when unset it leaves `editor` unspecified so Click falls back to `notepad`; when set it handles unquoted paths with spaces, quoted executables with flags, and `.cmd`/`.bat` shims via `shutil.which`, emitting a POSIX-quoted command with forward slashes in the executable path so Click's `shlex.split` reconstructs the exact Windows argv.
- **State tracking**: Uses a SHA-256 hash to track file changes securely and deterministically between before and after the editor is invoked.
- **Fallbacks**: Creates an empty closed local file if the target file on the Colab runtime doesn't exist yet, essentially acting like `touch`.

## Implementation Details
- **Base URL**: The backend URL obtained during session assignment.
- **Proxy Token**: The `colab-runtime-proxy-token` is required for each request.
- **Remote Path Normalization**: On `win32`, `ContentsClient` normalizes backslashes (`\`) to POSIX slashes (`/`) in remote paths before URL-quoting and populating upload `name`/`path` fields, while POSIX platforms preserve literal backslashes.
- **Error Handling**: Handle 404 (not found) and 403 (unauthorized).
- **Large Files**: The Contents API might have limitations for very large files. If so, we'll implement a fallback via the kernel (streaming chunks).

## Testing Strategy
TDD is mandatory for all file management features.

### 1. Mock Contents API
- **Test Case**: Verify `colab ls` correctly parses a Jupyter `contents` JSON response with `type: directory` and `type: file`.
- **Test Case**: Verify `colab upload` correctly base64-encodes a binary local file for the `PUT` payload.
- **Test Case**: Verify `colab download` correctly decodes the `content` field from the `GET` response and saves it locally.
- **Test Case**: Verify `ContentsClient` converts `\` to `/` in remote paths on `win32` and preserves literal backslashes on POSIX.
- **Test Case**: Verify `colab edit` safely handles when a file is or isn't modified, supports atomic save-via-rename editors, creates an empty closed local file for missing remote targets, and sanitizes remote basenames for Windows.
- **Test Case**: Verify `colab edit` resolves Windows `$VISUAL`/`$EDITOR` values (unquoted spaced paths, quoted paths with flags, `.cmd` shims, and unset default `notepad`) cleanly without stripping backslashes.

### 2. Error Cases
- **Test Case**: Verify 404 responses are correctly caught and presented as a "File not found" error to the user.
- **Test Case**: Verify correct handling of large file uploads exceeding API limits via kernel streaming.
