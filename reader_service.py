#!/usr/bin/env python3
"""
UHF reader bridge: serial (RS232/RS485) -> debounce -> enroll/log -> optional webhook.

Vendor SDK: once you know the frame format, set parser in extract_epc() or
call on_tag_epc(epc) from their callback.
"""
from __future__ import annotations

import argparse
import os
import random
import re
import socket
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

# Windows: Ctrl+C during pyserial read often raises inside native code — short timeout
# lets the loop return often so interrupt is handled cleanly.
_DEFAULT_READ_POLL_S = 0.15

import yaml

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from storage import Storage
from sql_server_contacts import get_contact_for_student, get_contact_and_grade_for_student


def _tap_state_meta_is_stale(updated_at_iso: str, max_age_hours: float) -> bool:
    """True when persisted arrived/left should not drive the next toggle (e.g. next morning)."""
    if max_age_hours <= 0 or not (updated_at_iso or "").strip():
        return False
    try:
        dt = datetime.fromisoformat(updated_at_iso.replace("Z", "+00:00"))
    except ValueError:
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    age_h = (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0
    return age_h >= max_age_hours


def _tap_state_last_update_is_prior_local_calendar_day(updated_at_iso: str | None) -> bool:
    """True when updated_at is missing/invalid or is strictly before today's local date."""
    if not (updated_at_iso or "").strip():
        return True
    try:
        dt = datetime.fromisoformat(updated_at_iso.replace("Z", "+00:00"))
    except ValueError:
        return True
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    last_day = dt.astimezone().date()
    today = datetime.now().astimezone().date()
    return last_day < today

try:
    import serial
except ImportError:
    serial = None

try:
    import httpx
except ImportError:
    httpx = None


def _normalize_sms_phone(phone: str) -> str:
    p = phone.strip()
    if p.startswith("+"):
        return p
    if p.startswith("09") and p.isdigit() and 10 <= len(p) <= 11:
        return "+63" + p[1:]
    if p.isdigit() and len(p) == 10 and p.startswith("9"):
        return "+63" + p
    return p


def _sms_bridge_endpoints_from_config(sms: dict) -> list[tuple[str, int]]:
    """
    Build ordered list of (host, port) for SMS bridges.
    If `endpoints` is set (non-empty), use it; otherwise fall back to legacy `host` + `port`.
    """
    out: list[tuple[str, int]] = []
    eps = sms.get("endpoints")
    if isinstance(eps, list):
        for item in eps:
            if not isinstance(item, dict):
                continue
            h = (item.get("host") or "").strip()
            p = int(item.get("port") or 0)
            if h and p:
                out.append((h, p))
    if out:
        return out
    h = (sms.get("host") or "").strip()
    p = int(sms.get("port") or 0)
    if h and p:
        return [(h, p)]
    return []


def _sms_templates(value, fallback: str) -> list[str]:
    if isinstance(value, list):
        out = [str(x).strip() for x in value if str(x).strip()]
        if out:
            return out
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    return [fallback]


def _normalize_person_role(raw: str | None) -> str:
    r = (raw or "student").strip().lower()
    return r if r in ("student", "teacher", "staff") else "student"


def _person_role_label(role: str) -> str:
    return {"teacher": "Teacher", "staff": "Staff", "student": "Student"}.get(role, "Student")


def _parse_management_phones(sms: dict) -> list[str]:
    """Comma/semicolon-separated or YAML list of numbers for teacher/staff attendance SMS."""
    raw = sms.get("management_phones") or sms.get("management_numbers")
    if not raw:
        return []
    if isinstance(raw, list):
        parts = [str(x).strip() for x in raw if str(x).strip()]
    else:
        parts = re.split(r"[,;\s]+", str(raw).strip())
    out: list[str] = []
    for p in parts:
        n = _normalize_sms_phone(p)
        if n:
            out.append(n)
    # dedupe, preserve order
    seen: set[str] = set()
    uniq: list[str] = []
    for n in out:
        if n not in seen:
            seen.add(n)
            uniq.append(n)
    return uniq


def _pick_template_no_repeat(
    templates: list[str],
    key: str,
    history: dict[str, str],
) -> str:
    pool = templates[:] if templates else [""]
    last = history.get(key, "")
    if len(pool) > 1 and last in pool:
        pool = [t for t in pool if t != last] or pool
    chosen = random.choice(pool)
    history[key] = chosen
    return chosen


def send_sms_via_bridge(host: str, port: int, phone_number: str, message: str, timeout: float = 10.0) -> bool:
    """
    TCP to Serial Bridge, then text-mode SMS: AT+CMGF=1, AT+CMGS, body, Ctrl+Z.
    """
    phone_number = _normalize_sms_phone(phone_number)
    if not host or not phone_number or not message:
        return False
    try:
        with socket.create_connection((host, int(port)), timeout=timeout) as sock:
            sock.settimeout(timeout)

            def send_raw(s: str) -> None:
                sock.sendall(s.encode("utf-8"))

            send_raw("AT+CMGF=1\r")
            time.sleep(0.4)
            send_raw(f'AT+CMGS="{phone_number}"\r')
            time.sleep(1.5)
            send_raw(message + "\r")
            time.sleep(0.4)
            sock.sendall(b"\x1a")  # Ctrl+Z only
            # Let modem finish +CMGS/OK before closing TCP (avoids bridge "forcibly closed" noise).
            time.sleep(2.5)
        return True
    except OSError as e:
        print(f"[WARN] SMS bridge failed: {e}", file=sys.stderr)
        return False


def load_config(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _bytes_from_hex(s: str) -> bytes:
    s = re.sub(r"[^0-9A-Fa-f]", "", s)
    if len(s) % 2:
        s = s[:-1]
    return bytes.fromhex(s) if s else b""


def _apply_frame_mask(
    frame: bytearray,
    mask_byte_index: int | None,
    mask_byte_indices: list[int] | None,
    mask_tail_bytes: int,
) -> None:
    """Zero bytes for stable ID when reader flickers."""
    if mask_tail_bytes > 0:
        for i in range(max(0, len(frame) - mask_tail_bytes), len(frame)):
            frame[i] = 0
    if mask_byte_indices:
        for i in mask_byte_indices:
            if 0 <= i < len(frame):
                frame[i] = 0
    elif mask_byte_index is not None and 0 <= mask_byte_index < len(frame):
        frame[mask_byte_index] = 0


def parse_fixed_binary_frames(
    buffer: bytes,
    header: bytes,
    frame_len: int,
    mask_byte_index: int | None = None,
    footer: bytes | None = None,
    mask_byte_indices: list[int] | None = None,
    mask_tail_bytes: int = 0,
) -> tuple[list[str], bytes]:
    """
    Peel fixed-length frames starting with header from buffer.
    Returns (list of canonical hex IDs, remaining buffer).
    If mask_byte_index / mask_byte_indices / mask_tail_bytes set, those bytes are zeroed
    before hex (stable ID when reader flickers).
    If footer is set, only accept frames whose last len(footer) bytes equal footer; otherwise
    slide forward 1 byte and search again (avoids false header matches inside payload).
    """
    out: list[str] = []
    if not header or frame_len < len(header):
        return out, buffer
    while True:
        idx = buffer.find(header)
        if idx < 0:
            # Keep tail so header can span chunks
            keep = max(0, len(buffer) - (frame_len - 1))
            buffer = buffer[keep:]
            break
        if len(buffer) < idx + frame_len:
            buffer = buffer[idx:]
            break
        frame_bytes = buffer[idx : idx + frame_len]
        if footer and len(footer) > 0:
            if frame_bytes[-len(footer) :] != footer:
                # False positive — header bytes appear inside payload; resync
                buffer = buffer[idx + 1 :]
                continue
        frame = bytearray(frame_bytes)
        _apply_frame_mask(frame, mask_byte_index, mask_byte_indices, mask_tail_bytes)
        out.append(bytes(frame).hex().upper())
        buffer = buffer[idx + frame_len :]
    return out, buffer


def parse_delimited_binary_frames(
    buffer: bytes,
    header: bytes,
    end_marker: bytes,
    max_len: int = 128,
    mask_byte_index: int | None = None,
) -> tuple[list[str], bytes]:
    """
    Frames from header through first end_marker inclusive (variable length).
    Use when the reader sends 51–52+ byte packets but fixed 28-byte parse fails.
    """
    out: list[str] = []
    if not header or not end_marker:
        return out, buffer
    while True:
        idx = buffer.find(header)
        if idx < 0:
            keep = max(0, len(buffer) - (max_len - 1))
            buffer = buffer[keep:]
            break
        rest = buffer[idx + len(header) :]
        end_rel = rest.find(end_marker)
        if end_rel < 0:
            if len(buffer) - idx > max_len:
                buffer = buffer[idx + 1 :]
                continue
            buffer = buffer[idx:]
            break
        frame_end = idx + len(header) + end_rel + len(end_marker)
        frame_bytes = buffer[idx:frame_end]
        if len(frame_bytes) > max_len:
            buffer = buffer[idx + 1 :]
            continue
        frame = bytearray(frame_bytes)
        if mask_byte_index is not None and 0 <= mask_byte_index < len(frame):
            frame[mask_byte_index] = 0
        out.append(bytes(frame).hex().upper())
        buffer = buffer[frame_end:]
    return out, buffer


def parse_binary_frames_hybrid(
    buffer: bytes,
    header: bytes,
    end_marker: bytes,
    fixed_len: int,
    max_len: int,
    mask_byte_index: int | None,
    footer: bytes | None,
) -> tuple[list[str], bytes]:
    """
    Try in order: fixed_len with footer at end, delimiter to first end_marker,
    fixed_len without footer. Handles 51–52 byte UART chunks that may not
    contain a unique delimiter.
    """
    out: list[str] = []
    if not header:
        return out, buffer
    while True:
        idx = buffer.find(header)
        if idx < 0:
            keep = max(0, len(buffer) - max(max_len, fixed_len) + 1)
            buffer = buffer[keep:]
            break
        # 1) Fixed length with footer (e.g. 52 bytes ending FE F8)
        if fixed_len > 0 and len(buffer) >= idx + fixed_len:
            frame_bytes = buffer[idx : idx + fixed_len]
            if footer and frame_bytes[-len(footer) :] == footer:
                frame = bytearray(frame_bytes)
                if mask_byte_index is not None and 0 <= mask_byte_index < len(frame):
                    frame[mask_byte_index] = 0
                out.append(bytes(frame).hex().upper())
                buffer = buffer[idx + fixed_len :]
                continue
        # 2) Delimiter from header to first end_marker
        if end_marker:
            rest = buffer[idx + len(header) :]
            end_rel = rest.find(end_marker)
            if end_rel >= 0:
                frame_end = idx + len(header) + end_rel + len(end_marker)
                frame_bytes = buffer[idx:frame_end]
                if len(frame_bytes) <= max_len:
                    frame = bytearray(frame_bytes)
                    if mask_byte_index is not None and 0 <= mask_byte_index < len(frame):
                        frame[mask_byte_index] = 0
                    out.append(bytes(frame).hex().upper())
                    buffer = buffer[frame_end:]
                    continue
        # 3) Fixed length without footer (reader always sends N bytes after header)
        if fixed_len > 0 and len(buffer) >= idx + fixed_len:
            frame_bytes = buffer[idx : idx + fixed_len]
            frame = bytearray(frame_bytes)
            if mask_byte_index is not None and 0 <= mask_byte_index < len(frame):
                frame[mask_byte_index] = 0
            out.append(bytes(frame).hex().upper())
            buffer = buffer[idx + fixed_len :]
            continue
        if len(buffer) - idx > max_len:
            buffer = buffer[idx + 1 :]
            continue
        buffer = buffer[idx:]
        break
    return out, buffer


def extract_epc(line: str):
    """
    Try to pull an EPC-like hex string from a reader line.
    ISO18000-6C EPC is often 96 bits = 24 hex chars; can vary.
    Adjust after capturing raw output with --raw-log.
    """
    line = line.strip()
    if not line:
        return None
    # Common: pure hex on a line
    hex_only = re.sub(r"[^0-9A-Fa-f]", "", line)
    if len(hex_only) >= 8:
        # Prefer longest contiguous hex token if mixed garbage
        tokens = re.findall(r"[0-9A-Fa-f]{8,}", line)
        if tokens:
            return max(tokens, key=len).upper()
        return hex_only.upper()
    return None


class ReaderService:
    def __init__(self, config: dict, config_path: str | None = None):
        self.reader_cfg = config.get("reader", {})
        # Optional: fixed binary frames (no CRLF) — header hex + length + optional mask index
        self._binary_header = _bytes_from_hex(
            self.reader_cfg.get("binary_frame_header_hex") or ""
        )
        self._binary_frame_len = int(self.reader_cfg.get("binary_frame_length") or 0)
        mask = self.reader_cfg.get("binary_frame_mask_byte_index")
        self._binary_mask_idx = int(mask) if mask is not None else None
        midx = self.reader_cfg.get("binary_frame_mask_byte_indices")
        self._binary_mask_indices = (
            [int(x) for x in midx] if isinstance(midx, list) else None
        )
        self._binary_mask_tail = int(self.reader_cfg.get("binary_frame_mask_tail_bytes") or 0)
        self._binary_footer = _bytes_from_hex(
            self.reader_cfg.get("binary_frame_footer_hex") or ""
        )
        self._binary_end = _bytes_from_hex(
            self.reader_cfg.get("binary_frame_end_hex") or ""
        )
        self._binary_max_len = int(self.reader_cfg.get("binary_frame_max_length") or 128)
        self._binary_fixed_len = int(self.reader_cfg.get("binary_frame_fixed_length") or 52)
        self.debounce_ms = int(config.get("debounce_ms", 2000))
        flow_raw = (config.get("attendance_flow") or "").strip().lower()
        self._attendance_flow = flow_raw if flow_raw in ("class_gated", "toggle") else "toggle"
        self._class_gated_staff_can_out_anytime = bool(
            (config.get("class_gated") or {}).get("staff_can_out_anytime", False)
            if isinstance(config.get("class_gated"), dict)
            else False
        )
        # Also allow top-level key
        if "staff_can_out_anytime" in config:
            self._class_gated_staff_can_out_anytime = bool(config.get("staff_can_out_anytime"))
        daily_reset_cfg = config.get("daily_cooldown_reset") or {}
        self._daily_clear_class_out_unlocks = bool(
            daily_reset_cfg.get("clear_class_out_unlocks", self._attendance_flow == "class_gated")
        )
        self._daily_cooldown_reset_enabled = bool(daily_reset_cfg.get("enabled", False))
        reset_time_raw = str(daily_reset_cfg.get("time") or "04:00").strip()
        self._daily_cooldown_reset_time = reset_time_raw
        self._daily_cooldown_reset_hour = 4
        self._daily_cooldown_reset_minute = 0
        try:
            hh_str, mm_str = reset_time_raw.split(":", 1)
            hh = int(hh_str)
            mm = int(mm_str)
            if 0 <= hh <= 23 and 0 <= mm <= 59:
                self._daily_cooldown_reset_hour = hh
                self._daily_cooldown_reset_minute = mm
        except Exception:
            pass
        self._daily_cooldown_reset_clear_epc_debounce = bool(
            daily_reset_cfg.get("clear_epc_debounce", True)
        )
        self._daily_purge_sms_outbox = bool(daily_reset_cfg.get("purge_sms_outbox", False))
        self._daily_purge_sms_outbox_include_sending = bool(
            daily_reset_cfg.get("purge_sms_outbox_include_sending", False)
        )
        self._daily_purge_pending_cards = bool(daily_reset_cfg.get("purge_pending_cards", False))
        self._daily_clear_sms_in_memory = bool(daily_reset_cfg.get("clear_sms_in_memory", False))
        self._daily_cooldown_reset_marker: str | None = None
        # Seed marker for "now" so a mid-day Enroll UI restart does NOT re-run
        # 04:00 maintenance (which clears Allow OUT unlocks).
        if self._daily_cooldown_reset_enabled:
            _now = datetime.now()
            if (_now.hour, _now.minute) >= (
                self._daily_cooldown_reset_hour,
                self._daily_cooldown_reset_minute,
            ):
                self._daily_cooldown_reset_marker = _now.date().isoformat()
            else:
                self._daily_cooldown_reset_marker = (_now.date() - timedelta(days=1)).isoformat()
            print(
                f"[DEBOUNCE] reset marker seeded to {self._daily_cooldown_reset_marker} "
                f"(no mid-day Allow OUT wipe on restart)",
                flush=True,
            )
        self._tap_state_max_age_hours_for_toggle = float(
            config.get("tap_state_max_age_hours_for_toggle") or 0
        )
        self.webhook_url = config.get("webhook_url")
        portal_sync = config.get("portal_sync") or {}
        self._portal_sync_enabled = bool(portal_sync.get("enabled", False))
        self._portal_sync_url = (portal_sync.get("url") or "").strip() or None
        self._portal_sync_api_key = (
            (portal_sync.get("api_key") or "").strip()
            or (os.environ.get("PORTAL_SYNC_API_KEY") or "").strip()
            or None
        )
        self._portal_sync_timeout = float(portal_sync.get("timeout_seconds") or 10)
        self._portal_config_path = config_path or "config.production.yaml"
        auto_flag = portal_sync.get("auto_sync_enabled")
        if auto_flag is None:
            auto_flag = portal_sync.get("auto_enabled")
        if auto_flag is None:
            auto_flag = bool(
                (portal_sync.get("full_sync_url") or portal_sync.get("sync_url") or "").strip()
            )
        self._portal_auto_sync_enabled = bool(auto_flag)
        self._portal_auto_sync_interval = max(
            60,
            int(portal_sync.get("auto_sync_interval_seconds") or portal_sync.get("auto_interval_seconds") or 300),
        )
        self._enroll_ui_url = (config.get("enroll_ui_url") or "").strip() or None
        db_path = config.get("database_path", "data/studentdetector.db")
        self.storage = Storage(db_path)
        self._last_epc: str | None = None
        self._last_ts: float = 0.0
        self._epc_last_seen_ms: dict[str, float] = {}
        self._ingest_paused = False
        self._last_pause_ignore_log = 0.0
        self._ingest_pause_lock = threading.Lock()
        # Optional: when a specific enrolled student taps, SMS via Serial-Ethernet Bridge (TAPnTEXT path)
        sms = config.get("sms_bridge") or {}
        self._sms_bridge_endpoints = _sms_bridge_endpoints_from_config(sms)
        self._sms_bridge_rr = 0
        self._sms_bridge_rr_lock = threading.Lock()
        self._sms_notify_student_id = (sms.get("notify_student_id") or "").strip() or None
        self._sms_notify_number = (sms.get("notify_number") or "").strip() or None
        self._sms_notify_message = sms.get("notify_message") or "{name} ({student_id}) tapped at {time}"
        self._sms_use_arrived_left = bool(sms.get("use_arrived_left", False))
        # When use_arrived_left: first accepted tap on each local calendar day is always "arrived"
        # (yesterday's "left" does not make the next morning "left").
        self._sms_force_arrived_first_local_day_tap = bool(
            sms.get("force_arrived_first_local_day_tap", True)
        )
        self._sms_arrived_message = sms.get("arrived_message") or "Your child {name} ({student_id}) has ARRIVED at school at {time}."
        self._sms_left_message = sms.get("left_message") or "Your child {name} ({student_id}) has LEFT school at {time}."
        self._sms_notify_templates = _sms_templates(
            sms.get("notify_templates"),
            self._sms_notify_message,
        )
        self._sms_arrived_templates = _sms_templates(
            sms.get("arrived_templates"),
            self._sms_arrived_message,
        )
        self._sms_left_templates = _sms_templates(
            sms.get("left_templates"),
            self._sms_left_message,
        )
        self._sms_management_phones = _parse_management_phones(sms)
        self._sms_mgmt_arrived_message = (sms.get("management_arrived_message") or "").strip() or (
            "[Attendance] {role} {name} (ID {student_id}) arrived at {time}."
        )
        self._sms_mgmt_left_message = (sms.get("management_left_message") or "").strip() or (
            "[Attendance] {role} {name} (ID {student_id}) left at {time}."
        )
        self._sms_mgmt_arrived_templates = _sms_templates(
            sms.get("management_arrived_templates"),
            self._sms_mgmt_arrived_message,
        )
        self._sms_mgmt_left_templates = _sms_templates(
            sms.get("management_left_templates"),
            self._sms_mgmt_left_message,
        )
        self._sms_mgmt_notify_message = (sms.get("management_notify_message") or "").strip() or (
            "[Attendance] {role} {name} (ID {student_id}) recorded at {time}."
        )
        self._sms_mgmt_notify_templates = _sms_templates(
            sms.get("management_notify_templates"),
            self._sms_mgmt_notify_message,
        )
        self._sms_student_cooldown_s = float(sms.get("student_cooldown_seconds") or 180)
        self._sms_daily_limit_per_phone = int(sms.get("daily_limit_per_phone") or 30)
        self._sms_next_allowed_by_key: dict[str, float] = {}
        self._sms_daily_count_by_phone: dict[tuple[str, str], int] = {}
        self._sms_sched_lock = threading.Lock()
        self._sms_delay = float(sms.get("min_seconds_between_sms") or 8)
        self._sms_retry_base_s = float(sms.get("retry_base_seconds") or 10)
        self._sms_retry_max_s = float(sms.get("retry_max_seconds") or 300)
        self._sms_retry_attempts = int(sms.get("retry_max_attempts") or 6)
        self._sms_same_msg_cooldown_s = float(sms.get("same_message_cooldown_seconds") or 900)
        self._sms_endpoint_cooldown_s = float(sms.get("endpoint_cooldown_seconds") or 45)
        self._sms_endpoint_unhealthy_until: dict[str, float] = {}
        self._sms_endpoint_state_lock = threading.Lock()
        self._sms_last_template_by_key: dict[str, str] = {}
        self._sms_worker_started = False
        self._sms_workers: list[threading.Thread] = []
        # Phase 2: SQL Server contact lookup (StudentManagementDB)
        sql_server = config.get("sql_server") or {}
        self._sql_server_config = sql_server if sql_server.get("enabled") else None
        if self._sms_bridge_endpoints:
            for i, (host, port) in enumerate(self._sms_bridge_endpoints, start=1):
                t = threading.Thread(
                    target=self._sms_worker_for_endpoint,
                    args=(host, port, i),
                    daemon=True,
                    name=f"sms-worker-{i}",
                )
                t.start()
                self._sms_workers.append(t)
            self._sms_worker_started = True
            print(
                f"[SMS] workers started: {len(self._sms_bridge_endpoints)} bridge endpoint(s) "
                f"{self._sms_bridge_endpoints}",
                flush=True,
            )
        if self._attendance_flow == "class_gated":
            print(
                f"[FLOW] attendance_flow=class_gated "
                f"(IN once + SMS; OUT when Allow OUT — even if they never tapped IN; "
                f"staff_anytime={self._class_gated_staff_can_out_anytime})",
                flush=True,
            )
        if self._daily_cooldown_reset_enabled:
            clr = "clears EPC debounce map" if self._daily_cooldown_reset_clear_epc_debounce else "keeps EPC debounce map"
            print(
                f"[DEBOUNCE] daily cooldown auto-reset enabled at "
                f"{self._daily_cooldown_reset_hour:02d}:{self._daily_cooldown_reset_minute:02d} ({clr})",
                flush=True,
            )
        if self._daily_purge_sms_outbox or self._daily_purge_pending_cards or self._daily_clear_sms_in_memory:
            print(
                "[MAINT] daily post-reset: "
                f"purge_sms_outbox={self._daily_purge_sms_outbox}"
                f"(+sending={self._daily_purge_sms_outbox_include_sending}) "
                f"purge_pending_cards={self._daily_purge_pending_cards} "
                f"clear_sms_in_memory={self._daily_clear_sms_in_memory}",
                flush=True,
            )
        if self._tap_state_max_age_hours_for_toggle > 0:
            print(
                f"[TAP] stale tap_state threshold: "
                f"{self._tap_state_max_age_hours_for_toggle}h (arrived/left toggle restarts as arrived)",
                flush=True,
            )
        if self._portal_auto_sync_enabled and self._portal_sync_api_key:
            t = threading.Thread(
                target=self._portal_auto_sync_worker,
                daemon=True,
                name="portal-sync-auto",
            )
            t.start()
            print(
                f"[PORTAL-AUTO] push+pull every {self._portal_auto_sync_interval}s "
                f"(config: {self._portal_config_path})",
                flush=True,
            )

    def _portal_auto_sync_worker(self) -> None:
        """Background push/pull with bcs-edu.com (enrollment queue + tap log)."""
        # Brief delay so reader/SMS workers finish starting first.
        time.sleep(15)
        while True:
            try:
                from portal_db_sync import run_sync

                rc = run_sync(self._portal_config_path)
                if rc != 0:
                    print(f"[PORTAL-AUTO] sync finished with code {rc}", file=sys.stderr)
            except Exception as e:
                print(f"[PORTAL-AUTO] sync error: {e}", file=sys.stderr)
            time.sleep(self._portal_auto_sync_interval)

    def _maybe_daily_cooldown_reset(self) -> None:
        if not self._daily_cooldown_reset_enabled:
            return
        now_local = datetime.now()
        today = now_local.date()
        reset_hh = self._daily_cooldown_reset_hour
        reset_mm = self._daily_cooldown_reset_minute
        # Marker changes once per reset window:
        # before 04:00 -> previous date marker, after 04:00 -> today marker.
        if (now_local.hour, now_local.minute) >= (reset_hh, reset_mm):
            marker = today.isoformat()
        else:
            marker = (today - timedelta(days=1)).isoformat()
        if marker == self._daily_cooldown_reset_marker:
            return
        kept = len(self._epc_last_seen_ms)
        if self._daily_cooldown_reset_clear_epc_debounce:
            self._epc_last_seen_ms.clear()
            self._daily_cooldown_reset_marker = marker
            print(
                f"[DEBOUNCE] daily reset @ {reset_hh:02d}:{reset_mm:02d} "
                f"cleared {kept} EPC cooldown(s)",
                flush=True,
            )
        else:
            self._daily_cooldown_reset_marker = marker
            print(
                f"[DEBOUNCE] daily reset @ {reset_hh:02d}:{reset_mm:02d}: "
                f"kept {kept} EPC debounce entries (clear_epc_debounce=false)",
                flush=True,
            )
        self._daily_post_reset_maintenance()

    def _daily_post_reset_maintenance(self) -> None:
        """Optional SQLite + RAM cleanup at daily marker (same moment as debounce reset)."""
        if self._daily_purge_sms_outbox:
            n = self.storage.delete_sms_outbox_queued(
                include_sending=self._daily_purge_sms_outbox_include_sending
            )
            print(
                f"[MAINT] @ daily reset: removed {n} sms_outbox row(s) "
                f"(pending/retry{'+sending' if self._daily_purge_sms_outbox_include_sending else ''})",
                flush=True,
            )
        if self._daily_purge_pending_cards:
            n = self.storage.clear_pending_cards(include_assigned=False)
            print(f"[MAINT] @ daily reset: removed {n} pending_cards (status=pending only)", flush=True)
        if self._daily_clear_sms_in_memory:
            with self._sms_sched_lock:
                self._sms_next_allowed_by_key.clear()
                self._sms_last_template_by_key.clear()
            with self._sms_endpoint_state_lock:
                self._sms_endpoint_unhealthy_until.clear()
            print(
                "[MAINT] @ daily reset: cleared SMS in-memory maps "
                "(next_allowed, last_template, endpoint cooldown)",
                flush=True,
            )
        if self._daily_clear_class_out_unlocks:
            counts = self.storage.clear_all_day_out_unlocks()
            print(
                f"[MAINT] @ daily reset: cleared Allow OUT unlocks "
                f"(class={counts.get('class', 0)} students={counts.get('students', 0)} "
                f"staff={counts.get('staff', 0)} person={counts.get('person', 0)})",
                flush=True,
            )

    def set_debounce_ms(self, debounce_ms: int) -> int:
        ms = max(1000, min(int(debounce_ms), 24 * 60 * 60 * 1000))
        self.debounce_ms = ms
        print(f"[DEBOUNCE] runtime debounce_ms set to {ms}", flush=True)
        return ms

    def set_ingest_paused(self, paused: bool) -> None:
        with self._ingest_pause_lock:
            new_val = bool(paused)
            if self._ingest_paused == new_val:
                return
            self._ingest_paused = new_val
            state = "PAUSED" if new_val else "RESUMED"
            print(f"[INGEST] ReaderService ingest {state}", flush=True)

    def is_ingest_paused(self) -> bool:
        with self._ingest_pause_lock:
            return bool(self._ingest_paused)

    def _photo_url_for_display(self, epc: str, enr: dict | None) -> str:
        """Public Enroll UI photo URL; ?v=mtime busts display cache after photo edits."""
        if not enr or not self._enroll_ui_url:
            return ""
        rel = (enr.get("photo_path") or "").strip().replace("\\", "/")
        if not rel:
            return ""
        base_ui = self._enroll_ui_url.rstrip("/")
        url = f"{base_ui}/photo/{quote(epc.strip().upper(), safe='')}"
        try:
            base = self.storage.db_path.resolve().parent
            path = (base / rel).resolve()
            root = base.resolve()
            if str(path).startswith(str(root)) and path.is_file():
                url += f"?v={int(path.stat().st_mtime)}"
        except OSError:
            pass
        return url

    def _post_portal_sync(self, payload: dict) -> None:
        """POST tap to school portal (bcs-edu.com) when portal_sync is enabled."""
        if not self._portal_sync_enabled or not self._portal_sync_url:
            return
        if not httpx:
            print(
                "[WARN] portal_sync enabled but httpx not installed; pip install httpx",
                file=sys.stderr,
            )
            return
        if not self._portal_sync_api_key:
            print(
                "[WARN] portal_sync enabled but api_key is missing "
                "(set portal_sync.api_key or PORTAL_SYNC_API_KEY in .env)",
                file=sys.stderr,
            )
            return

        body = dict(payload)
        body.setdefault("tapped_at", time.strftime("%Y-%m-%d %H:%M:%S"))
        headers = {
            "X-API-Key": self._portal_sync_api_key,
            "Content-Type": "application/json",
        }
        for attempt in range(4):
            try:
                resp = httpx.post(
                    self._portal_sync_url,
                    json=body,
                    headers=headers,
                    timeout=self._portal_sync_timeout,
                )
                if resp.status_code >= 400:
                    detail = (resp.text or "")[:300]
                    print(
                        f"[PORTAL] sync failed HTTP {resp.status_code}: {detail}",
                        file=sys.stderr,
                    )
                    return
                print("[PORTAL] attendance synced", flush=True)
                return
            except Exception as e:
                retryable = isinstance(e, httpx.ConnectError) or (
                    isinstance(e, OSError) and getattr(e, "winerror", None) == 10061
                )
                if retryable and attempt < 3:
                    time.sleep(0.5)
                    continue
                print(f"[WARN] portal sync failed: {e}", file=sys.stderr)
                return

    def on_tag_epc(self, epc: str, raw_line=None, tap_meta: dict | None = None):
        """Single entry point for any interface (serial, SDK, mock).

        tap_meta: optional small dict merged into tap_log JSON (e.g. http_client from Enroll UI).
        """
        if self.is_ingest_paused():
            epc_u = epc.strip().upper()
            now = time.time()
            if now - self._last_pause_ignore_log >= 10.0:
                self._last_pause_ignore_log = now
                print(f"[INGEST] Scans PAUSED — tag ignored epc={epc_u}", flush=True)
            return None
        self._maybe_daily_cooldown_reset()
        epc = epc.strip().upper()
        now = time.monotonic() * 1000
        last_seen = self._epc_last_seen_ms.get(epc)
        if last_seen is not None and (now - last_seen) < self.debounce_ms:
            return False
        self._epc_last_seen_ms[epc] = now
        # Keep memory bounded when running for long periods.
        if len(self._epc_last_seen_ms) > 5000:
            cutoff = now - (self.debounce_ms * 2)
            self._epc_last_seen_ms = {
                k: v for k, v in self._epc_last_seen_ms.items() if v >= cutoff
            }
        self._last_epc = epc
        self._last_ts = now

        if self.storage.is_epc_revoked(epc):
            print(f"[TAP] EPC={epc} (revoked — tag blocked; reported lost/stolen)")
            return True

        enr = self.storage.get_enrollment(epc)
        student_id = enr["student_id"] if enr else None
        extra: dict[str, object] = {}
        if raw_line:
            extra["raw"] = raw_line
        if tap_meta:
            for k, v in tap_meta.items():
                if v is None:
                    continue
                ks = str(k).strip()[:64]
                if not ks:
                    continue
                vs = str(v).strip()
                if not vs:
                    continue
                extra[ks] = vs[:500]
        if enr:
            pr = _normalize_person_role(enr.get("person_role"))
            print(f"[TAP] EPC={epc} -> {enr.get('student_name') or ''} ({student_id}) [{pr}]")
        else:
            print(f"[TAP] EPC={epc} (not enrolled — enroll with: python enroll.py {epc} <student_id> [name])")

        # Send EPC to Enroll UI so "Last scanned EPC" updates (no copy from console)
        if self._enroll_ui_url and httpx:
            try:
                base = self._enroll_ui_url.rstrip("/")
                httpx.post(f"{base}/api/last_epc", json={"epc": epc}, timeout=2.0)
            except Exception:
                pass

        # Contact + grade (SQL Server first, then SQLite enrollment for grade)
        sms_queued = False
        sms_to: str | None = None
        student_grade: str | None = None
        phone: str | None = None
        tap_event: str | None = None  # "arrived" | "left" for display/webhook
        if enr and self._sql_server_config:
            phone, student_grade = get_contact_and_grade_for_student(self._sql_server_config, student_id)
        if enr:
            if not student_grade:
                g = (enr.get("grade") or "").strip()
                if g:
                    student_grade = g
            if not phone and enr.get("contact"):
                phone = (enr.get("contact") or "").strip() or None

        person_role = _normalize_person_role(enr.get("person_role") if enr else None)

        def _can_out_now() -> bool:
            """True when Day Control has unlocked this person for OUT."""
            if not enr:
                return False
            if self.storage.is_person_out_unlocked(epc):
                return True
            staff_like = person_role in ("teacher", "staff")
            if staff_like and (
                self._class_gated_staff_can_out_anytime
                or self.storage.is_staff_out_unlocked()
            ):
                return True
            if not staff_like and self.storage.is_students_out_unlocked():
                return True
            class_id = str((enr or {}).get("class_id") or "").strip()
            if not staff_like and class_id and self.storage.is_class_out_unlocked(class_id):
                return True
            # Fallback when class_id missing/mismatched: match unlock by class_code / class_name
            if not staff_like:
                code = str((enr or {}).get("class_code") or "").strip().upper()
                name = str((enr or {}).get("class_name") or "").strip().upper()
                for u in self.storage.list_class_out_unlocks():
                    if class_id and str(u.get("class_id") or "").strip() == class_id:
                        return True
                    ucode = str(u.get("class_code") or "").strip().upper()
                    uname = str(u.get("class_name") or "").strip().upper()
                    if code and ucode and code == ucode:
                        return True
                    if name and uname and name == uname:
                        return True
            return False

        # Class-gated day flow (works even if SMS bridges are temporarily down).
        if enr and self._attendance_flow == "class_gated" and self._sms_use_arrived_left:
            last_event = self.storage.get_tap_state(epc)
            meta = self.storage.get_tap_state_meta(epc) or {}
            if self._tap_state_max_age_hours_for_toggle > 0 and last_event:
                if meta and _tap_state_meta_is_stale(
                    meta.get("updated_at") or "",
                    self._tap_state_max_age_hours_for_toggle,
                ):
                    last_event = None
            if (
                self._sms_force_arrived_first_local_day_tap
                and last_event
                and _tap_state_last_update_is_prior_local_calendar_day(meta.get("updated_at"))
            ):
                last_event = None
            staff_like_pre = person_role in ("teacher", "staff")
            if last_event == "left":
                print(
                    f"[IGNORE] EPC={epc}: already OUT today — waiting for daily reset",
                    flush=True,
                )
                return False
            if last_event == "arrived":
                if not _can_out_now():
                    if staff_like_pre:
                        label = "teachers/staff (Allow all OUT or individual)"
                    else:
                        class_id = str(enr.get("class_id") or "").strip()
                        label = (
                            "all students / class "
                            + (enr.get("class_name") or enr.get("class_code") or class_id or "none")
                        )
                    print(
                        f"[IGNORE] EPC={epc}: already IN — not Allow OUT yet ({label})",
                        flush=True,
                    )
                    return False
            # last_event is None (never IN today): always allowed — becomes IN normally,
            # or OUT if Allow OUT is already unlocked (missed morning tap).

        # Resolve arrived/left for display + portal (SMS block reuses this if already set).
        if enr and self._sms_use_arrived_left and tap_event is None:
            last_event = self.storage.get_tap_state(epc)
            meta = self.storage.get_tap_state_meta(epc) or {}
            if self._tap_state_max_age_hours_for_toggle > 0 and last_event:
                if meta and _tap_state_meta_is_stale(
                    meta.get("updated_at") or "",
                    self._tap_state_max_age_hours_for_toggle,
                ):
                    last_event = None
            if (
                self._sms_force_arrived_first_local_day_tap
                and last_event
                and _tap_state_last_update_is_prior_local_calendar_day(meta.get("updated_at"))
            ):
                last_event = None
            if self._attendance_flow == "class_gated":
                if last_event == "arrived":
                    tap_event = "left"
                elif last_event is None and _can_out_now():
                    tap_event = "left"
                    print(
                        f"[TAP] EPC={epc}: no IN today + Allow OUT unlocked → OUT",
                        flush=True,
                    )
                else:
                    tap_event = "arrived"
            else:
                tap_event = "left" if last_event == "arrived" else "arrived"

        # Phase 1 + 2: enqueue SMS — all enrolled roles use assigned contact first.
        # Teacher/staff can still fall back to management_phones when no contact is available.
        if enr and self._sms_bridge_endpoints:
            name = enr.get("student_name") or ""
            tap_time_str = time.strftime("%Y-%m-%d %H:%M:%S")
            role_label = _person_role_label(person_role)
            staff_like = person_role in ("teacher", "staff")

            if self._sms_use_arrived_left and enr:
                # Prefer already-resolved event from class_gated / no-IN OUT logic.
                if tap_event not in ("arrived", "left"):
                    last_event = self.storage.get_tap_state(epc)
                    meta = self.storage.get_tap_state_meta(epc) or {}
                    if self._tap_state_max_age_hours_for_toggle > 0 and last_event:
                        if meta and _tap_state_meta_is_stale(
                            meta.get("updated_at") or "",
                            self._tap_state_max_age_hours_for_toggle,
                        ):
                            print(
                                f"[TAP] EPC={epc}: tap_state '{last_event}' is older than "
                                f"{self._tap_state_max_age_hours_for_toggle}h; next event treated as arrived",
                                flush=True,
                            )
                            last_event = None
                    if (
                        self._sms_force_arrived_first_local_day_tap
                        and last_event
                        and _tap_state_last_update_is_prior_local_calendar_day(meta.get("updated_at"))
                    ):
                        print(
                            f"[TAP] EPC={epc}: first tap of local calendar day -> arrived "
                            f"(was tap_state={last_event!r})",
                            flush=True,
                        )
                        last_event = None

                    if self._attendance_flow == "class_gated":
                        if last_event == "arrived":
                            tap_event = "left"
                        elif last_event is None and _can_out_now():
                            tap_event = "left"
                            print(
                                f"[TAP] EPC={epc}: no IN today + Allow OUT unlocked → OUT",
                                flush=True,
                            )
                        else:
                            tap_event = "arrived"
                    else:
                        tap_event = "left" if last_event == "arrived" else "arrived"

            if staff_like:
                target_phones: list[str] = []
                if phone:
                    target_phones = [phone]
                elif self._sms_management_phones:
                    target_phones = self._sms_management_phones[:]
                else:
                    print(
                        "[SMS] teacher/staff tap: no assigned contact and no management_phones "
                        "in sms_bridge.",
                        flush=True,
                    )

                if target_phones:
                    sms_key = ((student_id or "").strip() or epc) + ":mgmt"
                    now_s = time.time()
                    send_at = now_s
                    with self._sms_sched_lock:
                        next_allowed = self._sms_next_allowed_by_key.get(sms_key, 0.0)
                        if self._sms_student_cooldown_s > 0:
                            send_at = max(now_s, next_allowed)
                            self._sms_next_allowed_by_key[sms_key] = send_at + self._sms_student_cooldown_s
                        else:
                            send_at = now_s

                    if self._sms_use_arrived_left:
                        if tap_event == "arrived":
                            template = _pick_template_no_repeat(
                                self._sms_mgmt_arrived_templates,
                                f"{sms_key}:arrived",
                                self._sms_last_template_by_key,
                            )
                        else:
                            template = _pick_template_no_repeat(
                                self._sms_mgmt_left_templates,
                                f"{sms_key}:left",
                                self._sms_last_template_by_key,
                            )
                    else:
                        template = _pick_template_no_repeat(
                            self._sms_mgmt_notify_templates,
                            f"{sms_key}:notify",
                            self._sms_last_template_by_key,
                        )
                    msg = template.format(
                        name=name,
                        student_id=student_id,
                        time=tap_time_str,
                        role=role_label,
                    )
                    send_at_iso = datetime.fromtimestamp(send_at, timezone.utc).isoformat()
                    queued_phones: list[str] = []
                    for mphone in target_phones:
                        if self._sms_daily_limit_per_phone > 0:
                            day_key = time.strftime("%Y-%m-%d")
                            phone_key = _normalize_sms_phone(mphone)
                            used_today = self._sms_daily_count_by_phone.get((phone_key, day_key), 0)
                            if used_today >= self._sms_daily_limit_per_phone:
                                if mphone == phone:
                                    print(
                                        f"[SMS] skipped daily limit for assigned contact {phone_key}",
                                        flush=True,
                                    )
                                else:
                                    print(
                                        f"[SMS] skipped daily limit for management {phone_key}",
                                        flush=True,
                                    )
                                continue
                        last_sent = self.storage.get_last_sent_sms_for_phone(mphone)
                        if last_sent and (last_sent.get("message") or "").strip() == msg.strip():
                            sent_at_raw = (last_sent.get("sent_at") or "").strip()
                            sent_at = None
                            if sent_at_raw:
                                try:
                                    sent_at = datetime.fromisoformat(sent_at_raw.replace("Z", "+00:00"))
                                except ValueError:
                                    sent_at = None
                            if sent_at is not None:
                                age_s = (datetime.now(timezone.utc) - sent_at).total_seconds()
                                if age_s < self._sms_same_msg_cooldown_s:
                                    continue
                        outbox_id = self.storage.enqueue_sms_outbox(
                            epc=epc,
                            student_id=student_id,
                            phone=mphone,
                            message=msg,
                            next_attempt_at=send_at_iso,
                        )
                        queued_phones.append(mphone)
                        delay_left = max(0, int(send_at - time.time()))
                        if delay_left > 0:
                            print(
                                f"[SMS] staff/teacher {mphone} queued delayed {delay_left}s (outbox_id={outbox_id})",
                                flush=True,
                            )
                        else:
                            print(
                                f"[SMS] staff/teacher {mphone} queued (outbox_id={outbox_id})",
                                flush=True,
                            )
                    if queued_phones:
                        sms_queued = True
                        sms_to = ",".join(queued_phones)
                        if self._sms_use_arrived_left:
                            self.storage.set_tap_state(epc, tap_event or "arrived")
            else:
                if not phone and self._sms_notify_student_id and student_id == self._sms_notify_student_id and self._sms_notify_number:
                    phone = self._sms_notify_number
                if phone:
                    sms_key = (student_id or "").strip() or _normalize_sms_phone(phone)
                    now_s = time.time()
                    send_at = now_s
                    with self._sms_sched_lock:
                        next_allowed = self._sms_next_allowed_by_key.get(sms_key, 0.0)
                        if self._sms_student_cooldown_s > 0:
                            send_at = max(now_s, next_allowed)
                            self._sms_next_allowed_by_key[sms_key] = (
                                send_at + self._sms_student_cooldown_s
                            )
                        else:
                            send_at = now_s

                    if self._sms_daily_limit_per_phone > 0:
                        day_key = time.strftime("%Y-%m-%d")
                        phone_key = _normalize_sms_phone(phone)
                        used_today = self._sms_daily_count_by_phone.get((phone_key, day_key), 0)
                        if used_today >= self._sms_daily_limit_per_phone:
                            print(
                                f"[SMS] skipped daily limit for {phone_key} (limit={self._sms_daily_limit_per_phone})",
                                flush=True,
                            )
                            phone = None

                if phone:
                    if self._sms_use_arrived_left:
                        if tap_event == "arrived":
                            template = _pick_template_no_repeat(
                                self._sms_arrived_templates,
                                f"{sms_key}:arrived",
                                self._sms_last_template_by_key,
                            )
                        else:
                            template = _pick_template_no_repeat(
                                self._sms_left_templates,
                                f"{sms_key}:left",
                                self._sms_last_template_by_key,
                            )
                        msg = template.format(name=name, student_id=student_id, time=tap_time_str)
                    else:
                        template = _pick_template_no_repeat(
                            self._sms_notify_templates,
                            f"{sms_key}:notify",
                            self._sms_last_template_by_key,
                        )
                        msg = template.format(name=name, student_id=student_id, time=tap_time_str)
                    last_sent = self.storage.get_last_sent_sms_for_phone(phone)
                    if last_sent and (last_sent.get("message") or "").strip() == msg.strip():
                        sent_at_raw = (last_sent.get("sent_at") or "").strip()
                        sent_at = None
                        if sent_at_raw:
                            try:
                                sent_at = datetime.fromisoformat(sent_at_raw.replace("Z", "+00:00"))
                            except ValueError:
                                sent_at = None
                        if sent_at is not None:
                            age_s = (datetime.now(timezone.utc) - sent_at).total_seconds()
                            if age_s < self._sms_same_msg_cooldown_s:
                                print(
                                    f"[SMS] skipped duplicate message for {phone} "
                                    f"(same body within {int(self._sms_same_msg_cooldown_s)}s)",
                                    flush=True,
                                )
                                phone = None
                    send_at_iso = datetime.fromtimestamp(send_at, timezone.utc).isoformat()
                    if phone:
                        outbox_id = self.storage.enqueue_sms_outbox(
                            epc=epc,
                            student_id=student_id,
                            phone=phone,
                            message=msg,
                            next_attempt_at=send_at_iso,
                        )
                        sms_queued = True
                        sms_to = phone
                        delay_left = max(0, int(send_at - time.time()))
                        if delay_left > 0:
                            print(f"[SMS] queued delayed {delay_left}s (outbox_id={outbox_id})", flush=True)
                        else:
                            print(f"[SMS] queued (outbox_id={outbox_id})", flush=True)
                        if self._sms_use_arrived_left:
                            self.storage.set_tap_state(epc, tap_event or "arrived")

        # Persist arrived/left even when SMS could not be queued (no phone / bridges down).
        if enr and self._sms_use_arrived_left and tap_event in ("arrived", "left"):
            self.storage.set_tap_state(epc, tap_event)

        # Webhook after we know SMS status (for WinForms / dashboards)
        if self.webhook_url and httpx:
            photo_url = self._photo_url_for_display(epc, enr)

            payload = {
                "epc": epc,
                "student_id": student_id or "",
                "student_name": (enr.get("student_name") or "") if enr else "",
                "student_grade": student_grade or "",
                "person_role": person_role,
                "event": tap_event,  # "arrived" | "left" for display
                "enrolled": enr is not None,
                "sms_queued": sms_queued,
                "sms_to": sms_to or "",
                "photo_url": photo_url,
            }
            for attempt in range(4):
                try:
                    httpx.post(self.webhook_url, json=payload, timeout=5.0)
                    print("[WEBHOOK] sent to display", flush=True)
                    break
                except Exception as e:
                    retryable = isinstance(e, httpx.ConnectError) or (
                        isinstance(e, OSError) and getattr(e, "winerror", None) == 10061
                    )
                    if retryable and attempt < 3:
                        time.sleep(0.25)
                        continue
                    print(f"[WARN] webhook failed: {e}", file=sys.stderr)
                    break
        elif self.webhook_url and not httpx:
            print("[WARN] webhook_url set but httpx not installed; pip install httpx", file=sys.stderr)

        # Log tap after arrived/left is resolved so bulk portal sync has check-out events (payroll).
        log_extra = dict(extra) if extra else {}
        if tap_event:
            log_extra["event"] = tap_event
        self.storage.log_tap(epc, student_id, extra=log_extra if log_extra else None)

        if self._portal_sync_enabled:
            portal_payload = {
                "epc": epc,
                "student_id": student_id or "",
                "student_name": (enr.get("student_name") or "") if enr else "",
                "student_grade": student_grade or "",
                "person_role": person_role,
                "event": tap_event,
                "enrolled": enr is not None,
            }
            self._post_portal_sync(portal_payload)

        return True

    def _sms_worker_for_endpoint(self, host: str, port: int, worker_index: int) -> None:
        """One persistent worker per bridge endpoint using durable DB outbox."""
        bridge = f"{host}:{port}"
        worker_name = f"sms-worker-{worker_index}"
        while True:
            with self._sms_endpoint_state_lock:
                unhealthy_until = self._sms_endpoint_unhealthy_until.get(bridge, 0.0)
            now_s = time.time()
            if unhealthy_until > now_s:
                # Endpoint recently failed; keep worker idle so healthy endpoints can drain queue.
                time.sleep(min(1.0, unhealthy_until - now_s))
                continue
            item = self.storage.claim_due_sms_outbox(worker_name=worker_name)
            if not item:
                time.sleep(0.35)
                continue
            outbox_id = int(item["id"])
            phone_number = item["phone"]
            message = item["message"]
            attempts = int(item.get("attempts") or 0) + 1
            try:
                if send_sms_via_bridge(host, port, phone_number, message):
                    with self._sms_endpoint_state_lock:
                        was_unhealthy = self._sms_endpoint_unhealthy_until.get(bridge, 0.0) > time.time()
                        self._sms_endpoint_unhealthy_until[bridge] = 0.0
                    if was_unhealthy:
                        print(f"[SMS] endpoint recovered: {bridge}", flush=True)
                    day_key = time.strftime("%Y-%m-%d")
                    phone_key = _normalize_sms_phone(phone_number)
                    prev = self._sms_daily_count_by_phone.get((phone_key, day_key), 0)
                    self._sms_daily_count_by_phone[(phone_key, day_key)] = prev + 1
                    # Cleanup old day counters to avoid long-run growth.
                    if len(self._sms_daily_count_by_phone) > 5000:
                        self._sms_daily_count_by_phone = {
                            k: v for k, v in self._sms_daily_count_by_phone.items() if k[1] == day_key
                        }
                    self.storage.mark_sms_outbox_sent(outbox_id, bridge=bridge)
                    print(
                        f"[SMS] sent to {phone_number} via {bridge} "
                        f"(outbox_id={outbox_id}, attempts={attempts})",
                        flush=True,
                    )
                else:
                    if attempts >= self._sms_retry_attempts:
                        self.storage.mark_sms_outbox_failed(
                            outbox_id,
                            attempts=attempts,
                            error=f"send failed via {bridge}",
                            bridge=bridge,
                        )
                        print(
                            f"[SMS] failed permanently via {bridge} "
                            f"(outbox_id={outbox_id}, attempts={attempts})",
                            file=sys.stderr,
                        )
                    else:
                        delay_s = min(self._sms_retry_max_s, self._sms_retry_base_s * (2 ** (attempts - 1)))
                        next_iso = (datetime.now(timezone.utc) + timedelta(seconds=delay_s)).isoformat()
                        self.storage.mark_sms_outbox_retry(
                            outbox_id,
                            attempts=attempts,
                            next_attempt_at=next_iso,
                            error=f"send failed via {bridge}",
                            bridge=bridge,
                        )
                        print(
                            f"[SMS] retry scheduled in {int(delay_s)}s via {bridge} "
                            f"(outbox_id={outbox_id}, attempts={attempts})",
                            file=sys.stderr,
                        )
                    if self._sms_endpoint_cooldown_s > 0:
                        until_s = time.time() + self._sms_endpoint_cooldown_s
                        with self._sms_endpoint_state_lock:
                            self._sms_endpoint_unhealthy_until[bridge] = max(
                                until_s,
                                self._sms_endpoint_unhealthy_until.get(bridge, 0.0),
                            )
                        print(
                            f"[SMS] endpoint {bridge} cooling down for "
                            f"{int(self._sms_endpoint_cooldown_s)}s after send failure",
                            file=sys.stderr,
                        )
            except Exception as e:
                if attempts >= self._sms_retry_attempts:
                    self.storage.mark_sms_outbox_failed(
                        outbox_id,
                        attempts=attempts,
                        error=str(e),
                        bridge=bridge,
                    )
                    print(
                        f"[SMS] failed permanently (exception) via {bridge} "
                        f"(outbox_id={outbox_id}): {e}",
                        file=sys.stderr,
                    )
                else:
                    delay_s = min(self._sms_retry_max_s, self._sms_retry_base_s * (2 ** (attempts - 1)))
                    next_iso = (datetime.now(timezone.utc) + timedelta(seconds=delay_s)).isoformat()
                    self.storage.mark_sms_outbox_retry(
                        outbox_id,
                        attempts=attempts,
                        next_attempt_at=next_iso,
                        error=str(e),
                        bridge=bridge,
                    )
                    print(
                        f"[SMS] retry scheduled after exception in {int(delay_s)}s "
                        f"(outbox_id={outbox_id}): {e}",
                        file=sys.stderr,
                    )
                if self._sms_endpoint_cooldown_s > 0:
                    until_s = time.time() + self._sms_endpoint_cooldown_s
                    with self._sms_endpoint_state_lock:
                        self._sms_endpoint_unhealthy_until[bridge] = max(
                            until_s,
                            self._sms_endpoint_unhealthy_until.get(bridge, 0.0),
                        )
                    print(
                        f"[SMS] endpoint {bridge} cooling down for "
                        f"{int(self._sms_endpoint_cooldown_s)}s after exception",
                        file=sys.stderr,
                    )
            time.sleep(self._sms_delay)

    def run_serial(self, raw_log_path=None, raw_log_hex_path=None, debug_serial=False):
        if serial is None:
            print("Install pyserial: pip install pyserial", file=sys.stderr)
            sys.exit(1)
        port = self.reader_cfg.get("serial_port", "/dev/ttyUSB0")
        baud = int(self.reader_cfg.get("baud_rate", 115200))
        timeout = float(self.reader_cfg.get("timeout_seconds", 1.0))
        # Cap blocking read so Ctrl+C works on Windows (overlapped I/O ignores short try/except)
        read_timeout = float(self.reader_cfg.get("read_poll_seconds", _DEFAULT_READ_POLL_S))
        read_timeout = max(0.05, min(read_timeout, timeout))
        print(f"Opening {port} @ {baud} … (Ctrl+C to stop)")
        if self._binary_header:
            if self._binary_end or self._binary_frame_len:
                print(
                    "Binary parse: header + fixed/delimited (wave tag; if no [TAP], run with --debug-serial)",
                    flush=True,
                )
        if raw_log_hex_path:
            print(f"Hex log: {raw_log_hex_path} (one line per read chunk)")
        ser = serial.Serial(port, baud, timeout=read_timeout)
        # Text log: only useful if reader sends ASCII/UTF-8 lines; binary shows as — use --raw-log-hex
        log_f = open(raw_log_path, "a", encoding="utf-8") if raw_log_path else None
        log_hex_f = open(raw_log_hex_path, "a", encoding="utf-8") if raw_log_hex_path else None
        try:
            buffer = b""
            while True:
                try:
                    chunk = ser.read(256)
                except KeyboardInterrupt:
                    print("\nStopped.", file=sys.stderr)
                    break
                except OSError:
                    break
                if not chunk:
                    continue
                if debug_serial:
                    preview = " ".join(f"{b:02x}" for b in chunk[:24])
                    if len(chunk) > 24:
                        preview += " ..."
                    print(f"[RX] {len(chunk)} bytes: {preview}", flush=True)
                if log_hex_f:
                    log_hex_f.write(" ".join(f"{b:02x}" for b in chunk) + "\n")
                    log_hex_f.flush()
                if log_f:
                    log_f.write(chunk.decode("utf-8", errors="replace"))
                    log_f.flush()
                buffer += chunk
                epcs_this_chunk: list[str] = []
                # Binary frames: hybrid fixed 52 + footer, then delimiter, then fixed only
                if self._binary_header and (
                    self._binary_end or self._binary_frame_len > 0 or self._binary_fixed_len > 0
                ):
                    if self._binary_frame_len > 0 and not self._binary_end:
                        epcs_this_chunk, buffer = parse_fixed_binary_frames(
                            buffer,
                            self._binary_header,
                            self._binary_frame_len,
                            self._binary_mask_idx,
                            self._binary_footer or None,
                            self._binary_mask_indices,
                            self._binary_mask_tail,
                        )
                    else:
                        epcs_this_chunk, buffer = parse_binary_frames_hybrid(
                            buffer,
                            self._binary_header,
                            self._binary_end,
                            self._binary_fixed_len if not self._binary_frame_len else self._binary_frame_len,
                            self._binary_max_len,
                            self._binary_mask_idx,
                            self._binary_footer or None,
                        )
                    for epc in epcs_this_chunk:
                        self.on_tag_epc(epc, raw_line=f"<binary {len(epc)//2}B>")
                    if debug_serial and epcs_this_chunk:
                        print(f"[PARSE] {len(epcs_this_chunk)} frame(s) -> [TAP] below", flush=True)
                    if debug_serial and chunk and not epcs_this_chunk:
                        hint = (
                            "header seen but frame length/footer mismatch — "
                            "set binary_frame_length to chunk size or use --raw-log-hex"
                        )
                        if buffer.find(self._binary_header) < 0:
                            hint = "no E0F8FEFE in chunk — try other baud"
                        print(
                            f"[DBG] {len(chunk)} bytes, no frame (buf={len(buffer)}). {hint}",
                            flush=True,
                        )
                while b"\n" in buffer or b"\r" in buffer:
                    if b"\n" in buffer:
                        line, buffer = buffer.split(b"\n", 1)
                    else:
                        line, buffer = buffer.split(b"\r", 1)
                    text = line.decode("utf-8", errors="replace")
                    epc = extract_epc(text)
                    if epc:
                        self.on_tag_epc(epc, raw_line=text)
                    elif text.strip():
                        # Uncomment to debug protocol:
                        # print("[RAW]", repr(text))
                        pass
        finally:
            ser.close()
            if log_f:
                log_f.close()
            if log_hex_f:
                log_hex_f.close()

    def run_mock(self):
        print("Mock mode — enter EPC hex (or 'quit'):")
        while True:
            try:
                line = input("> ").strip()
            except EOFError:
                break
            if line.lower() in ("q", "quit", "exit"):
                break
            epc = extract_epc(line) or line.upper()
            if len(epc) >= 8:
                self.on_tag_epc(epc, raw_line=line)
            else:
                print("Need at least 8 hex chars.")


def main():
    parser = argparse.ArgumentParser(description="UHF RFID reader service")
    parser.add_argument("--config", default="config.yaml", help="Path to config.yaml")
    parser.add_argument("--raw-log", metavar="FILE", help="Append serial as text (binary becomes )")
    parser.add_argument(
        "--raw-log-hex",
        metavar="FILE",
        help="Append each read chunk as one line of hex bytes (use when reader sends binary)",
    )
    parser.add_argument("--mock", action="store_true", help="No serial; type EPC manually")
    parser.add_argument(
        "--debug-serial",
        action="store_true",
        help="Print when bytes arrive on the port (proves COM/baud; stop with Ctrl+C)",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        dest="debug_serial",
        help="Same as --debug-serial",
    )
    args = parser.parse_args()

    config_path = Path(args.config)
    if not config_path.exists():
        print(f"Missing {config_path} — copy config.example.yaml to config.yaml", file=sys.stderr)
        sys.exit(1)

    config = load_config(str(config_path))
    # Only append raw log when explicitly set (non-empty); avoids huge files on every run
    rlp = config.get("raw_log_path")
    if args.raw_log is None and rlp:
        rlp = str(rlp).strip()
        if rlp and rlp.lower() not in ("null", "none", "false", ""):
            args.raw_log = rlp

    service = ReaderService(config, config_path=str(config_path))
    if args.mock:
        service.run_mock()
    else:
        for p in (args.raw_log, args.raw_log_hex):
            if p:
                Path(p).parent.mkdir(parents=True, exist_ok=True)
        service.run_serial(
            raw_log_path=args.raw_log,
            raw_log_hex_path=args.raw_log_hex,
            debug_serial=args.debug_serial,
        )


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped.", file=sys.stderr)
        sys.exit(0)
