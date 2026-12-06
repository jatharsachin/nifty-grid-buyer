@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"
title NIFTY Algo - Download Historical Data

echo ============================================================
echo   NIFTY Algo - Download Historical Data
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
echo Downloading data from %START% to %END%...
echo.
python -m src.backtest.download --from "%START%" --to "%END%"
set "RC=%ERRORLEVEL%"
echo.
if not "%RC%"=="0" (
    echo The download stopped with an error. The full error is shown above.
    pause
    exit /b 1
)
echo The coverage summary is printed above.
echo It is also saved as coverage.json inside each date folder under runtime\backtest\data.
pause
exit /b 0
