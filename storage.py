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
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS tap_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    epc TEXT NOT NULL,
                    student_id TEXT,
                    payload TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_tap_log_created ON tap_log(created_at);
            """)

    def enroll(self, epc: str, student_id: str, student_name=None):
        epc = epc.strip().upper()
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO enrollment (epc, student_id, student_name, created_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(epc) DO UPDATE SET
                     student_id = excluded.student_id,
                     student_name = excluded.student_name""",
                (epc, student_id, student_name, utc_now_iso()),
            )

    def get_enrollment(self, epc: str):
        epc = epc.strip().upper()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT epc, student_id, student_name FROM enrollment WHERE epc = ?",
                (epc,),
            ).fetchone()
        if not row:
            return None
        return {"epc": row[0], "student_id": row[1], "student_name": row[2]}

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
