@echo off
cd /d "%~dp0"
rem Bulk desk Enroll UI — separate from production :5050 (no SMS / no gate display).
set "PYTHONUNBUFFERED=1"
set "ENROLL_UI_CONFIG=config.bulk_enroll.yaml"
set "ENROLL_UI_HOST=0.0.0.0"
set "ENROLL_UI_PORT=5052"
set "ENROLL_UI_BULK_MODE=1"
rem Login security: set in .env (recommended) or here:
rem   set ENROLL_UI_USERNAME=admin
rem   set ENROLL_UI_PASSWORD=your_strong_password_here
title StudentDetector Bulk Enroll UI (:5052)
echo.
echo Bulk Enroll UI — config.bulk_enroll.yaml
echo Host: %ENROLL_UI_HOST%  Port: %ENROLL_UI_PORT%
echo Open: http://127.0.0.1:5052/bulk
echo Test enrolled cards: http://127.0.0.1:5052/test
echo Production Enroll UI on :5050 is NOT affected.
echo.
if defined ENROLL_UI_PASSWORD (echo Auth: ON) else (echo Auth: OFF - set ENROLL_UI_PASSWORD in .env)
echo.
echo CMD tip: if the title bar says "Select", the window is paused — press Enter to resume.
echo.
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" -u enroll_ui.py %*
) else (
  python enroll_ui.py %*
)
