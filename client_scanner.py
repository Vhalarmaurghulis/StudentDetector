#!/usr/bin/env python3
"""
Client scanner app:
- Reads EPC from local UHF serial reader OR Ethernet (NET) RFIDDemo / QW0A reader
- Sends each unique scan to server enroll UI pending queue (/api/pending_scan)
"""
from __future__ import annotations

import argparse
import os
import re
import socket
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


class _SerialTransport:
    def __init__(self, ser):
        self._ser = ser
        self.label = f"serial:{ser.port}"

    def read(self, n: int = 256) -> bytes:
        return self._ser.read(n) or b""

    def write(self, data: bytes) -> None:
        self._ser.write(data)

    def close(self) -> None:
        self._ser.close()


class _TcpTransport:
    def __init__(self, sock: socket.socket, host: str, port: int, read_timeout: float):
        self._sock = sock
        self._host = host
        self._port = port
        self._read_timeout = max(0.05, float(read_timeout))
        self.label = f"tcp:{host}:{port}"

    def read(self, n: int = 256) -> bytes:
        self._sock.settimeout(self._read_timeout)
        try:
            chunk = self._sock.recv(n)
            return chunk or b""
        except socket.timeout:
            return b""
        except OSError:
            raise

    def write(self, data: bytes) -> None:
        self._sock.sendall(data)

    def close(self) -> None:
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self._sock.close()


def _mm_rcp_host_packet(cmd: int, args: bytes = b"", msg_type: int = 0) -> bytes:
    """Build Adpmm/RFIDDemo host frame.

    Wire format: 7C FF FF | CMD | MSG_TYPE | LEN | ARGS[LEN] | CS
    where CS makes the full packet sum ≡ 0 (mod 256).
    MSG_TYPE: 0=CMD, 0x32=GET (same as RFIDDemo PARA get).
    """
    args = args or b""
    if len(args) > 255:
        raise ValueError("MM RCP args too long")
    body = bytes([0x7C, 0xFF, 0xFF, cmd & 0xFF, msg_type & 0xFF, len(args) & 0xFF]) + args
    return body + bytes([(-sum(body)) & 0xFF])


# Adpmm / RFIDDemo M-Series (QW0A) over NET:
# Loop Inventory in the demo ≈ poll Identify6C (CMD 0x20) every ~50ms.
_DEFAULT_NET_HANDSHAKE = _mm_rcp_host_packet(0x81, b"", msg_type=0x32)  # PARA GET
_DEFAULT_NET_POLL_INVENTORY = _mm_rcp_host_packet(0x20)  # Identify6C / READ_C_UII
_DEFAULT_NET_STOP_INVENTORY = _mm_rcp_host_packet(0x33)  # STOP_AUTO_READ_EX
# Optional continuous start (often returns error on some firmware; poll is reliable):
_DEFAULT_NET_START_INVENTORY = b""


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
    """Parse Adpmm/RFIDDemo inventory frames: CC FF FF | CODE | TYPE | LEN | PAYLOAD | CS.

    CODE 0x20 = READ_C_UII / inventory notify.
    TYPE 0x01 = RSP (error when LEN=1), TYPE 0x05 = AUTO tag notify.
    Also accepts the legacy serial layout 20 05 10 00 30 00 <EPC>.
    """

    out: list[str] = []
    if epc_len < 4 or epc_len > 32 or len(buffer) < 7:
        return out, buffer
    hdr = _MM_RCP_HDR
    seen: set[str] = set()
    off = 0
    consumed_through = 0

    def _take(epc: bytes, packet_end: int) -> None:
        nonlocal consumed_through, off
        hx = epc.hex().upper()
        if hx not in seen:
            seen.add(hx)
            out.append(hx)
        consumed_through = max(consumed_through, packet_end)
        off = packet_end

    while True:
        i = buffer.find(hdr, off)
        if i < 0:
            break
        rest = buffer[i + len(hdr) :]
        if len(rest) < 3:
            break
        code, msg_type, length = rest[0], rest[1], rest[2]
        # Full framed packet: header(3)+code+type+len+payload+cs
        framed_need = 3 + 1 + length  # code,type,len already in rest[0:3]; need length payload + cs
        if len(rest) < framed_need:
            # Legacy AUTO without explicit len byte in the old sense:
            # CC FF FF 20 05 10 00 30 00 <EPC>
            need_legacy = 6 + epc_len
            if (
                len(rest) >= need_legacy
                and code == _MM_RCP_INV_CMD
                and msg_type == 0x05
                and rest[2] == 0x10
                and rest[3] == 0x00
                and rest[4] == 0x30
                and rest[5] == 0x00
            ):
                _take(rest[6 : 6 + epc_len], i + len(hdr) + need_legacy)
                continue
            break

        payload = rest[3 : 3 + length]
        packet_end = i + len(hdr) + framed_need

        # Error RSP: ignore (e.g. no tag = 0x15)
        if code in (0x20, 0x22) and msg_type == 0x01 and length <= 2:
            consumed_through = max(consumed_through, packet_end)
            off = packet_end
            continue

        if code in (0x20, 0x22) and length >= epc_len:
            epc_hx = None
            # Prefer PC word 0x3000 then EPC
            pc = payload.find(b"\x30\x00")
            if pc >= 0 and pc + 2 + epc_len <= len(payload):
                epc_hx = payload[pc + 2 : pc + 2 + epc_len]
            if epc_hx is None:
                e280 = payload.find(b"\xe2\x80")
                if e280 >= 0 and e280 + epc_len <= len(payload):
                    epc_hx = payload[e280 : e280 + epc_len]
            if epc_hx is None and len(payload) >= epc_len:
                # last epc_len bytes of payload often are the EPC
                epc_hx = payload[-epc_len:]
            if epc_hx is not None and len(epc_hx) == epc_len:
                _take(epc_hx, packet_end)
                continue

        # Not an inventory frame we understand — skip header byte and keep scanning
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


def _resolve_reader_interface(reader_cfg: dict) -> str:
    """Return 'serial' or 'net'."""
    env = (os.environ.get("STUDENTDETECTOR_READER_INTERFACE") or "").strip().lower()
    if env in ("serial", "net", "tcp", "ethernet"):
        return "net" if env in ("net", "tcp", "ethernet") else "serial"
    raw = (reader_cfg.get("interface") or "serial")
    iface = str(raw).strip().lower()
    if iface in ("net", "tcp", "ethernet", "network"):
        return "net"
    return "serial"


def _resolve_net_endpoint(reader_cfg: dict) -> tuple[str, int]:
    env_host = (os.environ.get("STUDENTDETECTOR_READER_HOST") or "").strip()
    env_port = (os.environ.get("STUDENTDETECTOR_READER_PORT") or "").strip()
    host = env_host or str(reader_cfg.get("host") or reader_cfg.get("net_host") or "").strip()
    port_raw = env_port or reader_cfg.get("port") or reader_cfg.get("net_port") or 49152
    if not host:
        print(
            "[ERROR] reader.interface=net but reader.host is empty. "
            "Set host/port (RFIDDemo Device IP / Device Port).",
            file=sys.stderr,
        )
        sys.exit(1)
    try:
        port = int(port_raw)
    except (TypeError, ValueError):
        print(f"[ERROR] Invalid reader.port: {port_raw!r}", file=sys.stderr)
        sys.exit(1)
    return host, port


def _resolve_net_command_hex(reader_cfg: dict, key: str, default: bytes) -> bytes:
    raw = reader_cfg.get(key)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return _bytes_from_hex(str(raw))
    except ValueError:
        print(f"[WARN] Invalid hex in reader.{key}; using built-in default.", file=sys.stderr)
        return default


def _format_scanner_open_error(label: str, err: Exception, *, interface: str = "serial") -> str:
    msg = str(err).strip() or err.__class__.__name__
    msg_l = msg.lower()
    if interface == "net":
        hint = (
            "Check reader IP/port, Ethernet link, and DISCONNECT RFIDDemo "
            "(only one TCP client can hold the reader)."
        )
        if "timed out" in msg_l or "timeout" in msg_l:
            hint = f"Timeout reaching {label}. Ping the Device IP and confirm Device Port."
        elif "refused" in msg_l:
            hint = f"Connection refused at {label}. Reader busy? Close RFIDDemo and retry."
        return (
            f"[SCANNER ERROR] Failed to open {label}: {msg}\n"
            f"[SCANNER ERROR] {hint}"
        )
    ports = _list_serial_ports()
    available = ", ".join(ports) if ports else "(none detected)"
    hint = "Check scanner USB/cable, COM port in config, and close other apps using the same port."
    if "could not open port" in msg_l:
        if "file not found" in msg_l or "cannot find" in msg_l:
            hint = f"Port {label} is missing. Update config to an existing port."
        elif "permission" in msg_l or "access is denied" in msg_l:
            hint = f"Port {label} is busy/blocked. Close other serial apps and retry."
    return (
        f"[SCANNER ERROR] Failed to open {label}: {msg}\n"
        f"[SCANNER ERROR] Available ports: {available}\n"
        f"[SCANNER ERROR] {hint}"
    )


def _open_serial_transport(reader_cfg: dict) -> _SerialTransport:
    if serial is None:
        print("Install pyserial: pip install pyserial", file=sys.stderr)
        sys.exit(1)
    port = _resolve_serial_port(reader_cfg)
    baud = int(reader_cfg.get("baud_rate", 115200))
    timeout = float(reader_cfg.get("timeout_seconds", 0.2))
    ser = serial.Serial(port, baud, timeout=timeout)
    try:
        ser.reset_input_buffer()
    except Exception:
        pass
    return _SerialTransport(ser)


def _open_net_transport(reader_cfg: dict) -> _TcpTransport:
    host, port = _resolve_net_endpoint(reader_cfg)
    timeout = float(reader_cfg.get("timeout_seconds", 0.2))
    connect_timeout = float(reader_cfg.get("connect_timeout_seconds", 5.0))
    sock = socket.create_connection((host, port), timeout=connect_timeout)
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass
    transport = _TcpTransport(sock, host, port, read_timeout=timeout)

    def _drain(seconds: float = 0.35) -> bytes:
        got = b""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            chunk = transport.read(512)
            if chunk:
                got += chunk
            elif got:
                break
        return got

    # Same warmup RFIDDemo does: INFO + PARA GET
    info_pkt = _mm_rcp_host_packet(0x82)
    transport.write(info_pkt)
    info_rx = _drain(0.4)
    if info_rx:
        print(f"[INFO] NET reader info ({len(info_rx)}B)", flush=True)

    handshake = _resolve_net_command_hex(reader_cfg, "net_handshake_hex", _DEFAULT_NET_HANDSHAKE)
    if handshake:
        transport.write(handshake)
        print(
            f"[INFO] NET handshake sent ({handshake.hex().upper()})",
            flush=True,
        )
        _drain(0.4)

    start_pkt = _resolve_net_command_hex(
        reader_cfg, "net_start_inventory_hex", _DEFAULT_NET_START_INVENTORY
    )
    if start_pkt:
        transport.write(start_pkt)
        print(
            f"[INFO] NET start-inventory sent ({start_pkt.hex().upper()})",
            flush=True,
        )
        _drain(0.3)
    return transport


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
    client_cfg = config.get("client_scanner") or {}
    reader_cfg = client_cfg.get("reader") or config.get("reader") or {}
    server_base_url = (client_cfg.get("server_base_url") or "").strip()
    if not server_base_url:
        print("Missing client_scanner.server_base_url in config.yaml", file=sys.stderr)
        sys.exit(1)

    interface = _resolve_reader_interface(reader_cfg)
    if interface == "serial" and serial is None:
        print("Install pyserial: pip install pyserial", file=sys.stderr)
        sys.exit(1)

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
    net_restart_inventory_s = float(reader_cfg.get("net_restart_inventory_seconds") or 0)
    net_poll_interval_s = float(reader_cfg.get("net_poll_interval_ms") or 50) / 1000.0
    stop_pkt = (
        _resolve_net_command_hex(reader_cfg, "net_stop_inventory_hex", _DEFAULT_NET_STOP_INVENTORY)
        if interface == "net"
        else b""
    )
    start_pkt = (
        _resolve_net_command_hex(reader_cfg, "net_start_inventory_hex", _DEFAULT_NET_START_INVENTORY)
        if interface == "net"
        else b""
    )
    poll_pkt = (
        _resolve_net_command_hex(reader_cfg, "net_poll_inventory_hex", _DEFAULT_NET_POLL_INVENTORY)
        if interface == "net"
        else b""
    )

    if interface == "net":
        host, port = _resolve_net_endpoint(reader_cfg)
        print(f"Client scanner opening NET {host}:{port}")
        print(
            "[INFO] Close RFIDDemo (DISCONNECT) before starting — reader allows one TCP client.",
            flush=True,
        )
    else:
        port_name = _resolve_serial_port(reader_cfg)
        baud = int(reader_cfg.get("baud_rate", 115200))
        print(f"Client scanner opening {port_name} @ {baud}")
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
                f"[INFO] MM RCP EPC extractor: strict QB0A/QW0A inventory packets (cmd 0x20, "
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
            transport = None
            try:
                if interface == "net":
                    transport = _open_net_transport(reader_cfg)
                else:
                    transport = _open_serial_transport(reader_cfg)
                print(f"[INFO] reader connected: {transport.label}", flush=True)
                scanner_connected = True
            except Exception as e:
                label = "net reader" if interface == "net" else "serial reader"
                try:
                    if interface == "net":
                        h, p = _resolve_net_endpoint(reader_cfg)
                        label = f"{h}:{p}"
                    else:
                        label = _resolve_serial_port(reader_cfg)
                except SystemExit:
                    raise
                except Exception:
                    pass
                print(
                    _format_scanner_open_error(label, e, interface=interface),
                    file=sys.stderr,
                    flush=True,
                )
                print("[SCANNER ERROR] Retrying in 2 seconds...", file=sys.stderr, flush=True)
                scanner_connected = False
                time.sleep(2.0)
                continue

            buffer = b""
            last_data_at = time.monotonic()
            last_warn_at = 0.0
            last_inventory_at = time.monotonic()
            last_poll_at = 0.0
            try:
                while True:
                    now_mono = time.monotonic()
                    if (
                        interface == "net"
                        and poll_pkt
                        and net_poll_interval_s > 0
                        and (now_mono - last_poll_at) >= net_poll_interval_s
                    ):
                        try:
                            transport.write(poll_pkt)
                            last_poll_at = now_mono
                        except OSError as e:
                            raise RuntimeError(f"NET poll write failed: {e}") from e
                    if (
                        interface == "net"
                        and net_restart_inventory_s > 0
                        and start_pkt
                        and (now_mono - last_inventory_at) >= net_restart_inventory_s
                    ):
                        try:
                            transport.write(start_pkt)
                            last_inventory_at = now_mono
                            print(
                                f"[INFO] NET re-sent start-inventory after {net_restart_inventory_s:g}s",
                                flush=True,
                            )
                        except OSError as e:
                            raise RuntimeError(f"NET write failed: {e}") from e
                    chunk = transport.read(256)
                    if not chunk:
                        now_s = time.monotonic()
                        if no_data_warn_s > 0 and (now_s - last_data_at) >= no_data_warn_s:
                            if (now_s - last_warn_at) >= no_data_warn_s:
                                print(
                                    f"[SCANNER WARN] Connected to {transport.label} but no scanner data for "
                                    f"{int(no_data_warn_s)}s. "
                                    + (
                                        "Wave a tag; if still quiet, DISCONNECT RFIDDemo and confirm Loop Inventory works there first."
                                        if interface == "net"
                                        else "Check reader power, antenna, and baud rate."
                                    ),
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
                                f"[BURST] parsed {len(epcs)} EPC(s) from reader in one read "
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
                print(
                    f"[SCANNER ERROR] scanner loop error: {e}. reconnecting...",
                    file=sys.stderr,
                    flush=True,
                )
                scanner_connected = False
                time.sleep(1.0)
            finally:
                if transport is not None:
                    if interface == "net" and stop_pkt:
                        try:
                            transport.write(stop_pkt)
                        except Exception:
                            pass
                    try:
                        transport.close()
                    except Exception:
                        pass
                if scanner_connected:
                    print(
                        f"[WARN] reader disconnected: {getattr(transport, 'label', '?')}",
                        file=sys.stderr,
                        flush=True,
                    )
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
