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

Describe "Native argument quoting" {
    It "leaves simple arguments unchanged" {
        Assert-Equal "value" (ConvertTo-NativeArgument "value")
    }

    It "quotes arguments containing spaces" {
        Assert-Equal '"a b"' (ConvertTo-NativeArgument "a b")
    }

    It "escapes embedded quotes" {
        Assert-Equal '"a\"b"' (ConvertTo-NativeArgument 'a"b')
    }

    It "doubles trailing backslashes before the closing quote" {
        Assert-Equal '"C:\path with space\\"' (ConvertTo-NativeArgument "C:\path with space\")
    }

    It "quotes empty arguments" {
        Assert-Equal '""' (ConvertTo-NativeArgument "")
    }

    It "preserves Unicode" {
        Assert-Equal "C:\Données\файл.txt" (ConvertTo-NativeArgument "C:\Données\файл.txt")
    }

    It "joins arguments without shell interpretation" {
        $joined = Join-NativeArguments @("wsl.exe", "-d", "My Distro", "--", "bash", "echo", 'a"b')
        Assert-Equal 'wsl.exe -d "My Distro" -- bash echo "a\"b"' $joined
    }
}

Describe "WSL output decoding" {
    It "decodes UTF-8 text" {
        $bytes = [System.Text.Encoding]::UTF8.GetBytes("Ubuntu`r`n")
        Assert-Equal "Ubuntu`r`n" (ConvertFrom-WslOutputBytes $bytes)
    }

    It "decodes UTF-16LE text emitted by wsl.exe" {
        $bytes = [System.Text.Encoding]::Unicode.GetBytes("Ubuntu`r`n")
        Assert-Equal "Ubuntu`r`n" (ConvertFrom-WslOutputBytes $bytes)
    }

    It "decodes UTF-16LE with a byte order mark" {
        $bytes = @(0xFF, 0xFE) + [System.Text.Encoding]::Unicode.GetBytes("Ubuntu")
        Assert-Equal "Ubuntu" (ConvertFrom-WslOutputBytes ([byte[]]$bytes))
    }

    It "returns an empty string for no output" {
        Assert-Equal "" (ConvertFrom-WslOutputBytes ([byte[]]@()))
    }
}

Describe "Windows to WSL path conversion" {
    It "passes an empty path through unchanged" {
        Assert-Equal "" (ConvertTo-WslPath -Path "" -Distro "Ubuntu" -WorkingDirectory "C:\work")
    }

    It "translates relative paths with spaces and Unicode" {
        $resolver = { param($root) "/mnt/c/" }
        $result = Resolve-WindowsPathToLinux -Path ".\my dir\ü.py" -WorkingDirectory "C:\work" -ResolveMountRoot $resolver
        Assert-Equal "/mnt/c/work/my dir/ü.py" $result
    }

    It "normalizes parent directory segments" {
        $resolver = { param($root) "/mnt/c/" }
        $result = Resolve-WindowsPathToLinux -Path "..\data\file.txt" -WorkingDirectory "C:\work\sub" -ResolveMountRoot $resolver
        Assert-Equal "/mnt/c/work/data/file.txt" $result
    }

    It "resolves the mount root for each drive" {
        $roots = New-Object System.Collections.Generic.List[string]
        $resolver = {
            param($root)
            [void]$roots.Add($root)
            if ($root -like "D:*") { return "/mnt/d/" }
            return "/mnt/c/"
        }
        Assert-Equal "/mnt/d/ml/train.py" (Resolve-WindowsPathToLinux -Path "D:\ml\train.py" -WorkingDirectory "C:\work" -ResolveMountRoot $resolver)
        Assert-True ($roots.Contains("D:\"))
    }

    It "honors a custom automount root" {
        $resolver = { param($root) "/c/" }
        Assert-Equal "/c/Users/me/file.txt" (Resolve-WindowsPathToLinux -Path "C:\Users\me\file.txt" -WorkingDirectory "C:\work" -ResolveMountRoot $resolver)
    }

    It "passes Linux paths through unchanged" {
        $resolver = { param($root) throw "should not be called" }
        Assert-Equal "/content/data.csv" (Resolve-WindowsPathToLinux -Path "/content/data.csv" -WorkingDirectory "C:\work" -ResolveMountRoot $resolver)
        Assert-Equal "~/data.csv" (Resolve-WindowsPathToLinux -Path "~/data.csv" -WorkingDirectory "C:\work" -ResolveMountRoot $resolver)
    }

    It "rejects UNC paths with a clear error" {
        $resolver = { param($root) "/mnt/c/" }
        Assert-Throws -Pattern "UNC" -Body {
            Resolve-WindowsPathToLinux -Path "\\server\share\file.txt" -WorkingDirectory "C:\work" -ResolveMountRoot $resolver
        }
    }

    It "asks WSL for the mount root and preserves Unicode" {
        $fake = New-FakeWsl
        $result = ConvertTo-WslPath -Path "C:\Users\Me\My Files\ü.py" -Distro "Ubuntu"
        Assert-Equal "/mnt/c/Users/Me/My Files/ü.py" $result
        $wslPathCalls = @(Get-FakeCalls $fake.LogPath | Where-Object { $_ -contains "wslpath" })
        Assert-Equal 1 $wslPathCalls.Count
        Assert-True ($wslPathCalls[0] -contains "--exec")
    }

    It "translates paths on other drives" {
        $fake = New-FakeWsl
        $result = ConvertTo-WslPath -Path "D:\data\logs\run 1.txt" -Distro "Ubuntu"
        Assert-Equal "/mnt/d/data/logs/run 1.txt" $result
    }

    It "caches the mount root per distribution and drive" {
        $fake = New-FakeWsl
        $null = ConvertTo-WslPath -Path "C:\one.txt" -Distro "Ubuntu"
        $null = ConvertTo-WslPath -Path "C:\two.txt" -Distro "Ubuntu"
        $wslPathCalls = @(Get-FakeCalls $fake.LogPath | Where-Object { $_ -contains "wslpath" })
        Assert-Equal 1 $wslPathCalls.Count
    }
}

Describe "CLI argument translation" {
    It "translates exec file and output image paths" {
        $converter = { param($path) "<$path>" }
        $arguments = @("exec", "-f", ".\my dir\train.py", "--output-image", "C:\out dir\plot.png")
        $result = Convert-ColabArguments -Arguments $arguments -WorkingDirectory "C:\work" -PathConverter $converter
        Assert-SequenceEqual @("exec", "-f", "<.\my dir\train.py>", "--output-image", "<C:\out dir\plot.png>") $result
    }

    It "translates inline path options" {
        $converter = { param($path) "<$path>" }
        $result = Convert-ColabArguments -Arguments @("exec", "--file=.\train.py") -WorkingDirectory "C:\work" -PathConverter $converter
        Assert-SequenceEqual @("exec", "--file=<.\train.py>") $result
    }

    It "translates global config paths before the subcommand" {
        $converter = { param($path) "<$path>" }
        $result = Convert-ColabArguments -Arguments @("--auth", "adc", "--config", ".\state.json", "-c=.\client.json", "sessions") -WorkingDirectory "C:\work" -PathConverter $converter
        Assert-SequenceEqual @("--auth", "adc", "--config", "<.\state.json>", "-c=<.\client.json>", "sessions") $result
    }

    It "translates the upload source but not the remote path" {
        $converter = { param($path) if ($path.StartsWith("/")) { $path } else { "<$path>" } }
        $result = Convert-ColabArguments -Arguments @("upload", "-s", "my session", "C:\My Files\ü.csv", "/content/data.csv") -WorkingDirectory "C:\work" -PathConverter $converter
        Assert-SequenceEqual @("upload", "-s", "my session", "<C:\My Files\ü.csv>", "/content/data.csv") $result
    }

    It "translates the download destination only" {
        $converter = { param($path) if ($path.StartsWith("/")) { $path } else { "<$path>" } }
        $result = Convert-ColabArguments -Arguments @("download", "/content/model.bin", ".\out\model.bin") -WorkingDirectory "C:\work" -PathConverter $converter
        Assert-SequenceEqual @("download", "/content/model.bin", "<.\out\model.bin>") $result
    }

    It "translates the run script and leaves script arguments alone" {
        $converter = { param($path) "<$path>" }
        $result = Convert-ColabArguments -Arguments @("run", ".\train.py", "--epochs", "5", "C:\data\input.csv") -WorkingDirectory "C:\work" -PathConverter $converter
        Assert-SequenceEqual @("run", "<.\train.py>", "--epochs", "5", "C:\data\input.csv") $result
    }

    It "translates ssh identity paths and preserves the remote command" {
        $converter = { param($path) "<$path>" }
        $result = Convert-ColabArguments -Arguments @("ssh", "-i", "C:\keys\id_ed25519", "-s", "box", "--", "cat", "C:\remote-looking.txt") -WorkingDirectory "C:\work" -PathConverter $converter
        Assert-SequenceEqual @("ssh", "-i", "<C:\keys\id_ed25519>", "-s", "box", "--", "cat", "C:\remote-looking.txt") $result
    }

    It "translates install requirements and log output paths" {
        $converter = { param($path) "<$path>" }
        Assert-SequenceEqual @("install", "-r", "<.\requirements.txt>") (Convert-ColabArguments -Arguments @("install", "-r", ".\requirements.txt") -WorkingDirectory "C:\work" -PathConverter $converter)
        Assert-SequenceEqual @("log", "-s", "box", "-o", "<.\history.md>") (Convert-ColabArguments -Arguments @("log", "-s", "box", "-o", ".\history.md") -WorkingDirectory "C:\work" -PathConverter $converter)
    }

    It "does not translate option values that are not paths" {
        $converter = { param($path) "<$path>" }
        $result = Convert-ColabArguments -Arguments @("new", "-s", "C:\not-a-path", "--gpu", "T4") -WorkingDirectory "C:\work" -PathConverter $converter
        Assert-SequenceEqual @("new", "-s", "C:\not-a-path", "--gpu", "T4") $result
    }

    It "leaves unknown commands untouched for forward compatibility" {
        $converter = { param($path) "<$path>" }
        $result = Convert-ColabArguments -Arguments @("future", "--file", ".\x.py", "value") -WorkingDirectory "C:\work" -PathConverter $converter
        Assert-SequenceEqual @("future", "--file", ".\x.py", "value") $result
    }

    It "passes Linux paths through the converter unchanged" {
        $converter = { param($path) if ($path.StartsWith("/")) { $path } else { "<$path>" } }
        $result = Convert-ColabArguments -Arguments @("exec", "-f", "/content/remote.py") -WorkingDirectory "C:\work" -PathConverter $converter
        Assert-SequenceEqual @("exec", "-f", "/content/remote.py") $result
    }

    It "keeps an empty path value attached to its option" {
        $converter = { param($path) if ($path.Length -eq 0) { $path } else { "<$path>" } }
        $result = Convert-ColabArguments -Arguments @("exec", "--file=") -WorkingDirectory "C:\work" -PathConverter $converter
        Assert-SequenceEqual @("exec", "--file=") $result
    }

    It "keeps an empty argument element" {
        $converter = { param($path) $path }
        $result = Convert-ColabArguments -Arguments @("exec", "-f", "") -WorkingDirectory "C:\work" -PathConverter $converter
        Assert-SequenceEqual @("exec", "-f", "") $result
    }
}

Describe "WSL invocation construction" {
    It "builds a run invocation with distro, working directory, and arguments" {
        $result = New-ColabInvocationArguments -Distro "Ubuntu" -WorkingDirectory "C:\work" -ScriptLinuxPath "/mnt/c/windows/wsl/colab-win.sh" -Arguments @("exec", "-f", "/mnt/c/work/train.py")
        Assert-SequenceEqual @("-d", "Ubuntu", "--cd", "C:\work", "--exec", "bash", "/mnt/c/windows/wsl/colab-win.sh", "run", "exec", "-f", "/mnt/c/work/train.py") $result
    }

    It "adds isolated installer environment variables when requested" {
        $previousPython = $env:COLAB_WIN_PYTHON
        $previousSpec = $env:COLAB_WIN_PACKAGE_SPEC
        try {
            $env:COLAB_WIN_PYTHON = "3.12"
            $env:COLAB_WIN_PACKAGE_SPEC = "google-colab-cli==0.8.1"
            $result = New-ColabActionArguments -Distro "Ubuntu" -ScriptLinuxPath "/mnt/c/colab-win.sh" -Action "install"
            Assert-SequenceEqual @("-d", "Ubuntu", "--exec", "env", "COLAB_WIN_PYTHON=3.12", "COLAB_WIN_PACKAGE_SPEC=google-colab-cli==0.8.1", "bash", "/mnt/c/colab-win.sh", "install") $result
        } finally {
            $env:COLAB_WIN_PYTHON = $previousPython
            $env:COLAB_WIN_PACKAGE_SPEC = $previousSpec
        }
    }

    It "uses the native invocation when the arguments are safe" {
        Assert-True (Test-NativeInvocationSafe -Arguments @("exec", "-f", "C:\work\train.py"))
        Assert-True (Test-NativeInvocationSafe -Arguments @("exec", 'price$USD'))
        Assert-True (Test-NativeInvocationSafe -Arguments @("exec", "C:\path with space\train.py"))
    }

    It "detects arguments that the native invocation cannot preserve" {
        Assert-False (Test-NativeInvocationSafe -Arguments @('a"b'))
        Assert-False (Test-NativeInvocationSafe -Arguments @('C:\path with space\'))
        Assert-False (Test-NativeInvocationSafe -Arguments @(""))
    }
}

Describe "User PATH updates" {
    It "preserves expandable entries when adding and removing the integration directory" {
        $value = "%TOOLS_HOME%\bin;C:\existing"
        $added = Update-UserPathValue -Value $value -Directory "C:\colab-cli-win"
        Assert-Equal "%TOOLS_HOME%\bin;C:\existing;C:\colab-cli-win" $added
        $removed = Update-UserPathValue -Value $added -Directory "C:\colab-cli-win" -Remove
        Assert-Equal "%TOOLS_HOME%\bin;C:\existing" $removed
    }

    It "does not add a duplicate directory or remove a missing one" {
        Assert-Equal $null (Update-UserPathValue -Value "C:\one;C:\colab-cli-win" -Directory "C:\colab-cli-win")
        Assert-Equal $null (Update-UserPathValue -Value "C:\one" -Directory "C:\colab-cli-win" -Remove)
    }

    It "notifies the shell after changing the user PATH" {
        Send-EnvironmentChangeNotification
        Assert-True ($null -ne ("ColabWin.NativeMethods" -as [type]))
    }
}
