@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"
title NIFTY Algo - Main Menu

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

:menu
cls
echo ============================================================
echo   NIFTY Algo - Main Menu
echo ============================================================
echo.
echo   1. Check connection (health check)
echo   2. Start algo for today (dry-run, no orders)
echo   3. Start algo in Analyzer mode (paper orders)
echo   4. Download historical data
echo   5. Run backtest and open the report
echo   6. Replay recorded days
echo   7. Run all tests
echo   8. Show today's summary
echo   9. Check instruments (works on holidays)
echo   10. Export today's data for Home PC
echo   11. Import Office PC data
echo   0. Exit
echo.
set "CHOICE="
set /p "CHOICE=Type a number and press Enter: "
if not defined CHOICE goto menu
if "!CHOICE!"=="1" goto opt1
if "!CHOICE!"=="2" goto opt2
if "!CHOICE!"=="3" goto opt3
if "!CHOICE!"=="4" goto opt4
if "!CHOICE!"=="5" goto opt5
if "!CHOICE!"=="6" goto opt6
if "!CHOICE!"=="7" goto opt7
if "!CHOICE!"=="8" goto opt8
if "!CHOICE!"=="9" goto opt9
if "!CHOICE!"=="10" goto opt10
if "!CHOICE!"=="11" goto opt11
if "!CHOICE!"=="0" goto goodbye
echo Please type a number from the list.
pause
goto menu

:reminder
echo.
echo Make sure OpenAlgo Desktop is open and FYERS is logged in.
pause
exit /b 0

:opt1
call :reminder
call "1_CHECK_CONNECTION.bat"
goto menu

:opt2
call :reminder
call "2_START_ALGO_TODAY.bat"
goto menu

:opt3
call :reminder
call "3_START_ANALYZER.bat"
goto menu

:opt4
call "4_DOWNLOAD_DATA.bat"
goto menu

:opt5
call "5_RUN_BACKTEST.bat"
goto menu

:opt6
call "6_REPLAY_RECORDED.bat"
goto menu

:opt7
call "7_RUN_TESTS.bat"
goto menu

:opt8
call "8_TODAY_SUMMARY.bat"
goto menu

:opt9
call "9_CHECK_INSTRUMENTS.bat"
goto menu

:opt10
call "EXPORT_TODAY_DATA.bat"
goto menu

:opt11
call "IMPORT_OFFICE_DATA.bat"
goto menu

:goodbye
echo.
echo Goodbye.
pause
exit /b 0
