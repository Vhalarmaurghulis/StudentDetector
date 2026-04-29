@echo off
cd /d "%~dp0"
if "%ENROLL_UI_CONFIG%"=="" set "ENROLL_UI_CONFIG=config.production.yaml"
if "%ENROLL_UI_HOST%"=="" set "ENROLL_UI_HOST=0.0.0.0"
if "%ENROLL_UI_PORT%"=="" set "ENROLL_UI_PORT=5050"
echo Enroll UI config: %ENROLL_UI_CONFIG%
echo Enroll UI host: %ENROLL_UI_HOST%
echo Enroll UI port: %ENROLL_UI_PORT%
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" enroll_ui.py %*
) else (
  python enroll_ui.py %*
)
