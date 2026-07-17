@echo off
REM Central Hub - run on the central desktop (the machine with limsDocs + internet).
REM First run: creates a venv with uv, installs deps, asks for the super-admin
REM password and the limsDocs path, then prints the ingest URL for client installs.
setlocal
cd /d "%~dp0"

where uv >nul 2>nul
if errorlevel 1 (
    echo Installing uv...
    powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://astral.sh/uv/install.ps1 | iex"
    set "PATH=%USERPROFILE%\.local\bin;%PATH%"
)

if not exist ".venv" (
    uv venv .venv || goto :err
)
call .venv\Scripts\activate.bat
uv pip install -r requirements.txt || goto :err

REM hub/ is a package; its parent (the repo root) must be on the module path.
set "PYTHONPATH=%~dp0.."
python -m hub.app
goto :eof

:err
echo.
echo Hub setup failed. Check that this machine has internet for the first run.
pause
