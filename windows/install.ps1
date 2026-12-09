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

[CmdletBinding()]
param(
    [string]$Distro,
    [switch]$SkipWslSetup,
    [switch]$NoPath
)

$ErrorActionPreference = "Stop"
Import-Module (Join-Path $PSScriptRoot "ColabWin.psm1") -Force

try {
    if ($Distro) {
        $selected = Set-ColabDistroSelection -Name $Distro
        Write-Host ("Selected WSL distribution: {0}" -f $selected.Name)
    }
    if (-not $SkipWslSetup) {
        $exitCode = 0
        Install-ColabEnvironment -Distro $Distro -ExitCode ([ref]$exitCode)
        if ($exitCode -ne 0) {
            [Console]::Error.WriteLine("[colab] The WSL setup failed with exit code $exitCode.")
            exit $exitCode
        }
    }
    $installedTo = Install-ColabShim -SourceDirectory $PSScriptRoot -NoPath:$NoPath
    Write-Host ("Installed the Windows integration files to: {0}" -f $installedTo)
    if ($NoPath -or $env:COLAB_WIN_NO_PATH -eq "1") {
        Write-Host "Skipped the user PATH update."
    } else {
        Write-Host "Added the integration directory to the user PATH."
    }
    Write-Host ""
    Write-Host "Setup complete. Open a new PowerShell window, then run:"
    Write-Host "  colab --windows doctor"
    Write-Host "  colab --help"
    Write-Host ""
    Write-Host "The first command that talks to Colab starts Google's OAuth flow."
    Write-Host "Credentials stay inside the WSL distribution."
    exit 0
} catch {
    [Console]::Error.WriteLine("[colab] Installation failed: " + $_.Exception.Message)
    exit 1
}
