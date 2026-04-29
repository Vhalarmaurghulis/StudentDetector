#!/usr/bin/env python3
"""
Client scanner app:
- Reads EPC from local UHF serial reader
- Sends each unique scan to server enroll UI pending queue (/api/pending_scan)
"""
from __future__ import annotations

import argparse
import re
import sys
import time
from pathlib import Path

import yaml

try:
    import serial
except ImportError:
    serial = None

try:
    import httpx
except ImportError:
    httpx = None


def _bytes_from_hex(s: str) -> bytes:
    s = re.sub(r"[^0-9A-Fa-f]", "", s or "")
    if len(s) % 2:
        s = s[:-1]
    return bytes.fromhex(s) if s else b""


def _extract_epc(line: str) -> str | None:
    line = line.strip()
    if not line:
        return None
    tokens = re.findall(r"[0-9A-Fa-f]{8,}", line)
    if tokens:
        return max(tokens, key=len).upper()
    hex_only = re.sub(r"[^0-9A-Fa-f]", "", line)
    return hex_only.upper() if len(hex_only) >= 8 else None


def _parse_fixed_binary_frames(
    buffer: bytes,
    header: bytes,
    frame_len: int,
    mask_tail_bytes: int,
    mask_indices: list[int] | None = None,
) -> tuple[list[str], bytes]:
    out: list[str] = []
    if not header or frame_len < len(header):
        return out, buffer
    while True:
        idx = buffer.find(header)
        if idx < 0:
            keep = max(0, len(buffer) - (frame_len - 1))
            buffer = buffer[keep:]
            break
        if len(buffer) < idx + frame_len:
            buffer = buffer[idx:]
            break
        frame = bytearray(buffer[idx : idx + frame_len])
        if mask_tail_bytes > 0:
            for i in range(max(0, len(frame) - mask_tail_bytes), len(frame)):
                frame[i] = 0
        if mask_indices:
            for i in mask_indices:
                if 0 <= i < len(frame):
                    frame[i] = 0
        out.append(bytes(frame).hex().upper())
        buffer = buffer[idx + frame_len :]
    return out, buffer


def _load_config(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _list_serial_ports() -> list[str]:
    if serial is None:
        return []
    try:
        from serial.tools import list_ports  # type: ignore

        return [p.device for p in list_ports.comports()]
    except Exception:
        return []


def _format_scanner_open_error(port: str, err: Exception) -> str:
    msg = str(err).strip() or err.__class__.__name__
    msg_l = msg.lower()
    ports = _list_serial_ports()
    available = ", ".join(ports) if ports else "(none detected)"
    hint = "Check scanner USB/cable, COM port in config, and close other apps using the same port."
    if "could not open port" in msg_l:
        if "file not found" in msg_l or "cannot find" in msg_l:
            hint = f"Port {port} is missing. Update config to an existing port."
        elif "permission" in msg_l or "access is denied" in msg_l:
            hint = f"Port {port} is busy/blocked. Close other serial apps and retry."
    return (
        f"[SCANNER ERROR] Failed to open {port}: {msg}\n"
        f"[SCANNER ERROR] Available ports: {available}\n"
        f"[SCANNER ERROR] {hint}"
    )


def _post_pending(
    server_base_url: str, epc: str, timeout: float = 5.0
) -> tuple[bool, str, str, bool | None, bool]:
    if not httpx:
        print("[ERROR] Missing httpx. Install: pip install httpx", file=sys.stderr)
        return False, "", "", None, False
    url = server_base_url.rstrip("/") + "/api/pending_scan"
    for attempt in range(4):
        try:
            r = httpx.post(url, json={"epc": epc}, timeout=timeout)
            if r.status_code < 300:
                body = r.json() or {}
                item = body.get("item") or {}
                label = item.get("tag_label") or "tag?"
                status = item.get("status") or "pending"
                processed = body.get("attendance_processed")
                if processed is not None:
                    processed = bool(processed)
                paused = bool(body.get("paused", False))
                return True, label, status, processed, paused
            print(f"[WARN] server rejected scan ({r.status_code}) for {epc}", file=sys.stderr)
            return False, "", "", None, False
        except Exception as e:
            if attempt == 3:
                print(f"[WARN] failed to send {epc}: {e}", file=sys.stderr)
                return False, "", "", None, False
            time.sleep(0.6 * (attempt + 1))
    return False, "", "", None, False


def _check_server_ready(server_base_url: str, timeout: float = 3.0) -> tuple[bool, str]:
    if not httpx:
        return False, "Missing httpx dependency."
    url = server_base_url.rstrip("/") + "/api/pending_scan"
    try:
        r = httpx.get(url, timeout=timeout)
        if r.status_code < 500:
            return True, f"Server reachable ({r.status_code}) at {url}"
        return False, f"Server error {r.status_code} at {url}"
    except Exception as e:
        msg = str(e).lower()
        if "connection refused" in msg or "actively refused" in msg:
            return False, f"Connection refused: {url}. Start Enroll UI first."
        if "timed out" in msg or "timeout" in msg:
            return False, f"Timeout connecting to {url}. Check IP/port/network."
        if "nodename nor servname provided" in msg or "name or service not known" in msg:
            return False, f"Invalid server host in config: {server_base_url}"
        return False, f"Cannot reach server {url}: {e}"


def run_client(config: dict):
    if serial is None:
        print("Install pyserial: pip install pyserial", file=sys.stderr)
        sys.exit(1)
    client_cfg = config.get("client_scanner") or {}
    reader_cfg = client_cfg.get("reader") or config.get("reader") or {}
    server_base_url = (client_cfg.get("server_base_url") or "").strip()
    if not server_base_url:
        print("Missing client_scanner.server_base_url in config.yaml", file=sys.stderr)
        sys.exit(1)

    port = reader_cfg.get("serial_port", "COM6")
    baud = int(reader_cfg.get("baud_rate", 115200))
    timeout = float(reader_cfg.get("timeout_seconds", 0.2))
    debounce_ms = int(client_cfg.get("debounce_ms", 1200))
    no_data_warn_s = float(client_cfg.get("no_data_warning_seconds", 15))
    binary_header = _bytes_from_hex(reader_cfg.get("binary_frame_header_hex") or "")
    binary_len = int(reader_cfg.get("binary_frame_length") or 0)
    mask_tail = int(reader_cfg.get("binary_frame_mask_tail_bytes") or 0)
    mask_indices_raw = reader_cfg.get("binary_frame_mask_byte_indices")
    mask_indices = [int(x) for x in mask_indices_raw] if isinstance(mask_indices_raw, list) else []
    # Keep disabled by default so repeated taps keep flowing without restarting scanner.
    skip_known = bool(client_cfg.get("skip_known_cards", False))

    print(f"Client scanner opening {port} @ {baud}")
    print(f"Server queue endpoint: {server_base_url.rstrip('/')}/api/pending_scan")
    server_ok, server_msg = _check_server_ready(server_base_url)
    if server_ok:
        print(f"[SERVER] {server_msg}", flush=True)
    else:
        print(f"[SERVER ERROR] {server_msg}", file=sys.stderr, flush=True)
        print(
            "[SERVER ERROR] Scanner will keep running and retry send on each tap.",
            file=sys.stderr,
            flush=True,
        )
    last_seen_ms: dict[str, float] = {}
    sent_epcs: set[str] = set()
    scanner_connected = False
    last_server_error_at = 0.0
    try:
        while True:
            try:
                ser = serial.Serial(port, baud, timeout=timeout)
                print(f"[INFO] serial connected: {port} @ {baud}", flush=True)
                scanner_connected = True
            except Exception as e:
                print(_format_scanner_open_error(port, e), file=sys.stderr, flush=True)
                print("[SCANNER ERROR] Retrying in 2 seconds...", file=sys.stderr, flush=True)
                scanner_connected = False
                time.sleep(2.0)
                continue

            buffer = b""
            last_data_at = time.monotonic()
            last_warn_at = 0.0
            try:
                while True:
                    chunk = ser.read(256)
                    if not chunk:
                        now_s = time.monotonic()
                        if no_data_warn_s > 0 and (now_s - last_data_at) >= no_data_warn_s:
                            if (now_s - last_warn_at) >= no_data_warn_s:
                                print(
                                    f"[SCANNER WARN] Connected to {port} but no scanner data for "
                                    f"{int(no_data_warn_s)}s. Check reader power, antenna, and baud rate.",
                                    file=sys.stderr,
                                    flush=True,
                                )
                                last_warn_at = now_s
                        continue
                    last_data_at = time.monotonic()
                    buffer += chunk
                    epcs: list[str] = []
                    if binary_header and binary_len > 0:
                        epcs, buffer = _parse_fixed_binary_frames(
                            buffer,
                            binary_header,
                            binary_len,
                            mask_tail,
                            mask_indices=mask_indices,
                        )
                    while b"\n" in buffer or b"\r" in buffer:
                        if b"\n" in buffer:
                            line, buffer = buffer.split(b"\n", 1)
                        else:
                            line, buffer = buffer.split(b"\r", 1)
                        epc = _extract_epc(line.decode("utf-8", errors="replace"))
                        if epc:
                            epcs.append(epc)
                    now = time.monotonic() * 1000
                    for epc in epcs:
                        last = last_seen_ms.get(epc, 0)
                        if (now - last) < debounce_ms:
                            continue
                        if skip_known and epc in sent_epcs:
                            continue
                        last_seen_ms[epc] = now
                        ok, label, status, processed, paused = _post_pending(server_base_url, epc)
                        if ok:
                            sent_epcs.add(epc)
                            if paused:
                                print(f"[PAUSED] server ingestion paused; ignored ({epc})", flush=True)
                            elif processed is False:
                                print(f"[COOLDOWN] blocked by server debounce ({epc})", flush=True)
                            elif status == "assigned":
                                print(f"[QUEUE] {label} already assigned ({epc})", flush=True)
                            else:
                                print(f"[QUEUE] {label} <- {epc}", flush=True)
                        else:
                            now_s = time.monotonic()
                            if (now_s - last_server_error_at) > 8.0:
                                check_ok, check_msg = _check_server_ready(server_base_url, timeout=2.5)
                                if not check_ok:
                                    print(f"[SERVER ERROR] {check_msg}", file=sys.stderr, flush=True)
                                last_server_error_at = now_s
            except KeyboardInterrupt:
                raise
            except Exception as e:
                print(f"[SCANNER ERROR] scanner loop error: {e}. reconnecting serial...", file=sys.stderr, flush=True)
                scanner_connected = False
                time.sleep(1.0)
            finally:
                try:
                    ser.close()
                except Exception:
                    pass
                if scanner_connected:
                    print(f"[WARN] serial disconnected: {port}", file=sys.stderr, flush=True)
                    scanner_connected = False
    except KeyboardInterrupt:
        print("\nStopped.", file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description="Client scanner sender for StudentDetector server")
    parser.add_argument("--config", default="config.yaml", help="Path to config.yaml")
    args = parser.parse_args()
    p = Path(args.config)
    if not p.exists():
        print(f"Missing config file: {p}", file=sys.stderr)
        sys.exit(1)
    cfg = _load_config(str(p))
    run_client(cfg)


if __name__ == "__main__":
    main()
