@echo off
cd /d "%~dp0"
title StudentDetector reader (DEV)
echo.
echo Starting StudentDetector reader [DEVELOPMENT]...
echo Config: config.development.yaml
echo Folder: %CD%
echo.
if not exist ".venv\Scripts\python.exe" (
  echo [ERROR] No venv at .venv\Scripts\python.exe
  pause
  exit /b 1
)
".venv\Scripts\python.exe" reader_service.py --config config.development.yaml %*
set "RC=%ERRORLEVEL%"
echo.
if "%RC%"=="0" (
  echo Reader stopped.
) else (
  echo Reader exited (code %RC%^). Check config.development.yaml and COM/SMS settings.
)
pause
