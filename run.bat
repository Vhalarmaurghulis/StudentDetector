@echo off
cd /d "%~dp0"
title StudentDetector reader
echo.
echo Starting StudentDetector reader...
echo Folder: %CD%
echo.

if not exist ".venv\Scripts\python.exe" (
  echo [ERROR] No venv at .venv\Scripts\python.exe
  goto :fix_venv
)

echo Checking venv...
".venv\Scripts\python.exe" -c "import sys; sys.exit(0)" 2>nul
if errorlevel 1 (
  echo [ERROR] This .venv is broken ^(points to Python that is not on this PC/user^).
  goto :fix_venv
)

".venv\Scripts\python.exe" reader_service.py %*
set "RC=%ERRORLEVEL%"
echo.
if "%RC%"=="0" (
  echo Reader stopped.
) else (
  echo Reader exited (code %RC%^). Check config.yaml, COM port, and SQL settings.
)
pause
exit /b 0

:fix_venv
echo.
echo ------------------------------------------------------------------
echo FIX: Do not copy the .venv folder from another PC or user.
echo      It remembers paths like C:\Users\admin\...\python.exe that
echo      do not exist for this login (e.g. ADMIN2^).
echo.
echo   1. Install Python 3.12: https://www.python.org/downloads/
echo      - Tick "Add python.exe to PATH"
echo      - Use the same Windows user that will run run.bat
echo.
echo   2. Delete the old venv ^(in Command Prompt, from this folder^):
echo        rmdir /s /q .venv
echo.
echo   3. Then run:
echo        python -m venv .venv
echo        .venv\Scripts\pip install -r requirements.txt
echo.
echo   4. Run run.bat again.
echo ------------------------------------------------------------------
echo.
pause
exit /b 1
