@echo off
cd /d "%~dp0"
rem SMS test is part of production Enroll UI — no separate :5053 server needed.
if "%ENROLL_UI_CONFIG%"=="" set "ENROLL_UI_CONFIG=config.production.yaml"
if "%ENROLL_UI_PORT%"=="" set "ENROLL_UI_PORT=5050"
echo.
echo SMS Modem Test is built into the Enroll UI (production-safe).
echo.
echo 1. Make sure run_enroll_ui.bat is running (port %ENROLL_UI_PORT%)
echo 2. Open: http://127.0.0.1:%ENROLL_UI_PORT%/sms-test
echo.
echo Each test uses a short bridge connection — gate reader can stay running.
echo.
start "" "http://127.0.0.1:%ENROLL_UI_PORT%/sms-test"
pause
