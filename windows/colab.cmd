@echo off
setlocal DisableDelayedExpansion
where pwsh.exe >nul 2>nul
if errorlevel 1 goto windows_powershell
pwsh.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0colab.ps1" %*
exit /b %ERRORLEVEL%
:windows_powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0colab.ps1" %*
exit /b %ERRORLEVEL%
