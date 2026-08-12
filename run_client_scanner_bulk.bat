@echo off
cd /d "%~dp0"
set "PYTHONUNBUFFERED=1"
title StudentDetector desk scanner (BULK enroll :5052)
echo.
echo Desk scanner [BULK] — config.bulk_enroll.yaml
echo Sends tags to http://127.0.0.1:5052 (NO SMS / NO gate display)
echo Ethernet: set reader.host/port in config.bulk_enroll.yaml; DISCONNECT RFIDDemo first.
echo Serial fallback: set reader.interface: serial and reader.serial_port.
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
".venv\Scripts\python.exe" -u client_scanner.py --config config.bulk_enroll.yaml %*
set "RC=%ERRORLEVEL%"
echo.
if "%RC%"=="0" (
  echo Desk scanner stopped.
) else (
  echo Desk scanner exited with code %RC%.
)
pause
