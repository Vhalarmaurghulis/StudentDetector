@echo off
cd /d "%~dp0"
set "MODE_FILE=%~dp0.server_mode"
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
echo            StudentDetector Server Launcher
echo ======================================================
echo Active mode: %CURRENT_MODE%
echo.
echo 1. Switch mode (Development / Production)
echo 2. Run Enroll UI (Active mode)
echo 3. Run Reader Service (Active mode)
echo 4. Run Enroll UI (Development)
echo 5. Run Enroll UI (Production)
echo 6. Run Reader Service (Development)
echo 7. Run Reader Service (Production)
echo 8. Open project folder
echo 9. Exit
echo.
set /p CH=Select [1-9]:

if "%CH%"=="1" (
  if /I "%CURRENT_MODE%"=="development" (
    >"%MODE_FILE%" echo production
  ) else (
    >"%MODE_FILE%" echo development
  )
  goto load_mode
)
if "%CH%"=="2" (
  if /I "%CURRENT_MODE%"=="development" (
    call "%~dp0run_enroll_ui_dev.bat"
  ) else (
    call "%~dp0run_enroll_ui.bat"
  )
  goto menu
)
if "%CH%"=="3" (
  if /I "%CURRENT_MODE%"=="development" (
    call "%~dp0run_dev.bat"
  ) else (
    call "%~dp0run_prod.bat"
  )
  goto menu
)
if "%CH%"=="4" (
  call "%~dp0run_enroll_ui_dev.bat"
  goto menu
)
if "%CH%"=="5" (
  call "%~dp0run_enroll_ui.bat"
  goto menu
)
if "%CH%"=="6" (
  call "%~dp0run_dev.bat"
  goto menu
)
if "%CH%"=="7" (
  call "%~dp0run_prod.bat"
  goto menu
)
if "%CH%"=="8" (
  start "" "%~dp0"
  goto menu
)
if "%CH%"=="9" exit /b 0
goto menu
