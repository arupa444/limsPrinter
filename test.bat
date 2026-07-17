@echo off
REM Manage the SHARED "Test" dropdown (all 60 devices see the same list).
REM Runs as the normal user - no elevation needed. Talks to the central hub.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0test-manager.ps1"
