@echo off
REM Registers the Central Hub to start automatically at boot (as SYSTEM), so it
REM survives reboots without anyone logging in. Run AFTER run.bat has completed
REM its first-run setup (config + venv exist). Requires Administrator.
net session >nul 2>&1
if errorlevel 1 (
    echo Run this as Administrator.
    pause
    exit /b 1
)
schtasks /Create /F /SC ONSTART /RU SYSTEM /TN "VirtualCloudPrinterHub" ^
    /TR "\"%~dp0run.bat\""
if errorlevel 1 (
    echo Failed to register the scheduled task.
) else (
    echo Central Hub registered to start at boot (task: VirtualCloudPrinterHub).
    echo Start it now with:  schtasks /Run /TN "VirtualCloudPrinterHub"
)
pause
