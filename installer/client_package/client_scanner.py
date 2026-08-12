#!/usr/bin/env python3
"""
Client scanner app:
- Reads EPC from local UHF serial reader
- Sends each unique scan to server enroll UI pending queue (/api/pending_scan)
"""
from __future__ import annotations

import argparse
import os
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
    debug_frames: list[tuple[str, str]] | None = None,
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
        raw_hex = bytes(frame).hex().upper()
        if mask_tail_bytes > 0:
            for i in range(max(0, len(frame) - mask_tail_bytes), len(frame)):
                frame[i] = 0
        if mask_indices:
            for i in mask_indices:
                if 0 <= i < len(frame):
                    frame[i] = 0
        masked_hex = bytes(frame).hex().upper()
        out.append(masked_hex)
        if debug_frames is not None:
            debug_frames.append((raw_hex, masked_hex))
        buffer = buffer[idx + frame_len :]
    return out, buffer


_MM_RCP_HDR = b"\xcc\xff\xff"
_MM_RCP_INV_CMD = 0x20
# Cap serial buffer so stale bytes cannot be re-parsed forever.
_MAX_SERIAL_BUFFER_BYTES = 8192


def _cap_serial_buffer(buffer: bytes, max_len: int = _MAX_SERIAL_BUFFER_BYTES) -> bytes:
    if len(buffer) <= max_len:
        return buffer
    return buffer[-max_len:]


def _extract_epcs_mm_rcp_qb0a_inventory(buffer: bytes, epc_len: int) -> tuple[list[str], bytes]:
    """Parse QB0A / RFIDDemo «RCP AUTO» inventory lines: CC FF FF 20 … <EPC>.

    Returns (epcs, remaining_buffer). Consumes bytes through each matched inventory
    packet so old serial data is not re-posted on every read()."""

    out: list[str] = []
    if epc_len < 4 or epc_len > 32 or len(buffer) < 15:
        return out, buffer
    hdr = _MM_RCP_HDR
    seen: set[str] = set()
    off = 0
    consumed_through = 0
    while True:
        i = buffer.find(hdr, off)
        if i < 0:
            break
        payload = buffer[i + len(hdr) :]
        need = 6 + epc_len
        if (
            len(payload) >= need
            and payload[0] == _MM_RCP_INV_CMD
            and payload[1] == 0x05
            and payload[2] == 0x10
            and payload[3] == 0x00
            and payload[4] == 0x30
            and payload[5] == 0x00
        ):
            epc = payload[6 : 6 + epc_len]
            hx = epc.hex().upper()
            if hx not in seen:
                seen.add(hx)
                out.append(hx)
            packet_end = i + len(hdr) + need
            consumed_through = max(consumed_through, packet_end)
            off = packet_end
        else:
            off = i + 1
    if consumed_through > 0:
        buffer = buffer[consumed_through:]
    return out, buffer


def _extract_epcs_mm_rcp_e280_windows(buffer: bytes, epc_len: int) -> tuple[list[str], bytes]:
    """Legacy: scan every E2 80… window. Can emit multiple EPCs per reply — prefer strict mode."""

    out: list[str] = []
    if epc_len < 4 or epc_len > 64 or len(buffer) < epc_len:
        return out, buffer
    needle = b"\xe2\x80"
    offset = 0
    consumed_through = 0
    while True:
        idx = buffer.find(needle, offset)
        if idx < 0:
            break
        if idx + epc_len <= len(buffer):
            out.append(buffer[idx : idx + epc_len].hex().upper())
            consumed_through = max(consumed_through, idx + epc_len)
        offset = idx + len(needle)
    if consumed_through > 0:
        buffer = buffer[consumed_through:]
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


def _auto_pick_reader_port() -> str | None:
    """Pick a likely RFID USB-serial port when config says AUTO."""
    if serial is None:
        return None
    try:
        from serial.tools import list_ports  # type: ignore

        ports = list(list_ports.comports())
    except Exception:
        return None
    if not ports:
        return None
    if len(ports) == 1:
        d = ports[0].device
        print(f"[AUTO] One serial port: {d} — using it.", flush=True)
        return d

    keywords = (
        "usb",
        "ch340",
        "cp210",
        "ftdi",
        "silicon",
        "pl2303",
        "serial",
        "converter",
        "uart",
    )
    lines = []
    scored: list[tuple[int, str, str]] = []
    for p in ports:
        blob = f"{p.description or ''} {p.hwid or ''}".lower()
        score = sum(1 for k in keywords if k in blob)
        scored.append((score, p.device, p.description or ""))
        lines.append(f"  {p.device} — {p.description or '(no description)'}")
    print("[AUTO] Multiple COM ports:\n" + "\n".join(lines), flush=True)
    scored.sort(key=lambda t: (-t[0], t[1]))
    best_score, best_dev, best_desc = scored[0]
    if best_score > 0:
        print(
            f"[AUTO] Chose {best_dev} (USB/serial heuristic; score={best_score}). "
            f"If wrong, set env STUDENTDETECTOR_SERIAL_PORT or edit YAML serial_port.",
            flush=True,
        )
        return best_dev
    print(
        f"[AUTO] No USB heuristic match; using first port {ports[0].device}. "
        "Set STUDENTDETECTOR_SERIAL_PORT to override.",
        flush=True,
    )
    return ports[0].device


def _resolve_serial_port(reader_cfg: dict) -> str:
    env = (os.environ.get("STUDENTDETECTOR_SERIAL_PORT") or "").strip()
    if env:
        print(f"[CONFIG] Using serial port from env STUDENTDETECTOR_SERIAL_PORT={env}", flush=True)
        return env
    raw = reader_cfg.get("serial_port", "COM6")
    if isinstance(raw, str) and raw.strip().upper() == "AUTO":
        picked = _auto_pick_reader_port()
        if picked:
            return picked
        print("[ERROR] serial_port=AUTO but no serial ports were found.", file=sys.stderr)
        sys.exit(1)
    return str(raw).strip() or "COM6"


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

    port = _resolve_serial_port(reader_cfg)
    baud = int(reader_cfg.get("baud_rate", 115200))
    timeout = float(reader_cfg.get("timeout_seconds", 0.2))
    debounce_ms = int(client_cfg.get("debounce_ms", 1200))
    no_data_warn_s = float(client_cfg.get("no_data_warning_seconds", 15))
    binary_header = _bytes_from_hex(reader_cfg.get("binary_frame_header_hex") or "")
    binary_len = int(reader_cfg.get("binary_frame_length") or 0)
    mask_tail = int(reader_cfg.get("binary_frame_mask_tail_bytes") or 0)
    mask_indices_raw = reader_cfg.get("binary_frame_mask_byte_indices")
    mask_indices = [int(x) for x in mask_indices_raw] if isinstance(mask_indices_raw, list) else []
    mm_rcp_e280 = bool(reader_cfg.get("mm_rcp_pick_e280_12byte_epcs", False))
    mm_rcp_epc_len = int(reader_cfg.get("mm_rcp_epc_length_bytes") or 12)
    mm_rcp_mode = (reader_cfg.get("mm_rcp_epc_extraction_mode") or "strict").strip().lower()
    if mm_rcp_mode not in ("strict", "slide"):
        mm_rcp_mode = "strict"
    debug_frames_enabled = bool(client_cfg.get("debug_frames", False))
    debug_max_lines = int(client_cfg.get("debug_max_lines", 20))
    debug_lines_left = max(0, debug_max_lines)
    test_mode = bool(client_cfg.get("test_mode", False))
    test_expected_events = int(client_cfg.get("test_expected_events", 10))
    test_event_count = 0
    # Keep disabled by default so repeated taps keep flowing without restarting scanner.
    skip_known = bool(client_cfg.get("skip_known_cards", False))

    print(f"Client scanner opening {port} @ {baud}")
    print(f"Server queue endpoint: {server_base_url.rstrip('/')}/api/pending_scan")
    if debug_frames_enabled:
        print(
            "[DEBUG] Frame debug enabled. Printing raw/masked frame hex for "
            f"up to {debug_lines_left} frames.",
            flush=True,
        )
    if test_mode:
        print(
            "[TEST] Test mode enabled. Keep only 2 cards near reader. "
            f"Expected events: {test_expected_events}.",
            flush=True,
        )
    if mm_rcp_e280:
        if mm_rcp_mode == "slide":
            print(
                f"[INFO] MM RCP EPC extractor: slide mode (E2 80 windows, {mm_rcp_epc_len} bytes "
                "(may hallucinate multiple EPCs per tap).",
                flush=True,
            )
        else:
            print(
                f"[INFO] MM RCP EPC extractor: strict QB0A inventory packets (cmd 0x20, "
                f"{mm_rcp_epc_len}-byte EPC).",
                flush=True,
            )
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
                try:
                    ser.reset_input_buffer()
                except Exception:
                    pass
                print(f"[INFO] serial connected: {port} @ {baud} (input buffer flushed)", flush=True)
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
                    buf_len_before_parse = len(buffer)
                    epcs: list[str] = []
                    parsed_debug_frames: list[tuple[str, str]] = []
                    if binary_header and binary_len > 0:
                        epcs, buffer = _parse_fixed_binary_frames(
                            buffer,
                            binary_header,
                            binary_len,
                            mask_tail,
                            mask_indices=mask_indices,
                            debug_frames=parsed_debug_frames if debug_frames_enabled else None,
                        )
                    if debug_frames_enabled and debug_lines_left > 0 and parsed_debug_frames:
                        for raw_hex, masked_hex in parsed_debug_frames:
                            if debug_lines_left <= 0:
                                break
                            changed = "yes" if raw_hex != masked_hex else "no"
                            print(
                                f"[DEBUG_FRAME] changed_by_mask={changed} raw={raw_hex} masked={masked_hex}",
                                flush=True,
                            )
                            debug_lines_left -= 1
                        if debug_lines_left == 0:
                            print("[DEBUG] Reached debug_max_lines; stopping frame debug output.", flush=True)
                    if mm_rcp_e280:
                        if mm_rcp_mode == "slide":
                            extr, buffer = _extract_epcs_mm_rcp_e280_windows(buffer, mm_rcp_epc_len)
                        else:
                            extr, buffer = _extract_epcs_mm_rcp_qb0a_inventory(buffer, mm_rcp_epc_len)
                        for h in extr:
                            epcs.append(h)
                        buffer = _cap_serial_buffer(buffer)
                    # In strict MM/RCP mode, trust packet parser only. Line parsing can pick
                    # unrelated hex chunks in the same stream and create phantom EPCs.
                    if not (mm_rcp_e280 and mm_rcp_mode == "strict"):
                        while b"\n" in buffer or b"\r" in buffer:
                            if b"\n" in buffer:
                                line, buffer = buffer.split(b"\n", 1)
                            else:
                                line, buffer = buffer.split(b"\r", 1)
                            epc = _extract_epc(line.decode("utf-8", errors="replace"))
                            if epc:
                                epcs.append(epc)
                    if epcs:
                        epcs = list(dict.fromkeys(epcs))
                        if len(epcs) >= 2:
                            print(
                                f"[BURST] parsed {len(epcs)} EPC(s) from serial in one read "
                                f"(buffer {buf_len_before_parse}B -> {len(buffer)}B after consume, "
                                f"mode={mm_rcp_mode}): "
                                + ", ".join(epcs[:6])
                                + (" …" if len(epcs) > 6 else ""),
                                flush=True,
                            )
                    now = time.monotonic() * 1000
                    accepted_this_loop: list[str] = []
                    for epc in epcs:
                        last = last_seen_ms.get(epc, 0)
                        if (now - last) < debounce_ms:
                            continue
                        if skip_known and epc in sent_epcs:
                            continue
                        last_seen_ms[epc] = now
                        if test_mode:
                            test_event_count += 1
                            print(
                                f"[TEST_EVENT #{test_event_count}] epc={epc}",
                                flush=True,
                            )
                            if test_expected_events > 0 and test_event_count == test_expected_events:
                                print(
                                    "[TEST] Reached expected event count. You can stop and share logs.",
                                    flush=True,
                                )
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
                            if not paused and processed is not False:
                                accepted_this_loop.append(epc)
                        else:
                            now_s = time.monotonic()
                            if (now_s - last_server_error_at) > 8.0:
                                check_ok, check_msg = _check_server_ready(server_base_url, timeout=2.5)
                                if not check_ok:
                                    print(f"[SERVER ERROR] {check_msg}", file=sys.stderr, flush=True)
                                last_server_error_at = now_s
                    if len(accepted_this_loop) >= 2:
                        print(
                            f"[BURST] server accepted {len(accepted_this_loop)} tap(s) in one loop "
                            f"(likely stale buffer replay or debounce reset): "
                            + ", ".join(accepted_this_loop[:6])
                            + (" …" if len(accepted_this_loop) > 6 else ""),
                            flush=True,
                        )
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
