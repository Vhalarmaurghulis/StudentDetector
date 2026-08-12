@echo off
cd /d "%~dp0"
title StudentDetector reader (PROD)
echo.
echo Starting StudentDetector reader [PRODUCTION]...
echo Config: config.production.yaml
echo Portal auto-sync: enabled in config (push+pull bcs-edu.com every 3 min)
echo Folder: %CD%
echo.
if not exist ".venv\Scripts\python.exe" (
  echo [ERROR] No venv at .venv\Scripts\python.exe
  pause
  exit /b 1
)
".venv\Scripts\python.exe" reader_service.py --config config.production.yaml %*
set "RC=%ERRORLEVEL%"
echo.
if "%RC%"=="0" (
  echo Reader stopped.
) else (
  echo Reader exited (code %RC%^). Check config.production.yaml and COM/SMS settings.
)
pause
