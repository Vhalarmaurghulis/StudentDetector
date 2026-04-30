"""
SQLite storage: enroll EPC -> student, append tap log.
"""
from __future__ import annotations

import sqlite3
import json
from datetime import datetime, timezone
from pathlib import Path


def utc_now_iso():
    return datetime.now(timezone.utc).isoformat()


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
            """)
            # Migration: add contact if table existed without it
            try:
                conn.execute("ALTER TABLE enrollment ADD COLUMN contact TEXT")
            except sqlite3.OperationalError:
                pass
            for col in ("grade", "photo_path", "person_role"):
                try:
                    conn.execute(f"ALTER TABLE enrollment ADD COLUMN {col} TEXT")
                except sqlite3.OperationalError:
                    pass
            for ddl in (
                "ALTER TABLE pending_cards ADD COLUMN status TEXT NOT NULL DEFAULT 'pending'",
                "ALTER TABLE pending_cards ADD COLUMN assigned_student_id TEXT",
                "ALTER TABLE pending_cards ADD COLUMN assigned_at TEXT",
                "ALTER TABLE sms_outbox ADD COLUMN last_bridge TEXT",
            ):
                try:
                    conn.execute(ddl)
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
    ):
        epc = epc.strip().upper()
        g = (grade or "").strip() or None
        pp = (photo_path or "").strip().replace("\\", "/") or None
        pr = (person_role or "student").strip().lower()
        if pr not in ("student", "teacher", "staff"):
            pr = "student"
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO enrollment (epc, student_id, student_name, contact, grade, photo_path, person_role, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(epc) DO UPDATE SET
                     student_id = excluded.student_id,
                     student_name = excluded.student_name,
                     contact = excluded.contact,
                     grade = excluded.grade,
                     photo_path = excluded.photo_path,
                     person_role = excluded.person_role""",
                (
                    epc,
                    student_id,
                    student_name or None,
                    (contact or "").strip() or None,
                    g,
                    pp,
                    pr,
                    utc_now_iso(),
                ),
            )

    def get_enrollment(self, epc: str):
        epc = epc.strip().upper()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT epc, student_id, student_name, contact, grade, photo_path, person_role FROM enrollment WHERE epc = ?",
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
        sql = f"""SELECT epc, student_id, student_name, contact, grade, photo_path, person_role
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
                }
            )
        return out

    def get_tap_state(self, epc: str) -> str | None:
        epc = epc.strip().upper()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT last_event FROM tap_state WHERE epc = ?", (epc,)
            ).fetchone()
        return row[0] if row else None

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

    def add_pending_card(self, epc: str) -> dict:
        epc = epc.strip().upper()
        if not epc:
            raise ValueError("EPC is required")
        with self._connect() as conn:
            existing = conn.execute(
                """SELECT epc, tag_label, status, assigned_student_id, created_at, assigned_at
                   FROM pending_cards WHERE epc = ?""",
                (epc,),
            ).fetchone()
            if existing:
                return {
                    "epc": existing[0],
                    "tag_label": existing[1],
                    "status": existing[2],
                    "assigned_student_id": existing[3] or "",
                    "created_at": existing[4],
                    "assigned_at": existing[5] or "",
                }
            tag_label = self._friendly_pending_label(conn, epc)
            now = utc_now_iso()
            conn.execute(
                """INSERT INTO pending_cards (epc, tag_label, status, created_at)
                   VALUES (?, ?, 'pending', ?)""",
                (epc, tag_label, now),
            )
            return {
                "epc": epc,
                "tag_label": tag_label,
                "status": "pending",
                "assigned_student_id": "",
                "created_at": now,
                "assigned_at": "",
            }

    def list_pending_cards(self, include_assigned: bool = True, limit: int = 2000):
        where = "" if include_assigned else "WHERE status = 'pending'"
        with self._connect() as conn:
            rows = conn.execute(
                f"""SELECT epc, tag_label, status, assigned_student_id, created_at, assigned_at
                    FROM pending_cards
                    {where}
                    ORDER BY datetime(created_at) ASC, epc ASC
                    LIMIT ?""",
                (limit,),
            ).fetchall()
        return [
            {
                "epc": r[0],
                "tag_label": r[1],
                "status": r[2],
                "assigned_student_id": r[3] or "",
                "created_at": r[4],
                "assigned_at": r[5] or "",
            }
            for r in rows
        ]

    def get_pending_card(self, epc: str):
        epc = epc.strip().upper()
        with self._connect() as conn:
            row = conn.execute(
                """SELECT epc, tag_label, status, assigned_student_id, created_at, assigned_at
                   FROM pending_cards WHERE epc = ?""",
                (epc,),
            ).fetchone()
        if not row:
            return None
        return {
            "epc": row[0],
            "tag_label": row[1],
            "status": row[2],
            "assigned_student_id": row[3] or "",
            "created_at": row[4],
            "assigned_at": row[5] or "",
        }

    def mark_pending_assigned(self, epc: str, student_id: str):
        epc = epc.strip().upper()
        student_id = (student_id or "").strip()
        with self._connect() as conn:
            conn.execute(
                """UPDATE pending_cards
                   SET status = 'assigned', assigned_student_id = ?, assigned_at = ?
                   WHERE epc = ?""",
                (student_id or None, utc_now_iso(), epc),
            )

    def delete_pending_card(self, epc: str) -> bool:
        epc = epc.strip().upper()
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM pending_cards WHERE epc = ?", (epc,))
        return cur.rowcount > 0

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
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT id, epc, student_id, phone, status, attempts, next_attempt_at, last_error, last_bridge, created_at, updated_at, sent_at
                   FROM sms_outbox
                   ORDER BY id DESC
                   LIMIT ?""",
                (int(limit),),
            ).fetchall()
        return [
            {
                "id": int(r[0]),
                "epc": r[1] or "",
                "student_id": r[2] or "",
                "phone": r[3] or "",
                "status": r[4] or "",
                "attempts": int(r[5] or 0),
                "next_attempt_at": r[6] or "",
                "last_error": r[7] or "",
                "last_bridge": r[8] or "",
                "created_at": r[9] or "",
                "updated_at": r[10] or "",
                "sent_at": r[11] or "",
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
