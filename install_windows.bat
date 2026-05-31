@echo off
setlocal
cd /d "%~dp0"

echo ========================================
echo Alpha Lite Windows installer
echo ========================================
echo.

if not exist "requirements.txt" (
    echo Error: requirements.txt not found in %CD%
    echo Please run this file from the Alpha Lite project folder.
    pause
    exit /b 1
)

set "PYTHON_CMD="
py -3.14 --version >nul 2>nul
if %ERRORLEVEL%==0 set "PYTHON_CMD=py -3.14"

if not defined PYTHON_CMD (
    py -3 --version >nul 2>nul
    if %ERRORLEVEL%==0 set "PYTHON_CMD=py -3"
)

if not defined PYTHON_CMD (
    python --version >nul 2>nul
    if %ERRORLEVEL%==0 set "PYTHON_CMD=python"
)

if not defined PYTHON_CMD (
    echo Error: Python was not found.
    echo Please install Python 3.14 or newer from https://www.python.org/downloads/
    echo During installation, tick "Add python.exe to PATH".
    pause
    exit /b 1
)

echo Using Python:
%PYTHON_CMD% --version
echo.

if not exist ".venv\Scripts\python.exe" (
    echo Creating virtual environment...
    %PYTHON_CMD% -m venv .venv
    if %ERRORLEVEL% neq 0 (
        echo Error: failed to create virtual environment.
        pause
        exit /b 1
    )
)

echo Upgrading pip...
".venv\Scripts\python.exe" -m pip install --upgrade pip
if %ERRORLEVEL% neq 0 (
    echo Error: failed to upgrade pip.
    pause
    exit /b 1
)

echo Installing project requirements...
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if %ERRORLEVEL% neq 0 (
    echo Error: failed to install requirements.
    pause
    exit /b 1
)

echo.
echo Installation complete.
echo You can now double-click asset\scripts\start_app.bat to start Alpha Lite.
pause