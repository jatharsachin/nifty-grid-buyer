@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"
title NIFTY Algo - Today Summary

echo ============================================================
echo   NIFTY Algo - Today Summary
echo ============================================================
echo.

set "TODAY="
powershell -NoProfile -Command "(Get-Date).ToString('yyyy-MM-dd')" > "%TEMP%\nifty_today.txt" 2>nul
set /p TODAY=<"%TEMP%\nifty_today.txt"
if not defined TODAY (
    echo Could not determine today's date.
    pause
    exit /b 1
)

echo Today is %TODAY%.
echo.
echo --- Last 20 lines of today's dry-run journal ---
if exist "runtime\journal_dryrun.csv" (
    powershell -NoProfile -Command "$rows = Get-Content -LiteralPath 'runtime/journal_dryrun.csv' | Where-Object { $_ -like '%TODAY%*' }; if ($rows) { $rows | Select-Object -Last 20 } else { 'No journal entries for today yet.' }"
) else (
    echo No dry-run journal exists yet.
)
echo.
echo --- Files recorded today under runtime\recordings ---
if exist "runtime\recordings" (
    powershell -NoProfile -Command "$files = Get-ChildItem -LiteralPath 'runtime/recordings' -Recurse -File -ErrorAction SilentlyContinue | Where-Object { $_.LastWriteTime.Date -eq (Get-Date).Date }; if ($files) { $files | ForEach-Object { $_.FullName } } else { 'No files were recorded today.' }"
) else (
    echo No recordings folder exists yet.
)
echo.
if not exist "runtime\journal_dryrun.csv" (
    if not exist "runtime\recordings" (
        echo The algo has not run today.
    )
)
pause
exit /b 0
