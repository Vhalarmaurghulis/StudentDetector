# WinForms display app

**StudentDetectorDisplay** is a C# Windows Forms app that shows each tap (student who waved) and SMS status in a grid.

## What it does

- Listens at **http://127.0.0.1:5051/tap**
- When the **reader** (`run.bat`) sees a tag, it POSTs tap data to this URL (if `webhook_url` is set in `config.yaml`)
- The app adds a row: **Time**, **Student ID**, **Name**, **EPC**, **Enrolled**, **SMS** (e.g. “Queued → 0928…” or “—”)
- **SMS is still sent by the Python reader**; the app only displays

## Quick start

1. In **config.yaml** set:
   ```yaml
   webhook_url: "http://127.0.0.1:5051/tap"
   ```

2. Build and run the C# app:
   ```bat
   cd StudentDetectorDisplay
   dotnet run
   ```

3. Start the reader in another terminal:
   ```bat
   .\run.bat
   ```

4. Wave a tag — a row appears in the WinForms grid.

## Project location

`StudentDetectorDisplay/` — .NET 6 Windows Forms. See `StudentDetectorDisplay/README.md` for build details.
