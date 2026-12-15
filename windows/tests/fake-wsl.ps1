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
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)

$arguments = @($args)
$logPath = $env:COLAB_WIN_FAKE_LOG
if ($logPath) {
    $json = ConvertTo-Json -InputObject $arguments -Compress
    [System.IO.File]::AppendAllText($logPath, $json + "`n", [System.Text.Encoding]::UTF8)
}

$distros = @()
if ($env:COLAB_WIN_FAKE_DISTROS) {
    $parsed = ConvertFrom-Json $env:COLAB_WIN_FAKE_DISTROS
    foreach ($item in $parsed) {
        $distros += $item
    }
}
if ($distros.Count -eq 0 -and -not $env:COLAB_WIN_FAKE_DISTROS) {
    $distros = @([pscustomobject]@{ Name = "Ubuntu"; State = "Stopped"; Version = 2; IsDefault = $true })
}

function Write-RawUtf16([string]$Text) {
    $bytes = [System.Text.Encoding]::Unicode.GetBytes($Text)
    $stream = [Console]::OpenStandardOutput()
    $stream.Write($bytes, 0, $bytes.Length)
    $stream.Flush()
}

if ($arguments.Count -ge 1 -and ($arguments[0] -eq "--list" -or $arguments[0] -eq "-l")) {
    $mode = ""
    if ($arguments.Count -ge 2) {
        $mode = $arguments[1]
    }
    if ($mode -eq "--quiet" -or $mode -eq "-q") {
        $names = @($distros | ForEach-Object { $_.Name })
        [Console]::Out.Write((($names -join "`r`n") + "`r`n"))
        exit 0
    }
    $lines = @("  NAME            STATE           VERSION")
    foreach ($distro in $distros) {
        $prefix = "  "
        if ($distro.IsDefault) {
            $prefix = "* "
        }
        $state = "Stopped"
        if ($null -ne $distro.PSObject.Properties["State"]) {
            $state = [string]$distro.State
        }
        $version = 2
        if ($null -ne $distro.PSObject.Properties["Version"] -and $null -ne $distro.Version) {
            $version = $distro.Version
        }
        $lines += ("{0}{1}  {2}  {3}" -f $prefix, $distro.Name, $state, $version)
    }
    $text = ($lines -join "`r`n") + "`r`n"
    if ($env:COLAB_WIN_FAKE_UTF16 -eq "1") {
        Write-RawUtf16 $text
    } else {
        [Console]::Out.Write($text)
    }
    exit 0
}

if ($arguments.Count -ge 2 -and $arguments[0] -eq "-d") {
    $separator = [Array]::IndexOf($arguments, "--exec")
    if ($separator -lt 0) {
        $separator = [Array]::IndexOf($arguments, "--")
    }
    if ($separator -lt 0) {
        [Console]::Error.WriteLine("fake-wsl: missing --exec separator")
        exit 1
    }
    $command = @()
    if ($separator + 1 -lt $arguments.Count) {
        $command = @($arguments[($separator + 1)..($arguments.Count - 1)])
    }
    if ($command.Count -eq 0) {
        exit 0
    }
    if ($command[0] -eq "wslpath") {
        $path = [string]$command[$command.Count - 1]
        $mountRoot = ""
        if ($path -match '^([A-Za-z]):\\?$') {
            $mountRoot = "/mnt/" + $matches[1].ToLowerInvariant() + "/"
        } elseif ($path -match '^([A-Za-z]):\\(.*)$') {
            $mountRoot = "/mnt/" + $matches[1].ToLowerInvariant() + "/" + ($matches[2].Replace('\', '/'))
        } else {
            $mountRoot = $path
        }
        [Console]::Out.Write($mountRoot + "`n")
        exit 0
    }
    if ($command[0] -eq "uname") {
        [Console]::Out.Write("5.15.0-microsoft-standard-WSL2`n")
        exit 0
    }
    if ($command[0] -eq "env") {
        $bashIndex = [Array]::IndexOf($command, "bash")
        if ($bashIndex -lt 0) {
            exit 1
        }
        $command = @($command[$bashIndex..($command.Count - 1)])
    }
    if ($command[0] -eq "bash") {
        if ($command.Count -lt 3) {
            [Console]::Error.WriteLine("fake-wsl: missing action")
            exit 1
        }
        $action = [string]$command[2]
        $forwarded = @()
        if ($command.Count -gt 3) {
            $forwarded = @($command[3..($command.Count - 1)])
        }
        if ($action -eq "run") {
            if ($env:COLAB_WIN_FAKE_READ_STDIN -eq "1") {
                $line = [Console]::In.ReadLine()
                if ($null -ne $line) {
                    [Console]::Out.Write("STDIN:" + $line + "`n")
                }
            }
            if ($env:COLAB_WIN_FAKE_RUN_STDOUT) {
                [Console]::Out.Write($env:COLAB_WIN_FAKE_RUN_STDOUT)
            }
            if ($env:COLAB_WIN_FAKE_RUN_STDERR) {
                [Console]::Error.Write($env:COLAB_WIN_FAKE_RUN_STDERR)
            }
            $runExit = 0
            if ($env:COLAB_WIN_FAKE_RUN_EXIT) {
                $runExit = [int]$env:COLAB_WIN_FAKE_RUN_EXIT
            }
            if ($env:COLAB_WIN_FAKE_RUN_ARG_LOG) {
                $line = ConvertTo-Json -InputObject $forwarded -Compress
                [System.IO.File]::AppendAllText($env:COLAB_WIN_FAKE_RUN_ARG_LOG, $line + "`n", [System.Text.Encoding]::UTF8)
            }
            exit $runExit
        }
        if ($action -eq "install") {
            if ($env:COLAB_WIN_FAKE_INSTALL_EXIT) {
                exit [int]$env:COLAB_WIN_FAKE_INSTALL_EXIT
            }
            $state = $env:COLAB_WIN_FAKE_STATE
            if ($state -and (Test-Path -LiteralPath $state)) {
                [Console]::Out.Write("Google Colab CLI is already installed: fake 1.0.0`n")
                exit 0
            }
            if ($state) {
                Set-Content -LiteralPath $state -Value "installed"
            }
            [Console]::Out.Write("Installed fake google-colab-cli 1.0.0`n")
            exit 0
        }
        if ($action -eq "update") {
            if ($env:COLAB_WIN_FAKE_UPDATE_EXIT) {
                exit [int]$env:COLAB_WIN_FAKE_UPDATE_EXIT
            }
            [Console]::Out.Write("Installed fake google-colab-cli 1.1.0`n")
            exit 0
        }
        if ($action -eq "doctor") {
            $doctorOutput = "[ok] fake WSL doctor`n"
            if ($env:COLAB_WIN_FAKE_DOCTOR_OUTPUT) {
                $doctorOutput = $env:COLAB_WIN_FAKE_DOCTOR_OUTPUT
            }
            [Console]::Out.Write($doctorOutput)
            $doctorExit = 0
            if ($env:COLAB_WIN_FAKE_DOCTOR_EXIT) {
                $doctorExit = [int]$env:COLAB_WIN_FAKE_DOCTOR_EXIT
            }
            exit $doctorExit
        }
        if ($action -eq "uninstall") {
            if ($env:COLAB_WIN_FAKE_UNINSTALL_EXIT) {
                exit [int]$env:COLAB_WIN_FAKE_UNINSTALL_EXIT
            }
            if ($env:COLAB_WIN_FAKE_WSL_ROOT -and (Test-Path -LiteralPath $env:COLAB_WIN_FAKE_WSL_ROOT)) {
                Remove-Item -LiteralPath $env:COLAB_WIN_FAKE_WSL_ROOT -Recurse -Force
            }
            [Console]::Out.Write("Removed the fake WSL environment.`n")
            exit 0
        }
    }
}
exit 0
