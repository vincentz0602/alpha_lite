@echo off
setlocal
cd /d "%~dp0\..\.."

:: Parse --debug flag
set "DEBUG_MODE="
set "EXTRA_ARGS="
:parse
if "%~1"=="--debug" (
    set DEBUG_MODE=1
    shift
    goto parse
)
if "%~1"=="--prompts" (
    set DEBUG_MODE=1
    shift
    goto parse
)
if not "%~1"=="" (
    set "EXTRA_ARGS=%EXTRA_ARGS% %1"
    shift
    goto parse
)

if defined DEBUG_MODE (
    echo ============================================================
    echo  Alpha Lite Agents — DEBUG MODE
    echo.
    echo  Prompts API : GET /api/agent/prompts
    echo  Prompts UI  : click "查看 Agent Prompts" on the agents page
    echo ============================================================
    echo.
) else (
    echo Starting Alpha Lite Agents on http://127.0.0.1:8000/agents ...
)
echo.

call "%~dp0stop_agents.bat" /silent

set "PROJECT_PYTHON=%CD%\.venv\Scripts\python.exe"
if exist "%PROJECT_PYTHON%" (
	echo Using Python: %PROJECT_PYTHON%
) else (
	echo Warning: %PROJECT_PYTHON% not found. Using current Python environment.
	set "PROJECT_PYTHON=python"
)

if defined DEBUG_MODE (
    start "Alpha Lite Agents (debug)" http://127.0.0.1:8000/agents
    echo Opening agents page... (prompts button is in the left sidebar)
) else (
    start "Alpha Lite Agents" http://127.0.0.1:8000/agents
)

"%PROJECT_PYTHON%" asset\main.py
pause