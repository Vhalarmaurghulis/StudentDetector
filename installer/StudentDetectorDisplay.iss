[Setup]
AppId={{B2F2A0C1-4F2E-4D6A-9B0C-1A2B3C4D5E6F}
AppName=StudentDetector Display
AppVersion=1.0.0
AppPublisher=StudentDetector
DefaultDirName={autopf}\StudentDetector Display
DefaultGroupName=StudentDetector Display
DisableProgramGroupPage=yes
OutputDir=.\output
OutputBaseFilename=StudentDetectorDisplaySetup
Compression=lzma
SolidCompression=yes
WizardStyle=modern
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=admin

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Files]
Source: ".\display_package\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\Student Detector Display"; Filename: "{app}\StudentDetectorDisplay.exe"
Name: "{autoprograms}\Student Detector Display (launcher)"; Filename: "{app}\run_student_detector_display.bat"
Name: "{autodesktop}\Student Detector Display"; Filename: "{app}\StudentDetectorDisplay.exe"; Tasks: desktopicon

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Additional icons:"

[Run]
Filename: "{app}\StudentDetectorDisplay.exe"; Description: "Launch Student Detector Display"; Flags: nowait postinstall skipifsilent
