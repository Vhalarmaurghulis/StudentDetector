@echo off
setlocal
cd /d "%~dp0"

echo.
echo ======================================================
echo Building StudentDetector Client Installer
echo ======================================================
echo.

if not exist ".venv\Scripts\python.exe" (
  echo [ERROR] Missing .venv\Scripts\python.exe
  exit /b 1
)

where dotnet >nul 2>nul
if errorlevel 1 (
  echo [ERROR] dotnet SDK is not installed or not in PATH.
  exit /b 1
)

echo [1/5] Installing/refreshing PyInstaller...
".venv\Scripts\python.exe" -m pip install --upgrade pip >nul
if errorlevel 1 (
  echo [WARN] Failed to upgrade pip in .venv; continuing.
)
".venv\Scripts\python.exe" -m pip install --upgrade "setuptools<81" wheel pyinstaller >nul
if errorlevel 1 (
  echo [WARN] Failed to install/refresh PyInstaller in .venv.
  echo [WARN] Scanner EXE build may be skipped; Python fallback will be packaged.
)

echo [2/5] Building client_scanner.exe...
set "SCANNER_EXE_OK=1"
set "SCANNER_EXE_PATH="
set "PY312_OK=0"
where py >nul 2>nul
if not errorlevel 1 (
  py -3.12 --version >nul 2>nul
  if not errorlevel 1 set "PY312_OK=1"
)

if "%PY312_OK%"=="1" (
  echo [INFO] Python 3.12 found. Building scanner EXE with isolated toolchain...
  if exist ".build_py312" rmdir /s /q ".build_py312"
  py -3.12 -m venv ".build_py312"
  if errorlevel 1 (
    echo [WARN] Failed creating .build_py312, falling back to current environment.
    set "PY312_OK=0"
  )
)

if "%PY312_OK%"=="1" (
  ".build_py312\Scripts\python.exe" -m pip install --upgrade pip >nul
  if errorlevel 1 (
    echo [WARN] Failed to upgrade pip in .build_py312.
    set "PY312_OK=0"
  )
)

if "%PY312_OK%"=="1" (
  ".build_py312\Scripts\python.exe" -m pip install --upgrade "setuptools<81" wheel pyinstaller >nul
  if errorlevel 1 (
    echo [WARN] Failed installing PyInstaller in .build_py312.
    set "PY312_OK=0"
  )
)

if "%PY312_OK%"=="1" (
  ".build_py312\Scripts\python.exe" -m PyInstaller --clean --noconfirm --onefile --name student_client_scanner client_scanner.py
  if errorlevel 1 (
    echo [WARN] Python 3.12 build failed; falling back to current environment.
    set "PY312_OK=0"
  ) else (
    set "SCANNER_EXE_PATH=dist\student_client_scanner.exe"
  )
)

if "%PY312_OK%"=="0" (
  ".venv\Scripts\python.exe" -m PyInstaller --clean --noconfirm --onefile --name student_client_scanner client_scanner.py
  if errorlevel 1 (
    echo [WARN] Could not build student_client_scanner.exe in this Python environment.
  ) else (
    set "SCANNER_EXE_PATH=dist\student_client_scanner.exe"
  )
)

if defined SCANNER_EXE_PATH (
  if not exist "%SCANNER_EXE_PATH%" (
    set "SCANNER_EXE_PATH="
  )
)

if not defined SCANNER_EXE_PATH (
  if exist "installer\client\student_client_scanner.exe" set "SCANNER_EXE_PATH=installer\client\student_client_scanner.exe"
)
if not defined SCANNER_EXE_PATH (
  if exist "student_client_scanner.exe" set "SCANNER_EXE_PATH=student_client_scanner.exe"
)
if defined SCANNER_EXE_PATH (
  echo [INFO] Using scanner EXE: %SCANNER_EXE_PATH%
)

if not defined SCANNER_EXE_PATH (
  echo [WARN] No scanner EXE available - build failed and no prebuilt file found.
  echo [WARN] Installer will include client_scanner.py fallback; Python is required on client PC.
  set "SCANNER_EXE_OK=0"
)

echo [3/5] Publishing StudentDetectorDisplay.exe...
dotnet publish "StudentDetectorDisplay\StudentDetectorDisplay.csproj" -c Release -r win-x64 --self-contained true /p:PublishSingleFile=true /p:IncludeNativeLibrariesForSelfExtract=true
if errorlevel 1 (
  echo [ERROR] Failed to publish StudentDetectorDisplay.
  exit /b 1
)

echo [4/5] Staging client package files...
if exist "installer\client_package" rmdir /s /q "installer\client_package"
mkdir "installer\client_package"

if "%SCANNER_EXE_OK%"=="1" (
  copy /y "%SCANNER_EXE_PATH%" "installer\client_package\student_client_scanner.exe" >nul
)
copy /y "client_scanner.py" "installer\client_package\client_scanner.py" >nul
copy /y "StudentDetectorDisplay\bin\Release\net8.0-windows\win-x64\publish\StudentDetectorDisplay.exe" "installer\client_package\StudentDetectorDisplay.exe" >nul
copy /y "installer\client\config.client.development.yaml" "installer\client_package\config.client.development.yaml" >nul
copy /y "installer\client\config.client.production.yaml" "installer\client_package\config.client.production.yaml" >nul
copy /y "installer\client\run_client_scanner_dev.bat" "installer\client_package\run_client_scanner_dev.bat" >nul
copy /y "installer\client\run_client_scanner_prod.bat" "installer\client_package\run_client_scanner_prod.bat" >nul
copy /y "installer\client\run_student_detector_display.bat" "installer\client_package\run_student_detector_display.bat" >nul
copy /y "installer\client\StudentDetectorClientLauncher.bat" "installer\client_package\StudentDetectorClientLauncher.bat" >nul
copy /y "installer\client\CLIENT_DEPLOY.txt" "installer\client_package\CLIENT_DEPLOY.txt" >nul
copy /y "requirements.txt" "installer\client_package\requirements.txt" >nul

echo [5/5] Building setup package (.exe) with Inno Setup...
set "ISCC=%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe"
if not exist "%ISCC%" (
  set "ISCC=%ProgramFiles%\Inno Setup 6\ISCC.exe"
)
if not exist "%ISCC%" (
  echo [WARN] Inno Setup compiler not found.
  echo        Install Inno Setup 6, then rerun this script.
  echo        Staged files are available in installer\client_package
  exit /b 0
)

pushd "installer"
"%ISCC%" "StudentDetectorClient.iss"
if errorlevel 1 (
  popd
  echo [ERROR] Installer build failed.
  exit /b 1
)
popd

echo.
echo Build complete.
echo Installer path: installer\output\StudentDetectorClientSetup.exe
echo.
endlocal
