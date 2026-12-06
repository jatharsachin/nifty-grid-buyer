@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"
title NIFTY Algo - Analyzer Mode

echo ============================================================
echo   NIFTY Algo - Analyzer Mode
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

echo Paper orders only. Analyzer Mode must be ON in OpenAlgo.
echo.
set "CONFIRM="
set /p "CONFIRM=Type YES in capitals to continue: "
if not "!CONFIRM!"=="YES" (
    echo Cancelled. No orders were placed.
    pause
    exit /b 0
)

echo.
echo Starting in Analyzer mode. Press Ctrl+C to stop.
echo.
python -m src.main --analyzer-confirmed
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
