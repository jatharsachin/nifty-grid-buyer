@echo off
rem Internal helper with date prompts. Not for double-clicking.
rem Usage: call "_dates.bat" ask_range
if "%~1"=="" exit /b 0
goto %~1

:default_dates
set "DEFAULT_START="
set "DEFAULT_END="
powershell -NoProfile -Command "(Get-Date).AddMonths(-6).ToString('yyyy-MM-dd')" > "%TEMP%\nifty_default_start.txt" 2>nul
set /p DEFAULT_START=<"%TEMP%\nifty_default_start.txt"
powershell -NoProfile -Command "(Get-Date).AddDays(-1).ToString('yyyy-MM-dd')" > "%TEMP%\nifty_default_end.txt" 2>nul
set /p DEFAULT_END=<"%TEMP%\nifty_default_end.txt"
exit /b 0

:ask_range
call :today
call :default_dates
echo Press Enter to accept the date shown in brackets.
echo.
:ask_start
set "START="
set /p "START=Start date YYYY-MM-DD [%DEFAULT_START%]: "
if not defined START set "START=%DEFAULT_START%"
call :validate_date "%START%"
if errorlevel 1 (
    echo That date is not valid. Please type it like 2026-01-31.
    goto ask_start
)
if defined TODAY if "%START%" GTR "%TODAY%" (
    echo That date is in the future. Please enter today or an earlier date.
    goto ask_start
)
:ask_end
set "END="
set /p "END=End date YYYY-MM-DD [%DEFAULT_END%]: "
if not defined END set "END=%DEFAULT_END%"
call :validate_date "%END%"
if errorlevel 1 (
    echo That date is not valid. Please type it like 2026-01-31.
    goto ask_end
)
if defined TODAY if "%END%" GTR "%TODAY%" (
    echo That date is in the future. Please enter today or an earlier date.
    goto ask_end
)
if "%END%" LSS "%START%" (
    echo End date is before start date. Please enter the dates again.
    goto ask_start
)
exit /b 0

:today
set "TODAY="
powershell -NoProfile -Command "(Get-Date).ToString('yyyy-MM-dd')" > "%TEMP%\nifty_today.txt" 2>nul
set /p TODAY=<"%TEMP%\nifty_today.txt"
exit /b 0

:validate_date
set "CHECK_DATE=%~1"
if not defined CHECK_DATE exit /b 1
powershell -NoProfile -Command "try { [datetime]::ParseExact($env:CHECK_DATE,'yyyy-MM-dd',$null) | Out-Null; exit 0 } catch { exit 1 }"
if errorlevel 1 exit /b 1
exit /b 0
