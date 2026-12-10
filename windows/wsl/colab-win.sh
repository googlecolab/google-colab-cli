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

set -u

DATA_BASE="${XDG_DATA_HOME:-${HOME:-}/.local/share}"
while [ "${DATA_BASE%/}" != "$DATA_BASE" ]; do
    DATA_BASE="${DATA_BASE%/}"
done
ROOT="$DATA_BASE/colab-cli-win"
TOOL_DIR="$ROOT/uv-tools"
PYTHON_DIR="$ROOT/uv-python"
CACHE_DIR="$ROOT/uv-cache"
BIN_DIR="$ROOT/bin"
UV_BIN="$BIN_DIR/uv"
TOOL_BIN="$TOOL_DIR/google-colab-cli/bin/colab"
TOOL_PYTHON="$TOOL_DIR/google-colab-cli/bin/python"
PYTHON_VERSION="${COLAB_WIN_PYTHON:-3.12}"
PACKAGE_SPEC="${COLAB_WIN_PACKAGE_SPEC:-google-colab-cli}"

say() {
    printf '%s\n' "$*"
}

fail() {
    printf '[colab] %s\n' "$*" >&2
    exit 1
}

require_wsl2() {
    if [ "${COLAB_WIN_SKIP_WSL2_CHECK:-0}" = "1" ]; then
        return 0
    fi
    if ! grep -qi 'microsoft-standard' /proc/sys/kernel/osrelease 2>/dev/null; then
        fail "This Linux environment is not running under WSL 2. The Windows integration requires WSL 2."
    fi
}

assert_safe_root() {
    if [ -z "${HOME:-}" ]; then
        fail "HOME is not set inside this WSL distribution."
    fi
    if [ -z "$DATA_BASE" ] || [ "$ROOT" = "/colab-cli-win" ]; then
        fail "Refusing to use unexpected integration path: $ROOT"
    fi
}

ensure_root() {
    assert_safe_root
    mkdir -p "$BIN_DIR" "$TOOL_DIR" "$PYTHON_DIR" "$CACHE_DIR" || fail "Could not create $ROOT."
}

find_uv() {
    if [ -n "${COLAB_WIN_UV:-}" ] && [ -x "$COLAB_WIN_UV" ]; then
        printf '%s\n' "$COLAB_WIN_UV"
        return 0
    fi
    if [ -x "$UV_BIN" ]; then
        printf '%s\n' "$UV_BIN"
        return 0
    fi
    if command -v uv >/dev/null 2>&1; then
        command -v uv
        return 0
    fi
    return 1
}

bootstrap_uv() {
    say "Installing uv into the isolated integration directory..."
    if command -v curl >/dev/null 2>&1; then
        curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR="$BIN_DIR" UV_NO_MODIFY_PATH=1 sh || fail "Could not download the uv installer. Install curl or wget in the WSL distribution and retry."
    elif command -v wget >/dev/null 2>&1; then
        wget -qO- https://astral.sh/uv/install.sh | env UV_INSTALL_DIR="$BIN_DIR" UV_NO_MODIFY_PATH=1 sh || fail "Could not download the uv installer."
    else
        fail "Neither curl nor wget is available in the WSL distribution. Install one of them and retry."
    fi
    [ -x "$UV_BIN" ] || fail "The uv installer finished without creating $UV_BIN."
}

ensure_uv() {
    UV="$(find_uv)" || {
        bootstrap_uv
        UV="$(find_uv)" || fail "Could not find uv after bootstrapping it."
    }
    export UV_PYTHON_INSTALL_DIR="$PYTHON_DIR"
    export UV_PYTHON_BIN_DIR="$BIN_DIR"
    export UV_TOOL_DIR="$TOOL_DIR"
    export UV_TOOL_BIN_DIR="$BIN_DIR"
    export UV_CACHE_DIR="$CACHE_DIR"
    say "Using uv: $UV ($("$UV" --version 2>/dev/null || echo 'version unknown'))"
}

verify_tool() {
    if ! "$TOOL_BIN" version >/dev/null 2>&1; then
        fail "The Google Colab CLI is installed but 'colab version' failed. Run 'colab --windows doctor' or retry 'colab --windows install'."
    fi
}

install_environment() {
    ensure_uv
    say "Installing Python $PYTHON_VERSION in the isolated environment..."
    "$UV" python install "$PYTHON_VERSION" || fail "Could not install Python $PYTHON_VERSION."
    say "Installing $PACKAGE_SPEC from PyPI..."
    "$UV" tool install --force --python "$PYTHON_VERSION" "$PACKAGE_SPEC" || fail "Could not install $PACKAGE_SPEC."
    [ -x "$TOOL_BIN" ] || fail "The installer did not create $TOOL_BIN."
    verify_tool
    say "Installed $("$TOOL_BIN" version 2>/dev/null | head -n 1)"
}

action_install() {
    require_wsl2
    ensure_root
    if [ -x "$TOOL_BIN" ] && "$TOOL_BIN" version >/dev/null 2>&1; then
        say "Google Colab CLI is already installed: $("$TOOL_BIN" version 2>/dev/null | head -n 1)"
        say "Run 'colab --windows update' to upgrade it, or 'colab --windows doctor' to check it."
        return 0
    fi
    install_environment
}

action_update() {
    require_wsl2
    ensure_root
    ensure_uv
    local previous="not installed"
    if [ -x "$TOOL_BIN" ]; then
        previous="$("$TOOL_BIN" version 2>/dev/null | head -n 1 || echo 'unknown')"
    fi
    say "Upgrading $PACKAGE_SPEC (previous: $previous)..."
    "$UV" tool install --force --python "$PYTHON_VERSION" "$PACKAGE_SPEC" || fail "Could not upgrade $PACKAGE_SPEC."
    [ -x "$TOOL_BIN" ] || fail "The upgrade did not create $TOOL_BIN."
    verify_tool
    say "Installed $("$TOOL_BIN" version 2>/dev/null | head -n 1)"
}

action_doctor() {
    local failures=0
    local warnings=0

    if grep -qi 'microsoft-standard' /proc/sys/kernel/osrelease 2>/dev/null; then
        say "[ok] WSL 2 kernel: $(uname -r)"
    else
        say "[fail] WSL 2 kernel not detected: $(uname -r)"
        failures=$((failures + 1))
    fi

    if [ -d "$ROOT" ]; then
        say "[ok] WSL environment: $ROOT"
    else
        say "[fail] WSL environment is missing: $ROOT"
        failures=$((failures + 1))
    fi

    local uv=""
    local uv_version=""
    uv="$(find_uv)" || true
    if [ -z "$uv" ]; then
        say "[fail] uv is not installed in the integration environment"
        failures=$((failures + 1))
    elif ! uv_version="$("$uv" --version 2>/dev/null)"; then
        say "[fail] uv could not run: $uv"
        failures=$((failures + 1))
    else
        say "[ok] uv: $uv ($uv_version)"
    fi

    local python_version=""
    if [ ! -x "$TOOL_PYTHON" ]; then
        say "[fail] Python environment is missing: $TOOL_PYTHON"
        failures=$((failures + 1))
    elif ! python_version="$("$TOOL_PYTHON" --version 2>&1)"; then
        say "[fail] Python could not run: $TOOL_PYTHON"
        failures=$((failures + 1))
    else
        say "[ok] Python: $python_version"
    fi

    local cli_version=""
    if [ ! -x "$TOOL_BIN" ]; then
        say "[fail] Google Colab CLI is not installed: $TOOL_BIN"
        failures=$((failures + 1))
    elif ! cli_version="$("$TOOL_BIN" version 2>/dev/null)"; then
        say "[fail] Google Colab CLI could not run: $TOOL_BIN"
        failures=$((failures + 1))
    else
        say "[ok] Google Colab CLI: $cli_version"
    fi

    if [ -x "$TOOL_PYTHON" ]; then
        local backend=""
        backend="$("$TOOL_PYTHON" -c 'import keyring; k = keyring.get_keyring(); print(type(k).__module__ + "." + type(k).__name__)' 2>/dev/null)" || true
        if [ -n "$backend" ]; then
            say "[ok] Keyring backend: $backend"
            case "$backend" in
                *null*|*fail*)
                    say "[warn] No usable keyring backend. The CLI may ask you to authenticate for each command."
                    warnings=$((warnings + 1))
                    ;;
            esac
        else
            say "[warn] Could not determine the keyring backend."
            warnings=$((warnings + 1))
        fi
    fi

    if [ "$failures" -gt 0 ]; then
        say "Result: $failures failure(s), $warnings warning(s)"
        return 1
    fi
    say "Result: healthy ($warnings warning(s))"
    return 0
}

action_uninstall() {
    assert_safe_root
    if [ ! -d "$ROOT" ]; then
        say "The WSL environment is already absent."
        return 0
    fi
    rm -rf -- "$ROOT" || fail "Could not remove $ROOT."
    say "Removed the WSL environment: $ROOT"
    say "Credentials and session state under ~/.config/colab-cli were left untouched."
    return 0
}

action_run() {
    require_wsl2
    if [ ! -x "$TOOL_BIN" ]; then
        fail "The Google Colab CLI is not installed in this WSL distribution. Run 'colab --windows install' from PowerShell."
    fi
    exec "$TOOL_BIN" "$@"
}

ACTION="${1:-}"
if [ "$#" -gt 0 ]; then
    shift
fi

case "$ACTION" in
    install)
        action_install
        ;;
    update)
        action_update
        ;;
    doctor)
        action_doctor
        ;;
    uninstall)
        action_uninstall
        ;;
    run)
        action_run "$@"
        ;;
    *)
        fail "Usage: colab-win.sh <install|update|doctor|uninstall|run> [arguments]"
        ;;
esac
