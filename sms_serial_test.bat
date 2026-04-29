@echo off
cd /d "%~dp0"
setlocal enabledelayedexpansion

echo SIM800 SMS Serial Test
echo.

rem === EDIT THESE 2 ONCE ===
set "PORT=COM7"
set "BAUD=115200"
rem ==========================

if "%PORT%"=="" (
  echo PORT is empty. Edit this file and set: set "PORT=COM7"
  pause
  exit /b 1
)
if "%BAUD%"=="" set BAUD=9600

echo.
set /p PHONE=Enter phone number with country code (example: +639XXXXXXXXX): 
if "%PHONE%"=="" (
  echo Phone number required.
  pause
  exit /b 1
)

set "PHONE_PREFIX=%PHONE:~0,2%"
if /i "%PHONE_PREFIX%"=="09" (
  set "PHONE=+63%PHONE:~1%"
)

set /p MESSAGE=Enter message text: 
if "%MESSAGE%"=="" (
  echo Message required.
  pause
  exit /b 1
)

echo Sending test SMS...
echo Port=%PORT% Baud=%BAUD% Phone=%PHONE%
echo Message=!MESSAGE!
echo.

set "VENV_PY=%~dp0.venv\Scripts\python.exe"
if exist "%VENV_PY%" (
  "%VENV_PY%" sms_serial_test.py --port "%PORT%" --baud "%BAUD%" --phone "%PHONE%" --message "!MESSAGE!"
  goto :after_py
)

rem Do not use "py -3" here — broken Windows installs point to missing pythoncore-* paths.

where python >nul 2>&1
if !errorlevel! equ 0 (
  python "%~dp0sms_serial_test.py" --port "%PORT%" --baud "%BAUD%" --phone "%PHONE%" --message "!MESSAGE!"
  goto :after_py
)

echo.
echo ERROR: Python not found.
echo.
echo Fix option A - use project venv (same as run.bat^):
echo   cd /d "%~dp0"
echo   python -m venv .venv
echo   .venv\Scripts\pip install pyserial
echo   Then run this bat again.
echo.
echo Fix option B - install Python from https://www.python.org/downloads/
echo   Check "Add python.exe to PATH", then run this bat again.
echo.
echo Fix option C - Settings - Apps - App execution aliases: turn OFF python.exe
echo   so "python" is not redirected to the Microsoft Store.
echo.
pause
exit /b 1

:after_py
echo.
echo Done.
pause
