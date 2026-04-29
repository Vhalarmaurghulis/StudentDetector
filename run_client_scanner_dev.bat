@echo off
cd /d "%~dp0"
title StudentDetector client scanner (DEV)
echo.
echo Client scanner [DEVELOPMENT] — config.development.yaml
echo Folder: %CD%
echo.
if not exist ".venv\Scripts\python.exe" (
  echo [ERROR] No venv at .venv\Scripts\python.exe
  pause
  exit /b 1
)
".venv\Scripts\python.exe" client_scanner.py --config config.development.yaml %*
set "RC=%ERRORLEVEL%"
echo.
if "%RC%"=="0" (
  echo Client scanner stopped.
) else (
  echo Client scanner exited with code %RC%.
)
pause
