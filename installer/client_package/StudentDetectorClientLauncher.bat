@echo off
cd /d "%~dp0"
set "MODE_FILE=%~dp0.client_mode"
if not exist "%MODE_FILE%" (
  >"%MODE_FILE%" echo production
)
:load_mode
set "CURRENT_MODE=production"
for /f "usebackq delims=" %%M in ("%MODE_FILE%") do (
  if /I "%%M"=="development" set "CURRENT_MODE=development"
  if /I "%%M"=="production" set "CURRENT_MODE=production"
)
:menu
cls
echo ======================================================
echo            StudentDetector Client Launcher
echo ======================================================
echo Active mode: %CURRENT_MODE%
echo.
echo 1. Switch mode (Development / Production)
echo 2. Run Student Detector Display
echo 3. Run Client Scanner (Active mode)
echo 4. Run Client Scanner (Development)
echo 5. Run Client Scanner (Production)
echo 6. Open installation folder
echo 7. Exit
echo.
set /p CH=Select [1-7]:
if "%CH%"=="1" (
  if /I "%CURRENT_MODE%"=="development" (
    >"%MODE_FILE%" echo production
  ) else (
    >"%MODE_FILE%" echo development
  )
  goto load_mode
)
if "%CH%"=="2" (
  call "%~dp0run_student_detector_display.bat"
  goto menu
)
if "%CH%"=="3" (
  if /I "%CURRENT_MODE%"=="development" (
    call "%~dp0run_client_scanner_dev.bat"
  ) else (
    call "%~dp0run_client_scanner_prod.bat"
  )
  goto menu
)
if "%CH%"=="4" (
  call "%~dp0run_client_scanner_dev.bat"
  goto menu
)
if "%CH%"=="5" (
  call "%~dp0run_client_scanner_prod.bat"
  goto menu
)
if "%CH%"=="6" (
  start "" "%~dp0"
  goto menu
)
if "%CH%"=="7" exit /b 0
goto menu
