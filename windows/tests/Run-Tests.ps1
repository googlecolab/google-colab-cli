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

$ErrorActionPreference = "Stop"
$modulePath = Join-Path (Split-Path -Parent $PSScriptRoot) "ColabWin.psm1"
Import-Module $modulePath -Force

. (Join-Path $PSScriptRoot "TestFramework.ps1")
. (Join-Path $PSScriptRoot "TestHelpers.ps1")

try {
    . (Join-Path $PSScriptRoot "PathTests.ps1")
    . (Join-Path $PSScriptRoot "DistroTests.ps1")
    . (Join-Path $PSScriptRoot "LifecycleTests.ps1")
    Complete-TestRun
} finally {
    Remove-TestDirectories
}
