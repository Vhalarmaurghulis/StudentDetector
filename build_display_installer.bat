@echo off
setlocal
cd /d "%~dp0"

echo.
echo ======================================================
echo Building StudentDetector Display installer
echo ======================================================
echo.

where dotnet >nul 2>nul
if errorlevel 1 (
  echo [ERROR] dotnet SDK is not installed or not in PATH.
  exit /b 1
)

echo [1/3] Publishing StudentDetectorDisplay.exe (self-contained, single file)...
dotnet publish "StudentDetectorDisplay\StudentDetectorDisplay.csproj" -c Release -r win-x64 --self-contained true /p:PublishSingleFile=true /p:IncludeNativeLibrariesForSelfExtract=true
if errorlevel 1 (
  echo [ERROR] Failed to publish StudentDetectorDisplay.
  exit /b 1
)

echo [2/3] Staging display package...
if exist "installer\display_package" rmdir /s /q "installer\display_package"
mkdir "installer\display_package"

copy /y "StudentDetectorDisplay\bin\Release\net8.0-windows\win-x64\publish\StudentDetectorDisplay.exe" "installer\display_package\StudentDetectorDisplay.exe" >nul
copy /y "installer\display\run_student_detector_display.bat" "installer\display_package\run_student_detector_display.bat" >nul

if not exist "installer\output" mkdir "installer\output"
set "PORTABLE_ZIP=installer\output\StudentDetectorDisplay_portable.zip"
if exist "%PORTABLE_ZIP%" del /f /q "%PORTABLE_ZIP%" >nul 2>nul
powershell -NoProfile -Command "Compress-Archive -Path 'installer\display_package\*' -DestinationPath '%PORTABLE_ZIP%' -Force"
if errorlevel 1 (
  echo [WARN] Could not create portable zip. Staged files are in installer\display_package
) else (
  echo [INFO] Portable zip: %PORTABLE_ZIP%
)

echo [3/3] Building setup package (.exe) with Inno Setup...
set "ISCC=%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe"
if not exist "%ISCC%" (
  set "ISCC=%ProgramFiles%\Inno Setup 6\ISCC.exe"
)
if not exist "%ISCC%" (
  echo [WARN] Inno Setup compiler not found.
  echo        Install Inno Setup 6, then rerun this script for a one-click .exe installer.
  echo        Staged folder: installer\display_package
  echo        Portable zip: %PORTABLE_ZIP%
  exit /b 0
)

pushd "installer"
"%ISCC%" "StudentDetectorDisplay.iss"
if errorlevel 1 (
  popd
  echo [ERROR] Installer build failed.
  exit /b 1
)
popd

echo.
echo Build complete.
echo Installer path: installer\output\StudentDetectorDisplaySetup.exe
echo Portable zip:   %PORTABLE_ZIP%
echo.
endlocal
