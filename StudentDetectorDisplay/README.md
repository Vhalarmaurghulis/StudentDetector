# StudentDetector Display (WinForms)

C# Windows Forms app that shows **tap events** and **SMS status** when students wave their RFID tag at the reader.

## How it works

- The **Python reader** (`run.bat`) reads the scanner and sends each tap to a **webhook** URL.
- This app runs an HTTP listener on **http://127.0.0.1:5051/tap**. When the reader POSTs a tap, the app adds a row to the grid: **Time**, **Student ID**, **Name**, **EPC**, **Enrolled**, **SMS** (queued or —).
- **SMS is still sent by the Python reader** (same as before); this app only **displays** the data.

## Setup

1. **Build** (Visual Studio or command line):
   ```bat
   cd StudentDetectorDisplay
   dotnet build
   ```

2. **Set the webhook** in the Python project’s `config.yaml`:
   ```yaml
   webhook_url: "http://127.0.0.1:5051/tap"
   ```

3. **Run** (in order):
   - Start **StudentDetectorDisplay** (this app).
   - Start the **reader**: `.\run.bat` from the StudentDetector folder.

When someone waves a tag, a new row appears in the grid with the student and SMS status.

## Installer (Windows)

From the repo root (requires the **.NET 8 SDK**; optional **Inno Setup 6** for a one-click `.exe`):

```bat
build_display_installer.bat
```

Outputs:

- `installer\output\StudentDetectorDisplaySetup.exe` (when Inno Setup is installed)
- `installer\output\StudentDetectorDisplay_portable.zip` (always; unzip and run `StudentDetectorDisplay.exe`)

## Requirements

- .NET 8.0 SDK (or later).
- Windows (WinForms).
