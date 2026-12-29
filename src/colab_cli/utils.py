# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import base64
import html2text
import logging
import re
import sys
import tempfile
import webbrowser

from typing import Optional, Union

from rich.markdown import Markdown
from rich.text import Text


def get_status_code(e: Exception) -> Optional[int]:
    """Safely extracts status code from various exception types."""
    if hasattr(e, "response") and e.response is not None:
        if hasattr(e.response, "status_code"):
            return e.response.status_code
    if hasattr(e, "status_code"):
        return e.status_code
    return None


_TERMINAL_HTTP_STATUS_RE = re.compile(
    r"(?:"
    r"\bHTTP(?:/\d+(?:\.\d+)?)?\s+(?:401|404)\b"
    r"|\bstatus(?:\s+code)?\s*[:= ]\s*(?:401|404)\b"
    r"|\b401\s+(?:Unauthorized|Client\s+Error)\b"
    r"|\b404\s+(?:Not\s+Found|Client\s+Error)\b"
    r"|\bHandshake\s+status\s+(?:401|404)\b"
    r")",
    re.IGNORECASE,
)


def is_terminal_error(e: Exception) -> bool:
    """Checks if an exception indicates a lost session (404/401)."""
    code = get_status_code(e)
    if code in (404, 401):
        return True
    return bool(_TERMINAL_HTTP_STATUS_RE.search(str(e)))


def open_url_in_browser(url: str) -> bool:
    """Open ``url`` in the user's default browser.

    Returns ``True`` when a browser was launched and ``False`` when no opener
    is available (headless SSH hosts, containers, CI) or the opener fails.
    Callers must keep showing the URL so those environments can still complete
    the flow manually.
    """
    try:
        return bool(webbrowser.open(url))
    except Exception:
        return False


def print_kitty(image_bytes: bytes):
    """
    Outputs an image using the Kitty Graphics Protocol.
    Expects PNG bytes.

    No-op when stdout is not a TTY: the escape sequence is meaningless to a
    file/pipe and visually corrupts captured output (e.g. when piping
    `colab exec` into a shell tool, redirecting to a log file, or running
    under non-Kitty terminals). Callers still get the image via
    `handle_image`'s file-write path.
    """
    if not sys.stdout.isatty():
        return
    try:
        b64_data = base64.b64encode(image_bytes).decode("ascii")
        sys.stdout.write("\n\033_Ga=T,f=100;")
        sys.stdout.write(b64_data)
        sys.stdout.write("\033\\\n")
        sys.stdout.flush()
    except Exception:
        logging.exception("Kitty rendering failed")


def render_display_data(data: dict) -> Union[Markdown, Text, None]:
    """Extract the best text representation from a display_data dict.

    Priority: text/markdown > text/html (via html2text) > text/plain.
    Returns a Rich renderable (Markdown or Text) or None when no text mime
    type is present.  Callers can pass the result directly to Console.print().
    """
    if "text/markdown" in data:
        return Markdown(data["text/markdown"])
    if "text/html" in data:
        return Markdown(html2text.html2text(data["text/html"]))
    if "text/plain" in data:
        return Text.from_ansi(data["text/plain"])
    return None


def handle_image(image_b64: str, mime_type: str = "image/png", target_path: str = None):
    image_bytes = base64.b64decode(image_b64)
    # Print inline using Kitty protocol
    print_kitty(image_bytes)

    if target_path:
        # If a target path is specified, save it there
        with open(target_path, "wb") as f:
            f.write(image_bytes)
        print(f"\n[Image saved to: {target_path}]")
    else:
        # Save to temp file as fallback
        ext = mime_type.split("/")[-1]
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=f".{ext}")
        tmp.write(image_bytes)
        tmp.close()
        print(f"\n[Image saved to: {tmp.name}]")
