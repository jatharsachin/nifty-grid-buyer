@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"
title NIFTY Algo - Run Backtest

echo ============================================================
echo   NIFTY Algo - Run Backtest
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

call "_dates.bat" ask_range
echo.
echo Running the backtest from %START% to %END%...
echo.
python -m src.backtest.run --from "%START%" --to "%END%"
set "RC=%ERRORLEVEL%"
echo.
if not "%RC%"=="0" (
    echo The backtest could not run. The full error is shown above.
    pause
    exit /b 1
)

set "REPORT="
for /f "delims=" %%f in ('dir /b /o-d "runtime\backtest\report_*.md" 2^>nul') do (
    if not defined REPORT set "REPORT=%%f"
)
if defined REPORT (
    echo Opening the report: runtime\backtest\%REPORT%
    start "" "runtime\backtest\%REPORT%"
) else (
    echo No report was produced. Please check the messages above.
)
pause
exit /b 0
