@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"
title NIFTY Algo - Create Desktop Shortcut

echo ============================================================
echo   NIFTY Algo - Create Desktop Shortcut
echo ============================================================
echo.

echo Creating a shortcut named "NIFTY Algo" on your desktop...
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ws = New-Object -ComObject WScript.Shell; $desktop = [Environment]::GetFolderPath('Desktop'); $link = Join-Path $desktop 'NIFTY Algo.lnk'; $sc = $ws.CreateShortcut($link); $sc.TargetPath = (Join-Path (Get-Location).Path 'START_HERE.bat'); $sc.WorkingDirectory = (Get-Location).Path; $sc.IconLocation = '%SystemRoot%\System32\shell32.dll,14'; $sc.Save(); Write-Host ('Shortcut created: ' + $link)"
if errorlevel 1 (
    echo Something went wrong: the shortcut could not be created.
    pause
    exit /b 1
)
echo.
echo Done. Look for "NIFTY Algo" on your desktop.
pause
exit /b 0
