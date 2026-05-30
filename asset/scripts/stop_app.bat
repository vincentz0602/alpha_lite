@echo off
setlocal enabledelayedexpansion
set "SILENT=%~1"
set "APP_DIR=%~dp0.."

if /I not "%SILENT%"=="/silent" echo Stopping all Local Asset Analyzer instances...

for %%p in (8000 8001) do (
    FOR /F "tokens=5" %%a IN ('netstat -ano ^| findstr /R /C:":%%p .*LISTENING"') DO (
        IF NOT "%%a" == "0" (
            if /I not "%SILENT%"=="/silent" echo Killing process on port %%p, PID %%a...
            taskkill /F /PID %%a >nul 2>nul
        )
    )
)

for /f "usebackq tokens=1" %%a in (`powershell -NoProfile -ExecutionPolicy Bypass -Command "Get-CimInstance Win32_Process | Where-Object { ($_.Name -in @('python.exe','pythonw.exe')) -and ($_.CommandLine -match 'alpha_lite.*asset.*main\.py|uvicorn\.run\(main\.fastapi_app') } | Select-Object -ExpandProperty ProcessId" 2^>nul`) do (
    if not "%%a"=="" (
        if /I not "%SILENT%"=="/silent" echo Killing Alpha Lite Python process PID %%a...
        taskkill /F /PID %%a >nul 2>nul
    )
)

if /I not "%SILENT%"=="/silent" (
    echo Done.
    pause
)
