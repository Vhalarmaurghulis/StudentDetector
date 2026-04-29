@echo off
cd /d "%~dp0"
title StudentDetector client scanner
echo.
echo Starting StudentDetector client scanner...
echo Folder: %CD%
echo.
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" client_scanner.py %*
) else (
  python client_scanner.py %*
)
set "RC=%ERRORLEVEL%"
echo.
if "%RC%"=="0" (
  echo Client scanner stopped.
) else (
  echo Client scanner exited with code %RC%.
)
pause
