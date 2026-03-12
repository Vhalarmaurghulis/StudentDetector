#!/usr/bin/env python3
"""
UHF reader bridge: serial (RS232/RS485) -> debounce -> enroll/log -> optional webhook.

Vendor SDK: once you know the frame format, set parser in extract_epc() or
call on_tag_epc(epc) from their callback.
"""
from __future__ import annotations

import argparse
import re
import sys
import time
from pathlib import Path

import yaml

from storage import Storage

try:
    import serial
except ImportError:
    serial = None

try:
    import httpx
except ImportError:
    httpx = None


def load_config(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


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
        self.debounce_ms = int(config.get("debounce_ms", 2000))
        self.webhook_url = config.get("webhook_url")
        db_path = config.get("database_path", "data/studentdetector.db")
        self.storage = Storage(db_path)
        self._last_epc: str | None = None
        self._last_ts: float = 0.0

    def on_tag_epc(self, epc: str, raw_line=None):
        """Single entry point for any interface (serial, SDK, mock)."""
        epc = epc.strip().upper()
        now = time.monotonic() * 1000
        if epc == self._last_epc and (now - self._last_ts) < self.debounce_ms:
            return
        self._last_epc = epc
        self._last_ts = now

        enr = self.storage.get_enrollment(epc)
        student_id = enr["student_id"] if enr else None
        self.storage.log_tap(epc, student_id, extra={"raw": raw_line} if raw_line else None)

        if enr:
            print(f"[TAP] EPC={epc} -> {enr.get('student_name') or ''} ({student_id})")
        else:
            print(f"[TAP] EPC={epc} (not enrolled — enroll with: python enroll.py {epc} <student_id> [name])")

        if self.webhook_url and httpx:
            try:
                httpx.post(
                    self.webhook_url,
                    json={
                        "epc": epc,
                        "student_id": student_id,
                        "enrolled": enr is not None,
                    },
                    timeout=5.0,
                )
            except Exception as e:
                print(f"[WARN] webhook failed: {e}", file=sys.stderr)

    def run_serial(self, raw_log_path=None):
        if serial is None:
            print("Install pyserial: pip install pyserial", file=sys.stderr)
            sys.exit(1)
        port = self.reader_cfg.get("serial_port", "/dev/ttyUSB0")
        baud = int(self.reader_cfg.get("baud_rate", 115200))
        timeout = float(self.reader_cfg.get("timeout_seconds", 1.0))
        print(f"Opening {port} @ {baud} … (Ctrl+C to stop)")
        ser = serial.Serial(port, baud, timeout=timeout)
        log_f = open(raw_log_path, "a", encoding="utf-8") if raw_log_path else None
        try:
            buffer = b""
            while True:
                chunk = ser.read(256)
                if not chunk:
                    continue
                if log_f:
                    log_f.write(chunk.decode("utf-8", errors="replace"))
                    log_f.flush()
                buffer += chunk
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
    parser.add_argument("--raw-log", metavar="FILE", help="Append all serial bytes to file")
    parser.add_argument("--mock", action="store_true", help="No serial; type EPC manually")
    args = parser.parse_args()

    config_path = Path(args.config)
    if not config_path.exists():
        print(f"Missing {config_path} — copy config.example.yaml to config.yaml", file=sys.stderr)
        sys.exit(1)

    config = load_config(str(config_path))
    if args.raw_log is None and config.get("raw_log_path"):
        args.raw_log = config["raw_log_path"]

    service = ReaderService(config)
    if args.mock:
        service.run_mock()
    else:
        Path(args.raw_log).parent.mkdir(parents=True, exist_ok=True) if args.raw_log else None
        service.run_serial(raw_log_path=args.raw_log)


if __name__ == "__main__":
    main()
