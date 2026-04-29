# New client PC setup (RFID gate / reader)

Bridges and modems stay on the **bridge PC** (example **192.168.1.110**, TCP **5000** + **5001**). This guide is for each **new gate PC** that only has the UHF reader.

---

## 1. Copy to the new PC

- Copy the whole **StudentDetector** folder.
- **Do not** reuse **`.venv`** from another user or PC (paths break). Either omit **`.venv`** or delete it on the new PC and recreate (step 4).
- Optional: copy **`StudentDetectorDisplay`** build folder **`bin\Release\net8.0-windows\`** if this PC runs the big screen.

---

## 2. Install Python (once)

- Download **Python 3.12** from [python.org/downloads](https://www.python.org/downloads/).
- Enable **“Add python.exe to PATH”**.
- Install while logged in as the user who will run **`run.bat`**.

---

## 3. Create venv + install packages (once)

Open **Command Prompt** (adjust path if your folder is not on Desktop):

```bat
cd /d C:\Users\YOURUSER\Desktop\StudentDetector
rmdir /s /q .venv
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
```

---

## 4. Edit `config.yaml` on this client

| Key | What to set |
|-----|-------------|
| **`reader.serial_port`** | Reader COM on **this** PC (e.g. **`"COM3"`**) — check **Device Manager → Ports**. |
| **`sms_bridge.endpoints`** | **`host`:** bridge PC IP (**`192.168.1.110`**). **`port`:** **5000** and **5001** (two entries). |
| **`webhook_url`** | **`null`** if no display on this PC, or **`"http://127.0.0.1:5051/tap"`** if **StudentDetectorDisplay** runs **here**. |
| **`enroll_ui_url`** | **`"http://127.0.0.1:5050"`** if **Enroll UI** runs on this PC with **`run_enroll_ui.bat`**, or **`"http://BRIDGE_PC_IP:5050"`** if enroll runs on the server, or **`null`** if you only use **`enroll.py`**. |
| **`sql_server`** | Same as other clients if you use SQL **Contact**; **`host`** must be reachable from this PC. |
| **`debounce_ms`** | Increase (e.g. **3500**) if one tag wave fires multiple taps. |

**Do not** use **`127.0.0.1`** for **`sms_bridge`** unless both bridge apps run on **this same** PC.

---

## 5. Helper files (from your master copy)

- **`run.bat`** — starts the reader (includes venv check).
- **`test_sms_tcp.ps1`** — optional TCP/SMS test to the bridge.
- **`run_enroll_ui.bat`** — optional browser enrollment.

---

## 6. Network check (once)

On the client, **PowerShell**:

```powershell
Test-NetConnection 192.168.1.110 -Port 5000
Test-NetConnection 192.168.1.110 -Port 5001
```

Both should show **`TcpTestSucceeded : True`**. Adjust IP if your bridge PC differs.

---

## 7. What runs every day on this client

| Always while the gate is open | Optional |
|--------------------------------|----------|
| **`run.bat`** | **`run_enroll_ui.bat`** + browser **http://127.0.0.1:5050** when enrolling |
| | **StudentDetectorDisplay.exe** if this PC is the display |

**Stop the reader:** **Ctrl+C** in the **`run.bat`** window.

---

## 8. What must run on the bridge PC (not the client)

| Component | Action |
|-----------|--------|
| **EthernetBridgeConnector** (modem 1) | **Start server** TCP **5000** → **Connect serial** (e.g. COM4). |
| **EthernetBridgeConnector** (modem 2) | **Start server** TCP **5001** → **Connect serial** (e.g. COM8). |

Leave both open all day when SMS is required.

---

## 9. Quick verification

1. Both bridges running on the bridge PC (serial connected).
2. Optional: **`.\test_sms_tcp.ps1`** then **`.\test_sms_tcp.ps1 -Port 5001`** — SMS received.
3. **`run.bat`** → wave an **enrolled** tag → expect **`[TAP] ... -> Name (id)`** and **`[SMS] sent ... via 192.168.1.110:500x`**.

---

## 10. Register a new tag on this client

**Option A — Web UI**

1. **`run_enroll_ui.bat`** (leave running).
2. **`run.bat`** in another window.
3. Browser: **http://127.0.0.1:5050** (if **`enroll_ui_url`** is set to that).
4. Wave tag → **Use in form** → Student ID / name / contact → Enroll.

**Option B — Command line**

```bat
cd /d C:\Users\YOURUSER\Desktop\StudentDetector
.venv\Scripts\python.exe enroll.py EPC_HEX STUDENT_ID "Name" --contact 09XXXXXXXXX
```

See also [ENROLL_STUDENTS.md](ENROLL_STUDENTS.md).

---

## Summary

| Location | Always on for production |
|----------|---------------------------|
| **Bridge PC** | Two **EthernetBridgeConnector** instances (5000 + 5001, serial to modems). |
| **Client PC** | **`run.bat`** while the gate is in use. |

Everything else (enroll UI, display, **`test_sms_tcp.ps1`**) is optional.
