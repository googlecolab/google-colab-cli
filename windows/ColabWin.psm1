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

Set-StrictMode -Version 2.0
$ErrorActionPreference = "Stop"

$script:IntegrationVersion = "0.1.0"
$script:IntegrationDirectoryName = "colab-cli-win"
$script:WslScriptName = "colab-win.sh"
$script:ModuleRoot = $PSScriptRoot
$script:MountRootCache = @{}
$script:LastExitCode = 0

function Get-ColabIntegrationHome {
    if ($env:COLAB_WIN_HOME) {
        return [System.IO.Path]::GetFullPath($env:COLAB_WIN_HOME)
    }
    if ($env:LOCALAPPDATA) {
        return Join-Path $env:LOCALAPPDATA $script:IntegrationDirectoryName
    }
    return Join-Path $env:USERPROFILE (".local\" + $script:IntegrationDirectoryName)
}

function Get-ColabSettingsPath {
    return Join-Path (Get-ColabIntegrationHome) "settings.json"
}

function Get-ColabSettings {
    $path = Get-ColabSettingsPath
    if (-not (Test-Path -LiteralPath $path)) {
        return [pscustomobject]@{ Distro = $null }
    }
    try {
        $raw = Get-Content -LiteralPath $path -Raw -ErrorAction Stop
        if ([string]::IsNullOrWhiteSpace($raw)) {
            return [pscustomobject]@{ Distro = $null }
        }
        $data = $raw | ConvertFrom-Json
        $distro = $null
        if ($null -ne $data.PSObject.Properties["distro"] -and $null -ne $data.distro) {
            $distro = [string]$data.distro
        }
        return [pscustomobject]@{ Distro = $distro }
    } catch {
        throw "Could not read settings file '$path': $($_.Exception.Message)"
    }
}

function Save-ColabSettings {
    param(
        [Parameter(Mandatory = $true)]
        [AllowNull()]
        [AllowEmptyString()]
        [string]$Distro
    )
    $homePath = Get-ColabIntegrationHome
    if (-not (Test-Path -LiteralPath $homePath)) {
        New-Item -ItemType Directory -Path $homePath -Force | Out-Null
    }
    $data = [ordered]@{ distro = $null }
    if (-not [string]::IsNullOrWhiteSpace($Distro)) {
        $data.distro = $Distro
    }
    $json = $data | ConvertTo-Json
    Set-Content -LiteralPath (Get-ColabSettingsPath) -Value $json -Encoding UTF8
}

function Get-WslExecutable {
    if ($env:COLAB_WIN_WSL) {
        return $env:COLAB_WIN_WSL
    }
    return "wsl.exe"
}

function ConvertTo-NativeArgument {
    param(
        [Parameter(Mandatory = $true)]
        [AllowEmptyString()]
        [string]$Value
    )
    if ($Value.Length -gt 0 -and $Value -notmatch '[\s"]') {
        return $Value
    }
    $builder = New-Object System.Text.StringBuilder
    [void]$builder.Append('"')
    $backslashes = 0
    foreach ($character in $Value.ToCharArray()) {
        if ($character -eq '\') {
            $backslashes++
            continue
        }
        if ($character -eq '"') {
            [void]$builder.Append(('\' * (2 * $backslashes + 1)))
            [void]$builder.Append('"')
            $backslashes = 0
            continue
        }
        if ($backslashes -gt 0) {
            [void]$builder.Append(('\' * $backslashes))
            $backslashes = 0
        }
        [void]$builder.Append($character)
    }
    if ($backslashes -gt 0) {
        [void]$builder.Append(('\' * (2 * $backslashes)))
    }
    [void]$builder.Append('"')
    return $builder.ToString()
}

function Join-NativeArguments {
    param(
        [Parameter(Mandatory = $true)]
        [AllowEmptyCollection()]
        [AllowEmptyString()]
        [string[]]$Arguments
    )
    $quoted = @()
    foreach ($argument in $Arguments) {
        $quoted += ConvertTo-NativeArgument $argument
    }
    return ($quoted -join " ")
}

function ConvertFrom-WslOutputBytes {
    param(
        [AllowNull()]
        [byte[]]$Bytes
    )
    if ($null -eq $Bytes -or $Bytes.Length -eq 0) {
        return ""
    }
    if ($Bytes.Length -ge 2 -and $Bytes[0] -eq 0xFF -and $Bytes[1] -eq 0xFE) {
        return [System.Text.Encoding]::Unicode.GetString($Bytes, 2, $Bytes.Length - 2)
    }
    if ($Bytes.Length -ge 2 -and $Bytes[0] -eq 0xFE -and $Bytes[1] -eq 0xFF) {
        return [System.Text.Encoding]::BigEndianUnicode.GetString($Bytes, 2, $Bytes.Length - 2)
    }
    if ($Bytes.Length -ge 3 -and $Bytes[0] -eq 0xEF -and $Bytes[1] -eq 0xBB -and $Bytes[2] -eq 0xBF) {
        return [System.Text.Encoding]::UTF8.GetString($Bytes, 3, $Bytes.Length - 3)
    }
    $sampleLength = [Math]::Min($Bytes.Length, 64)
    $zeroPairs = 0
    $pairCount = 0
    $index = 1
    while ($index -lt $sampleLength) {
        $pairCount++
        if ($Bytes[$index] -eq 0) {
            $zeroPairs++
        }
        $index += 2
    }
    if ($pairCount -gt 0 -and $zeroPairs -ge [Math]::Ceiling($pairCount * 0.8)) {
        return [System.Text.Encoding]::Unicode.GetString($Bytes)
    }
    return [System.Text.Encoding]::UTF8.GetString($Bytes)
}

function Invoke-WslCapture {
    param(
        [Parameter(Mandatory = $true)]
        [AllowEmptyCollection()]
        [AllowEmptyString()]
        [string[]]$Arguments
    )
    $executable = Get-WslExecutable
    $command = Get-Command -Name $executable -ErrorAction SilentlyContinue
    if ($null -eq $command) {
        return [pscustomobject]@{
            Output   = ""
            Error    = "Executable '$executable' was not found."
            ExitCode = 127
        }
    }
    $startInfo = New-Object System.Diagnostics.ProcessStartInfo
    $startInfo.FileName = $executable
    $startInfo.Arguments = Join-NativeArguments $Arguments
    $startInfo.UseShellExecute = $false
    $startInfo.CreateNoWindow = $true
    $startInfo.RedirectStandardOutput = $true
    $startInfo.RedirectStandardError = $true
    $startInfo.RedirectStandardInput = $true
    $env:WSL_UTF8 = "1"
    $process = [System.Diagnostics.Process]::Start($startInfo)
    try {
        $process.StandardInput.Close()
        $standardOutput = New-Object System.IO.MemoryStream
        $standardError = New-Object System.IO.MemoryStream
        $outputTask = $process.StandardOutput.BaseStream.CopyToAsync($standardOutput)
        $errorTask = $process.StandardError.BaseStream.CopyToAsync($standardError)
        $process.WaitForExit()
        $outputTask.Wait()
        $errorTask.Wait()
        return [pscustomobject]@{
            Output   = ConvertFrom-WslOutputBytes $standardOutput.ToArray()
            Error    = ConvertFrom-WslOutputBytes $standardError.ToArray()
            ExitCode = $process.ExitCode
        }
    } finally {
        $process.Dispose()
    }
}

function ConvertFrom-WslDistroList {
    param(
        [AllowNull()]
        [AllowEmptyString()]
        [string]$Text
    )
    $distros = @()
    if ([string]::IsNullOrWhiteSpace($Text)) {
        return $distros
    }
    foreach ($line in ($Text -split "`r?`n")) {
        $trimmed = $line.Trim()
        if ($trimmed.Length -eq 0) {
            continue
        }
        $isDefault = $false
        if ($trimmed.StartsWith("*")) {
            $isDefault = $true
            $trimmed = $trimmed.Substring(1).Trim()
        }
        $parts = $trimmed -split '\s{2,}'
        if ($parts.Count -lt 3) {
            continue
        }
        $versionText = $parts[$parts.Count - 1].Trim()
        if ($versionText -notmatch '^\d+$') {
            continue
        }
        $state = $parts[$parts.Count - 2].Trim()
        $nameParts = $parts[0..($parts.Count - 3)]
        $name = ($nameParts -join "  ").Trim()
        if (-not $name -or $name -eq "NAME") {
            continue
        }
        $distros += [pscustomobject]@{
            Name      = $name
            State     = $state
            Version   = [int]$versionText
            IsDefault = $isDefault
        }
    }
    return $distros
}

function Get-WslInventory {
    $result = Invoke-WslCapture -Arguments @("--list", "--verbose")
    $distros = @(ConvertFrom-WslDistroList $result.Output)
    if ($distros.Count -eq 0) {
        $quiet = Invoke-WslCapture -Arguments @("--list", "--quiet")
        if ($quiet.ExitCode -eq 0 -and -not [string]::IsNullOrWhiteSpace($quiet.Output)) {
            $names = @()
            foreach ($line in ($quiet.Output -split "`r?`n")) {
                $name = $line.Trim()
                if ($name.Length -gt 0) {
                    $names += [pscustomobject]@{
                        Name      = $name
                        State     = "Unknown"
                        Version   = $null
                        IsDefault = ($names.Count -eq 0)
                    }
                }
            }
            $distros = $names
        }
    }
    $errorMessage = $result.Error.Trim()
    if ($result.ExitCode -ne 0 -and [string]::IsNullOrWhiteSpace($errorMessage) -and $distros.Count -eq 0) {
        $errorMessage = "wsl.exe exited with code $($result.ExitCode)."
    }
    $defaultDistro = $null
    foreach ($distro in $distros) {
        if ($distro.IsDefault) {
            $defaultDistro = $distro
            break
        }
    }
    return [pscustomobject]@{
        Available = ($result.ExitCode -eq 0)
        Distros   = $distros
        Default   = $defaultDistro
        Error     = $errorMessage
    }
}

function Test-DistroUsableForColab {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Name
    )
    return -not ($Name -like "docker-desktop*")
}

function Resolve-ColabDistro {
    param(
        [string]$ExplicitDistro,
        [switch]$ForDoctor
    )
    $inventory = Get-WslInventory
    if (-not $inventory.Available -and $inventory.Distros.Count -eq 0) {
        $detail = $inventory.Error
        if ([string]::IsNullOrWhiteSpace($detail)) {
            $detail = "wsl.exe could not list distributions."
        }
        throw "WSL 2 is not available: $detail Install WSL 2 and a Linux distribution, then run this command again."
    }
    $allNames = @($inventory.Distros | ForEach-Object { $_.Name })
    if ($allNames.Count -eq 0) {
        throw "No WSL distributions are installed. Install a Linux distribution for WSL 2 (for example, Ubuntu) and run this command again."
    }
    $requested = $ExplicitDistro
    $source = "command line"
    if ([string]::IsNullOrWhiteSpace($requested)) {
        try {
            $settings = Get-ColabSettings
            if (-not [string]::IsNullOrWhiteSpace($settings.Distro)) {
                $requested = $settings.Distro
                $source = "saved selection"
            }
        } catch {
            if (-not $ForDoctor) {
                throw
            }
        }
    }
    if ([string]::IsNullOrWhiteSpace($requested) -and $env:COLAB_WSL_DISTRO) {
        $requested = $env:COLAB_WSL_DISTRO
        $source = "COLAB_WSL_DISTRO"
    }
    $selected = $null
    if (-not [string]::IsNullOrWhiteSpace($requested)) {
        foreach ($distro in $inventory.Distros) {
            if ($distro.Name -ieq $requested) {
                $selected = $distro
                break
            }
        }
        if ($null -eq $selected) {
            throw "The distribution '$requested' (from $source) was not found. Available distributions: $($allNames -join ', '). Run 'colab --windows distro <name>' to choose another one."
        }
    } else {
        $candidate = $null
        if ($null -ne $inventory.Default -and (Test-DistroUsableForColab $inventory.Default.Name)) {
            $candidate = $inventory.Default
        } else {
            $usable = @($inventory.Distros | Where-Object { (Test-DistroUsableForColab $_.Name) -and ($null -eq $_.Version -or $_.Version -eq 2) })
            if ($usable.Count -eq 1) {
                $candidate = $usable[0]
            }
        }
        if ($null -eq $candidate) {
            throw "No usable default WSL distribution was found. Available distributions: $($allNames -join ', '). Run 'colab --windows distro <name>' to select one explicitly."
        }
        $selected = $candidate
    }
    if ($null -ne $selected.Version -and $selected.Version -ne 2) {
        throw "The distribution '$($selected.Name)' uses WSL $($selected.Version). This integration requires WSL 2. Convert the distribution with 'wsl --set-version $($selected.Name) 2' or select a WSL 2 distribution."
    }
    if ($null -eq $selected.Version) {
        $probe = Invoke-WslCapture -Arguments @("-d", $selected.Name, "--exec", "uname", "-r")
        if ($probe.ExitCode -ne 0) {
            $detail = $probe.Error.Trim()
            if ([string]::IsNullOrWhiteSpace($detail)) {
                $detail = "exit code $($probe.ExitCode)"
            }
            throw "Could not start the WSL distribution '$($selected.Name)': $detail"
        }
        if ($probe.Output -notmatch "microsoft-standard") {
            throw "The distribution '$($selected.Name)' does not appear to be WSL 2. This integration requires WSL 2."
        }
        $selected = [pscustomobject]@{
            Name      = $selected.Name
            State     = $selected.State
            Version   = 2
            IsDefault = $selected.IsDefault
        }
    }
    return $selected
}

function Resolve-WindowsPathToLinux {
    param(
        [Parameter(Mandatory = $true)]
        [AllowEmptyString()]
        [string]$Path,
        [Parameter(Mandatory = $true)]
        [string]$WorkingDirectory,
        [Parameter(Mandatory = $true)]
        [scriptblock]$ResolveMountRoot
    )
    if ($Path.Length -eq 0) {
        return $Path
    }
    if ($Path.StartsWith("/") -or $Path.StartsWith("~")) {
        return $Path
    }
    if ($Path.StartsWith("\\")) {
        throw "UNC path '$Path' cannot be used from WSL. Copy the file to a local drive or pass a Linux path instead."
    }
    if ($Path -match '^[A-Za-z]:[\\/]') {
        $fullPath = [System.IO.Path]::GetFullPath($Path)
    } else {
        $fullPath = [System.IO.Path]::GetFullPath((Join-Path $WorkingDirectory $Path))
    }
    $root = [System.IO.Path]::GetPathRoot($fullPath)
    $mountRoot = [string](& $ResolveMountRoot $root)
    if ([string]::IsNullOrWhiteSpace($mountRoot)) {
        throw "Could not translate the Windows drive '$root' to a WSL path."
    }
    $relative = $fullPath.Substring($root.Length).Replace('\', '/')
    return $mountRoot.TrimEnd('/') + "/" + $relative
}

function ConvertTo-WslPath {
    param(
        [Parameter(Mandatory = $true)]
        [AllowEmptyString()]
        [string]$Path,
        [Parameter(Mandatory = $true)]
        [string]$Distro,
        [string]$WorkingDirectory = (Get-Location).Path
    )
    $resolver = {
        param([string]$Root)
        $cacheKey = $Distro + "|" + $Root
        if ($script:MountRootCache.ContainsKey($cacheKey)) {
            return $script:MountRootCache[$cacheKey]
        }
        $result = Invoke-WslCapture -Arguments @("-d", $Distro, "--exec", "wslpath", "-u", $Root)
        if ($result.ExitCode -ne 0) {
            $detail = $result.Error.Trim()
            if ([string]::IsNullOrWhiteSpace($detail)) {
                $detail = "wslpath exited with code $($result.ExitCode)"
            }
            throw "Could not translate '$Root' to a WSL path: $detail"
        }
        $mountRoot = $result.Output.Trim()
        $script:MountRootCache[$cacheKey] = $mountRoot
        return $mountRoot
    }
    return Resolve-WindowsPathToLinux -Path $Path -WorkingDirectory $WorkingDirectory -ResolveMountRoot $resolver
}

function Get-ColabCommandSpec {
    param([string]$Command)
    $specs = @{
        "exec"          = @{ PathOptions = @("-f", "--file", "--output-image"); ValueOptions = @("-s", "--session", "--env", "--timeout"); PathPositionals = @() }
        "repl"          = @{ PathOptions = @("--output-image"); ValueOptions = @("-s", "--session"); PathPositionals = @() }
        "upload"        = @{ PathOptions = @(); ValueOptions = @("-s", "--session"); PathPositionals = @(0) }
        "download"      = @{ PathOptions = @(); ValueOptions = @("-s", "--session"); PathPositionals = @(1) }
        "run"           = @{ PathOptions = @(); ValueOptions = @("-s", "--session", "--gpu", "--tpu", "--env", "--timeout"); PathPositionals = @(0); StopAfterFirstPositional = $true }
        "ssh"           = @{ PathOptions = @("-i", "--identity"); ValueOptions = @("-s", "--session", "--gpu", "--tpu"); PathPositionals = @() }
        "install"       = @{ PathOptions = @("-r", "--requirement"); ValueOptions = @("-s", "--session"); PathPositionals = @() }
        "log"           = @{ PathOptions = @("-o", "--output"); ValueOptions = @("-s", "--session", "-n", "--lines", "-t", "--type"); PathPositionals = @() }
        "new"           = @{ PathOptions = @(); ValueOptions = @("-s", "--session", "--gpu", "--tpu"); PathPositionals = @() }
        "status"        = @{ PathOptions = @(); ValueOptions = @("-s", "--session"); PathPositionals = @() }
        "stop"          = @{ PathOptions = @(); ValueOptions = @("-s", "--session"); PathPositionals = @() }
        "restart-kernel" = @{ PathOptions = @(); ValueOptions = @("-s", "--session"); PathPositionals = @() }
        "url"           = @{ PathOptions = @(); ValueOptions = @("-s", "--session"); PathPositionals = @() }
        "auth"          = @{ PathOptions = @(); ValueOptions = @("-s", "--session"); PathPositionals = @() }
        "drivemount"    = @{ PathOptions = @(); ValueOptions = @("-s", "--session"); PathPositionals = @() }
    }
    if ($specs.ContainsKey($Command)) {
        return $specs[$Command]
    }
    return $null
}

function Convert-ColabArguments {
    param(
        [Parameter(Mandatory = $true)]
        [AllowEmptyCollection()]
        [AllowEmptyString()]
        [string[]]$Arguments,
        [Parameter(Mandatory = $true)]
        [string]$WorkingDirectory,
        [Parameter(Mandatory = $true)]
        [scriptblock]$PathConverter
    )
    $converted = New-Object System.Collections.Generic.List[string]
    $globalPathOptions = @("-c", "--client-oauth-config", "--config")
    $globalValueOptions = @("--auth")
    $command = $null
    $spec = $null
    $positionalIndex = 0
    $stopProcessing = $false
    $index = 0
    while ($index -lt $Arguments.Count) {
        $argument = $Arguments[$index]
        if ($stopProcessing) {
            $converted.Add($argument)
            $index++
            continue
        }
        if ($argument -eq "--") {
            $converted.Add($argument)
            $stopProcessing = $true
            $index++
            continue
        }
        if ($null -eq $command) {
            if ($argument.StartsWith("-")) {
                $optionName = $argument
                $inlineValue = $null
                $equalsIndex = $argument.IndexOf("=")
                if ($equalsIndex -gt 0) {
                    $optionName = $argument.Substring(0, $equalsIndex)
                    $inlineValue = $argument.Substring($equalsIndex + 1)
                }
                if ($globalPathOptions -contains $optionName) {
                    if ($null -ne $inlineValue) {
                        $converted.Add($optionName + "=" + (& $PathConverter $inlineValue))
                    } else {
                        $converted.Add($argument)
                        if ($index + 1 -lt $Arguments.Count) {
                            $index++
                            $converted.Add((& $PathConverter $Arguments[$index]))
                        }
                    }
                    $index++
                    continue
                }
                if ($globalValueOptions -contains $optionName -and $null -eq $inlineValue) {
                    $converted.Add($argument)
                    if ($index + 1 -lt $Arguments.Count) {
                        $index++
                        $converted.Add($Arguments[$index])
                    }
                    $index++
                    continue
                }
                $converted.Add($argument)
                $index++
                continue
            }
            $command = $argument
            $spec = Get-ColabCommandSpec $command
            $converted.Add($argument)
            $index++
            continue
        }
        if ($argument.StartsWith("-")) {
            $optionName = $argument
            $inlineValue = $null
            $equalsIndex = $argument.IndexOf("=")
            if ($equalsIndex -gt 0) {
                $optionName = $argument.Substring(0, $equalsIndex)
                $inlineValue = $argument.Substring($equalsIndex + 1)
            }
            if ($null -ne $spec -and $spec.PathOptions -contains $optionName) {
                if ($null -ne $inlineValue) {
                    $converted.Add($optionName + "=" + (& $PathConverter $inlineValue))
                } else {
                    $converted.Add($argument)
                    if ($index + 1 -lt $Arguments.Count) {
                        $index++
                        $converted.Add((& $PathConverter $Arguments[$index]))
                    }
                }
                $index++
                continue
            }
            if ($null -ne $spec -and $spec.ValueOptions -contains $optionName -and $null -eq $inlineValue) {
                $converted.Add($argument)
                if ($index + 1 -lt $Arguments.Count) {
                    $index++
                    $converted.Add($Arguments[$index])
                }
                $index++
                continue
            }
            $converted.Add($argument)
            $index++
            continue
        }
        if ($null -ne $spec -and $spec.PathPositionals -contains $positionalIndex) {
            $converted.Add((& $PathConverter $argument))
        } else {
            $converted.Add($argument)
        }
        if ($null -ne $spec -and $spec.ContainsKey("StopAfterFirstPositional") -and $spec.StopAfterFirstPositional -and $positionalIndex -eq 0) {
            $stopProcessing = $true
        }
        $positionalIndex++
        $index++
    }
    return $converted.ToArray()
}

function Get-ColabWslScriptLinuxPath {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Distro,
        [string]$ScriptPath
    )
    if (-not $ScriptPath) {
        $ScriptPath = Join-Path (Join-Path $script:ModuleRoot "wsl") $script:WslScriptName
    }
    if (-not (Test-Path -LiteralPath $ScriptPath)) {
        throw "The WSL helper script was not found at '$ScriptPath'. Reinstall the Windows integration."
    }
    return ConvertTo-WslPath -Path $ScriptPath -Distro $Distro
}

function New-ColabInvocationArguments {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Distro,
        [Parameter(Mandatory = $true)]
        [string]$WorkingDirectory,
        [Parameter(Mandatory = $true)]
        [string]$ScriptLinuxPath,
        [Parameter(Mandatory = $true)]
        [AllowEmptyCollection()]
        [AllowEmptyString()]
        [string[]]$Arguments
    )
    return @("-d", $Distro, "--cd", $WorkingDirectory, "--exec", "bash", $ScriptLinuxPath, "run") + $Arguments
}

function New-ColabActionArguments {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Distro,
        [Parameter(Mandatory = $true)]
        [string]$ScriptLinuxPath,
        [Parameter(Mandatory = $true)]
        [string]$Action
    )
    $arguments = @("-d", $Distro, "--exec")
    $assignments = @()
    if ($env:COLAB_WIN_PYTHON) {
        $assignments += ("COLAB_WIN_PYTHON=" + $env:COLAB_WIN_PYTHON)
    }
    if ($env:COLAB_WIN_PACKAGE_SPEC) {
        $assignments += ("COLAB_WIN_PACKAGE_SPEC=" + $env:COLAB_WIN_PACKAGE_SPEC)
    }
    if ($assignments.Count -gt 0) {
        $arguments += "env"
        $arguments += $assignments
    }
    $arguments += @("bash", $ScriptLinuxPath, $Action)
    return $arguments
}

function Test-NativeInvocationSafe {
    param(
        [Parameter(Mandatory = $true)]
        [AllowEmptyCollection()]
        [AllowEmptyString()]
        [string[]]$Arguments
    )
    foreach ($argument in $Arguments) {
        if ([string]::IsNullOrEmpty($argument)) {
            return $false
        }
        if ($argument.Contains('"')) {
            return $false
        }
        if ($argument.EndsWith('\')) {
            return $false
        }
    }
    return $true
}

function Invoke-WslNative {
    param(
        [Parameter(Mandatory = $true)]
        [AllowEmptyCollection()]
        [AllowEmptyString()]
        [string[]]$Arguments,
        [AllowNull()]
        [string]$StandardInputText,
        [switch]$ForwardStandardInput
    )
    $executable = Get-WslExecutable
    if (-not (Get-Command -Name $executable -ErrorAction SilentlyContinue)) {
        throw "Executable '$executable' was not found. Install WSL 2 and a Linux distribution, then run this command again."
    }
    $previousPreference = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        if ((-not $ForwardStandardInput) -and (Test-NativeInvocationSafe -Arguments $Arguments)) {
            & $executable @Arguments
            $exitCode = $global:LASTEXITCODE
            if ($null -eq $exitCode) {
                $exitCode = 0
            }
            $script:LastExitCode = [int]$exitCode
            return
        }
        $startInfo = New-Object System.Diagnostics.ProcessStartInfo
        $startInfo.FileName = $executable
        $startInfo.Arguments = Join-NativeArguments $Arguments
        $startInfo.UseShellExecute = $false
        $startInfo.RedirectStandardOutput = $true
        $startInfo.RedirectStandardError = $true
        $env:WSL_UTF8 = "1"
        if ($ForwardStandardInput) {
            $startInfo.RedirectStandardInput = $true
        }
        $process = $null
        $standardOutput = New-Object System.IO.MemoryStream
        $standardError = New-Object System.IO.MemoryStream
        try {
            $process = [System.Diagnostics.Process]::Start($startInfo)
            $outputTask = $process.StandardOutput.BaseStream.CopyToAsync($standardOutput)
            $errorTask = $process.StandardError.BaseStream.CopyToAsync($standardError)
            if ($ForwardStandardInput) {
                if (-not [string]::IsNullOrEmpty($StandardInputText)) {
                    $bytes = [System.Text.Encoding]::UTF8.GetBytes($StandardInputText)
                    $process.StandardInput.BaseStream.Write($bytes, 0, $bytes.Length)
                    $process.StandardInput.BaseStream.Flush()
                }
                $process.StandardInput.Close()
            }
            $process.WaitForExit()
            $outputTask.Wait()
            $errorTask.Wait()
            $exitCode = $process.ExitCode
            $outputText = ConvertFrom-WslOutputBytes $standardOutput.ToArray()
            $errorText = ConvertFrom-WslOutputBytes $standardError.ToArray()
            if (-not [string]::IsNullOrEmpty($outputText)) {
                Write-Output $outputText
            }
            if (-not [string]::IsNullOrEmpty($errorText)) {
                [Console]::Error.Write($errorText)
            }
        } finally {
            $standardOutput.Dispose()
            $standardError.Dispose()
            if ($null -ne $process) {
                $process.Dispose()
            }
        }
        if ($null -eq $exitCode) {
            $exitCode = 0
        }
        $script:LastExitCode = [int]$exitCode
    } finally {
        $ErrorActionPreference = $previousPreference
    }
}

function Invoke-ColabAction {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Action,
        [string]$Distro,
        [ref]$ExitCode
    )
    if (-not $Distro) {
        $selected = Resolve-ColabDistro
        $Distro = $selected.Name
    }
    $scriptLinuxPath = Get-ColabWslScriptLinuxPath -Distro $Distro
    $arguments = New-ColabActionArguments -Distro $Distro -ScriptLinuxPath $scriptLinuxPath -Action $Action
    Invoke-WslNative -Arguments $arguments
    if ($null -ne $ExitCode) {
        $ExitCode.Value = $script:LastExitCode
    }
}

function Invoke-ColabEntry {
    param(
        [AllowEmptyCollection()]
        [AllowEmptyString()]
        [string[]]$Arguments = @(),
        [string]$WorkingDirectory = (Get-Location).Path,
        [AllowNull()]
        [AllowEmptyCollection()]
        [object[]]$PipelineInput = @(),
        [ref]$ExitCode
    )
    $script:LastExitCode = 0
    if ($Arguments.Count -gt 0 -and $Arguments[0] -eq "--windows") {
        $windowsArguments = @()
        if ($Arguments.Count -gt 1) {
            $windowsArguments = $Arguments[1..($Arguments.Count - 1)]
        }
        Invoke-WindowsCommand -Arguments $windowsArguments
        if ($null -ne $ExitCode) {
            $ExitCode.Value = $script:LastExitCode
        }
        return
    }
    if ($WorkingDirectory.StartsWith("\\")) {
        throw "The current directory '$WorkingDirectory' is a UNC path, which WSL cannot use as a working directory. Change to a local directory or a WSL path and try again."
    }
    $selected = Resolve-ColabDistro
    $pathConverter = {
        param([string]$Path)
        ConvertTo-WslPath -Path $Path -Distro $selected.Name -WorkingDirectory $WorkingDirectory
    }
    $converted = @(Convert-ColabArguments -Arguments $Arguments -WorkingDirectory $WorkingDirectory -PathConverter $pathConverter)
    $scriptLinuxPath = Get-ColabWslScriptLinuxPath -Distro $selected.Name
    $invocation = New-ColabInvocationArguments -Distro $selected.Name -WorkingDirectory $WorkingDirectory -ScriptLinuxPath $scriptLinuxPath -Arguments $converted
    if ($null -ne $PipelineInput -and $PipelineInput.Count -gt 0) {
        $lines = @($PipelineInput | ForEach-Object { [string]$_ })
        $inputText = ($lines -join "`n") + "`n"
        Invoke-WslNative -Arguments $invocation -StandardInputText $inputText -ForwardStandardInput
    } else {
        Invoke-WslNative -Arguments $invocation
    }
    if ($null -ne $ExitCode) {
        $ExitCode.Value = $script:LastExitCode
    }
}

function Install-ColabEnvironment {
    param(
        [string]$Distro,
        [ref]$ExitCode
    )
    if ($Distro) {
        if ($null -ne $ExitCode) {
            Invoke-ColabAction -Action "install" -Distro $Distro -ExitCode $ExitCode
        } else {
            Invoke-ColabAction -Action "install" -Distro $Distro
        }
        return
    }
    if ($null -ne $ExitCode) {
        Invoke-ColabAction -Action "install" -ExitCode $ExitCode
    } else {
        Invoke-ColabAction -Action "install"
    }
}

function Update-ColabEnvironment {
    param([ref]$ExitCode)
    if ($null -ne $ExitCode) {
        Invoke-ColabAction -Action "update" -ExitCode $ExitCode
    } else {
        Invoke-ColabAction -Action "update"
    }
}

function Uninstall-ColabEnvironment {
    param([ref]$ExitCode)
    if ($null -ne $ExitCode) {
        Invoke-ColabAction -Action "uninstall" -ExitCode $ExitCode
    } else {
        Invoke-ColabAction -Action "uninstall"
    }
}

function Get-UserPathRegistryValue {
    $key = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey("Environment", $false)
    if ($null -eq $key) {
        return $null
    }
    try {
        $value = $key.GetValue("Path", $null, [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
        if ($null -eq $value) {
            return $null
        }
        return [pscustomobject]@{
            Value = [string]$value
            Kind  = $key.GetValueKind("Path")
        }
    } finally {
        $key.Close()
    }
}

function Set-UserPathRegistryValue {
    param(
        [Parameter(Mandatory = $true)]
        [AllowEmptyString()]
        [string]$Value,
        [Parameter(Mandatory = $true)]
        [Microsoft.Win32.RegistryValueKind]$Kind
    )
    $key = [Microsoft.Win32.Registry]::CurrentUser.CreateSubKey("Environment")
    if ($null -eq $key) {
        throw "Could not open the user environment registry key."
    }
    try {
        $key.SetValue("Path", $Value, $Kind)
    } finally {
        $key.Close()
    }
}

function Update-UserPathValue {
    param(
        [AllowNull()]
        [AllowEmptyString()]
        [string]$Value,
        [Parameter(Mandatory = $true)]
        [string]$Directory,
        [switch]$Remove
    )
    $entries = @()
    if (-not [string]::IsNullOrWhiteSpace($Value)) {
        $entries = @($Value -split ";" | Where-Object { $_.Length -gt 0 })
    }
    $normalized = $Directory.TrimEnd('\')
    $kept = @($entries | Where-Object { $_.TrimEnd('\') -ine $normalized })
    if ($Remove) {
        if ($kept.Count -eq $entries.Count) {
            return $null
        }
        return ($kept -join ";")
    }
    if ($kept.Count -ne $entries.Count) {
        return $null
    }
    return ((@($entries) + $Directory) -join ";")
}

function Get-UserPathEntries {
    $entry = Get-UserPathRegistryValue
    if ($null -eq $entry -or [string]::IsNullOrWhiteSpace($entry.Value)) {
        return @()
    }
    return @($entry.Value -split ";" | Where-Object { $_.Length -gt 0 })
}

function Send-EnvironmentChangeNotification {
    if (-not ("ColabWin.NativeMethods" -as [type])) {
        Add-Type -Namespace ColabWin -Name NativeMethods -MemberDefinition @'
[System.Runtime.InteropServices.DllImport("user32.dll", SetLastError = true, CharSet = System.Runtime.InteropServices.CharSet.Auto)]
public static extern System.IntPtr SendMessageTimeout(System.IntPtr hWnd, uint Msg, System.UIntPtr wParam, string lParam, uint fuFlags, uint uTimeout, out System.UIntPtr lpdwResult);
'@
    }
    $result = [System.UIntPtr]::Zero
    $null = [ColabWin.NativeMethods]::SendMessageTimeout([System.IntPtr]0xffff, 0x001A, [System.UIntPtr]::Zero, "Environment", 0x0002, 5000, [ref]$result)
}

function Add-ColabToUserPath {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Directory
    )
    if ($env:COLAB_WIN_NO_PATH -eq "1") {
        return $false
    }
    $current = Get-UserPathRegistryValue
    $value = $null
    if ($null -ne $current) {
        $value = $current.Value
    }
    $newValue = Update-UserPathValue -Value $value -Directory $Directory
    if ($null -eq $newValue) {
        return $false
    }
    $kind = [Microsoft.Win32.RegistryValueKind]::ExpandString
    if ($null -ne $current) {
        $kind = $current.Kind
    }
    Set-UserPathRegistryValue -Value $newValue -Kind $kind
    try {
        Send-EnvironmentChangeNotification
    } catch {
    }
    return $true
}

function Remove-ColabFromUserPath {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Directory
    )
    $current = Get-UserPathRegistryValue
    if ($null -eq $current) {
        return $false
    }
    $newValue = Update-UserPathValue -Value $current.Value -Directory $Directory -Remove
    if ($null -eq $newValue) {
        return $false
    }
    Set-UserPathRegistryValue -Value $newValue -Kind $current.Kind
    try {
        Send-EnvironmentChangeNotification
    } catch {
    }
    return $true
}

function Install-ColabShim {
    param(
        [Parameter(Mandatory = $true)]
        [string]$SourceDirectory,
        [switch]$NoPath
    )
    $destination = Get-ColabIntegrationHome
    $files = @("ColabWin.psm1", "colab.ps1", "colab.cmd")
    if ($SourceDirectory.TrimEnd('\') -ine $destination.TrimEnd('\')) {
        if (-not (Test-Path -LiteralPath $destination)) {
            New-Item -ItemType Directory -Path $destination -Force | Out-Null
        }
        $installedFiles = @()
        foreach ($file in $files) {
            $source = Join-Path $SourceDirectory $file
            if (-not (Test-Path -LiteralPath $source)) {
                throw "The integration file '$source' is missing. Download the complete windows directory."
            }
            $target = Join-Path $destination $file
            Copy-Item -LiteralPath $source -Destination $target -Force
            $installedFiles += $target
        }
        $wslSource = Join-Path (Join-Path $SourceDirectory "wsl") $script:WslScriptName
        if (-not (Test-Path -LiteralPath $wslSource)) {
            throw "The WSL helper script '$wslSource' is missing. Download the complete windows directory."
        }
        $wslDestination = Join-Path $destination "wsl"
        if (-not (Test-Path -LiteralPath $wslDestination)) {
            New-Item -ItemType Directory -Path $wslDestination -Force | Out-Null
        }
        $wslTarget = Join-Path $wslDestination $script:WslScriptName
        Copy-Item -LiteralPath $wslSource -Destination $wslTarget -Force
        $installedFiles += $wslTarget
        $readmeSource = Join-Path $SourceDirectory "README.md"
        if (Test-Path -LiteralPath $readmeSource) {
            $readmeTarget = Join-Path $destination "README.md"
            Copy-Item -LiteralPath $readmeSource -Destination $readmeTarget -Force
            $installedFiles += $readmeTarget
        }
        foreach ($installedFile in $installedFiles) {
            Unblock-File -LiteralPath $installedFile -ErrorAction SilentlyContinue
        }
    }
    if (-not $NoPath) {
        Add-ColabToUserPath -Directory $destination | Out-Null
    }
    return $destination
}

function Test-ColabOnPath {
    $directory = (Get-ColabIntegrationHome).TrimEnd('\')
    foreach ($entry in (Get-UserPathEntries)) {
        if ($entry.TrimEnd('\') -ieq $directory) {
            return $true
        }
    }
    return $false
}

function Set-ColabDistroSelection {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Name
    )
    $inventory = Get-WslInventory
    $selected = $null
    foreach ($distro in $inventory.Distros) {
        if ($distro.Name -ieq $Name) {
            $selected = $distro
            break
        }
    }
    if ($null -eq $selected) {
        $available = @($inventory.Distros | ForEach-Object { $_.Name }) -join ", "
        throw "The distribution '$Name' was not found. Available distributions: $available."
    }
    if ($null -ne $selected.Version -and $selected.Version -ne 2) {
        throw "The distribution '$($selected.Name)' uses WSL $($selected.Version). Select a WSL 2 distribution."
    }
    Save-ColabSettings -Distro $selected.Name
    return $selected
}

function Clear-ColabDistroSelection {
    Save-ColabSettings -Distro $null
}

function Show-ColabDistroList {
    $inventory = Get-WslInventory
    if ($inventory.Distros.Count -eq 0) {
        $detail = $inventory.Error
        if ([string]::IsNullOrWhiteSpace($detail)) {
            $detail = "No WSL distributions are installed."
        }
        Write-Host $detail
        return 1
    }
    $settings = Get-ColabSettings
    $selectedName = $settings.Distro
    $environmentName = $env:COLAB_WSL_DISTRO
    foreach ($distro in $inventory.Distros) {
        $markers = @()
        if ($distro.IsDefault) {
            $markers += "default"
        }
        if ($selectedName -and $distro.Name -ieq $selectedName) {
            $markers += "selected"
        }
        if ($environmentName -and $distro.Name -ieq $environmentName -and $distro.Name -ine $selectedName) {
            $markers += "env"
        }
        $suffix = ""
        if ($markers.Count -gt 0) {
            $suffix = " (" + ($markers -join ", ") + ")"
        }
        $versionLabel = ""
        if ($null -ne $distro.Version) {
            $versionLabel = "WSL $($distro.Version)"
        }
        Write-Host ("{0}  {1}  {2}{3}" -f $distro.Name, $versionLabel, $distro.State, $suffix)
    }
    return 0
}

function Get-ColabDoctor {
    $failures = 0
    $warnings = 0
    $homePath = Get-ColabIntegrationHome
    Write-Host "Colab Windows/WSL integration $($script:IntegrationVersion)"
    Write-Host ""
    Write-Host ("[ok] PowerShell {0}" -f $PSVersionTable.PSVersion)
    $wslExecutable = Get-WslExecutable
    if (Get-Command -Name $wslExecutable -ErrorAction SilentlyContinue) {
        Write-Host ("[ok] WSL executable: {0}" -f $wslExecutable)
    } else {
        Write-Host ("[fail] WSL executable not found: {0}" -f $wslExecutable)
        return 1
    }
    $inventory = Get-WslInventory
    if ($inventory.Distros.Count -eq 0) {
        $detail = $inventory.Error
        if ([string]::IsNullOrWhiteSpace($detail)) {
            $detail = "No WSL distributions are installed."
        }
        Write-Host ("[fail] WSL distributions: {0}" -f $detail)
        return 1
    }
    $availableNames = @($inventory.Distros | ForEach-Object { $_.Name }) -join ", "
    Write-Host ("[ok] WSL distributions: {0}" -f $availableNames)
    try {
        $null = Get-ColabSettings
    } catch {
        Write-Host ("[fail] Settings: {0}" -f $_.Exception.Message)
        $failures++
    }
    $selected = $null
    try {
        $selected = Resolve-ColabDistro -ForDoctor
        $versionLabel = "unknown WSL version"
        if ($null -ne $selected.Version) {
            $versionLabel = "WSL $($selected.Version)"
        }
        Write-Host ("[ok] Selected distribution: {0} ({1}, {2})" -f $selected.Name, $versionLabel, $selected.State)
    } catch {
        Write-Host ("[fail] Distribution selection: {0}" -f $_.Exception.Message)
        $failures++
    }
    if (Test-Path -LiteralPath $homePath) {
        Write-Host ("[ok] Windows integration directory: {0}" -f $homePath)
    } else {
        Write-Host ("[fail] Windows integration directory is missing: {0}" -f $homePath)
        $failures++
    }
    if ($env:COLAB_WIN_HOME) {
        Write-Host "[warn] PATH check skipped because COLAB_WIN_HOME is set."
        $warnings++
    } elseif (Test-ColabOnPath) {
        Write-Host "[ok] Integration directory is on the user PATH"
    } else {
        Write-Host ("[fail] Integration directory is not on the user PATH: {0}" -f $homePath)
        $failures++
    }
    if ($null -ne $selected) {
        try {
            $scriptLinuxPath = Get-ColabWslScriptLinuxPath -Distro $selected.Name
            Write-Host ("[ok] WSL helper script: {0}" -f $scriptLinuxPath)
        } catch {
            Write-Host ("[fail] WSL helper script: {0}" -f $_.Exception.Message)
            $failures++
            $selected = $null
        }
    }
    if ($null -ne $selected) {
        $result = Invoke-WslCapture -Arguments (New-ColabActionArguments -Distro $selected.Name -ScriptLinuxPath $scriptLinuxPath -Action "doctor")
        if (-not [string]::IsNullOrWhiteSpace($result.Output)) {
            Write-Host ""
            Write-Host $result.Output.TrimEnd()
        }
        if (-not [string]::IsNullOrWhiteSpace($result.Error)) {
            Write-Host $result.Error.TrimEnd()
        }
        if ($result.ExitCode -ne 0) {
            $failures++
        }
    }
    Write-Host ""
    if ($failures -eq 0) {
        Write-Host "Result: healthy ($warnings warning(s))"
        return 0
    }
    Write-Host ("Result: {0} failure(s), {1} warning(s)" -f $failures, $warnings)
    return 1
}

function Remove-ColabWindowsFiles {
    param(
        [Parameter(Mandatory = $true)]
        [string]$HomePath
    )
    $owned = @(
        "ColabWin.psm1",
        "colab.ps1",
        "colab.cmd",
        "README.md",
        "settings.json",
        (Join-Path "wsl" $script:WslScriptName)
    )
    $failed = @()
    foreach ($relative in $owned) {
        $file = Join-Path $HomePath $relative
        if (Test-Path -LiteralPath $file -PathType Leaf) {
            Remove-Item -LiteralPath $file -Force -ErrorAction SilentlyContinue
            if (Test-Path -LiteralPath $file) {
                $failed += $relative
            }
        }
    }
    $wslDirectory = Join-Path $HomePath "wsl"
    if ((Test-Path -LiteralPath $wslDirectory -PathType Container) -and (@(Get-ChildItem -LiteralPath $wslDirectory -Force).Count -eq 0)) {
        Remove-Item -LiteralPath $wslDirectory -Force -ErrorAction SilentlyContinue
        if (Test-Path -LiteralPath $wslDirectory) {
            $failed += "wsl"
        }
    }
    $directoryRemoved = $false
    if ($failed.Count -eq 0 -and (@(Get-ChildItem -LiteralPath $HomePath -Force).Count -eq 0)) {
        Remove-Item -LiteralPath $HomePath -Force -ErrorAction SilentlyContinue
        $directoryRemoved = -not (Test-Path -LiteralPath $HomePath)
    }
    return [pscustomobject]@{
        DirectoryRemoved = $directoryRemoved
        Failed           = $failed
    }
}

function Uninstall-ColabIntegration {
    param(
        [switch]$SkipWsl,
        [ref]$ExitCode
    )
    $script:LastExitCode = 0
    $homePath = Get-ColabIntegrationHome
    $wslSucceeded = $true
    if (-not $SkipWsl) {
        try {
            if ($null -ne $ExitCode) {
                Uninstall-ColabEnvironment -ExitCode $ExitCode
            } else {
                Uninstall-ColabEnvironment
            }
            if ($script:LastExitCode -ne 0) {
                $wslSucceeded = $false
                Write-Host ("[warn] WSL cleanup failed with exit code {0}." -f $script:LastExitCode)
            }
        } catch {
            $wslSucceeded = $false
            Write-Host ("[warn] Could not remove the WSL environment: {0}" -f $_.Exception.Message)
        }
    }
    if (-not $wslSucceeded) {
        Write-Host "The Windows launcher and saved distribution selection were kept so you can retry."
        Write-Host "To remove only the Windows side, run 'colab --windows uninstall --windows-only'."
        $script:LastExitCode = 1
        if ($null -ne $ExitCode) {
            $ExitCode.Value = $script:LastExitCode
        }
        return
    }
    $removedFromPath = Remove-ColabFromUserPath -Directory $homePath
    if ($removedFromPath) {
        Write-Host "Removed the integration directory from the user PATH."
    }
    $windowsFailed = $false
    if (Test-Path -LiteralPath $homePath) {
        $result = Remove-ColabWindowsFiles -HomePath $homePath
        if ($result.Failed.Count -gt 0) {
            $windowsFailed = $true
            Write-Host ("[fail] Could not remove: {0}" -f ($result.Failed -join ", "))
            Write-Host ("Close any program that is using '{0}' and run the uninstaller again." -f $homePath)
        } elseif ($result.DirectoryRemoved) {
            Write-Host ("Removed the Windows integration directory: {0}" -f $homePath)
        } else {
            Write-Host ("[warn] Kept '{0}' because it contains files the integration did not create." -f $homePath)
        }
    } else {
        Write-Host "The Windows integration directory is already absent."
    }
    Write-Host "Credentials and session state stored by the official CLI were left untouched."
    if ($windowsFailed) {
        $script:LastExitCode = 1
    } else {
        $script:LastExitCode = 0
    }
    if ($null -ne $ExitCode) {
        $ExitCode.Value = $script:LastExitCode
    }
}

function Show-WindowsUsage {
    $usage = @"
Usage: colab --windows <command> [options]

Commands:
  install                 Install or repair the CLI environment inside WSL
  update                  Upgrade the official CLI inside WSL
  doctor                  Diagnose WSL, distribution, and CLI problems
  distro [NAME]           List distributions or select one explicitly
  distro --default        Clear the saved distribution selection
  uninstall               Remove integration-owned files and environment
  uninstall --windows-only
                          Remove only the Windows launcher and PATH entry
  help                    Show this help

The default 'colab' commands are forwarded to the official Google Colab CLI
inside WSL 2. Examples:
  colab --help
  colab sessions
  colab new
  colab exec -f .\train.py
  colab stop

A saved selection from 'colab --windows distro NAME' takes precedence over
COLAB_WSL_DISTRO. Use 'colab --windows distro --default' to clear it.
"@
    Write-Host $usage
    return 0
}

function Invoke-WindowsCommand {
    param(
        [AllowEmptyCollection()]
        [AllowEmptyString()]
        [string[]]$Arguments = @(),
        [ref]$ExitCode
    )
    $script:LastExitCode = 0
    if ($Arguments.Count -eq 0 -or $Arguments[0] -eq "help" -or $Arguments[0] -eq "--help" -or $Arguments[0] -eq "-h") {
        $script:LastExitCode = Show-WindowsUsage
    } else {
        $command = $Arguments[0]
        switch ($command) {
            "install" {
                Install-ColabEnvironment
            }
            "update" {
                Update-ColabEnvironment
            }
            "doctor" {
                $script:LastExitCode = Get-ColabDoctor
            }
            "uninstall" {
                $skipWsl = $false
                if ($Arguments.Count -gt 1 -and ($Arguments[1] -eq "--windows-only" -or $Arguments[1] -eq "--skip-wsl")) {
                    $skipWsl = $true
                }
                Uninstall-ColabIntegration -SkipWsl:$skipWsl
            }
            "distro" {
                if ($Arguments.Count -eq 1) {
                    $script:LastExitCode = Show-ColabDistroList
                } else {
                    $name = $Arguments[1]
                    if ($name -eq "--default") {
                        Clear-ColabDistroSelection
                        Write-Host "Cleared the saved distribution selection."
                        $script:LastExitCode = 0
                    } else {
                        $selected = Set-ColabDistroSelection -Name $name
                        Write-Host ("Selected WSL distribution: {0}" -f $selected.Name)
                        $script:LastExitCode = 0
                    }
                }
            }
            default {
                [Console]::Error.WriteLine("[colab] Unknown --windows command '$command'. Run 'colab --windows help'.")
                $script:LastExitCode = 2
            }
        }
    }
    if ($null -ne $ExitCode) {
        $ExitCode.Value = $script:LastExitCode
    }
}

Export-ModuleMember -Function @(
    "Get-ColabIntegrationHome",
    "Get-ColabSettings",
    "Save-ColabSettings",
    "Get-WslExecutable",
    "ConvertTo-NativeArgument",
    "Join-NativeArguments",
    "ConvertFrom-WslOutputBytes",
    "ConvertFrom-WslDistroList",
    "Get-WslInventory",
    "Resolve-ColabDistro",
    "Resolve-WindowsPathToLinux",
    "ConvertTo-WslPath",
    "Convert-ColabArguments",
    "New-ColabInvocationArguments",
    "New-ColabActionArguments",
    "Get-ColabWslScriptLinuxPath",
    "Invoke-ColabEntry",
    "Invoke-WindowsCommand",
    "Install-ColabEnvironment",
    "Update-ColabEnvironment",
    "Uninstall-ColabEnvironment",
    "Get-ColabDoctor",
    "Set-ColabDistroSelection",
    "Clear-ColabDistroSelection",
    "Show-ColabDistroList",
    "Install-ColabShim",
    "Uninstall-ColabIntegration",
    "Test-ColabOnPath",
    "Add-ColabToUserPath",
    "Remove-ColabFromUserPath",
    "Update-UserPathValue",
    "Get-UserPathRegistryValue",
    "Set-UserPathRegistryValue",
    "Send-EnvironmentChangeNotification",
    "Test-NativeInvocationSafe"
)
