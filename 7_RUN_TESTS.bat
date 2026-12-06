@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"
title NIFTY Algo - Run All Tests

echo ============================================================
echo   NIFTY Algo - Run All Tests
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

echo Running the tests. This can take a minute.
echo.
python -m pytest -q
set "RC=%ERRORLEVEL%"
echo.
if not "%RC%"=="0" (
    echo Tests FAILED. Please take a screenshot and send it to your developer.
    pause
    exit /b 1
)
echo Tests PASSED. Everything looks good.
pause
exit /b 0
