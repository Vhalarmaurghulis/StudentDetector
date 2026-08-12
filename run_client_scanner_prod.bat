@echo off
cd /d "%~dp0"
set "PYTHONUNBUFFERED=1"
title StudentDetector client scanner (PROD)
echo.
echo Client scanner [PRODUCTION] — config.production.yaml
echo Folder: %CD%
echo.
echo CMD tip: if the title bar says "Select", the window is paused — press Enter to resume.
echo          Do not click inside this window while scanning; that freezes the reader loop.
echo.
if not exist ".venv\Scripts\python.exe" (
  echo [ERROR] No venv at .venv\Scripts\python.exe
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -u client_scanner.py --config config.production.yaml %*
set "RC=%ERRORLEVEL%"
echo.
if "%RC%"=="0" (
  echo Client scanner stopped.
) else (
  echo Client scanner exited with code %RC%.
)
pause
