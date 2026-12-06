@echo off
rem Internal helper used by the launcher .bat files. Not for double-clicking.
rem Ensures the Python environment exists and the required packages are installed.
cd /d "%~dp0"

if exist "venv\Scripts\activate.bat" exit /b 0

echo First-time setup is running. This can take a few minutes.
echo Creating the Python environment...
python -m venv venv
if errorlevel 1 exit /b 1

call "venv\Scripts\activate.bat"
if errorlevel 1 exit /b 1

echo Installing the required packages...
python -m pip install --upgrade pip >nul 2>&1
pip install -r "requirements.txt"
if errorlevel 1 exit /b 1

echo First-time setup finished.
exit /b 0
