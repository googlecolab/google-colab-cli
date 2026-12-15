#!/bin/bash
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

# Integration Test: `colab upload -r`
# Uploads a directory tree twice (the second run hits existing directories)
# and verifies the nested file and the empty directory arrive on the VM.
# Global flags can be passed via COLAB_FLAGS, e.g. COLAB_FLAGS=--auth=adc.

COLAB="colab ${COLAB_FLAGS:-}"
SESSION_NAME="repro-upload-r-$(date +%s)"
TREE=$(mktemp -d)

cleanup() {
    echo "[*] Cleaning up..."
    $COLAB stop -s "$SESSION_NAME" || true
    rm -rf "$TREE"
}
trap cleanup EXIT

mkdir -p "$TREE/sub/empty"
echo "top" > "$TREE/a.txt"
echo "nested" > "$TREE/sub/b.txt"

echo "[*] Starting session..."
$COLAB new -s "$SESSION_NAME"

echo "[*] Uploading the tree twice..."
$COLAB upload -s "$SESSION_NAME" -r "$TREE" content/tree || exit 1
$COLAB upload -s "$SESSION_NAME" -r "$TREE" content/tree || exit 1

OUTPUT=$(echo '!cd /content/tree && find . | sort && cat a.txt sub/b.txt' | $COLAB exec -s "$SESSION_NAME" 2>&1)
EXPECTED=".
./a.txt
./sub
./sub/b.txt
./sub/empty
top
nested"

echo "[*] Result:"
echo "$OUTPUT"

if [[ "$OUTPUT" == *"$EXPECTED"* ]]; then
    echo "[SUCCESS] Recursive upload verified."
else
    echo "[FAILURE] Remote tree does not match the local tree."
    exit 1
fi
