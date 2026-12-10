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

Describe "Windows shim installation" {
    It "copies the shim and WSL helper into the integration directory" {
        $env:COLAB_WIN_HOME = New-TestDirectory
        $source = Split-Path -Parent $PSScriptRoot
        $installed = Install-ColabShim -SourceDirectory $source -NoPath
        Assert-Equal $env:COLAB_WIN_HOME $installed
        Assert-True (Test-Path -LiteralPath (Join-Path $installed "ColabWin.psm1"))
        Assert-True (Test-Path -LiteralPath (Join-Path $installed "colab.ps1"))
        Assert-True (Test-Path -LiteralPath (Join-Path $installed "colab.cmd"))
        Assert-True (Test-Path -LiteralPath (Join-Path $installed "wsl\colab-win.sh"))
    }

    It "is idempotent" {
        $env:COLAB_WIN_HOME = New-TestDirectory
        $source = Split-Path -Parent $PSScriptRoot
        $first = Install-ColabShim -SourceDirectory $source -NoPath
        Set-Content -LiteralPath (Join-Path $first "marker.txt") -Value "keep"
        $second = Install-ColabShim -SourceDirectory $source -NoPath
        Assert-Equal $first $second
        Assert-True (Test-Path -LiteralPath (Join-Path $first "marker.txt"))
    }

    It "does not change the user PATH when COLAB_WIN_NO_PATH is set" {
        $env:COLAB_WIN_HOME = New-TestDirectory
        $env:COLAB_WIN_NO_PATH = "1"
        $source = Split-Path -Parent $PSScriptRoot
        $null = Install-ColabShim -SourceDirectory $source
        Assert-False (Test-ColabOnPath)
    }
}

Describe "Environment lifecycle actions" {
    It "forwards install to WSL and is idempotent" {
        $fake = New-FakeWsl
        $env:COLAB_WIN_HOME = New-TestDirectory
        $env:COLAB_WIN_FAKE_STATE = Join-Path $fake.Directory "installed.state"
        Assert-Equal 0 (Invoke-TestWindowsCommand @("install"))
        Assert-True (Test-Path -LiteralPath $env:COLAB_WIN_FAKE_STATE)
        Assert-Equal 0 (Invoke-TestWindowsCommand @("install"))
        $actions = @(Get-FakeActionCalls $fake.LogPath)
        Assert-Equal 2 $actions.Count
        Assert-Equal "install" $actions[0][2]
        Assert-Equal "install" $actions[1][2]
    }

    It "propagates installation failures" {
        $fake = New-FakeWsl
        $env:COLAB_WIN_HOME = New-TestDirectory
        $env:COLAB_WIN_FAKE_INSTALL_EXIT = "1"
        Assert-Equal 1 (Invoke-TestWindowsCommand @("install"))
    }

    It "forwards update to WSL" {
        $fake = New-FakeWsl
        $env:COLAB_WIN_HOME = New-TestDirectory
        Assert-Equal 0 (Invoke-TestWindowsCommand @("update"))
        $actions = @(Get-FakeActionCalls $fake.LogPath)
        Assert-Equal 1 $actions.Count
        Assert-Equal "update" $actions[0][2]
    }

    It "propagates update failures" {
        $fake = New-FakeWsl
        $env:COLAB_WIN_HOME = New-TestDirectory
        $env:COLAB_WIN_FAKE_UPDATE_EXIT = "1"
        Assert-Equal 1 (Invoke-TestWindowsCommand @("update"))
    }

    It "passes the Python and package overrides to the WSL installer" {
        $fake = New-FakeWsl
        $previousPython = $env:COLAB_WIN_PYTHON
        $previousSpec = $env:COLAB_WIN_PACKAGE_SPEC
        try {
            $env:COLAB_WIN_HOME = New-TestDirectory
            $env:COLAB_WIN_PYTHON = "3.13"
            $env:COLAB_WIN_PACKAGE_SPEC = "google-colab-cli==0.8.1"
            Assert-Equal 0 (Invoke-TestWindowsCommand @("install"))
            $calls = @(Get-FakeCalls $fake.LogPath)
            $installCall = $null
            foreach ($call in $calls) {
                if ($call -contains "install") {
                    $installCall = $call
                }
            }
            Assert-True ($null -ne $installCall)
            Assert-True ($installCall -contains "COLAB_WIN_PYTHON=3.13")
            Assert-True ($installCall -contains "COLAB_WIN_PACKAGE_SPEC=google-colab-cli==0.8.1")
            Assert-True ($installCall -contains "env")
        } finally {
            $env:COLAB_WIN_PYTHON = $previousPython
            $env:COLAB_WIN_PACKAGE_SPEC = $previousSpec
        }
    }

    It "uses an explicit distribution even when COLAB_WSL_DISTRO differs" {
        $fake = New-FakeWsl -Distros @(
            [pscustomobject]@{ Name = "Ubuntu"; State = "Stopped"; Version = 2; IsDefault = $true },
            [pscustomobject]@{ Name = "Debian"; State = "Stopped"; Version = 2; IsDefault = $false }
        )
        $env:COLAB_WIN_HOME = New-TestDirectory
        $env:COLAB_WSL_DISTRO = "Debian"
        $code = 0
        Install-ColabEnvironment -Distro "Ubuntu" -ExitCode ([ref]$code)
        Assert-Equal 0 $code
        $installCall = $null
        foreach ($call in (Get-FakeCalls $fake.LogPath)) {
            if ($call -contains "install") {
                $installCall = $call
            }
        }
        Assert-True ($null -ne $installCall)
        Assert-Equal "Ubuntu" $installCall[1]
    }
}

Describe "Uninstallation" {
    It "removes only the Windows integration directory when WSL cleanup is skipped" {
        $env:COLAB_WIN_HOME = New-TestDirectory
        $source = Split-Path -Parent $PSScriptRoot
        $installed = Install-ColabShim -SourceDirectory $source -NoPath
        $outside = New-TestDirectory
        $credentialFile = Join-Path $outside "sessions.json"
        Set-Content -LiteralPath $credentialFile -Value "{}"
        $code = 0
        Uninstall-ColabIntegration -SkipWsl -ExitCode ([ref]$code) | Out-Null
        Assert-Equal 0 $code
        Assert-False (Test-Path -LiteralPath $installed)
        Assert-True (Test-Path -LiteralPath $credentialFile)
    }

    It "requests WSL environment removal and leaves credentials alone" {
        $fake = New-FakeWsl
        $env:COLAB_WIN_HOME = New-TestDirectory
        $source = Split-Path -Parent $PSScriptRoot
        $installed = Install-ColabShim -SourceDirectory $source -NoPath
        $fakeWslRoot = New-TestDirectory
        Set-Content -LiteralPath (Join-Path $fakeWslRoot "tool") -Value "x"
        $env:COLAB_WIN_FAKE_WSL_ROOT = $fakeWslRoot
        $credentials = New-TestDirectory
        $credentialFile = Join-Path $credentials "token"
        Set-Content -LiteralPath $credentialFile -Value "secret"
        $code = 0
        Uninstall-ColabIntegration -ExitCode ([ref]$code) | Out-Null
        Assert-Equal 0 $code
        Assert-False (Test-Path -LiteralPath $installed)
        Assert-False (Test-Path -LiteralPath $fakeWslRoot)
        Assert-True (Test-Path -LiteralPath $credentialFile)
        $actions = @(Get-FakeActionCalls $fake.LogPath)
        Assert-Equal "uninstall" $actions[0][2]
    }

    It "keeps the Windows launcher when WSL cleanup fails" {
        $fake = New-FakeWsl
        $env:COLAB_WIN_HOME = New-TestDirectory
        $source = Split-Path -Parent $PSScriptRoot
        $installed = Install-ColabShim -SourceDirectory $source -NoPath
        $env:COLAB_WIN_FAKE_UNINSTALL_EXIT = "1"
        $code = 0
        Uninstall-ColabIntegration -ExitCode ([ref]$code) | Out-Null
        Assert-Equal 1 $code
        Assert-True (Test-Path -LiteralPath (Join-Path $installed "colab.cmd"))
        Assert-True (Test-Path -LiteralPath (Join-Path $installed "ColabWin.psm1"))
    }

    It "keeps the Windows launcher when the distribution cannot be resolved" {
        $fake = New-FakeWsl
        $env:COLAB_WIN_HOME = New-TestDirectory
        $source = Split-Path -Parent $PSScriptRoot
        $installed = Install-ColabShim -SourceDirectory $source -NoPath
        $env:COLAB_WSL_DISTRO = "Fedora"
        $code = 0
        Uninstall-ColabIntegration -ExitCode ([ref]$code) | Out-Null
        Assert-Equal 1 $code
        Assert-True (Test-Path -LiteralPath (Join-Path $installed "colab.cmd"))
    }

    It "removes only integration-owned files from a shared directory" {
        $env:COLAB_WIN_HOME = New-TestDirectory
        $source = Split-Path -Parent $PSScriptRoot
        $installed = Install-ColabShim -SourceDirectory $source -NoPath
        $keep = Join-Path $installed "keep.txt"
        Set-Content -LiteralPath $keep -Value "user data"
        $code = 0
        Uninstall-ColabIntegration -SkipWsl -ExitCode ([ref]$code) | Out-Null
        Assert-Equal 0 $code
        Assert-True (Test-Path -LiteralPath $keep)
        Assert-False (Test-Path -LiteralPath (Join-Path $installed "colab.cmd"))
        Assert-True (Test-Path -LiteralPath $installed)
    }

    It "fails when an integration-owned file cannot be removed" {
        $fake = New-FakeWsl
        $env:COLAB_WIN_HOME = New-TestDirectory
        $source = Split-Path -Parent $PSScriptRoot
        $installed = Install-ColabShim -SourceDirectory $source -NoPath
        $locked = Join-Path $installed "colab.cmd"
        $stream = [System.IO.File]::Open($locked, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::None)
        try {
            $code = 0
            Uninstall-ColabIntegration -SkipWsl -ExitCode ([ref]$code) | Out-Null
            Assert-Equal 1 $code
            Assert-True (Test-Path -LiteralPath $locked)
        } finally {
            $stream.Dispose()
        }
    }
}

Describe "Doctor" {
    It "reports a healthy environment" {
        $fake = New-FakeWsl
        $env:COLAB_WIN_HOME = New-TestDirectory
        $source = Split-Path -Parent $PSScriptRoot
        $null = Install-ColabShim -SourceDirectory $source -NoPath
        $output = (& { Get-ColabDoctor }) 6>&1 | Out-String
        Assert-Match -Pattern "Selected distribution: Ubuntu" -Text $output
        Assert-Match -Pattern "fake WSL doctor" -Text $output
        Assert-Match -Pattern "Result: healthy" -Text $output
    }

    It "returns a failure when the WSL side reports a problem" {
        $fake = New-FakeWsl
        $env:COLAB_WIN_HOME = New-TestDirectory
        $source = Split-Path -Parent $PSScriptRoot
        $null = Install-ColabShim -SourceDirectory $source -NoPath
        $env:COLAB_WIN_FAKE_DOCTOR_EXIT = "1"
        $env:COLAB_WIN_FAKE_DOCTOR_OUTPUT = "[fail] fake problem`n"
        $code = & { Get-ColabDoctor } 6>&1
        Assert-True ($code -contains 1)
    }

    It "reports missing distributions as a failure" {
        $fake = New-FakeWsl
        $env:COLAB_WIN_FAKE_DISTROS = "[]"
        $env:COLAB_WIN_HOME = New-TestDirectory
        $output = (& { Get-ColabDoctor }) 6>&1 | Out-String
        Assert-Match -Pattern "\[fail\] WSL distributions" -Text $output
    }

    It "reports an unreadable settings file as a failure" {
        $fake = New-FakeWsl
        $env:COLAB_WIN_HOME = New-TestDirectory
        $source = Split-Path -Parent $PSScriptRoot
        $null = Install-ColabShim -SourceDirectory $source -NoPath
        Set-Content -LiteralPath (Join-Path $env:COLAB_WIN_HOME "settings.json") -Value "{ not json"
        $code = & { Get-ColabDoctor } 6>&1
        Assert-True ($code -contains 1)
    }
}

Describe "Command forwarding" {
    It "forwards a simple command and working directory to WSL" {
        $fake = New-FakeWsl
        $env:COLAB_WIN_FAKE_RUN_ARG_LOG = Join-Path $fake.Directory "run-args.log"
        $code = Invoke-TestEntry -Arguments @("sessions") -WorkingDirectory "C:\work"
        Assert-Equal 0 $code
        $calls = @(Get-FakeCalls $fake.LogPath)
        $runCall = $calls[$calls.Count - 1]
        Assert-Equal "Ubuntu" $runCall[1]
        Assert-Equal "--cd" $runCall[2]
        Assert-Equal "C:\work" $runCall[3]
        Assert-True ($runCall -contains "sessions")
    }

    It "propagates the exit code from the CLI" {
        $fake = New-FakeWsl
        $env:COLAB_WIN_FAKE_RUN_EXIT = "42"
        Assert-Equal 42 (Invoke-TestEntry -Arguments @("sessions") -WorkingDirectory "C:\work")
    }

    It "forwards CLI stderr without aborting the command" {
        $fake = New-FakeWsl
        $env:COLAB_WIN_HOME = New-TestDirectory
        $env:COLAB_WIN_FAKE_RUN_STDERR = "warning: fake notice`n"
        $result = Invoke-ChildEntry -Arguments @("version")
        Assert-Equal 0 $result.ExitCode
        Assert-Match -Pattern "warning: fake notice" -Text ($result.Output + $result.Error)
    }

    It "forwards PowerShell pipeline input to the CLI stdin" {
        $fake = New-FakeWsl
        $env:COLAB_WIN_HOME = New-TestDirectory
        $env:COLAB_WIN_FAKE_READ_STDIN = "1"
        $result = Invoke-ChildEntry -Arguments @("exec") -PipelineInput @("print(42)")
        Assert-Equal 0 $result.ExitCode
        Assert-Match -Pattern "STDIN:print\(42\)" -Text $result.Output
    }

    It "forwards redirected stdin when there is no PowerShell pipeline" {
        $fake = New-FakeWsl
        $env:COLAB_WIN_HOME = New-TestDirectory
        $env:COLAB_WIN_FAKE_READ_STDIN = "1"
        $result = Invoke-ChildEntry -Arguments @("exec") -StandardInputText "print(7)`n"
        Assert-Equal 0 $result.ExitCode
        Assert-Match -Pattern "STDIN:print\(7\)" -Text $result.Output
    }

    It "preserves quotes, dollar signs, and trailing backslashes" {
        $fake = New-FakeWsl
        $env:COLAB_WIN_HOME = New-TestDirectory
        $env:COLAB_WIN_FAKE_RUN_ARG_LOG = Join-Path $fake.Directory "run-args.log"
        $code = Invoke-TestEntry -Arguments @("exec", 'a"b', 'price$USD', 'C:\path with space\')
        Assert-Equal 0 $code
        $lines = @(Read-Utf8Lines $env:COLAB_WIN_FAKE_RUN_ARG_LOG)
        $forwarded = ConvertFrom-FakeJsonArray $lines[$lines.Count - 1]
        Assert-SequenceEqual @('exec', 'a"b', 'price$USD', 'C:\path with space\') $forwarded
    }

    It "forwards a bare command with no arguments" {
        $fake = New-FakeWsl
        $env:COLAB_WIN_HOME = New-TestDirectory
        $code = Invoke-TestEntry -Arguments @()
        Assert-Equal 0 $code
        $calls = @(Get-FakeCalls $fake.LogPath)
        Assert-True ($calls.Count -gt 0)
    }

    It "returns CLI output to a PowerShell pipeline consumer" {
        $fake = New-FakeWsl
        $env:COLAB_WIN_HOME = New-TestDirectory
        $env:COLAB_WIN_FAKE_RUN_STDOUT = "colab 9.9.9`n"
        $output = Invoke-ColabEntry -Arguments @("version") -WorkingDirectory "C:\work"
        Assert-Match -Pattern "colab 9\.9\.9" -Text ($output | Out-String)
    }

    It "captures output from the serializer path too" {
        $fake = New-FakeWsl
        $env:COLAB_WIN_HOME = New-TestDirectory
        $env:COLAB_WIN_FAKE_RUN_STDOUT = "fallback 8.8.8`n"
        $output = Invoke-ColabEntry -Arguments @("exec", 'a"b') -WorkingDirectory "C:\work"
        Assert-Match -Pattern "fallback 8\.8\.8" -Text ($output | Out-String)
    }

    It "translates exec file paths with spaces and Unicode" {
        $fake = New-FakeWsl
        $env:COLAB_WIN_FAKE_RUN_ARG_LOG = Join-Path $fake.Directory "run-args.log"
        $code = Invoke-TestEntry -Arguments @("exec", "-f", "C:\work\my dir\ü.py") -WorkingDirectory "C:\work"
        Assert-Equal 0 $code
        $lines = @(Read-Utf8Lines $env:COLAB_WIN_FAKE_RUN_ARG_LOG)
        $forwarded = ConvertFrom-FakeJsonArray $lines[$lines.Count - 1]
        Assert-SequenceEqual @("exec", "-f", "/mnt/c/work/my dir/ü.py") $forwarded
    }

    It "translates upload, download, and run paths end to end" {
        $fake = New-FakeWsl
        $env:COLAB_WIN_FAKE_RUN_ARG_LOG = Join-Path $fake.Directory "run-args.log"
        $null = Invoke-TestEntry -Arguments @("upload", ".\input ü.csv", "/content/input.csv") -WorkingDirectory "C:\work"
        $null = Invoke-TestEntry -Arguments @("download", "/content/out.bin", ".\results\out.bin") -WorkingDirectory "C:\work"
        $null = Invoke-TestEntry -Arguments @("run", ".\train.py", "--lr", "0.1") -WorkingDirectory "C:\work"
        $lines = @(Read-Utf8Lines $env:COLAB_WIN_FAKE_RUN_ARG_LOG)
        Assert-Equal 3 $lines.Count
        $upload = ConvertFrom-FakeJsonArray $lines[0]
        $download = ConvertFrom-FakeJsonArray $lines[1]
        $run = ConvertFrom-FakeJsonArray $lines[2]
        Assert-SequenceEqual @("upload", "/mnt/c/work/input ü.csv", "/content/input.csv") $upload
        Assert-SequenceEqual @("download", "/content/out.bin", "/mnt/c/work/results/out.bin") $download
        Assert-SequenceEqual @("run", "/mnt/c/work/train.py", "--lr", "0.1") $run
    }

    It "rejects UNC working directories before invoking WSL" {
        $fake = New-FakeWsl
        Assert-Throws -Pattern "UNC" -Body {
            Invoke-ColabEntry -Arguments @("sessions") -WorkingDirectory "\\server\share"
        }
        Assert-Equal 0 (@(Get-FakeCalls $fake.LogPath)).Count
    }

    It "reports a missing wsl.exe" {
        $env:COLAB_WIN_WSL = Join-Path (New-TestDirectory) "missing-wsl.exe"
        Assert-Throws -Pattern "not found|not available" -Body {
            Invoke-ColabEntry -Arguments @("sessions") -WorkingDirectory "C:\work"
        }
    }

    It "returns a usage error for unknown --windows commands" {
        Assert-Equal 2 (Invoke-TestWindowsCommand @("bogus"))
    }
}

Describe "cmd.exe wrapper" {
    It "propagates exit codes and arguments through colab.cmd" {
        $fake = New-FakeWsl
        $env:COLAB_WIN_FAKE_RUN_EXIT = "37"
        $env:COLAB_WIN_FAKE_RUN_ARG_LOG = Join-Path $fake.Directory "wrapper-args.log"
        $command = Join-Path (Split-Path -Parent $PSScriptRoot) "colab.cmd"
        & cmd.exe /c "`"$command`" exec -f `"C:\My Files\ü.py`"" | Out-Null
        Assert-Equal 37 $LASTEXITCODE
        $lines = @(Read-Utf8Lines $env:COLAB_WIN_FAKE_RUN_ARG_LOG)
        $forwarded = ConvertFrom-FakeJsonArray $lines[$lines.Count - 1]
        Assert-SequenceEqual @("exec", "-f", "/mnt/c/My Files/ü.py") $forwarded
    }
}
