#!/usr/bin/env python3
"""
UHF reader bridge: serial (RS232/RS485) -> debounce -> enroll/log -> optional webhook.

Vendor SDK: once you know the frame format, set parser in extract_epc() or
call on_tag_epc(epc) from their callback.
"""
from __future__ import annotations

import argparse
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
    def __init__(self, config: dict):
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
        daily_reset_cfg = config.get("daily_cooldown_reset") or {}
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
        self._daily_cooldown_reset_marker: str | None = None
        self.webhook_url = config.get("webhook_url")
        self._enroll_ui_url = (config.get("enroll_ui_url") or "").strip() or None
        db_path = config.get("database_path", "data/studentdetector.db")
        self.storage = Storage(db_path)
        self._last_epc: str | None = None
        self._last_ts: float = 0.0
        self._epc_last_seen_ms: dict[str, float] = {}
        self._ingest_paused = False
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
        if self._daily_cooldown_reset_enabled:
            print(
                f"[DEBOUNCE] daily cooldown auto-reset enabled at "
                f"{self._daily_cooldown_reset_hour:02d}:{self._daily_cooldown_reset_minute:02d}",
                flush=True,
            )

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
        cleared = len(self._epc_last_seen_ms)
        self._epc_last_seen_ms.clear()
        self._daily_cooldown_reset_marker = marker
        print(
            f"[DEBOUNCE] daily reset @ {reset_hh:02d}:{reset_mm:02d} "
            f"cleared {cleared} EPC cooldown(s)",
            flush=True,
        )

    def set_ingest_paused(self, paused: bool) -> None:
        with self._ingest_pause_lock:
            self._ingest_paused = bool(paused)

    def is_ingest_paused(self) -> bool:
        with self._ingest_pause_lock:
            return bool(self._ingest_paused)

    def on_tag_epc(self, epc: str, raw_line=None):
        """Single entry point for any interface (serial, SDK, mock)."""
        if self.is_ingest_paused():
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

        enr = self.storage.get_enrollment(epc)
        student_id = enr["student_id"] if enr else None
        self.storage.log_tap(epc, student_id, extra={"raw": raw_line} if raw_line else None)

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
        if enr and person_role in ("teacher", "staff"):
            phone = None

        # Phase 1 + 2: enqueue SMS — students → parent/contact; teacher/staff → management_phones
        if enr and self._sms_bridge_endpoints:
            name = enr.get("student_name") or ""
            tap_time_str = time.strftime("%Y-%m-%d %H:%M:%S")
            role_label = _person_role_label(person_role)
            staff_like = person_role in ("teacher", "staff")

            if self._sms_use_arrived_left and enr:
                last_event = self.storage.get_tap_state(epc)
                tap_event = "left" if last_event == "arrived" else "arrived"

            if staff_like:
                if not self._sms_management_phones:
                    print(
                        "[SMS] teacher/staff tap: no management_phones in sms_bridge — "
                        "add comma-separated numbers to receive attendance SMS.",
                        flush=True,
                    )
                else:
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
                        self.storage.set_tap_state(epc, tap_event or "arrived")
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
                    for mphone in self._sms_management_phones:
                        if self._sms_daily_limit_per_phone > 0:
                            day_key = time.strftime("%Y-%m-%d")
                            phone_key = _normalize_sms_phone(mphone)
                            used_today = self._sms_daily_count_by_phone.get((phone_key, day_key), 0)
                            if used_today >= self._sms_daily_limit_per_phone:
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
                                f"[SMS] management {mphone} queued delayed {delay_left}s (outbox_id={outbox_id})",
                                flush=True,
                            )
                        else:
                            print(f"[SMS] management {mphone} queued (outbox_id={outbox_id})", flush=True)
                    if queued_phones:
                        sms_queued = True
                        sms_to = ",".join(queued_phones)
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
                        self.storage.set_tap_state(epc, tap_event or "arrived")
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

        # Webhook after we know SMS status (for WinForms / dashboards)
        if self.webhook_url and httpx:
            photo_url = ""
            if enr and self._enroll_ui_url and (enr.get("photo_path") or "").strip():
                base_ui = self._enroll_ui_url.rstrip("/")
                photo_url = f"{base_ui}/photo/{quote(epc, safe='')}"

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
        return True

    def _sms_worker_for_endpoint(self, host: str, port: int, worker_index: int) -> None:
        """One persistent worker per bridge endpoint using durable DB outbox."""
        bridge = f"{host}:{port}"
        worker_name = f"sms-worker-{worker_index}"
        while True:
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

    service = ReaderService(config)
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
