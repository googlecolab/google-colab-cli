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

Import-Module (Join-Path $PSScriptRoot "ColabWin.psm1") -Force

$exitCode = 0
$pipelineInput = @($input)
try {
    Invoke-ColabEntry -Arguments @($args) -WorkingDirectory (Get-Location).Path -PipelineInput $pipelineInput -ExitCode ([ref]$exitCode)
} catch {
    [Console]::Error.WriteLine("[colab] " + $_.Exception.Message)
    $exitCode = 1
}
exit $exitCode
