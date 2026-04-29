# Step 2 — Test SQL Server contact (Phase 2)

Phase 2 is in place: when an **enrolled** student taps, we look up **Contact** from SQL Server (StudentManagementDB) and send SMS to that number.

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

2. **Wave Daniel’s tag** (or any enrolled student who has a Contact in SQL Server).

   - You should see `[TAP] EPC=... -> Daniel (2024-001)`.
   - Then **`[SMS] queued`** — the number used is from SQL Server **Contact** for that **StudentId**, not from `notify_number` in config.
   - Then **`[SMS] sent to <that number>`** after the delay.

3. **Check** — The phone for that Contact receives the SMS.

---

## If something’s wrong

| What you see | What to check |
|--------------|----------------|
| No `[SMS] queued` for Daniel | SQL Server: `sql_server.enabled: true`, password set, and a row in **Students** with `StudentId = '2024-001'` and non-empty **Contact**. |
| Still sends to 09288334687 only | That’s the legacy fallback: SQL Server lookup returned no contact (wrong password, wrong host, or no matching row). Check config and DB. |
| Connection / driver errors | ODBC Driver 18 installed; `config.yaml` has correct host, database, user; firewall allows port 1433. |
| Wrong table/columns | Set in config: `students_table`, `student_id_column`, `contact_column` to match your schema. |

---

## Temporarily use only legacy (one number)

Set **`sql_server.enabled: false`** in config. Then only `notify_student_id` + `notify_number` are used (Phase 1 behavior).

---

## Next (when Step 2 looks good)

- **Phase 1b:** 3 modems, 3 bridges, faster queue drain.
- **Phase 3:** Bulk enroll ~600 tags (CSV → enrollment).
