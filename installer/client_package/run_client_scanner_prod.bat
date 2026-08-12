@echo off
setlocal EnableExtensions
cd /d "%~dp0"
set "PYTHONUNBUFFERED=1"
title StudentDetector Client Scanner (PROD)
echo.
echo Starting StudentDetector Client Scanner [PROD]...
echo Config: config.client.production.yaml
echo Tip: serial_port AUTO picks a COM port; wrong one? Set env STUDENTDETECTOR_SERIAL_PORT=COMx
echo.
echo CMD tip: if the title bar says "Select", press Enter to resume (window was paused by a click).
echo          Do not click inside this window while scanning.
echo.
set "RC=0"

if not exist "%~dp0config.client.production.yaml" (
  echo [ERROR] Missing config: "%~dp0config.client.production.yaml"
  set "RC=1"
  goto :done
)
if not exist "%~dp0client_scanner.py" (
  echo [ERROR] Missing client_scanner.py in scanner folder.
  set "RC=1"
  goto :done
)

set "FORCE_PYTHON=0"
findstr /R /C:"^[ ]*force_python:[ ]*true" "%~dp0config.client.production.yaml" >nul 2>nul
if not errorlevel 1 set "FORCE_PYTHON=1"
if "%FORCE_PYTHON%"=="1" (
  echo [INFO] force_python=true in config. Using Python scanner script.
)

set "USE_EXE=0"
if exist "%~dp0student_client_scanner.exe" (
  if "%FORCE_PYTHON%"=="0" set "USE_EXE=1"
)

if "%USE_EXE%"=="1" (
  echo [INFO] Starting bundled student_client_scanner.exe ...
  "%~dp0student_client_scanner.exe" --config "%~dp0config.client.production.yaml"
  set "RC=%ERRORLEVEL%"
  goto :done
)

if "%FORCE_PYTHON%"=="1" (
  echo [INFO] Using Python scanner script - EXE skipped by config.
) else (
  echo [INFO] Scanner EXE not bundled. Using Python scanner script.
)
set "VENV=%~dp0.scanner_venv"
if not exist "%VENV%\Scripts\python.exe" (
  echo [INFO] Preparing local scanner runtime...
  where py >nul 2>nul
  if not errorlevel 1 (
    py -m venv "%VENV%"
  ) else (
    python -m venv "%VENV%"
  )
  if errorlevel 1 (
    echo [ERROR] Failed to create scanner runtime.
    echo         Install Python 3.12+ from python.org or Microsoft Store.
    echo         Tip: reopen this window twice after installing Python so PATH refreshes.
    set "RC=1"
    goto :done
  )
  if not exist "%VENV%\Scripts\python.exe" (
    echo [ERROR] Scanner runtime incomplete: "%VENV%\Scripts\python.exe" not found.
    set "RC=1"
    goto :done
  )
  "%VENV%\Scripts\python.exe" -m pip install -r "%~dp0requirements.txt"
  if errorlevel 1 (
    echo [ERROR] Failed to install scanner dependencies.
    set "RC=1"
    goto :done
  )
)
"%VENV%\Scripts\python.exe" -u "%~dp0client_scanner.py" --config "%~dp0config.client.production.yaml"
set "RC=%ERRORLEVEL%"

:done
echo.
if "%RC%"=="" set "RC=0"
if "%RC%"=="0" (
  echo Scanner stopped.
) else (
  echo Scanner exited with code %RC%.
)
pause
if "%RC%"=="0" (
  exit /b 0
) else (
  exit /b %RC%
)
