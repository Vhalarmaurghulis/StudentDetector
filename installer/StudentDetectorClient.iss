[Setup]
AppId={{3E040E3D-AB9A-4E85-BD9A-6DFB6A619A31}
AppName=StudentDetector Client Suite
AppVersion=1.0.1
AppPublisher=StudentDetector
DefaultDirName={autopf}\StudentDetector Client
DefaultGroupName=StudentDetector Client
DisableProgramGroupPage=yes
OutputDir=.\output
OutputBaseFilename=StudentDetectorClientSetup
Compression=lzma
SolidCompression=yes
WizardStyle=modern
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=admin

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Files]
Source: ".\client_package\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\StudentDetector Client Launcher"; Filename: "{app}\StudentDetectorClientLauncher.bat"
Name: "{autodesktop}\StudentDetector Client Launcher"; Filename: "{app}\StudentDetectorClientLauncher.bat"; Tasks: desktopicon
Name: "{autoprograms}\Student Detector Display"; Filename: "{app}\StudentDetectorDisplay.exe"
Name: "{autoprograms}\Client Scanner (DEV)"; Filename: "{app}\run_client_scanner_dev.bat"
Name: "{autoprograms}\Client Scanner (PROD)"; Filename: "{app}\run_client_scanner_prod.bat"

[Tasks]
Name: "desktopicon"; Description: "Create a desktop launcher icon"; GroupDescription: "Additional icons:"

[Run]
Filename: "{app}\StudentDetectorClientLauncher.bat"; Description: "Launch StudentDetector Client"; Flags: nowait postinstall skipifsilent
