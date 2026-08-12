"""
SQLite storage: enroll EPC -> student, append tap log.
"""
from __future__ import annotations

import sqlite3
import json
import re
from datetime import datetime, timezone
from pathlib import Path


def utc_now_iso():
    return datetime.now(timezone.utc).isoformat()


def _normalize_role_for_monitor(raw) -> str:
    pr = (raw or "student").strip().lower()
    if pr not in ("student", "teacher", "staff"):
        return "student"
    return pr


class Storage:
    def __init__(self, db_path: str):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self):
        return sqlite3.connect(str(self.db_path))

    def _init_db(self):
        with self._connect() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS enrollment (
                    epc TEXT PRIMARY KEY,
                    student_id TEXT NOT NULL,
                    student_name TEXT,
                    contact TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS tap_state (
                    epc TEXT PRIMARY KEY,
                    last_event TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS tap_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    epc TEXT NOT NULL,
                    student_id TEXT,
                    payload TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_tap_log_created ON tap_log(created_at);
                CREATE TABLE IF NOT EXISTS pending_cards (
                    epc TEXT PRIMARY KEY,
                    tag_label TEXT UNIQUE NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    assigned_student_id TEXT,
                    assigned_at TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sms_outbox (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    epc TEXT,
                    student_id TEXT,
                    phone TEXT NOT NULL,
                    message TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at TEXT NOT NULL,
                    last_error TEXT,
                    last_bridge TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    sent_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_sms_outbox_status_next ON sms_outbox(status, next_attempt_at, id);
                CREATE TABLE IF NOT EXISTS revoked_epcs (
                    epc TEXT PRIMARY KEY,
                    reason TEXT,
                    revoked_at TEXT NOT NULL
                );
            """)
            # Migration: add contact if table existed without it
            try:
                conn.execute("ALTER TABLE enrollment ADD COLUMN contact TEXT")
            except sqlite3.OperationalError:
                pass
            for col in (
                "grade",
                "photo_path",
                "person_role",
                "updated_at",
                "class_id",
                "class_code",
                "class_name",
            ):
                try:
                    conn.execute(f"ALTER TABLE enrollment ADD COLUMN {col} TEXT")
                except sqlite3.OperationalError:
                    pass
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS class_out_unlock (
                    class_id TEXT PRIMARY KEY,
                    class_code TEXT,
                    class_name TEXT,
                    unlocked_at TEXT NOT NULL,
                    unlocked_by TEXT
                );
                CREATE TABLE IF NOT EXISTS staff_out_unlock (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    unlocked_at TEXT NOT NULL,
                    unlocked_by TEXT
                );
                CREATE TABLE IF NOT EXISTS students_out_unlock (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    unlocked_at TEXT NOT NULL,
                    unlocked_by TEXT
                );
                CREATE TABLE IF NOT EXISTS person_out_unlock (
                    epc TEXT PRIMARY KEY,
                    student_id TEXT,
                    student_name TEXT,
                    person_role TEXT,
                    reason TEXT,
                    unlocked_at TEXT NOT NULL,
                    unlocked_by TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_enrollment_class_id
                    ON enrollment(class_id);
                CREATE INDEX IF NOT EXISTS idx_person_out_unlock_student
                    ON person_out_unlock(student_id COLLATE NOCASE);
                """
            )
            try:
                conn.execute(
                    "UPDATE enrollment SET updated_at = created_at "
                    "WHERE updated_at IS NULL OR updated_at = ''"
                )
            except sqlite3.OperationalError:
                pass
            for ddl in (
                "ALTER TABLE pending_cards ADD COLUMN status TEXT NOT NULL DEFAULT 'pending'",
                "ALTER TABLE pending_cards ADD COLUMN assigned_student_id TEXT",
                "ALTER TABLE pending_cards ADD COLUMN assigned_at TEXT",
                "ALTER TABLE pending_cards ADD COLUMN previous_student_id TEXT",
                "ALTER TABLE pending_cards ADD COLUMN previous_student_name TEXT",
                "ALTER TABLE pending_cards ADD COLUMN last_scanned_at TEXT",
                "ALTER TABLE sms_outbox ADD COLUMN last_bridge TEXT",
            ):
                try:
                    conn.execute(ddl)
                except sqlite3.OperationalError:
                    pass
            try:
                conn.execute(
                    "UPDATE pending_cards SET last_scanned_at = created_at "
                    "WHERE last_scanned_at IS NULL OR last_scanned_at = ''"
                )
            except sqlite3.OperationalError:
                pass
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_enrollment_student_id ON enrollment(student_id COLLATE NOCASE)"
            )

    def enroll(
        self,
        epc: str,
        student_id: str,
        student_name=None,
        contact=None,
        grade=None,
        photo_path=None,
        person_role=None,
        class_id=None,
        class_code=None,
        class_name=None,
    ):
        epc = epc.strip().upper()
        g = (grade or "").strip() or None
        pp = (photo_path or "").strip().replace("\\", "/") or None
        pr = (person_role or "student").strip().lower()
        if pr not in ("student", "teacher", "staff"):
            pr = "student"
        cid = str(class_id).strip() if class_id is not None and str(class_id).strip() else None
        ccode = (class_code or "").strip() or None
        cname = (class_name or "").strip() or None
        self.clear_epc_revoked(epc)
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO enrollment (
                       epc, student_id, student_name, contact, grade, photo_path, person_role,
                       class_id, class_code, class_name, created_at, updated_at
                   )
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(epc) DO UPDATE SET
                     student_id = excluded.student_id,
                     student_name = excluded.student_name,
                     contact = excluded.contact,
                     grade = excluded.grade,
                     photo_path = excluded.photo_path,
                     person_role = excluded.person_role,
                     class_id = COALESCE(excluded.class_id, enrollment.class_id),
                     class_code = COALESCE(excluded.class_code, enrollment.class_code),
                     class_name = COALESCE(excluded.class_name, enrollment.class_name),
                     updated_at = excluded.updated_at""",
                (
                    epc,
                    student_id,
                    student_name or None,
                    (contact or "").strip() or None,
                    g,
                    pp,
                    pr,
                    cid,
                    ccode,
                    cname,
                    now,
                    now,
                ),
            )

    def get_enrollment(self, epc: str):
        epc = epc.strip().upper()
        with self._connect() as conn:
            row = conn.execute(
                """SELECT epc, student_id, student_name, contact, grade, photo_path, person_role,
                          created_at, updated_at, class_id, class_code, class_name
                   FROM enrollment WHERE epc = ?""",
                (epc,),
            ).fetchone()
        if not row:
            return None
        pr = (row[6] or "student").strip().lower()
        if pr not in ("student", "teacher", "staff"):
            pr = "student"
        return {
            "epc": row[0],
            "student_id": row[1],
            "student_name": row[2],
            "contact": row[3],
            "grade": row[4] or None,
            "photo_path": row[5] or None,
            "person_role": pr,
            "created_at": row[7] or None,
            "updated_at": row[8] or row[7] or None,
            "class_id": (row[9] or None) if len(row) > 9 else None,
            "class_code": (row[10] or None) if len(row) > 10 else None,
            "class_name": (row[11] or None) if len(row) > 11 else None,
        }

    def _enrollment_search_clause(self, search: str | None) -> tuple[str, list]:
        """Returns (WHERE fragment, params) for LIKE search across common columns."""
        if not search or not str(search).strip():
            return "", []
        raw = str(search).strip()
        esc = raw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        term = f"%{esc}%"
        where = """ WHERE (
            student_id LIKE ? ESCAPE '\\' OR COALESCE(student_name,'') LIKE ? ESCAPE '\\'
            OR COALESCE(contact,'') LIKE ? ESCAPE '\\' OR COALESCE(grade,'') LIKE ? ESCAPE '\\'
            OR epc LIKE ? ESCAPE '\\' OR COALESCE(person_role,'') LIKE ? ESCAPE '\\'
        )"""
        return where, [term, term, term, term, term, term]

    def count_enrollments(self, search: str | None = None) -> int:
        where, params = self._enrollment_search_clause(search)
        with self._connect() as conn:
            row = conn.execute(f"SELECT COUNT(*) FROM enrollment{where}", params).fetchone()
        return int(row[0]) if row else 0

    def list_enrollments(
        self,
        limit: int = 50,
        offset: int = 0,
        search: str | None = None,
    ):
        where, params = self._enrollment_search_clause(search)
        sql = f"""SELECT epc, student_id, student_name, contact, grade, photo_path, person_role,
                         class_id, class_code, class_name
                  FROM enrollment{where}
                  ORDER BY student_id COLLATE NOCASE
                  LIMIT ? OFFSET ?"""
        params = list(params)
        params.extend([limit, offset])
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        out = []
        for r in rows:
            pr = (r[6] or "student").strip().lower()
            if pr not in ("student", "teacher", "staff"):
                pr = "student"
            out.append(
                {
                    "epc": r[0],
                    "student_id": r[1],
                    "student_name": r[2] or "",
                    "contact": r[3] or "",
                    "grade": r[4] or "",
                    "photo_path": r[5] or "",
                    "person_role": pr,
                    "class_id": r[7] or "",
                    "class_code": r[8] or "",
                    "class_name": r[9] or "",
                }
            )
        return out

    def list_enrollments_by_student_id(self, student_id: str) -> list[dict]:
        sid = (student_id or "").strip()
        if not sid:
            return []
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT epc, student_id, student_name, contact, grade, photo_path, person_role,
                          class_id, class_code, class_name
                   FROM enrollment
                   WHERE student_id = ? COLLATE NOCASE""",
                (sid,),
            ).fetchall()
        out = []
        for r in rows:
            pr = (r[6] or "student").strip().lower()
            if pr not in ("student", "teacher", "staff"):
                pr = "student"
            out.append(
                {
                    "epc": r[0],
                    "student_id": r[1],
                    "student_name": r[2] or "",
                    "contact": r[3] or "",
                    "grade": r[4] or "",
                    "photo_path": r[5] or "",
                    "person_role": pr,
                    "class_id": r[7] or "",
                    "class_code": r[8] or "",
                    "class_name": r[9] or "",
                }
            )
        return out

    def update_enrollment_class(
        self,
        epc: str,
        *,
        class_id: str | None,
        class_code: str | None = None,
        class_name: str | None = None,
        grade: str | None = None,
    ) -> bool:
        epc = epc.strip().upper()
        cid = str(class_id).strip() if class_id is not None and str(class_id).strip() else None
        with self._connect() as conn:
            cur = conn.execute(
                """UPDATE enrollment SET
                     class_id = ?,
                     class_code = COALESCE(?, class_code),
                     class_name = COALESCE(?, class_name),
                     grade = COALESCE(?, grade),
                     updated_at = ?
                   WHERE epc = ?""",
                (
                    cid,
                    (class_code or "").strip() or None,
                    (class_name or "").strip() or None,
                    (grade or "").strip() or None,
                    utc_now_iso(),
                    epc,
                ),
            )
            return cur.rowcount > 0

    def set_class_out_unlock(
        self,
        class_id: str,
        *,
        enabled: bool,
        class_code: str | None = None,
        class_name: str | None = None,
        unlocked_by: str | None = None,
    ) -> bool:
        cid = str(class_id or "").strip()
        if not cid:
            return False
        with self._connect() as conn:
            if not enabled:
                conn.execute("DELETE FROM class_out_unlock WHERE class_id = ?", (cid,))
                return True
            conn.execute(
                """INSERT INTO class_out_unlock (class_id, class_code, class_name, unlocked_at, unlocked_by)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(class_id) DO UPDATE SET
                     class_code = COALESCE(excluded.class_code, class_out_unlock.class_code),
                     class_name = COALESCE(excluded.class_name, class_out_unlock.class_name),
                     unlocked_at = excluded.unlocked_at,
                     unlocked_by = excluded.unlocked_by""",
                (
                    cid,
                    (class_code or "").strip() or None,
                    (class_name or "").strip() or None,
                    utc_now_iso(),
                    (unlocked_by or "").strip() or None,
                ),
            )
        return True

    def is_class_out_unlocked(self, class_id: str | None) -> bool:
        cid = str(class_id or "").strip()
        if not cid:
            return False
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM class_out_unlock WHERE class_id = ?", (cid,)
            ).fetchone()
        return bool(row)

    def list_class_out_unlocks(self) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT class_id, class_code, class_name, unlocked_at, unlocked_by
                   FROM class_out_unlock
                   ORDER BY unlocked_at DESC"""
            ).fetchall()
        return [
            {
                "class_id": r[0],
                "class_code": r[1] or "",
                "class_name": r[2] or "",
                "unlocked_at": r[3] or "",
                "unlocked_by": r[4] or "",
            }
            for r in rows
        ]

    def clear_all_class_out_unlocks(self) -> int:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM class_out_unlock")
            return int(cur.rowcount or 0)

    def set_staff_out_unlock(self, *, enabled: bool, unlocked_by: str | None = None) -> bool:
        with self._connect() as conn:
            if not enabled:
                conn.execute("DELETE FROM staff_out_unlock")
                return True
            conn.execute(
                """INSERT INTO staff_out_unlock (id, unlocked_at, unlocked_by)
                   VALUES (1, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                     unlocked_at = excluded.unlocked_at,
                     unlocked_by = excluded.unlocked_by""",
                (utc_now_iso(), (unlocked_by or "").strip() or None),
            )
        return True

    def is_staff_out_unlocked(self) -> bool:
        with self._connect() as conn:
            row = conn.execute("SELECT 1 FROM staff_out_unlock WHERE id = 1").fetchone()
        return bool(row)

    def get_staff_out_unlock(self) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT unlocked_at, unlocked_by FROM staff_out_unlock WHERE id = 1"
            ).fetchone()
        if not row:
            return None
        return {"unlocked_at": row[0] or "", "unlocked_by": row[1] or ""}

    def set_students_out_unlock(self, *, enabled: bool, unlocked_by: str | None = None) -> bool:
        """Allow / lock OUT for all students (separate from teachers/staff)."""
        with self._connect() as conn:
            if not enabled:
                conn.execute("DELETE FROM students_out_unlock")
                return True
            conn.execute(
                """INSERT INTO students_out_unlock (id, unlocked_at, unlocked_by)
                   VALUES (1, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                     unlocked_at = excluded.unlocked_at,
                     unlocked_by = excluded.unlocked_by""",
                (utc_now_iso(), (unlocked_by or "").strip() or None),
            )
        return True

    def is_students_out_unlocked(self) -> bool:
        with self._connect() as conn:
            row = conn.execute("SELECT 1 FROM students_out_unlock WHERE id = 1").fetchone()
        return bool(row)

    def get_students_out_unlock(self) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT unlocked_at, unlocked_by FROM students_out_unlock WHERE id = 1"
            ).fetchone()
        if not row:
            return None
        return {"unlocked_at": row[0] or "", "unlocked_by": row[1] or ""}

    def set_person_out_unlock(
        self,
        epc: str,
        *,
        enabled: bool,
        student_id: str | None = None,
        student_name: str | None = None,
        person_role: str | None = None,
        reason: str | None = None,
        unlocked_by: str | None = None,
    ) -> bool:
        epc_clean = (epc or "").strip().upper()
        if not epc_clean:
            return False
        with self._connect() as conn:
            if not enabled:
                conn.execute("DELETE FROM person_out_unlock WHERE epc = ?", (epc_clean,))
                return True
            conn.execute(
                """INSERT INTO person_out_unlock
                       (epc, student_id, student_name, person_role, reason, unlocked_at, unlocked_by)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(epc) DO UPDATE SET
                     student_id = COALESCE(excluded.student_id, person_out_unlock.student_id),
                     student_name = COALESCE(excluded.student_name, person_out_unlock.student_name),
                     person_role = COALESCE(excluded.person_role, person_out_unlock.person_role),
                     reason = COALESCE(excluded.reason, person_out_unlock.reason),
                     unlocked_at = excluded.unlocked_at,
                     unlocked_by = excluded.unlocked_by""",
                (
                    epc_clean,
                    (student_id or "").strip() or None,
                    (student_name or "").strip() or None,
                    (person_role or "").strip() or None,
                    (reason or "").strip() or None,
                    utc_now_iso(),
                    (unlocked_by or "").strip() or None,
                ),
            )
        return True

    def is_person_out_unlocked(self, epc: str | None) -> bool:
        epc_clean = (epc or "").strip().upper()
        if not epc_clean:
            return False
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM person_out_unlock WHERE epc = ?", (epc_clean,)
            ).fetchone()
        return bool(row)

    def list_person_out_unlocks(self) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT epc, student_id, student_name, person_role, reason, unlocked_at, unlocked_by
                   FROM person_out_unlock
                   ORDER BY unlocked_at DESC"""
            ).fetchall()
        return [
            {
                "epc": r[0],
                "student_id": r[1] or "",
                "student_name": r[2] or "",
                "person_role": r[3] or "",
                "reason": r[4] or "",
                "unlocked_at": r[5] or "",
                "unlocked_by": r[6] or "",
            }
            for r in rows
        ]

    def clear_all_day_out_unlocks(self) -> dict[str, int]:
        """Clear class + all-students + staff-group + individual early-out unlocks (daily reset)."""
        with self._connect() as conn:
            n_class = conn.execute("DELETE FROM class_out_unlock").rowcount or 0
            n_students = conn.execute("DELETE FROM students_out_unlock").rowcount or 0
            n_staff = conn.execute("DELETE FROM staff_out_unlock").rowcount or 0
            n_person = conn.execute("DELETE FROM person_out_unlock").rowcount or 0
        return {
            "class": int(n_class),
            "students": int(n_students),
            "staff": int(n_staff),
            "person": int(n_person),
        }

    def list_enrollments_by_role(self, roles: list[str]) -> list[dict]:
        wanted = [(r or "").strip().lower() for r in roles if (r or "").strip()]
        if not wanted:
            return []
        placeholders = ",".join("?" for _ in wanted)
        with self._connect() as conn:
            rows = conn.execute(
                f"""SELECT epc, student_id, student_name, contact, grade, photo_path, person_role,
                           class_id, class_code, class_name
                    FROM enrollment
                    WHERE lower(COALESCE(person_role, 'student')) IN ({placeholders})
                    ORDER BY student_name COLLATE NOCASE, student_id COLLATE NOCASE""",
                wanted,
            ).fetchall()
        out = []
        for r in rows:
            pr = (r[6] or "student").strip().lower()
            if pr not in ("student", "teacher", "staff"):
                pr = "student"
            out.append(
                {
                    "epc": r[0],
                    "student_id": r[1],
                    "student_name": r[2] or "",
                    "contact": r[3] or "",
                    "grade": r[4] or "",
                    "photo_path": r[5] or "",
                    "person_role": pr,
                    "class_id": r[7] or "",
                    "class_code": r[8] or "",
                    "class_name": r[9] or "",
                }
            )
        return out

    def list_local_classes(self) -> list[dict]:
        """Distinct classes from enrollment (fallback when portal list_classes fails)."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT COALESCE(class_id, '') AS cid,
                          MAX(COALESCE(class_name, '')) AS cname,
                          MAX(COALESCE(class_code, '')) AS ccode,
                          COUNT(*) AS n
                   FROM enrollment
                   WHERE COALESCE(person_role, 'student') = 'student'
                     AND TRIM(COALESCE(class_id, '')) != ''
                   GROUP BY COALESCE(class_id, '')
                   ORDER BY cname COLLATE NOCASE, ccode COLLATE NOCASE"""
            ).fetchall()
        out = []
        for r in rows:
            cid = str(r[0] or "").strip()
            if not cid:
                continue
            name = (r[1] or "").strip()
            code = (r[2] or "").strip()
            out.append(
                {
                    "class_id": cid,
                    "name": name,
                    "code": code,
                    "label": (name + (f" ({code})" if code else "")).strip() or cid,
                    "enrolled": int(r[3] or 0),
                }
            )
        return out

    def count_enrollments_by_class(self) -> dict[str, int]:
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT COALESCE(class_id, '') AS cid, COUNT(*)
                   FROM enrollment
                   WHERE COALESCE(person_role, 'student') = 'student'
                   GROUP BY COALESCE(class_id, '')"""
            ).fetchall()
        return {str(r[0] or ""): int(r[1] or 0) for r in rows}

    def count_day_events_by_class(self, local_day: str) -> dict[str, dict[str, int]]:
        """Count arrived/left today per class_id using tap_state updated_at (local day prefix)."""
        day = (local_day or "").strip()
        if not day:
            return {}
        # updated_at is UTC ISO; also match local-ish date strings. Prefer payload tap_log for accuracy.
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT COALESCE(e.class_id, '') AS cid,
                          SUM(CASE WHEN ts.last_event = 'arrived' THEN 1 ELSE 0 END) AS inn,
                          SUM(CASE WHEN ts.last_event = 'left' THEN 1 ELSE 0 END) AS outt
                   FROM enrollment e
                   INNER JOIN tap_state ts ON ts.epc = e.epc
                   WHERE COALESCE(e.person_role, 'student') = 'student'
                     AND (
                       substr(ts.updated_at, 1, 10) = ?
                       OR date(ts.updated_at, 'localtime') = ?
                     )
                   GROUP BY COALESCE(e.class_id, '')""",
                (day, day),
            ).fetchall()
        out: dict[str, dict[str, int]] = {}
        for r in rows:
            out[str(r[0] or "")] = {"in": int(r[1] or 0), "out": int(r[2] or 0)}
        return out

    def get_tap_state(self, epc: str) -> str | None:
        epc = epc.strip().upper()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT last_event FROM tap_state WHERE epc = ?", (epc,)
            ).fetchone()
        return row[0] if row else None

    def get_tap_state_meta(self, epc: str) -> dict | None:
        """Return last arrived/left toggle time for stale-state heuristics."""
        epc = epc.strip().upper()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT last_event, updated_at FROM tap_state WHERE epc = ?", (epc,)
            ).fetchone()
        if not row:
            return None
        return {"last_event": row[0] or "", "updated_at": row[1] or ""}

    def set_tap_state(self, epc: str, event: str) -> None:
        epc = epc.strip().upper()
        if event not in ("arrived", "left"):
            return
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO tap_state (epc, last_event, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(epc) DO UPDATE SET last_event = excluded.last_event, updated_at = excluded.updated_at""",
                (epc, event, utc_now_iso()),
            )

    def _unlink_enrollment_photo(self, enr: dict) -> None:
        if not enr or not enr.get("photo_path"):
            return
        try:
            rel = enr["photo_path"].strip().replace("\\", "/")
            base = self.db_path.resolve().parent
            p = (base / rel).resolve()
            root = base.resolve()
            if p.is_file() and str(p).startswith(str(root)):
                p.unlink()
        except OSError:
            pass

    def clear_enrollment_photo(self, epc: str) -> None:
        """Remove photo file and set photo_path to NULL (other columns unchanged)."""
        epc = epc.strip().upper()
        enr = self.get_enrollment(epc)
        if not enr:
            return
        self._unlink_enrollment_photo(enr)
        with self._connect() as conn:
            conn.execute("UPDATE enrollment SET photo_path = NULL WHERE epc = ?", (epc,))

    def delete_enrollment(self, epc: str) -> bool:
        epc = epc.strip().upper()
        enr = self.get_enrollment(epc)
        self._unlink_enrollment_photo(enr or {})
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM enrollment WHERE epc = ?", (epc,))
        return cur.rowcount > 0

    def reassign_enrollment_epc(
        self, old_epc: str, new_epc: str, *, old_card_lost: bool = False
    ) -> None:
        """Move an enrollment to a new tag; old tag is reused or blocked."""
        old_epc = old_epc.strip().upper()
        new_epc = new_epc.strip().upper()
        if not old_epc or not new_epc:
            raise ValueError("Both current and new EPC are required to replace a tag.")
        if old_epc == new_epc:
            return
        if not re.fullmatch(r"[0-9A-F]+", new_epc):
            raise ValueError("Invalid new EPC format.")

        with self._connect() as conn:
            row = conn.execute(
                """SELECT student_id, student_name, contact, grade, photo_path, person_role, created_at
                   FROM enrollment WHERE epc = ?""",
                (old_epc,),
            ).fetchone()
            if not row:
                raise ValueError(f"No enrollment found for EPC {old_epc}.")
            if conn.execute("SELECT 1 FROM enrollment WHERE epc = ?", (new_epc,)).fetchone():
                raise ValueError(
                    f"EPC {new_epc} is already enrolled. Remove that enrollment first or pick another tag."
                )

        photo_path = (row[4] or "").strip().replace("\\", "/") or None
        if photo_path:
            base = self.db_path.resolve().parent
            old_path = (base / photo_path).resolve()
            root = base.resolve()
            if old_path.is_file() and str(old_path).startswith(str(root)):
                ext = old_path.suffix.lower() or ".jpg"
                new_rel = f"enrollment_photos/{new_epc}{ext}"
                new_path = (base / new_rel).resolve()
                new_path.parent.mkdir(parents=True, exist_ok=True)
                if new_path.exists():
                    new_path.unlink()
                old_path.rename(new_path)
                photo_path = new_rel

        with self._connect() as conn:
            conn.execute(
                """INSERT INTO enrollment
                   (epc, student_id, student_name, contact, grade, photo_path, person_role, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (new_epc, row[0], row[1], row[2], row[3], photo_path, row[5], row[6]),
            )
            conn.execute("DELETE FROM enrollment WHERE epc = ?", (old_epc,))

            tap = conn.execute(
                "SELECT last_event, updated_at FROM tap_state WHERE epc = ?", (old_epc,)
            ).fetchone()
            if tap:
                conn.execute("DELETE FROM tap_state WHERE epc = ?", (old_epc,))
                conn.execute(
                    """INSERT INTO tap_state (epc, last_event, updated_at) VALUES (?, ?, ?)
                       ON CONFLICT(epc) DO UPDATE SET
                         last_event = excluded.last_event, updated_at = excluded.updated_at""",
                    (new_epc, tap[0], tap[1]),
                )

            if old_card_lost:
                conn.execute("DELETE FROM pending_cards WHERE epc = ?", (old_epc,))
            elif conn.execute(
                "SELECT 1 FROM pending_cards WHERE epc = ?", (old_epc,)
            ).fetchone():
                conn.execute(
                    """UPDATE pending_cards
                       SET status = 'pending', assigned_student_id = NULL, assigned_at = NULL,
                           previous_student_id = ?, previous_student_name = ?
                       WHERE epc = ?""",
                    (row[0], row[1], old_epc),
                )

        if old_card_lost:
            self.revoke_epc(old_epc, reason="lost")
        else:
            self.add_pending_card(old_epc)
            self.reset_pending_card(
                old_epc,
                previous_student_id=row[0],
                previous_student_name=row[1],
            )

        self.add_pending_card(new_epc)
        self.mark_pending_assigned(new_epc, row[0] or "")

    def revoke_epc(self, epc: str, reason: str | None = None) -> None:
        epc = epc.strip().upper()
        if not epc:
            return
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO revoked_epcs (epc, reason, revoked_at) VALUES (?, ?, ?)
                   ON CONFLICT(epc) DO UPDATE SET reason = excluded.reason, revoked_at = excluded.revoked_at""",
                (epc, (reason or "").strip() or None, utc_now_iso()),
            )

    def is_epc_revoked(self, epc: str) -> bool:
        epc = epc.strip().upper()
        with self._connect() as conn:
            row = conn.execute("SELECT 1 FROM revoked_epcs WHERE epc = ?", (epc,)).fetchone()
        return row is not None

    def clear_epc_revoked(self, epc: str) -> bool:
        epc = epc.strip().upper()
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM revoked_epcs WHERE epc = ?", (epc,))
        return cur.rowcount > 0

    def log_tap(self, epc: str, student_id=None, extra=None):
        epc = epc.strip().upper()
        payload = json.dumps(extra) if extra else None
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO tap_log (epc, student_id, payload, created_at) VALUES (?, ?, ?, ?)",
                (epc, student_id, payload, utc_now_iso()),
            )

    def list_recent_taps(self, limit: int = 50):
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT epc, student_id, payload, created_at FROM tap_log
                   ORDER BY id DESC LIMIT ?""",
                (limit,),
            ).fetchall()
        return [
            {"epc": r[0], "student_id": r[1], "payload": r[2], "created_at": r[3]}
            for r in rows
        ]

    def list_recent_taps_enriched(self, limit: int = 120):
        """Recent taps with enrollment name/role for operator monitors."""
        lim = max(1, min(int(limit), 500))
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT t.epc, t.student_id, t.payload, t.created_at,
                          e.student_name, e.person_role
                   FROM tap_log t
                   LEFT JOIN enrollment e ON e.epc = t.epc
                   ORDER BY t.id DESC
                   LIMIT ?""",
                (lim,),
            ).fetchall()
        return [
            {
                "epc": r[0] or "",
                "student_id": r[1] or "",
                "payload": r[2] or "",
                "created_at": r[3] or "",
                "student_name": r[4] or "",
                "person_role": _normalize_role_for_monitor(r[5]),
            }
            for r in rows
        ]

    def _friendly_pending_label(self, conn: sqlite3.Connection, epc: str) -> str:
        """
        Human-friendly stable label for a new unassigned EPC.
        Same card always shows the same name until enrolled (e.g. NEW-00861E00780000).
        """
        epc = epc.strip().upper()
        tail_len = min(14, max(6, len(epc)))
        tail = epc[-tail_len:] if epc else "UNKNOWN"
        base = f"NEW-{tail}"
        label = base
        n = 0
        while True:
            row = conn.execute(
                "SELECT 1 FROM pending_cards WHERE tag_label = ?", (label,)
            ).fetchone()
            if not row:
                return label
            n += 1
            label = f"{base}-{n}"

    def _pending_card_dict(self, row) -> dict:
        last_scanned = (row[8] or row[4] or "") if len(row) > 8 else (row[4] or "")
        return {
            "epc": row[0],
            "tag_label": row[1],
            "status": row[2],
            "assigned_student_id": row[3] or "",
            "created_at": row[4],
            "assigned_at": row[5] or "",
            "previous_student_id": (row[6] or "") if len(row) > 6 else "",
            "previous_student_name": (row[7] or "") if len(row) > 7 else "",
            "last_scanned_at": last_scanned or "",
        }

    def _pending_select_sql(self) -> str:
        return """SELECT epc, tag_label, status, assigned_student_id, created_at, assigned_at,
                         previous_student_id, previous_student_name, last_scanned_at
                  FROM pending_cards"""

    def touch_pending_scan(self, epc: str) -> None:
        """Update last_scanned_at when a tag is seen again (re-tap after reset)."""
        epc = epc.strip().upper()
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                "UPDATE pending_cards SET last_scanned_at = ? WHERE epc = ?",
                (now, epc),
            )

    def add_pending_card(self, epc: str) -> dict:
        epc = epc.strip().upper()
        if not epc:
            raise ValueError("EPC is required")
        if self.is_epc_revoked(epc):
            return {
                "epc": epc,
                "tag_label": "",
                "status": "revoked",
                "assigned_student_id": "",
                "created_at": "",
                "assigned_at": "",
                "previous_student_id": "",
                "previous_student_name": "",
                "last_scanned_at": "",
            }
        now = utc_now_iso()
        with self._connect() as conn:
            existing = conn.execute(
                self._pending_select_sql() + " WHERE epc = ?",
                (epc,),
            ).fetchone()
            if existing:
                conn.execute(
                    "UPDATE pending_cards SET last_scanned_at = ? WHERE epc = ?",
                    (now, epc),
                )
                updated = conn.execute(
                    self._pending_select_sql() + " WHERE epc = ?",
                    (epc,),
                ).fetchone()
                return self._pending_card_dict(updated)
            tag_label = self._friendly_pending_label(conn, epc)
            conn.execute(
                """INSERT INTO pending_cards (epc, tag_label, status, created_at, last_scanned_at)
                   VALUES (?, ?, 'pending', ?, ?)""",
                (epc, tag_label, now, now),
            )
            return {
                "epc": epc,
                "tag_label": tag_label,
                "status": "pending",
                "assigned_student_id": "",
                "created_at": now,
                "assigned_at": "",
                "previous_student_id": "",
                "previous_student_name": "",
                "last_scanned_at": now,
            }

    def list_pending_cards(self, include_assigned: bool = True, limit: int = 2000):
        where = "" if include_assigned else "WHERE status = 'pending'"
        with self._connect() as conn:
            rows = conn.execute(
                f"""{self._pending_select_sql()}
                    {where}
                    ORDER BY datetime(created_at) DESC, epc ASC
                    LIMIT ?""",
                (limit,),
            ).fetchall()
        return [self._pending_card_dict(r) for r in rows]

    def get_pending_card(self, epc: str):
        epc = epc.strip().upper()
        with self._connect() as conn:
            row = conn.execute(
                self._pending_select_sql() + " WHERE epc = ?",
                (epc,),
            ).fetchone()
        if not row:
            return None
        return self._pending_card_dict(row)

    def mark_pending_assigned(self, epc: str, student_id: str):
        epc = epc.strip().upper()
        student_id = (student_id or "").strip()
        with self._connect() as conn:
            conn.execute(
                """UPDATE pending_cards
                   SET status = 'assigned', assigned_student_id = ?, assigned_at = ?,
                       previous_student_id = NULL, previous_student_name = NULL
                   WHERE epc = ?""",
                (student_id or None, utc_now_iso(), epc),
            )

    def delete_pending_card(self, epc: str) -> bool:
        epc = epc.strip().upper()
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM pending_cards WHERE epc = ?", (epc,))
        return cur.rowcount > 0

    def reset_pending_card(
        self,
        epc: str,
        *,
        previous_student_id: str | None = None,
        previous_student_name: str | None = None,
    ) -> bool:
        """Mark a queue row pending again after enrollment is removed or replaced."""
        epc = epc.strip().upper()
        prev_id = (previous_student_id or "").strip() or None
        prev_name = (previous_student_name or "").strip() or None
        with self._connect() as conn:
            cur = conn.execute(
                """UPDATE pending_cards
                   SET status = 'pending', assigned_student_id = NULL, assigned_at = NULL,
                       previous_student_id = COALESCE(?, previous_student_id),
                       previous_student_name = COALESCE(?, previous_student_name)
                   WHERE epc = ?""",
                (prev_id, prev_name, epc),
            )
        return cur.rowcount > 0

    def clear_pending_cards(self, include_assigned: bool = False) -> int:
        with self._connect() as conn:
            if include_assigned:
                cur = conn.execute("DELETE FROM pending_cards")
            else:
                cur = conn.execute("DELETE FROM pending_cards WHERE status = 'pending'")
        return int(cur.rowcount or 0)

    def delete_sms_outbox_queued(self, include_sending: bool = False) -> int:
        """Delete unsent SMS rows. Keeps sent/failed for history. include_sending: also remove stuck 'sending'."""
        statuses = ["pending", "retry"]
        if include_sending:
            statuses.append("sending")
        placeholders = ",".join("?" * len(statuses))
        with self._connect() as conn:
            cur = conn.execute(
                f"DELETE FROM sms_outbox WHERE lower(status) IN ({placeholders})",
                [s.lower() for s in statuses],
            )
        return int(cur.rowcount or 0)

    def enqueue_sms_outbox(
        self,
        epc: str | None,
        student_id: str | None,
        phone: str,
        message: str,
        next_attempt_at: str | None = None,
    ) -> int:
        now = utc_now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """INSERT INTO sms_outbox (
                    epc, student_id, phone, message, status, attempts, next_attempt_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'pending', 0, ?, ?, ?)""",
                (
                    (epc or "").strip().upper() or None,
                    (student_id or "").strip() or None,
                    (phone or "").strip(),
                    (message or "").strip(),
                    next_attempt_at or now,
                    now,
                    now,
                ),
            )
            return int(cur.lastrowid)

    def claim_due_sms_outbox(self, worker_name: str):
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """SELECT id, epc, student_id, phone, message, status, attempts, next_attempt_at
                   FROM sms_outbox
                   WHERE status IN ('pending', 'retry') AND next_attempt_at <= ?
                   ORDER BY next_attempt_at ASC, id ASC
                   LIMIT 1""",
                (now,),
            ).fetchone()
            if not row:
                conn.commit()
                return None
            conn.execute(
                """UPDATE sms_outbox
                   SET status = 'sending', updated_at = ?, last_error = ?
                   WHERE id = ?""",
                (now, f"worker={worker_name}", row[0]),
            )
            conn.commit()
        return {
            "id": int(row[0]),
            "epc": row[1] or "",
            "student_id": row[2] or "",
            "phone": row[3] or "",
            "message": row[4] or "",
            "status": row[5] or "",
            "attempts": int(row[6] or 0),
            "next_attempt_at": row[7] or "",
        }

    def mark_sms_outbox_sent(self, outbox_id: int, bridge: str = "") -> None:
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """UPDATE sms_outbox
                   SET status = 'sent', sent_at = ?, updated_at = ?, last_error = NULL, last_bridge = ?
                   WHERE id = ?""",
                (now, now, (bridge or "").strip() or None, int(outbox_id)),
            )

    def mark_sms_outbox_retry(
        self,
        outbox_id: int,
        attempts: int,
        next_attempt_at: str,
        error: str,
        bridge: str = "",
    ) -> None:
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """UPDATE sms_outbox
                   SET status = 'retry', attempts = ?, next_attempt_at = ?, last_error = ?, last_bridge = ?, updated_at = ?
                   WHERE id = ?""",
                (
                    int(attempts),
                    next_attempt_at,
                    (error or "").strip()[:500],
                    (bridge or "").strip() or None,
                    now,
                    int(outbox_id),
                ),
            )

    def mark_sms_outbox_failed(self, outbox_id: int, attempts: int, error: str, bridge: str = "") -> None:
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """UPDATE sms_outbox
                   SET status = 'failed', attempts = ?, last_error = ?, last_bridge = ?, updated_at = ?
                   WHERE id = ?""",
                (
                    int(attempts),
                    (error or "").strip()[:500],
                    (bridge or "").strip() or None,
                    now,
                    int(outbox_id),
                ),
            )

    def get_last_sent_sms_for_phone(self, phone: str):
        p = (phone or "").strip()
        if not p:
            return None
        with self._connect() as conn:
            row = conn.execute(
                """SELECT message, sent_at
                   FROM sms_outbox
                   WHERE status = 'sent' AND phone = ?
                   ORDER BY sent_at DESC, id DESC
                   LIMIT 1""",
                (p,),
            ).fetchone()
        if not row:
            return None
        return {"message": row[0] or "", "sent_at": row[1] or ""}

    def list_sms_outbox_recent(self, limit: int = 80):
        lim = max(1, min(int(limit), 500))
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT id, epc, student_id, phone, message, status, attempts, next_attempt_at, last_error, last_bridge, created_at, updated_at, sent_at
                   FROM sms_outbox
                   ORDER BY id DESC
                   LIMIT ?""",
                (lim,),
            ).fetchall()
        return [
            {
                "id": int(r[0]),
                "epc": r[1] or "",
                "student_id": r[2] or "",
                "phone": r[3] or "",
                "message": r[4] or "",
                "status": r[5] or "",
                "attempts": int(r[6] or 0),
                "next_attempt_at": r[7] or "",
                "last_error": r[8] or "",
                "last_bridge": r[9] or "",
                "created_at": r[10] or "",
                "updated_at": r[11] or "",
                "sent_at": r[12] or "",
            }
            for r in rows
        ]

    def reset_runtime_data(self) -> dict:
        """
        Clears runtime/operational data only.
        Keeps enrollment and pending_cards intact.
        """
        with self._connect() as conn:
            tap_log_deleted = conn.execute("DELETE FROM tap_log").rowcount
            tap_state_deleted = conn.execute("DELETE FROM tap_state").rowcount
            sms_outbox_deleted = conn.execute("DELETE FROM sms_outbox").rowcount
        return {
            "tap_log_deleted": int(tap_log_deleted or 0),
            "tap_state_deleted": int(tap_state_deleted or 0),
            "sms_outbox_deleted": int(sms_outbox_deleted or 0),
        }
