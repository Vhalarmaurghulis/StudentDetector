@echo off
cd /d "%~dp0"
title StudentDetector Enroll UI (DEV)
set "ENROLL_UI_CONFIG=config.development.yaml"
if "%ENROLL_UI_HOST%"=="" set "ENROLL_UI_HOST=0.0.0.0"
if "%ENROLL_UI_PORT%"=="" set "ENROLL_UI_PORT=5050"
echo Enroll UI using %ENROLL_UI_CONFIG%
echo Enroll UI host: %ENROLL_UI_HOST%
echo Enroll UI port: %ENROLL_UI_PORT%
echo Auth: set ENROLL_UI_PASSWORD in .env or environment (python-dotenv loads .env)
echo Open http://127.0.0.1:%ENROLL_UI_PORT% or http://SERVER_IP:%ENROLL_UI_PORT% when started
echo.
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" enroll_ui.py %*
) else (
  python enroll_ui.py %*
)
