@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"
title NIFTY Algo - Start Algo Today

echo ============================================================
echo   NIFTY Algo - Start Algo Today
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

echo No real orders will be placed. Press Ctrl+C to stop.
echo.
python -m src.main
set "RC=%ERRORLEVEL%"
echo.
if "%RC%"=="130" (
    echo You stopped the algo.
    pause
    exit /b 0
)
if not "%RC%"=="0" (
    echo The algo stopped with an error. The full error is shown above.
    pause
    exit /b 1
)
echo The algo stopped normally.
pause
exit /b 0
