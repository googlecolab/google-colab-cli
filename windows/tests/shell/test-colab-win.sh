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

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COLAB_WIN_SH="$SCRIPT_DIR/../../wsl/colab-win.sh"
WORK="$(mktemp -d)"
PASSED=0
FAILED=0
FAILURES=""

cleanup() {
    rm -rf "$WORK"
}
trap cleanup EXIT

pass() {
    PASSED=$((PASSED + 1))
    printf '  [pass] %s\n' "$1"
}

fail() {
    FAILED=$((FAILED + 1))
    FAILURES="$FAILURES
  - $1: $2"
    printf '  [FAIL] %s\n         %s\n' "$1" "$2"
}

assert_contains() {
    local text="$1" needle="$2" message="$3"
    case "$text" in
        *"$needle"*) pass "$message"; return 0 ;;
        *) fail "$message" "expected output to contain '$needle', got: $text"; return 1 ;;
    esac
}

assert_equals() {
    local expected="$1" actual="$2" message="$3"
    if [ "$expected" = "$actual" ]; then
        pass "$message"
        return 0
    fi
    fail "$message" "expected '$expected', got '$actual'"
    return 1
}

assert_file() {
    local path="$1" message="$2"
    if [ -f "$path" ]; then
        pass "$message"
        return 0
    fi
    fail "$message" "expected file '$path' to exist"
    return 1
}

write_fake_uv() {
    cat > "$WORK/fake-uv" <<'FAKE_UV'
#!/usr/bin/env bash
set -u
printf '%s\n' "$*" >> "${FAKE_UV_LOG:?}"
command="${1:-}"
if [ "$command" = "--version" ]; then
    printf 'uv 9.9.9-fake\n'
    exit 0
fi
if [ "$command" = "python" ]; then
    version="${3:-unknown}"
    mkdir -p "${UV_PYTHON_INSTALL_DIR:?}/$version"
    printf 'Installed Python %s\n' "$version"
    exit 0
fi
if [ "$command" = "tool" ]; then
    printf 'UV_TOOL_BIN_DIR=%s\nUV_PYTHON_BIN_DIR=%s\n' "${UV_TOOL_BIN_DIR:-unset}" "${UV_PYTHON_BIN_DIR:-unset}" >> "${FAKE_UV_ENV_LOG:-/dev/null}"
    if [ "${FAKE_UV_FAIL:-0}" = "1" ]; then
        printf 'fake uv tool install failure\n' >&2
        exit 1
    fi
    mkdir -p "${UV_TOOL_DIR:?}/google-colab-cli/bin"
    cat > "$UV_TOOL_DIR/google-colab-cli/bin/colab" <<'FAKE_COLAB'
#!/usr/bin/env bash
if [ "${1:-}" = "version" ]; then
    printf 'google-colab-cli 9.9.9\n'
    exit 0
fi
if [ "${FAKE_READ_STDIN:-0}" = "1" ]; then
    IFS= read -r line || true
    printf 'STDIN:%s\n' "$line"
fi
for argument in "$@"; do
    printf 'ARG:%s\n' "$argument"
done
exit "${FAKE_COLAB_EXIT:-0}"
FAKE_COLAB
    cat > "$UV_TOOL_DIR/google-colab-cli/bin/python" <<'FAKE_PYTHON'
#!/usr/bin/env bash
if [ "${1:-}" = "--version" ]; then
    printf 'Python 3.12.9\n'
    exit 0
fi
if [ "${1:-}" = "-c" ]; then
    printf 'keyring.backends.SecretService.Keyring\n'
    exit 0
fi
exit 0
FAKE_PYTHON
    chmod +x "$UV_TOOL_DIR/google-colab-cli/bin/colab" "$UV_TOOL_DIR/google-colab-cli/bin/python"
    printf 'Installed google-colab-cli 9.9.9\n'
    exit 0
fi
exit 0
FAKE_UV
    chmod +x "$WORK/fake-uv"
}

new_case() {
    CASE_DATA="$WORK/data-$$-$RANDOM"
    HOME_DIR="$WORK/home-$$-$RANDOM"
    mkdir -p "$HOME_DIR" "$CASE_DATA"
    export HOME="$HOME_DIR"
    export XDG_DATA_HOME="$CASE_DATA"
    export COLAB_WIN_UV="$WORK/fake-uv"
    export COLAB_WIN_SKIP_WSL2_CHECK=1
    export COLAB_WIN_PYTHON="3.12"
    export FAKE_UV_LOG="$WORK/uv.log"
    export FAKE_UV_ENV_LOG="$WORK/uv-env.log"
    export FAKE_UV_STATE="$WORK/uv.state"
    export FAKE_UV_FAIL=0
    export FAKE_COLAB_EXIT=0
    export FAKE_READ_STDIN=0
    : > "$FAKE_UV_LOG"
    : > "$FAKE_UV_ENV_LOG"
}

run_colab_win() {
    bash "$COLAB_WIN_SH" "$@"
}

ROOT_SUFFIX="colab-cli-win"
TOOL_SUFFIX="colab-cli-win/uv-tools/google-colab-cli/bin/colab"

write_fake_uv

printf '\nWSL install actions\n'

new_case
output="$(run_colab_win install 2>&1)"
code=$?
assert_equals "0" "$code" "install succeeds"
assert_file "$CASE_DATA/$TOOL_SUFFIX" "install creates the tool binary"
assert_contains "$output" "Using uv:" "install reuses the selected uv"
assert_contains "$output" "Installed google-colab-cli" "install reports the package"
assert_contains "$(cat "$FAKE_UV_ENV_LOG")" "UV_TOOL_BIN_DIR=$CASE_DATA/colab-cli-win/bin" "uv tool links stay inside the integration directory"
assert_contains "$(cat "$FAKE_UV_ENV_LOG")" "UV_PYTHON_BIN_DIR=$CASE_DATA/colab-cli-win/bin" "uv python links stay inside the integration directory"
assert_contains "$(run_colab_win install 2>&1)" "already installed" "second install is a no-op"

printf '\nWSL uv bootstrap\n'

new_case
mkdir -p "$WORK/fakebin"
cat > "$WORK/fake-installer.sh" <<'FAKE_INSTALLER'
printf '%s' "${UV_NO_MODIFY_PATH:-unset}" > "$UV_NO_MODIFY_PATH_LOG"
mkdir -p "$UV_INSTALL_DIR"
cp "$FAKE_UV_SOURCE" "$UV_INSTALL_DIR/uv"
chmod +x "$UV_INSTALL_DIR/uv"
FAKE_INSTALLER
cat > "$WORK/fakebin/curl" <<FAKE_CURL
#!/usr/bin/env bash
cat "$WORK/fake-installer.sh"
FAKE_CURL
chmod +x "$WORK/fakebin/curl"
output="$(unset COLAB_WIN_UV; PATH="$WORK/fakebin:/usr/bin:/bin" FAKE_UV_SOURCE="$WORK/fake-uv" UV_NO_MODIFY_PATH_LOG="$WORK/nomodify.log" run_colab_win install 2>&1)"
code=$?
assert_equals "0" "$code" "install bootstraps uv when none is available"
assert_file "$CASE_DATA/$TOOL_SUFFIX" "bootstrap installs the tool binary"
assert_equals "1" "$(cat "$WORK/nomodify.log" 2>/dev/null)" "bootstrap disables shell profile changes"
if grep -q "colab-cli-win" "$HOME/.profile" "$HOME/.bashrc" 2>/dev/null; then
    fail "bootstrap leaves shell profiles untouched" "a profile still references the integration directory"
else
    pass "bootstrap leaves shell profiles untouched"
fi

printf '\nWSL update actions\n'

new_case
output="$(run_colab_win update 2>&1)"
code=$?
assert_equals "0" "$code" "update succeeds without a previous install"
assert_file "$CASE_DATA/$TOOL_SUFFIX" "update installs the tool binary"
assert_contains "$output" "Upgrading" "update reports the upgrade"
output="$(run_colab_win update 2>&1)"
assert_contains "$output" "Installed google-colab-cli 9.9.9" "update reports the new version"

printf '\nWSL run forwarding\n'

new_case
output="$(run_colab_win install 2>&1)"
output="$(FAKE_COLAB_EXIT=42 run_colab_win run exec -f "/content/my file ü.py" --session "my session" 2>&1)"
code=$?
assert_equals "42" "$code" "run propagates the CLI exit code"
assert_contains "$output" "ARG:exec" "run forwards the subcommand"
assert_contains "$output" "ARG:-f" "run forwards options"
assert_contains "$output" "ARG:/content/my file ü.py" "run preserves spaces and Unicode"
assert_contains "$output" "ARG:my session" "run preserves option values with spaces"

new_case
run_colab_win install >/dev/null 2>&1
output="$(FAKE_READ_STDIN=1 run_colab_win run exec 2>&1 <<< "print(42)")"
assert_contains "$output" "STDIN:print(42)" "run forwards stdin"
assert_contains "$output" "ARG:exec" "piped run forwards arguments"

new_case
output="$(run_colab_win run exec 2>&1)"
code=$?
assert_equals "1" "$code" "run fails when the CLI is not installed"
assert_contains "$output" "not installed" "run explains how to install the CLI"

printf '\nWSL doctor\n'

new_case
output="$(run_colab_win doctor 2>&1)"
code=$?
assert_equals "1" "$code" "doctor fails before installation"
assert_contains "$output" "[fail] Google Colab CLI is not installed" "doctor reports the missing CLI"

new_case
run_colab_win install >/dev/null 2>&1
output="$(run_colab_win doctor 2>&1)"
code=$?
assert_contains "$output" "[ok] Google Colab CLI: google-colab-cli 9.9.9" "doctor reports the CLI version"
assert_contains "$output" "[ok] Python: Python 3.12.9" "doctor reports the Python version"
assert_contains "$output" "[ok] Keyring backend" "doctor reports the keyring backend"
if grep -qi 'microsoft-standard' /proc/sys/kernel/osrelease 2>/dev/null; then
    assert_equals "0" "$code" "doctor is healthy inside WSL 2"
else
    assert_equals "1" "$code" "doctor reports non-WSL environments"
    assert_contains "$output" "[fail] WSL 2 kernel" "doctor explains the WSL 2 requirement"
fi

printf '\nWSL uninstall\n'

new_case
run_colab_win install >/dev/null 2>&1
mkdir -p "$HOME/.config/colab-cli"
printf '{}\n' > "$HOME/.config/colab-cli/sessions.json"
output="$(run_colab_win uninstall 2>&1)"
code=$?
assert_equals "0" "$code" "uninstall succeeds"
assert_contains "$output" "Removed the WSL environment" "uninstall reports removal"
if [ -e "$CASE_DATA/$ROOT_SUFFIX" ]; then
    fail "uninstall removes the integration environment" "root still exists"
else
    pass "uninstall removes the integration environment"
fi
assert_file "$HOME/.config/colab-cli/sessions.json" "uninstall preserves CLI credentials and session state"

new_case
output="$(run_colab_win uninstall 2>&1)"
code=$?
assert_equals "0" "$code" "uninstall is idempotent"
assert_contains "$output" "already absent" "uninstall reports an absent environment"

CASE_DATA="/"
HOME="$WORK/home-safety-$$"
mkdir -p "$HOME"
output="$(HOME="$HOME" XDG_DATA_HOME="/" COLAB_WIN_UV="$WORK/fake-uv" COLAB_WIN_SKIP_WSL2_CHECK=1 bash "$COLAB_WIN_SH" uninstall 2>&1)"
code=$?
assert_equals "1" "$code" "uninstall refuses an unexpected root"
assert_contains "$output" "Refusing" "uninstall explains the unsafe path"

printf '\nWSL installation failures\n'

new_case
output="$(FAKE_UV_FAIL=1 run_colab_win install 2>&1)"
code=$?
assert_equals "1" "$code" "install fails when uv fails"
assert_contains "$output" "Could not install google-colab-cli" "install reports the failure"
output="$(run_colab_win install 2>&1)"
code=$?
assert_equals "0" "$code" "install can be retried after a failure"

printf '\nSpaces and Unicode in the integration path\n'

new_case
UNICODE_DATA="$WORK/données dir/with space"
mkdir -p "$UNICODE_DATA"
output="$(XDG_DATA_HOME="$UNICODE_DATA" run_colab_win install 2>&1)"
code=$?
assert_equals "0" "$code" "install works under a Unicode path"
assert_file "$UNICODE_DATA/$TOOL_SUFFIX" "tool installed under a Unicode path"
output="$(XDG_DATA_HOME="$UNICODE_DATA" run_colab_win run exec 2>&1)"
code=$?
assert_equals "0" "$code" "run works under a Unicode path"

printf '\n'
if [ "$FAILED" -eq 0 ]; then
    printf 'All %s shell tests passed.\n' "$PASSED"
    exit 0
fi
printf 'Failed %s of %s shell tests.\n%s\n' "$FAILED" "$((PASSED + FAILED))" "$FAILURES"
exit 1
