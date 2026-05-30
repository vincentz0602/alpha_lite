@echo off
setlocal
cd /d "%~dp0\.."
echo Starting Local Asset Analyzer on http://127.0.0.1:8000 ...

call "%~dp0stop_app.bat" /silent

set "PROJECT_PYTHON=%~dp0..\..\.venv\Scripts\python.exe"
if exist "%PROJECT_PYTHON%" (
	echo Using Python: %PROJECT_PYTHON%
) else (
	echo Warning: %PROJECT_PYTHON% not found. Using current Python environment.
	set "PROJECT_PYTHON=python"
)

start "Alpha Lite Asset App" http://127.0.0.1:8000
"%PROJECT_PYTHON%" main.py --clear-cache
pause
