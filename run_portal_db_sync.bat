@echo off
cd /d "%~dp0"
title StudentDetector portal DB sync
echo.
echo Pushing StudentDetector database to bcs-edu.com ...
echo Config: config.production.yaml
echo.

if not exist ".venv\Scripts\python.exe" (
  echo [ERROR] No venv at .venv\Scripts\python.exe
  pause
  exit /b 1
)

".venv\Scripts\python.exe" portal_db_sync.py --config config.production.yaml %*
set "RC=%ERRORLEVEL%"
echo.
if "%RC%"=="0" (
  echo Sync finished. View Admin -^> RFID Gate on bcs-edu.com
) else (
  echo Sync failed ^(code %RC%^). Check portal_sync in config.production.yaml and internet.
)
pause
