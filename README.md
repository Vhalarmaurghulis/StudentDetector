# StudentDetector — UHF RFID (ISO18000-6C / 6B)

Integrates a **middle-range UHF reader** (RS232 / RS485 / Wiegand) with your tags (Alien H3 cards, KM4Q stickers, etc.) for attendance, access, or “tap” workflows.

## How to use it (short)

| Step | What to do |
|------|------------|
| **1. One-time setup** | Install Python, create venv, `pip install -r requirements.txt`, copy `config.example.yaml` → `config.yaml`, set **COM port** + **baud** (Windows section below). |
| **2. First run with reader** | Connect reader + USB adapter, power reader (+9V). Run:<br>`python reader_service.py --raw-log captures\raw_session.log` (Windows) or `captures/raw_session.log` (Mac/Linux). Wave a tag — check the log for the **EPC** line format. |
| **3. Enroll each tag** | When you know the EPC (from console or log):<br>`python enroll.py <EPC_HEX> <student_id> "Optional Name"`<br>Example: `python enroll.py E20000123456789012345678 2024-001 "Juan Dela Cruz"` |
| **4. Normal use** | Run `python reader_service.py`. Each read prints `[TAP] EPC=...` and logs to SQLite. Same EPC within **2 seconds** counts as one tap (debounce). |
| **5. Optional webhook** | In `config.yaml`, set `webhook_url: "https://..."` — each tap POSTs JSON `{ "epc", "student_id", "enrolled" }`. |
| **6. No hardware yet** | `python reader_service.py --mock` — type/paste EPC hex to test enrollment and logging. |

## Client-Server tag assignment mode (new)

Use this when scanner is on a different PC and assignment is done on the server PC.

### What you get

- Client scans cards quickly and sends EPC to server over HTTP.
- Server stores scanned cards in order as `tag1`, `tag2`, `tag3`, ...
- In server Enroll UI, pick a scanned tag and assign it to students one-by-one.

Example workflow:

- Scan 100 cards on client -> server queue shows `tag1..tag100`
- On server UI: assign `Daniel Agua -> tag1`, `Maria Cruz -> tag2`, etc.

### Run steps

1. **Server PC**
   - Run `run_enroll_ui.bat` (or `python enroll_ui.py`)
   - Keep server reachable from client network (example `http://192.168.1.12:5050`)
2. **Client PC (reader attached)**
   - Set `client_scanner.server_base_url` in `config.yaml` to server URL
   - Run `run_client_scanner.bat` (or `python client_scanner.py`)
3. **Assign on server UI**
   - Open enroll UI and use **Client scanned tags (server queue)** section
   - Click **Use selected tag in form**, then save student assignment

**Where data is stored**

- **Enrollments + tap history:** SQLite file `data/studentdetector.db` (path set in `config.yaml`).
- Open with [DB Browser for SQLite](https://sqlitebrowser.org/) or any SQLite tool — tables `enrollment` and `tap_log`.

**If taps don’t appear**

- Wrong **COM** or **baud** → fix in `config.yaml`.
- Reader sends binary/custom frames → use `--raw-log`, send a sample line to adapt the parser in `reader_service.py` (`extract_epc()`).

## Your reader (summary)

| Item | Detail |
|------|--------|
| Protocol | Passive, **ISO18000-6C** (EPC Gen2), **ISO18000-6B** |
| Interfaces | **RS232**, **RS485**, **Wiegand 26/34** |
| Modes | Auto-running, interactive, trigger-activating |
| Power | **+9V DC** |
| Antenna | 8 dBi built-in, ~**3–6 m** range |
| Band | **919–925 MHz** (match tag frequency to reader) |
| SDK | Vendor provides **free SDK + manual** — use that for read/write; this app focuses on **ingesting tag IDs** once you know the wire format |

## Which interface to use for the app

| Interface | Connect to PC | This project |
|-----------|----------------|--------------|
| **RS232** | USB–RS232 adapter (or USB cable if reader has USB-UART) | **Supported** — `reader_service.py` via PySerial |
| **RS485** | USB–RS485 converter (A/B polarity, sometimes 120Ω termination) | Same code if converter presents as COM/tty; baud from manual |
| **Wiegand** | Not serial — needs **Wiegand-to-USB** or GPIO | Document only unless you add a bridge |

**Recommendation:** Use **RS232** (or RS485 via converter) and run the Python service on a small PC or Raspberry Pi near the reader.

## Windows 10 install

### 1. Python

1. Install **Python 3.10+** from [python.org/downloads/windows](https://www.python.org/downloads/windows/) (64-bit).
2. On the first installer screen, check **“Add python.exe to PATH”**, then **Install Now**.
3. Open **Command Prompt** or **PowerShell** and verify:
   ```bat
   python --version
   pip --version
   ```

### 2. Project folder

Put the `StudentDetector` folder somewhere simple, e.g. `C:\StudentDetector`, then:

```bat
cd C:\StudentDetector
python -m venv .venv
```

Activate the venv (use **one** of these):

```bat
REM Command Prompt
.venv\Scripts\activate.bat

REM PowerShell (if execution policy blocks scripts, run once as Admin):
REM   Set-ExecutionPolicy -ExecutionPolicy RemoteSigned -Scope CurrentUser
.venv\Scripts\Activate.ps1
```

Install dependencies:

```bat
pip install -r requirements.txt
```

### 3. Serial port (COM)

1. Plug in your **USB–RS232** or **USB–RS485** adapter (or the reader’s USB cable).
2. Open **Device Manager** → **Ports (COM & LPT)** — note the port, e.g. **COM3** or **COM5**.
3. Copy the example config and set that port:
   ```bat
   copy config.example.yaml config.yaml
   notepad config.yaml
   ```
4. Set `serial_port: "COM5"` (quotes matter in YAML) and **baud_rate** from the reader manual (often `9600` or `115200`).

### 4. Run

```bat
python reader_service.py
```

**Raw capture** (save everything the reader sends):

```bat
python reader_service.py --raw-log captures\raw_session.log
```

**Mock mode** (no hardware):

```bat
python reader_service.py --mock
```

**Enroll** (after you know the EPC from the log or SDK):

```bat
python enroll.py E20000123456789012345678 2024-001 "Student Name"
```

### 5. Run as a background service (optional)

For a PC that stays on, you can use **Task Scheduler** to run at logon:

- Program: `C:\StudentDetector\.venv\Scripts\python.exe`
- Arguments: `reader_service.py`
- Start in: `C:\StudentDetector`

Or run in a minimized window with `pythonw` if you don’t need the console (logging still goes to SQLite).

## Dev vs Production profiles

Use separate configs/scripts so you can test aggressively in dev and enforce strict limits in production:

- Development:
  - Config: `config.development.yaml`
  - Run: `run_dev.bat`
  - Higher SMS limits / shorter cooldowns for validation.
- Production:
  - Config: `config.production.yaml`
  - Run: `run_prod.bat`
  - Parent-safe defaults (includes `daily_limit_per_phone: 2` for IN/OUT behavior).

Before first run, set SQL password for each shell session (recommended):

```bat
set SQL_SERVER_PASSWORD=your_password_here
```

## Client installer package (scanner + display)

This project includes a Windows installer pipeline for client machines:

- `client_scanner` packaged as `student_client_scanner.exe`
- `StudentDetectorDisplay` published as standalone exe
- launcher menu after install:
  - Run Student Detector Display
  - Run Client Scanner (Development)
  - Run Client Scanner (Production)

Build installer on the server/dev machine:

```bat
build_client_installer.bat
```

Result:

- `installer\output\StudentDetectorClientSetup.exe`

On client PC:

1. Run `StudentDetectorClientSetup.exe`
2. Open installed folder/config and set `SERVER_IP` in:
   - `config.client.development.yaml`
   - `config.client.production.yaml`
3. Launch `StudentDetector Client Launcher` from desktop/start menu.

Notes:

- If scanner exe build is not available on your build Python version, installer still includes `client_scanner.py`.
- In that fallback mode, install Python 3.12+ on client PC and run:
  - `pip install -r requirements.txt`
- Installer builder now auto-tries `py -3.12` first for scanner EXE packaging (recommended).

### 6. Firewall / webhook

If you set `webhook_url` in `config.yaml`, Windows may prompt for network access the first time — allow it if your server is reachable.

---

## Quick start (macOS / Linux)

```bash
cd /path/to/StudentDetector
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp config.example.yaml config.yaml
# Edit config.yaml: serial port, baud, debounce_ms
python reader_service.py
```

### Raw capture (no SDK yet)

If you don’t have the exact frame format, run with **raw logging** to record what the reader sends when you wave a tag:

```bash
python reader_service.py --raw-log captures/raw_session.log
```

Send a sample line from that log — we can add a **parser profile** for your reader model.

### Mock mode (no hardware)

```bash
python reader_service.py --mock
# Type or paste EPC hex and press Enter
```

## Project layout

```
StudentDetector/
├── README.md
├── requirements.txt
├── config.example.yaml
├── config.yaml          # your local config (gitignored)
├── reader_service.py    # serial reader + debounce + enroll + webhook
├── storage.py           # SQLite enrollment + tap log
└── captures/            # optional raw logs
```

## Next step with vendor SDK

When you use the **free SDK**, you’ll typically:

1. Get **tag EPC** (and optionally TID/User memory) via their API or demo.
2. Either:
   - **A)** Run their demo/service and **pipe or HTTP-post** EPC into this app, or  
   - **B)** Replace `read_line_from_serial()` in `reader_service.py` with their SDK callback that calls `on_tag_epc(epc)`.

The important part is **one function** that receives a **normalized EPC string** — the rest (debounce, enrollment, webhook) stays the same.

## Wiegand 26/34 (access control)

Wiegand is **not** a serial stream — it’s pulse timing on D0/D1. To use it with this stack you need:

- A **Wiegand-to-serial/USB** module that outputs ASCII/hex, or  
- A Pi GPIO listener — then call the same `on_tag_epc()` logic from your script.

## License

MIT — use as you like for school/parking/warehouse.
