# How to register (enroll) students

Registering a student so their tap is recognized and SMS is sent has **two parts**.

---

## Quick way: Enroll UI

Run the web UI and add students in the browser:

```powershell
.\run_enroll_ui.bat
```
(In PowerShell you need the `.\` prefix; in CMD you can use `run_enroll_ui.bat`.)

Then open **http://127.0.0.1:5050** in your browser. Enter:
- **EPC** — Wave the tag at the reader, then copy the EPC from the reader console and paste it here (or type it).
- **Student ID** — Must match **StudentId** in SQL Server (e.g. `2024-001`).
- **Name** — Optional.

Click **Enroll**. You can also remove enrollments from the table. The reader must be running in another terminal if you want to capture EPC by waving the tag; otherwise paste the EPC manually.

---

## 1. Person in SQL Server (AdminStudentDB)

The person (student/teacher/staff) must exist in your database with **StudentId** and **Contact** (phone number for SMS).

- **Where:** AdminStudentDB → **Students** table (or your app that manages students).
- **Required:** A row with the **same** `StudentId` you will use in Step 2, and a non‑empty **Contact** (e.g. `09288334687`).
- **Who does it:** Usually your school/admin system or TAPnTEXT. StudentDetector only **reads** this table; it does not create or edit records.

If the person is not in SQL Server or has no Contact, taps will still be logged.  
For teacher/staff only, if Contact is missing, the app can fall back to `sms_bridge.management_phones` (if configured).

---

## 2. Enroll the RFID tag in StudentDetector (EPC → student_id)

This links one **physical card/tag** (its EPC) to one **student_id**.

### Option A — One student at a time

**Step 1: Get the tag’s EPC**

- Run the reader: `run.bat` (or `.venv\Scripts\python.exe reader_service.py`).
- Wave the card in front of the reader.
- In the console you’ll see either:
  - `[TAP] EPC=XXXXXXXX... -> ...` → copy the full EPC (the long hex after `EPC=`).
  - `[TAP] EPC=XXXXXXXX... (not enrolled ...)` → copy that EPC.
- Stop the reader (Ctrl+C) if you want.

**Step 2: Enroll that EPC to a student**

```bat
.venv\Scripts\python.exe enroll.py <EPC> <student_id> "Optional Name"
```

**Example (Daniel):**

```bat
.venv\Scripts\python.exe enroll.py E0F8FEFE0098060060601818001E18000000001878066000000000 2024-001 Daniel
```

- **EPC** = the hex you copied (same as used in SQL Server / your system).
- **student_id** = must match **StudentId** in the Students table (e.g. `2024-001`).
- **Name** = optional; shown in logs when they tap.

After this, the next time that tag is waved you should see `[TAP] ... -> Daniel (2024-001)` and SMS will go to the Contact from SQL Server.

### Teacher/Staff note

- Enroll teacher/staff normally (same EPC → student_id flow), but set their role as `teacher` or `staff` in the Enroll UI.
- SMS destination priority is now:
  1) assigned Contact (SQL Server Contact, or enrollment contact fallback), then
  2) `sms_bridge.management_phones` if no Contact exists.

### Option B — Bulk desk enroll (class of tags, no SMS)

Use this on the **server PC** with a **second desk scanner**. Production Enroll UI on **:5050** and the gate client scanner stay running as usual.

**Does not send SMS or hit the gate display** (`forward_to_attendance: false` on port **5052**). Enrollments still write to the same `data/studentdetector.db`, so the gate recognizes new cards immediately.

#### One-time: Hostinger people API

Upload these files from your BCS portal source (`UPDATED_BCS/bcs-edu.online`) to Hostinger:

- `api/rfid_people_search.php` (new)
- `includes/rfid_gate_enroll.php` (updated — grade filter / larger limit)

StudentDetector already calls `https://bcs-edu.com/api/rfid_people_search` via `portal_sync.people_search_url`.

#### Run on the server

1. Configure the desk scanner in [`config.bulk_enroll.yaml`](../config.bulk_enroll.yaml):
   - **Ethernet (QW0A / RFIDDemo NET):** `reader.interface: net`, `host` + `port` (example `192.168.1.136` / `49152`). **DISCONNECT RFIDDemo** before starting (one TCP client only).
   - **USB/serial:** `reader.interface: serial` and `serial_port` (or `AUTO`).
2. Start Bulk Enroll UI:

```powershell
.\run_enroll_ui_bulk.bat
```

Open **http://127.0.0.1:5052/bulk**

3. Start the desk scanner (separate window):

```powershell
.\run_client_scanner_bulk.bat
```

4. **Capture** — wave each class tag once. Each gets an auto name (`NEW-…`) in the pending queue.
5. **Assign** — Load roster from Hostinger (pick grade / search), select a tag + student, Save. Repeat.
6. **Verify (optional)** — open **http://127.0.0.1:5052/test** with the desk scanner still running. Wave each enrolled card; the page shows ENROLLED OK + name/photo (no SMS).

**Photos:** Bulk Assign downloads the portal student photo when `photo_url` is present (from updated `api/rfid_people_search.php`). If the portal has no photo, upload via **http://127.0.0.1:5052/test** or Classic enroll. Gate display needs `photo_path` under `data/enrollment_photos/` and production Enroll UI reachable at `enroll_ui_url`.

Upload this Hostinger file after pulling the latest people-search photo fields:

- `api/rfid_people_search.php` (from `UPDATED_BCS/bcs-edu.online`)

Caution: **Clear pending** clears the shared `pending_cards` queue (same DB as production Enroll UI). Prefer removing one tag at a time during school hours.

---

## Summary

| Step | Where | What |
|------|--------|------|
| 1 | **SQL Server** (AdminStudentDB.Students) / **Hostinger** students | Person exists with **StudentId** and **Contact**. |
| 2 | **StudentDetector** (Enroll UI, Bulk Enroll, or `enroll.py`) | Link EPC → student_id in SQLite. |

After both are done, when that card is waved: reader sees EPC → SQLite says “this is 2024-001” → SQL Server gives Contact → SMS is queued and sent.
