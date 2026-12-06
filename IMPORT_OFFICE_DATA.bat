@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"
title NIFTY Algo - Import Office PC Data

echo ============================================================
echo   NIFTY Algo - Import Office PC Data
echo ============================================================
echo.

set "TODAY="
powershell -NoProfile -Command "(Get-Date).ToString('yyyy-MM-dd')" > "%TEMP%\nifty_import_today.txt" 2>nul
set /p TODAY=<"%TEMP%\nifty_import_today.txt"

echo Drag and drop the exported ZIP into this window, then press Enter.
echo.
set "ZIP_PATH="
set /p "ZIP_PATH=ZIP file: "
if not defined ZIP_PATH goto :cancelled
set "ZIP_PATH=!ZIP_PATH:"=!"
if not exist "!ZIP_PATH!" goto :missing

set "IMPORT_DIR=%TEMP%\nifty_import_%RANDOM%"
mkdir "%IMPORT_DIR%" 2>nul
powershell -NoProfile -Command "Expand-Archive -LiteralPath $env:ZIP_PATH -DestinationPath $env:IMPORT_DIR -Force"
if errorlevel 1 goto :bad_zip

if not exist "%IMPORT_DIR%\runtime\recordings" goto :bad_zip
set "ANY_DATE="
for /f "delims=" %%d in ('dir /b /ad "%IMPORT_DIR%\runtime\recordings" 2^>nul') do set "ANY_DATE=1"
if not defined ANY_DATE goto :bad_zip

set "CONFLICT="
for /f "delims=" %%d in ('dir /b /ad "%IMPORT_DIR%\runtime\recordings" 2^>nul') do (
    if exist "runtime\recordings\%%d" (
        echo A recording folder already exists for this date:
        echo   Existing: runtime\recordings\%%d
        echo   Incoming: %IMPORT_DIR%\runtime\recordings\%%d
        set "CONFLICT=1"
    )
)
if defined CONFLICT (
    echo.
    echo Nothing was imported. Move or rename the existing folder and try again.
    echo The temporary extraction folder was kept for inspection:
    echo   %IMPORT_DIR%
    echo.
    pause
    exit /b 1
)

if not exist "runtime\recordings" mkdir "runtime\recordings"
echo.
for /f "delims=" %%d in ('dir /b /ad "%IMPORT_DIR%\runtime\recordings" 2^>nul') do (
    rem Never copy env files, acknowledgements or databases, even from a malformed ZIP.
    robocopy "%IMPORT_DIR%\runtime\recordings\%%d" "runtime\recordings\%%d" /E /XF .env LIVE_TRADING_ACK.txt *.db *.db-wal *.db-shm /NFL /NDL /NJH /NJS /NP >nul
    if !ERRORLEVEL! GEQ 8 (
        echo Something went wrong while copying %%d.
    ) else (
        echo Imported recording date: %%d
    )
)

set "EXPORT_DATE=%TODAY%"
if exist "%IMPORT_DIR%\EXPORT_INFO.txt" (
    for /f "tokens=3" %%a in ('findstr /b /c:"Export date:" "%IMPORT_DIR%\EXPORT_INFO.txt"') do set "EXPORT_DATE=%%a"
)
if not defined EXPORT_DATE set "EXPORT_DATE=%TODAY%"
set "OFFICE_DIR=runtime\office_imports\%EXPORT_DATE%"
if not exist "%OFFICE_DIR%" mkdir "%OFFICE_DIR%"
if exist "%IMPORT_DIR%\runtime\journal_dryrun.csv" copy /Y "%IMPORT_DIR%\runtime\journal_dryrun.csv" "%OFFICE_DIR%\journal_dryrun.csv" >nul
if exist "%IMPORT_DIR%\runtime\journal_analyzer.csv" copy /Y "%IMPORT_DIR%\runtime\journal_analyzer.csv" "%OFFICE_DIR%\journal_analyzer.csv" >nul
if exist "%IMPORT_DIR%\runtime\logs\strategy_dryrun.jsonl" copy /Y "%IMPORT_DIR%\runtime\logs\strategy_dryrun.jsonl" "%OFFICE_DIR%\strategy_dryrun.jsonl" >nul
if exist "%IMPORT_DIR%\runtime\logs\strategy_analyzer.jsonl" copy /Y "%IMPORT_DIR%\runtime\logs\strategy_analyzer.jsonl" "%OFFICE_DIR%\strategy_analyzer.jsonl" >nul
echo.
echo Office journals and logs were stored separately under:
echo   %OFFICE_DIR%

rmdir /s /q "%IMPORT_DIR%"
echo.
echo Import complete. These dates are now available for recorded-data replay.
echo.
pause
exit /b 0

:cancelled
echo Nothing was entered. Nothing was imported.
echo.
pause
exit /b 0

:missing
echo The ZIP file was not found:
echo   !ZIP_PATH!
echo.
pause
exit /b 1

:bad_zip
echo Something went wrong: the ZIP is not a valid export, or it contains no runtime\recordings folder.
echo The temporary extraction folder was kept for inspection:
echo   %IMPORT_DIR%
echo.
pause
exit /b 1
