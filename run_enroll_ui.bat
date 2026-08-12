@echo off
cd /d "%~dp0"
rem Unbuffered Python so logs appear immediately (not only after Ctrl+C).
set "PYTHONUNBUFFERED=1"
if "%ENROLL_UI_CONFIG%"=="" set "ENROLL_UI_CONFIG=config.production.yaml"
if "%ENROLL_UI_HOST%"=="" set "ENROLL_UI_HOST=0.0.0.0"
if "%ENROLL_UI_PORT%"=="" set "ENROLL_UI_PORT=5050"
rem Login security: set in .env (recommended) or here:
rem   set ENROLL_UI_USERNAME=admin
rem   set ENROLL_UI_PASSWORD=your_strong_password_here
echo Enroll UI config: %ENROLL_UI_CONFIG%
echo Enroll UI host: %ENROLL_UI_HOST%
echo Enroll UI port: %ENROLL_UI_PORT%
if defined ENROLL_UI_PASSWORD (echo Enroll UI auth: ON) else (echo Enroll UI auth: OFF - set ENROLL_UI_PASSWORD)
echo.
echo CMD tip: if the title bar says "Select", the window is paused — press Enter to resume.
echo          Avoid clicking inside this window while running; use Gate monitor in the browser instead.
echo.
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" -u enroll_ui.py %*
) else (
  python enroll_ui.py %*
)
