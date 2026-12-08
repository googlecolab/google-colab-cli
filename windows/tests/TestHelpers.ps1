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

$script:TestDirectories = @()

function New-TestDirectory {
    $path = Join-Path ([System.IO.Path]::GetTempPath()) ("colab-win-test-" + [guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Path $path -Force | Out-Null
    $script:TestDirectories += $path
    return $path
}

function Remove-TestDirectories {
    foreach ($directory in $script:TestDirectories) {
        if (Test-Path -LiteralPath $directory) {
            Remove-Item -LiteralPath $directory -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
    $script:TestDirectories = @()
}

function New-FakeWsl {
    param(
        [object[]]$Distros,
        [switch]$Utf16
    )
    if ($null -eq $Distros -or $Distros.Count -eq 0) {
        $Distros = @([pscustomobject]@{ Name = "Ubuntu"; State = "Stopped"; Version = 2; IsDefault = $true })
    }
    $directory = New-TestDirectory
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot "fake-wsl.ps1") -Destination (Join-Path $directory "fake-wsl.ps1")
    $commandPath = Join-Path $directory "fake-wsl.cmd"
    $content = "@echo off`r`npowershell.exe -NoProfile -ExecutionPolicy Bypass -File `"%~dp0fake-wsl.ps1`" %*`r`nexit /b %ERRORLEVEL%`r`n"
    Set-Content -LiteralPath $commandPath -Value $content -Encoding ASCII
    $logPath = Join-Path $directory "calls.log"
    $env:COLAB_WIN_WSL = $commandPath
    $env:COLAB_WIN_FAKE_LOG = $logPath
    $env:COLAB_WIN_FAKE_DISTROS = ConvertTo-Json -InputObject @($Distros) -Compress -Depth 4
    if ($Utf16) {
        $env:COLAB_WIN_FAKE_UTF16 = "1"
    }
    return [pscustomobject]@{
        Directory = $directory
        Command   = $commandPath
        LogPath   = $logPath
    }
}

function Get-FakeCalls {
    param(
        [Parameter(Mandatory = $true)]
        [string]$LogPath
    )
    $calls = @()
    if (-not (Test-Path -LiteralPath $LogPath)) {
        return $calls
    }
    foreach ($line in [System.IO.File]::ReadAllLines($LogPath, [System.Text.Encoding]::UTF8)) {
        if ([string]::IsNullOrWhiteSpace($line)) {
            continue
        }
        $parsed = ConvertFrom-Json -InputObject $line
        $calls += ,@($parsed)
    }
    return $calls
}

function Get-FakeActionCalls {
    param(
        [Parameter(Mandatory = $true)]
        [string]$LogPath
    )
    $actions = @()
    foreach ($call in (Get-FakeCalls -LogPath $LogPath)) {
        $bashIndex = [Array]::IndexOf($call, "bash")
        if ($bashIndex -ge 0 -and $bashIndex + 2 -lt $call.Count) {
            $actions += ,@($call[$bashIndex..($call.Count - 1)])
        }
    }
    return $actions
}

function Get-ForwardedRunArguments {
    param(
        [Parameter(Mandatory = $true)]
        [string]$LogPath
    )
    $runs = @()
    foreach ($call in (Get-FakeCalls -LogPath $LogPath)) {
        $runIndex = [Array]::IndexOf($call, "run")
        if ($runIndex -ge 0) {
            $runs += ,@($call[$runIndex..($call.Count - 1)])
        }
    }
    return $runs
}

function ConvertFrom-FakeJsonArray {
    param([string]$Text)
    if ([string]::IsNullOrWhiteSpace($Text)) {
        return @()
    }
    $parsed = ConvertFrom-Json -InputObject $Text
    return @($parsed)
}

function Read-Utf8Lines {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Path
    )
    if (-not (Test-Path -LiteralPath $Path)) {
        return @()
    }
    return @([System.IO.File]::ReadAllLines($Path, [System.Text.Encoding]::UTF8))
}

function Invoke-TestEntry {
    param(
        [string[]]$Arguments,
        [string]$WorkingDirectory = "C:\work",
        [object[]]$PipelineInput = @()
    )
    $exitCode = 0
    Invoke-ColabEntry -Arguments $Arguments -WorkingDirectory $WorkingDirectory -PipelineInput $PipelineInput -ExitCode ([ref]$exitCode) | Out-Null
    return $exitCode
}

function Invoke-TestWindowsCommand {
    param([string[]]$Arguments)
    $exitCode = 0
    Invoke-WindowsCommand -Arguments $Arguments -ExitCode ([ref]$exitCode) | Out-Null
    return $exitCode
}

function Invoke-ChildEntry {
    param(
        [string[]]$Arguments = @(),
        [object[]]$PipelineInput = @(),
        [AllowNull()]
        [string]$StandardInputText
    )
    $entry = Join-Path (Split-Path -Parent $PSScriptRoot) "colab.ps1"
    $startInfo = New-Object System.Diagnostics.ProcessStartInfo
    $startInfo.FileName = (Get-Process -Id $PID).Path
    $startInfo.UseShellExecute = $false
    $startInfo.RedirectStandardOutput = $true
    $startInfo.RedirectStandardError = $true
    $startInfo.RedirectStandardInput = $true
    $target = $entry
    if ($null -ne $PipelineInput -and $PipelineInput.Count -gt 0) {
        $runner = Join-Path (New-TestDirectory) "runner.ps1"
        $items = @($PipelineInput | ForEach-Object { "'" + ([string]$_).Replace("'", "''") + "'" })
        $array = "@(" + ($items -join ", ") + ")"
        $content = @(
            "`$ErrorActionPreference = 'Stop'",
            ($array + " | & '" + $entry.Replace("'", "''") + "' @args")
        ) -join "`r`n"
        Set-Content -LiteralPath $runner -Value $content -Encoding UTF8
        $target = $runner
    }
    $startInfo.Arguments = "-NoProfile -ExecutionPolicy Bypass -File " + (ConvertTo-NativeArgument $target)
    if ($Arguments.Count -gt 0) {
        $startInfo.Arguments += " " + (Join-NativeArguments $Arguments)
    }
    $process = [System.Diagnostics.Process]::Start($startInfo)
    try {
        if (-not [string]::IsNullOrEmpty($StandardInputText)) {
            $process.StandardInput.Write($StandardInputText)
        }
        $process.StandardInput.Close()
        $output = $process.StandardOutput.ReadToEnd()
        $errorText = $process.StandardError.ReadToEnd()
        $process.WaitForExit()
        return [pscustomobject]@{
            ExitCode = $process.ExitCode
            Output   = $output
            Error    = $errorText
        }
    } finally {
        $process.Dispose()
    }
}
