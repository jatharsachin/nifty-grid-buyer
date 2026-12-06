@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"
title NIFTY Algo - Check Connection

echo ============================================================
echo   NIFTY Algo - Check Connection
echo ============================================================
echo.

call "_bootstrap.bat"
if errorlevel 1 (
    echo Something went wrong: first-time setup could not finish.
    pause
    exit /b 1
)
call "venv\Scripts\activate.bat"
if errorlevel 1 (
    echo Something went wrong: the Python environment could not be started.
    pause
    exit /b 1
)

echo Checking the connection to OpenAlgo...
echo.
python -m src.main --health > "%TEMP%\nifty_health.txt" 2>&1
set "RC=%ERRORLEVEL%"
type "%TEMP%\nifty_health.txt"
echo.
if not "%RC%"=="0" (
    echo Connection check: FAILED.
    echo OpenAlgo Desktop may be closed, or the API key in .env may be wrong.
    echo The full error is shown above.
    pause
    exit /b 1
)
echo Connection check: OK.
findstr /c:"analyze_mode" "%TEMP%\nifty_health.txt" > "%TEMP%\nifty_mode.txt" 2>nul
set "MODE_LINE="
set /p MODE_LINE=<"%TEMP%\nifty_mode.txt"
echo %MODE_LINE% | findstr /c:"true" >nul
if errorlevel 1 (
    echo Analyzer Mode: OFF.
) else (
    echo Analyzer Mode: ON.
)
echo.
echo Done. You can close this window.
pause
exit /b 0
