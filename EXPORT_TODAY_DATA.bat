@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"
title NIFTY Algo - Export Today's Data

echo ============================================================
echo   NIFTY Algo - Export Today's Data
echo ============================================================
echo.

echo Stop the algo with Ctrl+C before exporting.
echo.
set "CONFIRM="
set /p "CONFIRM=Type YES in capitals to continue: "
if not "!CONFIRM!"=="YES" (
    echo Cancelled. Nothing was exported.
    pause
    exit /b 0
)

set "TODAY="
powershell -NoProfile -Command "(Get-Date).ToString('yyyy-MM-dd')" > "%TEMP%\nifty_export_today.txt" 2>nul
set /p TODAY=<"%TEMP%\nifty_export_today.txt"
if not defined TODAY (
    echo Something went wrong: today's date could not be determined.
    pause
    exit /b 1
)
set "HHMM="
powershell -NoProfile -Command "(Get-Date).ToString('HHmm')" > "%TEMP%\nifty_export_hhmm.txt" 2>nul
set /p HHMM=<"%TEMP%\nifty_export_hhmm.txt"
if not defined HHMM set "HHMM=0000"
set "NOWTIME="
powershell -NoProfile -Command "(Get-Date).ToString('yyyy-MM-dd HH:mm:ss')" > "%TEMP%\nifty_export_stamp.txt" 2>nul
set /p NOWTIME=<"%TEMP%\nifty_export_stamp.txt"

set "SOURCE=runtime\recordings\%TODAY%"
if not exist "%SOURCE%" (
    echo No recording data was found for today.
    pause
    exit /b 0
)
set "HAS_FILES="
for /f "delims=" %%f in ('dir /b "%SOURCE%" 2^>nul') do set "HAS_FILES=1"
if not defined HAS_FILES (
    echo No recording data was found for today.
    pause
    exit /b 0
)

set "EXPORT_DIR=%TEMP%\nifty_export_%TODAY%_%HHMM%_%RANDOM%"
if not exist "%EXPORT_DIR%\runtime\recordings" mkdir "%EXPORT_DIR%\runtime\recordings"
if not exist "%EXPORT_DIR%\runtime\logs" mkdir "%EXPORT_DIR%\runtime\logs"
if not exist "%EXPORT_DIR%\runtime" (
    echo Something went wrong: the temporary export folder could not be created.
    pause
    exit /b 1
)

xcopy "%SOURCE%" "%EXPORT_DIR%\runtime\recordings\%TODAY%\" /E /I /Q /Y >nul
if errorlevel 1 (
    echo Something went wrong: the recording files could not be copied.
    pause
    exit /b 1
)

if exist "runtime\journal_dryrun.csv" copy /Y "runtime\journal_dryrun.csv" "%EXPORT_DIR%\runtime\" >nul
if exist "runtime\journal_analyzer.csv" copy /Y "runtime\journal_analyzer.csv" "%EXPORT_DIR%\runtime\" >nul
if exist "runtime\logs\strategy_dryrun.jsonl" copy /Y "runtime\logs\strategy_dryrun.jsonl" "%EXPORT_DIR%\runtime\logs\" >nul
if exist "runtime\logs\strategy_analyzer.jsonl" copy /Y "runtime\logs\strategy_analyzer.jsonl" "%EXPORT_DIR%\runtime\logs\" >nul

set "LIST_FILE=%TEMP%\nifty_export_list.txt"
dir /b /s "%EXPORT_DIR%" > "%LIST_FILE%" 2>nul
(
    echo Export date: %TODAY%
    echo Created at: %NOWTIME%
    echo Computer: %COMPUTERNAME%
    echo.
    echo Included files:
    type "%LIST_FILE%"
) > "%EXPORT_DIR%\EXPORT_INFO.txt"

set "DESKTOP="
powershell -NoProfile -Command "[Environment]::GetFolderPath('Desktop')" > "%TEMP%\nifty_desktop.txt" 2>nul
set /p DESKTOP=<"%TEMP%\nifty_desktop.txt"
if not defined DESKTOP (
    echo Something went wrong: the Desktop folder could not be found.
    pause
    exit /b 1
)
set "ZIP_PATH=%DESKTOP%\NIFTY_ALGO_DATA_%TODAY%_%HHMM%.zip"
if exist "%ZIP_PATH%" set "ZIP_PATH=%DESKTOP%\NIFTY_ALGO_DATA_%TODAY%_%HHMM%_%RANDOM%.zip"

powershell -NoProfile -Command "Compress-Archive -Path (Join-Path $env:EXPORT_DIR '*') -DestinationPath $env:ZIP_PATH -Force"
if errorlevel 1 (
    echo Something went wrong: the ZIP file could not be created.
    pause
    exit /b 1
)

echo.
echo SHA256 checksum:
powershell -NoProfile -Command "(Get-FileHash -Algorithm SHA256 -LiteralPath $env:ZIP_PATH).Hash"
echo.

rmdir /s /q "%EXPORT_DIR%"

echo Export complete. Copy this ZIP to Google Drive, OneDrive or USB.
echo.
echo ZIP file:
echo   %ZIP_PATH%
pause
exit /b 0
