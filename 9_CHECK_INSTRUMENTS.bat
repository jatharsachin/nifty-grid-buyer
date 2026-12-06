@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"
title NIFTY Algo - Check Instruments

echo ============================================================
echo   NIFTY Algo - Check Instruments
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

echo Loading the real NIFTY instrument list from OpenAlgo...
echo This works even when the market is closed.
echo.
python -m src.instruments --check
set "RC=%ERRORLEVEL%"
echo.
if not "%RC%"=="0" (
    echo The instrument check failed. The full error is shown above.
    pause
    exit /b 1
)
echo The instrument check passed.
pause
exit /b 0
