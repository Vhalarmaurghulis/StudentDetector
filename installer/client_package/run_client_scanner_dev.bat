@echo off
setlocal EnableDelayedExpansion
cd /d "%~dp0"
title StudentDetector Client Scanner (DEV)
echo.
echo Starting StudentDetector Client Scanner [DEV]...
echo Config: config.client.development.yaml
echo Tip: serial_port AUTO picks a COM port; wrong one? Set env STUDENTDETECTOR_SERIAL_PORT=COMx
echo.
if exist "%~dp0student_client_scanner.exe" (
  "%~dp0student_client_scanner.exe" --config "%~dp0config.client.development.yaml"
) else (
  echo [INFO] Scanner EXE not bundled. Falling back to Python script.
  set "VENV=%~dp0.scanner_venv"
  if not exist "!VENV!\Scripts\python.exe" (
    echo [INFO] Preparing local scanner runtime...
    where py >nul 2>nul
    if not errorlevel 1 (
      py -m venv "!VENV!"
    ) else (
      python -m venv "!VENV!"
    )
    if errorlevel 1 (
      echo [ERROR] Failed to create scanner runtime.
      echo         Install Python 3.12+ and rerun.
      set "RC=1"
      goto :done
    )
    if not exist "!VENV!\Scripts\python.exe" (
      echo [ERROR] Scanner runtime incomplete: "!VENV!\Scripts\python.exe" not found.
      set "RC=1"
      goto :done
    )
    "!VENV!\Scripts\python.exe" -m pip install -r "%~dp0requirements.txt"
    if errorlevel 1 (
      echo [ERROR] Failed to install scanner dependencies.
      set "RC=1"
      goto :done
    )
  )
  "!VENV!\Scripts\python.exe" "%~dp0client_scanner.py" --config "%~dp0config.client.development.yaml"
)
set "RC=%ERRORLEVEL%"
:done
echo.
if "%RC%"=="0" (
  echo Scanner stopped.
  pause
  exit /b 0
) else (
  echo Scanner exited with code %RC%.
  pause
  exit /b %RC%
)
