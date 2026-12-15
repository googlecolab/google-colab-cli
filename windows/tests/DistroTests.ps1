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

Describe "WSL distribution list parsing" {
    It "parses names, states, versions, and the default marker" {
        $text = "  NAME            STATE           VERSION`r`n* Ubuntu 22.04    Stopped         2`r`n  Debian          Running         2`r`n  Legacy          Stopped         1"
        $distros = @(ConvertFrom-WslDistroList $text)
        Assert-Equal 3 $distros.Count
        Assert-Equal "Ubuntu 22.04" $distros[0].Name
        Assert-Equal "Stopped" $distros[0].State
        Assert-Equal 2 $distros[0].Version
        Assert-True $distros[0].IsDefault
        Assert-Equal "Debian" $distros[1].Name
        Assert-False $distros[1].IsDefault
        Assert-Equal 1 $distros[2].Version
    }

    It "ignores headers, blank lines, and install messages" {
        $text = "`r`nWindows Subsystem for Linux has no installed distributions.`r`n`r`n"
        Assert-Equal 0 (@(ConvertFrom-WslDistroList $text)).Count
    }

    It "handles empty input" {
        Assert-Equal 0 (@(ConvertFrom-WslDistroList "")).Count
    }
}

Describe "WSL inventory detection" {
    It "detects distributions and the default" {
        $fake = New-FakeWsl -Distros @(
            [pscustomobject]@{ Name = "Ubuntu"; State = "Stopped"; Version = 2; IsDefault = $true },
            [pscustomobject]@{ Name = "Debian"; State = "Running"; Version = 2; IsDefault = $false }
        )
        $inventory = Get-WslInventory
        Assert-True $inventory.Available
        Assert-Equal 2 $inventory.Distros.Count
        Assert-Equal "Ubuntu" $inventory.Default.Name
        Assert-Equal "Debian" $inventory.Distros[1].Name
    }

    It "decodes the UTF-16 output produced by wsl.exe on some Windows builds" {
        $fake = New-FakeWsl -Utf16 -Distros @(
            [pscustomobject]@{ Name = "Ubuntu"; State = "Stopped"; Version = 2; IsDefault = $true }
        )
        $inventory = Get-WslInventory
        Assert-Equal 1 $inventory.Distros.Count
        Assert-Equal "Ubuntu" $inventory.Distros[0].Name
    }

    It "reports an empty inventory when no distributions exist" {
        $fake = New-FakeWsl
        $env:COLAB_WIN_FAKE_DISTROS = "[]"
        $inventory = Get-WslInventory
        Assert-Equal 0 $inventory.Distros.Count
    }
}

Describe "Distribution selection" {
    It "uses the default WSL distribution" {
        $fake = New-FakeWsl -Distros @(
            [pscustomobject]@{ Name = "Ubuntu"; State = "Stopped"; Version = 2; IsDefault = $true },
            [pscustomobject]@{ Name = "Debian"; State = "Stopped"; Version = 2; IsDefault = $false }
        )
        $selected = Resolve-ColabDistro
        Assert-Equal "Ubuntu" $selected.Name
        Assert-Equal 2 $selected.Version
    }

    It "honors an explicit distribution over environment and settings" {
        $fake = New-FakeWsl -Distros @(
            [pscustomobject]@{ Name = "Ubuntu"; State = "Stopped"; Version = 2; IsDefault = $true },
            [pscustomobject]@{ Name = "Debian"; State = "Stopped"; Version = 2; IsDefault = $false }
        )
        $env:COLAB_WSL_DISTRO = "Ubuntu"
        $env:COLAB_WIN_HOME = New-TestDirectory
        Save-ColabSettings -Distro "Ubuntu"
        $selected = Resolve-ColabDistro -ExplicitDistro "Debian"
        Assert-Equal "Debian" $selected.Name
    }

    It "honors the COLAB_WSL_DISTRO environment variable when nothing is saved" {
        $fake = New-FakeWsl -Distros @(
            [pscustomobject]@{ Name = "Ubuntu"; State = "Stopped"; Version = 2; IsDefault = $true },
            [pscustomobject]@{ Name = "Debian"; State = "Stopped"; Version = 2; IsDefault = $false }
        )
        $env:COLAB_WIN_HOME = New-TestDirectory
        $env:COLAB_WSL_DISTRO = "Debian"
        Assert-Equal "Debian" (Resolve-ColabDistro).Name
    }

    It "keeps an explicit saved selection ahead of COLAB_WSL_DISTRO" {
        $fake = New-FakeWsl -Distros @(
            [pscustomobject]@{ Name = "Ubuntu"; State = "Stopped"; Version = 2; IsDefault = $true },
            [pscustomobject]@{ Name = "Debian"; State = "Stopped"; Version = 2; IsDefault = $false }
        )
        $env:COLAB_WIN_HOME = New-TestDirectory
        $env:COLAB_WSL_DISTRO = "Debian"
        $null = Set-ColabDistroSelection -Name "Ubuntu"
        Assert-Equal "Ubuntu" (Resolve-ColabDistro).Name
    }

    It "honors the saved distribution selection" {
        $fake = New-FakeWsl -Distros @(
            [pscustomobject]@{ Name = "Ubuntu"; State = "Stopped"; Version = 2; IsDefault = $true },
            [pscustomobject]@{ Name = "Debian"; State = "Stopped"; Version = 2; IsDefault = $false }
        )
        $env:COLAB_WIN_HOME = New-TestDirectory
        Save-ColabSettings -Distro "Debian"
        Assert-Equal "Debian" (Resolve-ColabDistro).Name
    }

    It "ignores WSL 1 distributions when choosing a fallback" {
        $fake = New-FakeWsl -Distros @(
            [pscustomobject]@{ Name = "docker-desktop"; State = "Running"; Version = 2; IsDefault = $true },
            [pscustomobject]@{ Name = "Ubuntu"; State = "Stopped"; Version = 2; IsDefault = $false },
            [pscustomobject]@{ Name = "Legacy"; State = "Stopped"; Version = 1; IsDefault = $false }
        )
        $env:COLAB_WIN_HOME = New-TestDirectory
        Assert-Equal "Ubuntu" (Resolve-ColabDistro).Name
    }

    It "rejects an unknown explicit distribution with available names" {
        $fake = New-FakeWsl -Distros @(
            [pscustomobject]@{ Name = "Ubuntu"; State = "Stopped"; Version = 2; IsDefault = $true }
        )
        Assert-Throws -Pattern "not found" -Body { Resolve-ColabDistro -ExplicitDistro "Fedora" }
        Assert-Throws -Pattern "Ubuntu" -Body { Resolve-ColabDistro -ExplicitDistro "Fedora" }
    }

    It "rejects a WSL 1 distribution" {
        $fake = New-FakeWsl -Distros @(
            [pscustomobject]@{ Name = "Legacy"; State = "Stopped"; Version = 1; IsDefault = $true }
        )
        Assert-Throws -Pattern "requires WSL 2" -Body { Resolve-ColabDistro }
    }

    It "falls back to the single usable distribution when the default is docker-desktop" {
        $fake = New-FakeWsl -Distros @(
            [pscustomobject]@{ Name = "docker-desktop"; State = "Stopped"; Version = 2; IsDefault = $true },
            [pscustomobject]@{ Name = "Ubuntu"; State = "Stopped"; Version = 2; IsDefault = $false }
        )
        Assert-Equal "Ubuntu" (Resolve-ColabDistro).Name
    }

    It "fails when the default is docker-desktop and several distributions are usable" {
        $fake = New-FakeWsl -Distros @(
            [pscustomobject]@{ Name = "docker-desktop"; State = "Stopped"; Version = 2; IsDefault = $true },
            [pscustomobject]@{ Name = "Ubuntu"; State = "Stopped"; Version = 2; IsDefault = $false },
            [pscustomobject]@{ Name = "Debian"; State = "Stopped"; Version = 2; IsDefault = $false }
        )
        Assert-Throws -Pattern "No usable default" -Body { Resolve-ColabDistro }
    }

    It "fails clearly when no distributions are installed" {
        $fake = New-FakeWsl
        $env:COLAB_WIN_FAKE_DISTROS = "[]"
        $env:COLAB_WIN_HOME = New-TestDirectory
        Assert-Throws -Pattern "No WSL distributions are installed" -Body { Resolve-ColabDistro }
    }

    It "fails clearly when wsl.exe is missing" {
        $env:COLAB_WIN_WSL = Join-Path (New-TestDirectory) "missing-wsl.exe"
        Assert-Throws -Pattern "not available|not found" -Body { Resolve-ColabDistro }
    }
}

Describe "Distribution settings" {
    It "saves and loads the selected distribution" {
        $env:COLAB_WIN_HOME = New-TestDirectory
        $fake = New-FakeWsl -Distros @(
            [pscustomobject]@{ Name = "Ubuntu"; State = "Stopped"; Version = 2; IsDefault = $true },
            [pscustomobject]@{ Name = "Debian"; State = "Stopped"; Version = 2; IsDefault = $false }
        )
        $selected = Set-ColabDistroSelection -Name "Debian"
        Assert-Equal "Debian" $selected.Name
        Assert-Equal "Debian" (Get-ColabSettings).Distro
        Assert-True (Test-Path -LiteralPath (Join-Path $env:COLAB_WIN_HOME "settings.json"))
    }

    It "clears the saved distribution" {
        $env:COLAB_WIN_HOME = New-TestDirectory
        Save-ColabSettings -Distro "Debian"
        Clear-ColabDistroSelection
        Assert-Equal $null (Get-ColabSettings).Distro
    }

    It "rejects selecting an unknown distribution" {
        $env:COLAB_WIN_HOME = New-TestDirectory
        $fake = New-FakeWsl
        Assert-Throws -Pattern "not found" -Body { Set-ColabDistroSelection -Name "Fedora" }
    }

    It "refuses to select a WSL 1 distribution" {
        $env:COLAB_WIN_HOME = New-TestDirectory
        $fake = New-FakeWsl -Distros @(
            [pscustomobject]@{ Name = "Legacy"; State = "Stopped"; Version = 1; IsDefault = $true }
        )
        Assert-Throws -Pattern "WSL 2" -Body { Set-ColabDistroSelection -Name "Legacy" }
    }

    It "lists distributions with default and selected markers" {
        $env:COLAB_WIN_HOME = New-TestDirectory
        $fake = New-FakeWsl -Distros @(
            [pscustomobject]@{ Name = "Ubuntu"; State = "Stopped"; Version = 2; IsDefault = $true },
            [pscustomobject]@{ Name = "Debian"; State = "Stopped"; Version = 2; IsDefault = $false }
        )
        Save-ColabSettings -Distro "Debian"
        $output = (& { Show-ColabDistroList }) 6>&1 | Out-String
        Assert-Match -Pattern "Ubuntu.*default" -Text $output
        Assert-Match -Pattern "Debian.*selected" -Text $output
    }
}
