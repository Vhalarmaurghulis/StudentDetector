@echo off
cd /d "%~dp0"
set "SERVER_LAUNCHER=%~dp0StudentDetectorServerLauncher.bat"
set "CLIENT_LAUNCHER=%~dp0installer\client\StudentDetectorClientLauncher.bat"

:menu
cls
echo ======================================================
echo        StudentDetector One-PC Test Launcher
echo ======================================================
echo Use this to test SERVER + CLIENT flows on this PC.
echo.
echo 1. Open Server Launcher (Dev/Prod switch)
echo 2. Open Client Launcher (Dev/Prod switch)
echo 3. Run quick DEV test (Server UI + Reader + Client Scanner DEV)
echo 4. Run quick PROD test (Server UI + Reader + Client Scanner PROD)
echo 5. Open project folder
echo 6. Exit
echo.
set /p CH=Select [1-6]:

if "%CH%"=="1" (
  if exist "%SERVER_LAUNCHER%" start "Server Launcher" "%SERVER_LAUNCHER%"
  goto menu
)
if "%CH%"=="2" (
  if exist "%CLIENT_LAUNCHER%" start "Client Launcher" "%CLIENT_LAUNCHER%"
  goto menu
)
if "%CH%"=="3" goto quick_dev
if "%CH%"=="4" goto quick_prod
if "%CH%"=="5" (
  start "" "%~dp0"
  goto menu
)
if "%CH%"=="6" exit /b 0
goto menu

:quick_dev
if exist "%SERVER_LAUNCHER%" (
  start "Enroll UI DEV" cmd /k "cd /d ""%~dp0"" && call run_enroll_ui_dev.bat"
  start "Reader DEV" cmd /k "cd /d ""%~dp0"" && call run_dev.bat"
)
if exist "%CLIENT_LAUNCHER%" (
  start "Client Scanner DEV" cmd /k "cd /d ""%~dp0installer\client"" && call run_client_scanner_dev.bat"
)
echo.
echo DEV quick test launched in separate windows.
timeout /t 2 >nul
goto menu

:quick_prod
if exist "%SERVER_LAUNCHER%" (
  start "Enroll UI PROD" cmd /k "cd /d ""%~dp0"" && call run_enroll_ui.bat"
  start "Reader PROD" cmd /k "cd /d ""%~dp0"" && call run_prod.bat"
)
if exist "%CLIENT_LAUNCHER%" (
  start "Client Scanner PROD" cmd /k "cd /d ""%~dp0installer\client"" && call run_client_scanner_prod.bat"
)
echo.
echo PROD quick test launched in separate windows.
timeout /t 2 >nul
goto menu
