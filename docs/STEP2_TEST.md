# Step 2 — Test SQL Server contact (Phase 2)

Phase 2 is in place: when an **enrolled** person taps (student/teacher/staff), we look up **Contact** from SQL Server (StudentManagementDB) and send SMS to that number.
For teacher/staff only, if Contact is missing, the app falls back to `sms_bridge.management_phones` (if configured).

---

## Before you run

1. **ODBC Driver 18** — Installed (you’re good).
2. **Password** — Set one of:
   - In **config.yaml**: `sql_server.password: "YourActualPassword"`
   - Or in PowerShell before running: `$env:SQL_SERVER_PASSWORD = "YourActualPassword"`
3. **SQL Server** — Your database (e.g. AdminStudentDB) on 192.168.1.110 is reachable; **Students** has **StudentId** and **Contact**.
4. **Enrollment match** — Your SQLite enrollment uses the **same** student IDs as SQL Server.  
   Example: Daniel enrolled as `2024-001` in StudentDetector; in SQL Server, **Students** has a row with `StudentId = '2024-001'` and `Contact = '09288334687'` (or the number you want).

---

## How to test

1. **Bridge + reader** (same as Step 1):
   ```bat
   cd C:\Users\admin\Desktop\StudentDetector
   .venv\Scripts\activate
   python reader_service.py
   ```

2. **Wave an enrolled tag** (student/teacher/staff with Contact in SQL Server).

   - You should see `[TAP] EPC=... -> Name (ID)`.
   - Then **`[SMS] queued`** — the number used is from SQL Server **Contact** for that **StudentId**, not from `notify_number` in config.
   - Then **`[SMS] sent to <that number>`** after the delay.

3. **Check** — The phone for that Contact receives the SMS.

### Teacher/staff fallback check (optional)

- If a teacher/staff record has no Contact, set `sms_bridge.management_phones` in config.
- Wave that teacher/staff tag.
- You should see SMS queued to the management number(s).

---

## If something’s wrong

| What you see | What to check |
|--------------|----------------|
| No `[SMS] queued` | SQL Server: `sql_server.enabled: true`, password set, and a row in **Students** with matching `StudentId` and non-empty **Contact**. |
| Teacher/staff SMS goes to management number | Expected only when teacher/staff Contact is missing. Add Contact in SQL Server to send directly to assigned contact. |
| Connection / driver errors | ODBC Driver 18 installed; `config.yaml` has correct host, database, user; firewall allows port 1433. |
| Wrong table/columns | Set in config: `students_table`, `student_id_column`, `contact_column` to match your schema. |

---

## Temporarily use only legacy (one number)

Set **`sql_server.enabled: false`** in config. Then only `notify_student_id` + `notify_number` are used (Phase 1 behavior).

---

## Next (when Step 2 looks good)

- **Phase 1b:** 3 modems, 3 bridges, faster queue drain.
- **Phase 3:** Bulk enroll ~600 tags (CSV → enrollment).
