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

## 1. Student in SQL Server (AdminStudentDB)

The student must exist in your database with **StudentId** and **Contact** (phone number for SMS).

- **Where:** AdminStudentDB → **Students** table (or your app that manages students).
- **Required:** A row with the **same** `StudentId` you will use in Step 2, and a non‑empty **Contact** (e.g. `09288334687`).
- **Who does it:** Usually your school/admin system or TAPnTEXT. StudentDetector only **reads** this table; it does not create or edit students.

If the student is not in SQL Server or has no Contact, taps will still be logged but no SMS will be sent.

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

### Option B — Many students (bulk)

For many tags (e.g. ~600):

1. **Capture EPCs** — Run the reader and wave each card once; write down or log each EPC (or export to CSV).
2. **CSV format** — e.g. `epc,student_id,student_name`.
3. **Bulk script** — A script that reads the CSV and calls `Storage(...).enroll(epc, student_id, name)` for each row (Phase 3 in the plan). You can add this when you’re ready.

---

## Summary

| Step | Where | What |
|------|--------|------|
| 1 | **SQL Server** (AdminStudentDB.Students) | Student exists with **StudentId** and **Contact**. |
| 2 | **StudentDetector** (`enroll.py`) | Run `enroll.py <EPC> <student_id> [name]` so that tag’s EPC is linked to that student_id. |

After both are done, when that card is waved: reader sees EPC → SQLite says “this is 2024-001” → SQL Server gives Contact → SMS is queued and sent.
