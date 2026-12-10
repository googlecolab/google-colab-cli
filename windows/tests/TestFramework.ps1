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

$script:Passed = 0
$script:Failed = 0
$script:Failures = @()
$script:CurrentGroup = ""

function Describe {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Name,
        [Parameter(Mandatory = $true)]
        [scriptblock]$Body
    )
    $script:CurrentGroup = $Name
    Write-Host ""
    Write-Host $Name
    & $Body
}

function Clear-TestEnvironment {
    $names = @(
        "COLAB_WIN_HOME",
        "COLAB_WSL_DISTRO",
        "COLAB_WIN_WSL",
        "COLAB_WIN_NO_PATH",
        "COLAB_WIN_FAKE_DISTROS",
        "COLAB_WIN_FAKE_DEFAULT",
        "COLAB_WIN_FAKE_LOG",
        "COLAB_WIN_FAKE_RUN_LOG",
        "COLAB_WIN_FAKE_RUN_ARG_LOG",
        "COLAB_WIN_FAKE_RUN_EXIT",
        "COLAB_WIN_FAKE_RUN_STDOUT",
        "COLAB_WIN_FAKE_RUN_STDERR",
        "COLAB_WIN_FAKE_STATE",
        "COLAB_WIN_FAKE_INSTALL_EXIT",
        "COLAB_WIN_FAKE_UPDATE_EXIT",
        "COLAB_WIN_FAKE_DOCTOR_EXIT",
        "COLAB_WIN_FAKE_DOCTOR_OUTPUT",
        "COLAB_WIN_FAKE_UTF16",
        "COLAB_WIN_FAKE_WSL_ROOT",
        "COLAB_WIN_FAKE_READ_STDIN",
        "COLAB_WIN_FAKE_UNINSTALL_EXIT",
        "COLAB_WIN_PYTHON",
        "COLAB_WIN_PACKAGE_SPEC"
    )
    foreach ($name in $names) {
        Remove-Item -LiteralPath ("Env:" + $name) -ErrorAction SilentlyContinue
    }
    $module = Get-Module -Name ColabWin
    if ($null -ne $module) {
        & $module { $script:MountRootCache.Clear() }
    }
}

function It {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Name,
        [Parameter(Mandatory = $true)]
        [scriptblock]$Body
    )
    try {
        & $Body
        $script:Passed++
        Write-Host ("  [pass] " + $Name)
    } catch {
        $script:Failed++
        $script:Failures += ($script:CurrentGroup + " / " + $Name + ": " + $_.Exception.Message)
        Write-Host ("  [FAIL] " + $Name)
        Write-Host ("         " + $_.Exception.Message)
    } finally {
        Clear-TestEnvironment
    }
}

function Assert-Equal {
    param(
        $Expected,
        $Actual,
        [string]$Message = ""
    )
    if ($Expected -cne $Actual) {
        throw ("Expected '" + $Expected + "' but got '" + $Actual + "'. " + $Message)
    }
}

function Assert-True {
    param(
        [bool]$Condition,
        [string]$Message = ""
    )
    if (-not $Condition) {
        throw ("Expected true. " + $Message)
    }
}

function Assert-False {
    param(
        [bool]$Condition,
        [string]$Message = ""
    )
    if ($Condition) {
        throw ("Expected false. " + $Message)
    }
}

function Assert-Match {
    param(
        [string]$Pattern,
        [string]$Text,
        [string]$Message = ""
    )
    if ($Text -notmatch $Pattern) {
        throw ("Expected text to match '" + $Pattern + "' but got '" + $Text + "'. " + $Message)
    }
}

function Assert-SequenceEqual {
    param(
        [string[]]$Expected,
        [string[]]$Actual,
        [string]$Message = ""
    )
    if ($Expected.Count -ne $Actual.Count) {
        throw ("Expected " + $Expected.Count + " items but got " + $Actual.Count + ". Expected: " + ($Expected -join ", ") + " Actual: " + ($Actual -join ", ") + ". " + $Message)
    }
    for ($index = 0; $index -lt $Expected.Count; $index++) {
        if ($Expected[$index] -cne $Actual[$index]) {
            throw ("Item " + $index + " differs. Expected '" + $Expected[$index] + "' but got '" + $Actual[$index] + "'. " + $Message)
        }
    }
}

function Assert-Throws {
    param(
        [Parameter(Mandatory = $true)]
        [scriptblock]$Body,
        [string]$Pattern = "",
        [string]$Message = ""
    )
    $thrown = $false
    try {
        & $Body | Out-Null
    } catch {
        $thrown = $true
        if ($Pattern) {
            Assert-Match -Pattern $Pattern -Text $_.Exception.Message -Message $Message
        }
    }
    if (-not $thrown) {
        throw ("Expected an exception. " + $Message)
    }
}

function Complete-TestRun {
    Write-Host ""
    if ($script:Failed -eq 0) {
        Write-Host ("All " + $script:Passed + " tests passed.")
        exit 0
    }
    Write-Host ("Failed " + $script:Failed + " of " + ($script:Passed + $script:Failed) + " tests.")
    foreach ($failure in $script:Failures) {
        Write-Host ("  - " + $failure)
    }
    exit 1
}
