#!/usr/bin/env bash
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

set -euo pipefail

TMP_DIR=$(mktemp -d)
SESSION_FILE="$TMP_DIR/sessions.json"
ERROR_FILE="$TMP_DIR/stderr.txt"
export XDG_STATE_HOME="$TMP_DIR/state"
export XDG_RUNTIME_DIR="$TMP_DIR/runtime"

cleanup_local() {
    rm -rf "$TMP_DIR"
}
trap cleanup_local EXIT

BC=(uv run better-colab --config "$SESSION_FILE")

echo "[*] Proving the unapproved production provider fails before controller use..."
set +e
BLOCKED_OUTPUT=$(
    "${BC[@]}" drive-auth authorize no-such-session \
        --no-open-browser --format=json 2>"$ERROR_FILE"
)
BLOCKED_EXIT=$?
set -e

test "$BLOCKED_EXIT" -eq 3
printf '%s' "$BLOCKED_OUTPUT" | uv run python -c '
import json, sys
payload = json.load(sys.stdin)
assert payload["ok"] is False, payload
assert payload["error"]["code"] == "PRODUCTION_OAUTH_UNAVAILABLE", payload
assert payload["error"]["retryable"] is False, payload
assert payload["error"]["suggested_action"] == "complete_google_oauth_verification", payload
'
test ! -S "$XDG_RUNTIME_DIR/better-colab/controller.sock"

CAPABILITIES=$("${BC[@]}" capabilities drive-auth.authorize --format=json)
printf '%s' "$CAPABILITIES" | uv run python -c '
import json, sys
commands = json.load(sys.stdin)["result"]["commands"]
assert [command["name"] for command in commands] == ["drive-auth authorize"], commands
'

if [ "${1:-}" != "--live-development" ]; then
    echo "[SUCCESS] Production-unavailable boundary reproduced without auth or allocation."
    echo "[*] Pass --live-development with BETTER_COLAB_DRIVE_OAUTH_CONFIG to run the human-consent development check."
    exit 0
fi

if [ -z "${BETTER_COLAB_DRIVE_OAUTH_CONFIG:-}" ]; then
    echo "BETTER_COLAB_DRIVE_OAUTH_CONFIG is required for --live-development." >&2
    exit 2
fi

SESSION_NAME="drive-readonly-development-$(date +%s)"
if [ -f "$HOME/.config/colab-cli/token.json" ]; then
    AUTH_FLAGS=(--auth=oauth2)
elif command -v gcloud >/dev/null &&
    gcloud auth application-default print-access-token >/dev/null 2>&1; then
    AUTH_FLAGS=(--auth=adc)
else
    echo "No non-interactive Colab control-plane credential is available." >&2
    exit 3
fi
BC=(uv run better-colab "${AUTH_FLAGS[@]}" --config "$SESSION_FILE")

cleanup_live() {
    "${BC[@]}" drive-auth clear "$SESSION_NAME" --confirm --format=json \
        >/dev/null 2>&1 || true
    "${BC[@]}" session stop "$SESSION_NAME" --format=json \
        >/dev/null 2>&1 || true
    "${BC[@]}" controller stop --force --format=json \
        >/dev/null 2>&1 || true
    cleanup_local
}
trap cleanup_live EXIT

echo "[*] Allocating one disposable CPU session..."
"${BC[@]}" session ensure "$SESSION_NAME" --format=json >/dev/null

echo "[*] Starting development consent; only the human may approve in the browser..."
"${BC[@]}" drive-auth authorize "$SESSION_NAME" \
    --oauth-config "$BETTER_COLAB_DRIVE_OAUTH_CONFIG" \
    --format=json >/dev/null

STATUS=$("${BC[@]}" drive-auth status "$SESSION_NAME" --format=json)
printf '%s' "$STATUS" | uv run python -c '
import json, sys
result = json.load(sys.stdin)["result"]
assert result["credential_present"] is True, result
assert result["kernel_bound"] is True, result
assert result["refresh_token_present"] is True, result
assert result["refresh_valid"] is True, result
assert result["scope"] == "https://www.googleapis.com/auth/drive.readonly", result
assert result["provider_mode"] == "development", result
assert result["production_authorized"] is False, result
'

echo "[*] Revoking the development grant and proving local deletion..."
REVOKED=$(
    "${BC[@]}" drive-auth revoke "$SESSION_NAME" --confirm --format=json
)
printf '%s' "$REVOKED" | uv run python -c '
import json, sys
result = json.load(sys.stdin)["result"]
assert result["action"] == "revoked", result
assert result["credential_present"] is False, result
assert result["production_authorized"] is False, result
'

"${BC[@]}" session stop "$SESSION_NAME" --format=json >/dev/null
"${BC[@]}" controller stop --format=json >/dev/null
trap cleanup_local EXIT
echo "[SUCCESS] Live development provider check passed; it is non-authorizing."
