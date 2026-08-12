#!/usr/bin/env python3
"""
Push StudentDetector SQLite → bcs-edu.com, then pull portal enrollments back to Windows.

  run_portal_db_sync.bat

Push: enrollment + pending_cards + tap_log + tap_state
Pull: enrollments saved on Hostinger (Admin → RFID Enroll) → local studentdetector.db
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import yaml

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

try:
    import httpx
except ImportError:
    httpx = None

from storage import Storage

DEFAULT_CHUNK = 500


def _load_config(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _sync_settings(config: dict) -> tuple[str | None, str | None, str | None, int]:
    portal = config.get("portal_sync") or {}
    push_url = (portal.get("full_sync_url") or portal.get("sync_url") or "").strip()
    if not push_url:
        base = (portal.get("url") or "").strip().rstrip("/")
        if base.endswith("/rfid_attendance"):
            base = base[: -len("/rfid_attendance")]
        push_url = (base + "/rfid_sync") if base else ""
    pull_url = (portal.get("enroll_pull_url") or "").strip()
    if not pull_url and push_url:
        pull_url = push_url.replace("/rfid_sync", "/rfid_enroll_export")
    api_key = (
        (portal.get("api_key") or "").strip()
        or (os.environ.get("PORTAL_SYNC_API_KEY") or "").strip()
        or None
    )
    chunk = int(portal.get("sync_chunk_size") or DEFAULT_CHUNK)
    return push_url or None, pull_url or None, api_key, max(50, min(chunk, 2000))


def _connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    return conn


def _export_enrollments(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        """SELECT epc, student_id, student_name, contact, grade, photo_path, person_role,
                  created_at, COALESCE(updated_at, created_at) AS updated_at
           FROM enrollment ORDER BY student_id COLLATE NOCASE"""
    ).fetchall()
    return [dict(r) for r in rows]


def _parse_sync_timestamp(raw: str | None) -> float | None:
    if not raw or not str(raw).strip():
        return None
    text = str(raw).strip()
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text[:19], fmt).timestamp()
        except ValueError:
            continue
    return None


def _export_pending_cards(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        """SELECT epc, tag_label, status, assigned_student_id, previous_student_id,
                  previous_student_name, created_at, last_scanned_at, assigned_at
           FROM pending_cards ORDER BY datetime(created_at) DESC"""
    ).fetchall()
    return [dict(r) for r in rows]


def _export_tap_state(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT epc, last_event, updated_at FROM tap_state ORDER BY epc"
    ).fetchall()
    return [dict(r) for r in rows]


def _export_tap_log(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT id, epc, student_id, payload, created_at FROM tap_log ORDER BY id ASC"
    ).fetchall()
    return [dict(r) for r in rows]


def _post(url: str, api_key: str, payload: dict, timeout: float) -> dict:
    headers = {"Content-Type": "application/json", "X-API-Key": api_key}
    resp = httpx.post(url, json=payload, headers=headers, timeout=timeout)
    try:
        data = resp.json()
    except Exception:
        data = {"ok": False, "message": (resp.text or "")[:500]}
    if resp.status_code >= 400 or not data.get("ok"):
        raise RuntimeError(f"HTTP {resp.status_code}: {data.get('message') or resp.text[:300]}")
    return data


def _pull_enrollments(pull_url: str, api_key: str, storage: Storage, timeout: float) -> int:
    headers = {"X-API-Key": api_key}
    resp = httpx.get(pull_url, headers=headers, timeout=timeout)
    try:
        data = resp.json()
    except Exception:
        raise RuntimeError(f"Pull failed: {(resp.text or '')[:300]}")
    if resp.status_code >= 400 or not data.get("ok"):
        raise RuntimeError(f"Pull HTTP {resp.status_code}: {data.get('message') or resp.text[:300]}")

    enrollments = data.get("enrollments") or []
    applied = 0
    skipped_mirror = 0
    skipped_stale = 0
    for row in enrollments:
        if not isinstance(row, dict):
            continue
        source = (row.get("enrollment_source") or "").strip().lower()
        if source != "portal":
            skipped_mirror += 1
            continue
        epc = (row.get("epc") or "").strip().upper()
        student_id = (row.get("student_id") or "").strip()
        if not epc or not student_id:
            continue
        portal_ts = _parse_sync_timestamp(row.get("portal_updated_at"))
        local = storage.get_enrollment(epc)
        local_ts = _parse_sync_timestamp((local or {}).get("updated_at"))
        if portal_ts is not None and local_ts is not None and portal_ts <= local_ts:
            skipped_stale += 1
            continue
        role = (row.get("person_role") or "student").strip().lower()
        if role not in ("student", "teacher", "staff"):
            role = "student"
        storage.enroll(
            epc=epc,
            student_id=student_id,
            student_name=(row.get("student_name") or "").strip() or None,
            contact=(row.get("contact") or "").strip() or None,
            grade=(row.get("grade") or "").strip() or None,
            photo_path=(row.get("photo_path") or "").strip() or None,
            person_role=role,
        )
        storage.mark_pending_assigned(epc, student_id)
        applied += 1

    print(
        f"[PULL] Applied {applied} portal enrollment(s) to local SQLite "
        f"(skipped {skipped_mirror} windows mirror, {skipped_stale} older than local).",
        flush=True,
    )
    return applied


def run_sync(config_path: str, chunk_size: int | None = None, push_only: bool = False, pull_only: bool = False) -> int:
    if not httpx:
        print("[ERROR] httpx not installed. Run: .venv\\Scripts\\pip install httpx", file=sys.stderr)
        return 1

    config = _load_config(config_path)
    push_url, pull_url, api_key, default_chunk = _sync_settings(config)
    chunk = chunk_size or default_chunk
    timeout = float((config.get("portal_sync") or {}).get("timeout_seconds") or 60)

    if not api_key:
        print("[ERROR] Set portal_sync.api_key or PORTAL_SYNC_API_KEY in .env", file=sys.stderr)
        return 1

    db_path = Path(config.get("database_path") or "data/studentdetector.db")
    if not db_path.is_file():
        print(f"[ERROR] Database not found: {db_path}", file=sys.stderr)
        return 1

    storage = Storage(str(db_path))

    if not pull_only:
        if not push_url:
            print("[ERROR] portal_sync.full_sync_url not set.", file=sys.stderr)
            return 1

        synced_at = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")
        print(f"[SYNC] Reading {db_path} ...", flush=True)

        with _connect(db_path) as conn:
            enrollments = _export_enrollments(conn)
            pending_cards = _export_pending_cards(conn)
            tap_state = _export_tap_state(conn)
            tap_log = _export_tap_log(conn)

        print(
            f"[SYNC] {len(enrollments)} enrollments, {len(pending_cards)} pending, "
            f"{len(tap_log)} taps, {len(tap_state)} tap states",
            flush=True,
        )

        base_payload = {
            "mode": "full",
            "replace_all": True,
            "source": "studentdetector",
            "synced_at": synced_at,
            "enrollments": enrollments,
            "pending_cards": pending_cards,
            "tap_state": tap_state,
            "tap_log": [],
        }

        if not tap_log:
            result = _post(push_url, api_key, base_payload, timeout)
            print(f"[SYNC] Push done: {result.get('message')}", flush=True)
        else:
            first = True
            total_inserted = 0
            for i in range(0, len(tap_log), chunk):
                chunk_rows = tap_log[i : i + chunk]
                payload = dict(base_payload)
                payload["tap_log"] = chunk_rows
                if not first:
                    payload["mode"] = "tap_log_chunk"
                    payload["enrollments"] = []
                    payload["pending_cards"] = []
                    payload["tap_state"] = []
                    payload["replace_all"] = False
                result = _post(push_url, api_key, payload, timeout)
                inserted = int((result.get("data") or {}).get("tap_log_inserted") or 0)
                total_inserted += inserted
                print(
                    f"[SYNC] Chunk {i // chunk + 1}: sent {len(chunk_rows)} taps, inserted {inserted}",
                    flush=True,
                )
                first = False
                time.sleep(0.2)
            print(f"[SYNC] Push finished. New tap rows: {total_inserted}", flush=True)

    if not push_only:
        if not pull_url:
            print("[WARN] enroll_pull_url not set; skip pull.", file=sys.stderr)
        else:
            print(f"[PULL] Fetching enrollments from {pull_url} ...", flush=True)
            try:
                _pull_enrollments(pull_url, api_key, storage, timeout)
            except Exception as e:
                print(f"[WARN] Pull failed: {e}", file=sys.stderr)
                return 1

    print("[DONE] Sync complete.", flush=True)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Push/pull StudentDetector ↔ bcs-edu.com")
    parser.add_argument("--config", default="config.production.yaml")
    parser.add_argument("--chunk-size", type=int, default=None)
    parser.add_argument("--push-only", action="store_true")
    parser.add_argument("--pull-only", action="store_true")
    args = parser.parse_args()
    return run_sync(args.config, args.chunk_size, args.push_only, args.pull_only)


if __name__ == "__main__":
    raise SystemExit(main())
