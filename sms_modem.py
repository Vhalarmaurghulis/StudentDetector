"""GSM modem helpers for manual SMS / AT testing (TCP bridge or direct serial)."""
from __future__ import annotations

import socket
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Callable, Iterator, Literal

from reader_service import (
    _normalize_sms_phone,
    _sms_bridge_endpoints_from_config,
    send_sms_via_bridge,
)


@dataclass
class ModemLogLine:
    ts: float
    direction: Literal["out", "in", "info", "err"]
    text: str


@dataclass
class ModemSession:
    """One modem connection (TCP bridge or serial COM port)."""

    mode: Literal["tcp", "serial"] = "tcp"
    host: str = ""
    port: int = 0
    serial_port: str = ""
    baud: int = 115200
    timeout: float = 12.0
    _sock: socket.socket | None = field(default=None, init=False, repr=False)
    _serial: object | None = field(default=None, init=False, repr=False)
    log: list[ModemLogLine] = field(default_factory=list)

    def _append(self, direction: Literal["out", "in", "info", "err"], text: str) -> None:
        line = (text or "").rstrip("\r\n")
        if not line:
            return
        self.log.append(ModemLogLine(time.time(), direction, line))
        if len(self.log) > 500:
            self.log = self.log[-500:]

    @property
    def connected(self) -> bool:
        if self.mode == "tcp":
            return self._sock is not None
        return self._serial is not None

    @property
    def label(self) -> str:
        if self.mode == "tcp":
            return f"TCP {self.host}:{self.port}"
        return f"Serial {self.serial_port} @ {self.baud}"

    def disconnect(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._serial is not None:
            try:
                self._serial.close()
            except Exception:
                pass
            self._serial = None
        self._append("info", "Disconnected")

    def connect_tcp(self, host: str, port: int) -> None:
        self.disconnect()
        self.mode = "tcp"
        self.host = (host or "").strip()
        self.port = int(port)
        if not self.host or self.port <= 0:
            raise ValueError("host and port required")
        sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        sock.settimeout(0.15)
        self._sock = sock
        self._append("info", f"Connected to {self.label}")

    def connect_serial(self, port: str, baud: int = 115200) -> None:
        try:
            import serial  # type: ignore
        except ImportError as e:
            raise RuntimeError("pyserial not installed (pip install pyserial)") from e
        self.disconnect()
        self.mode = "serial"
        self.serial_port = (port or "").strip()
        self.baud = int(baud or 115200)
        if not self.serial_port:
            raise ValueError("serial port required")
        ser = serial.Serial(self.serial_port, self.baud, timeout=0.2)
        time.sleep(0.5)
        self._serial = ser
        self._append("info", f"Connected to {self.label}")

    def _write_raw(self, data: bytes) -> None:
        if self._sock is not None:
            self._sock.sendall(data)
        elif self._serial is not None:
            self._serial.write(data)
            self._serial.flush()
        else:
            raise RuntimeError("Not connected")

    def _read_available(self, idle_s: float = 0.35, max_wait_s: float | None = None) -> str:
        wait = self.timeout if max_wait_s is None else max_wait_s
        end = time.time() + wait
        chunks: list[str] = []
        last_data = time.time()
        while time.time() < end:
            got = False
            if self._sock is not None:
                try:
                    data = self._sock.recv(4096)
                except socket.timeout:
                    data = b""
                if data:
                    chunks.append(data.decode("utf-8", errors="replace"))
                    got = True
                    last_data = time.time()
            elif self._serial is not None:
                waiting = int(getattr(self._serial, "in_waiting", 0) or 0)
                if waiting > 0:
                    data = self._serial.read(waiting)
                    if data:
                        chunks.append(data.decode("utf-8", errors="replace"))
                        got = True
                        last_data = time.time()
            if not got and chunks and (time.time() - last_data) >= idle_s:
                break
            if not got:
                time.sleep(0.05)
        return "".join(chunks)

    def _read_until(
        self,
        predicate: Callable[[str], bool],
        timeout_s: float | None = None,
    ) -> str:
        wait = self.timeout if timeout_s is None else timeout_s
        end = time.time() + wait
        buf = ""
        while time.time() < end:
            part = self._read_available(idle_s=0.2, max_wait_s=0.5)
            if part:
                buf += part
                if predicate(buf):
                    return buf
            else:
                time.sleep(0.05)
        return buf

    def send_raw(self, text: str, *, log_out: bool = True) -> str:
        if not self.connected:
            raise RuntimeError("Not connected")
        payload = text if text.endswith("\r") else text + "\r"
        if log_out:
            shown = payload.replace("\x1a", "<Ctrl+Z>").rstrip("\r")
            self._append("out", shown)
        self._write_raw(payload.encode("utf-8"))
        time.sleep(0.05)
        return self._read_available()

    def send_at(self, command: str, wait_s: float = 2.0) -> str:
        cmd = (command or "").strip()
        if not cmd:
            raise ValueError("AT command required")
        if not cmd.upper().startswith("AT"):
            cmd = "AT" + cmd
        self.send_raw(cmd)
        resp = self._read_until(lambda s: "OK" in s or "ERROR" in s or "+CMS ERROR" in s, timeout_s=wait_s)
        if resp.strip():
            self._append("in", resp.strip())
        return resp

    def send_sms(self, phone: str, message: str, wait_s: float = 30.0) -> str:
        if not self.connected:
            raise RuntimeError("Not connected")
        normalized = _normalize_sms_phone((phone or "").strip())
        body = (message or "").strip()
        if not normalized or not body:
            raise ValueError("phone and message required")

        out: list[str] = []
        out.append(self.send_at("AT+CMGF=1", wait_s=2.0))
        self.send_raw(f'AT+CMGS="{normalized}"')
        prompt = self._read_until(lambda s: ">" in s, timeout_s=min(wait_s, 15.0))
        out.append(prompt)
        if ">" not in prompt:
            err = "\n".join(x.strip() for x in out if x.strip())
            self._append("err", "No > prompt from modem")
            return err

        self._append("out", f"{body}<Ctrl+Z>")
        self._write_raw((body + "\x1a").encode("utf-8"))
        final = self._read_until(
            lambda s: "OK" in s or "+CMGS" in s or "ERROR" in s or "+CMS ERROR" in s,
            timeout_s=wait_s,
        )
        if final.strip():
            self._append("in", final.strip())
        out.append(final)
        # Extra async reports (+CDS etc.)
        extra = self._read_available(idle_s=0.5, max_wait_s=3.0)
        if extra.strip():
            self._append("in", extra.strip())
            out.append(extra)
        return "\n".join(x.strip() for x in out if x and x.strip())

    def log_snapshot(self) -> list[dict]:
        return [
            {
                "ts": line.ts,
                "direction": line.direction,
                "text": line.text,
            }
            for line in self.log
        ]


def endpoints_from_config(cfg: dict) -> list[dict]:
    sms = (cfg or {}).get("sms_bridge") or {}
    eps = _sms_bridge_endpoints_from_config(sms)
    out: list[dict] = []
    for i, (h, p) in enumerate(eps, start=1):
        out.append(
            {
                "host": h,
                "port": p,
                "label": f"SMS Modem {i}",
                "detail": f"{h}:{p}",
            }
        )
    return out


def endpoints_from_yaml(path: str) -> list[dict]:
    import yaml

    with open(path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    return endpoints_from_config(cfg)


@contextmanager
def ephemeral_tcp_modem(host: str, port: int, timeout: float = 12.0) -> Iterator[ModemSession]:
    """Open TCP bridge, run commands, close — same pattern as production SMS (no lock held)."""
    modem = ModemSession(timeout=timeout)
    modem.connect_tcp(host, port)
    try:
        yield modem
    finally:
        modem.disconnect()


def _log_line(direction: Literal["out", "in", "info", "err"], text: str) -> dict:
    return {"ts": time.time(), "direction": direction, "text": text}


def _bridge_at_command(host: str, port: int, command: str, *, wait_after: float = 0.8) -> str:
    """Send one AT line with production-style timing (sleep, then read)."""
    cmd = (command or "").strip()
    if not cmd.upper().startswith("AT"):
        cmd = "AT" + cmd
    with socket.create_connection((host, int(port)), timeout=12.0) as sock:
        sock.settimeout(0.5)
        sock.sendall((cmd + "\r").encode("utf-8"))
        time.sleep(wait_after)
        chunks: list[str] = []
        deadline = time.time() + 2.5
        while time.time() < deadline:
            try:
                data = sock.recv(4096)
            except socket.timeout:
                if chunks:
                    break
                continue
            if not data:
                break
            chunks.append(data.decode("utf-8", errors="replace"))
        return "".join(chunks)


def run_at_on_tcp(host: str, port: int, command: str, *, wait_s: float = 3.0) -> tuple[str, list[dict]]:
    cmd = (command or "").strip()
    if not cmd.upper().startswith("AT"):
        cmd = "AT" + cmd
    lines = [_log_line("out", cmd)]
    try:
        response = _bridge_at_command(host, port, cmd, wait_after=min(wait_s, 1.2))
        if response.strip():
            lines.append(_log_line("in", response.strip()))
        return response, lines
    except OSError as e:
        lines.append(_log_line("err", str(e)))
        return "", lines


def run_sms_on_tcp(
    host: str,
    port: int,
    phone: str,
    message: str,
    *,
    wait_s: float = 35.0,
) -> tuple[bool, str, list[dict]]:
    """
    Send SMS using the exact same function as production gate (reader_service.send_sms_via_bridge).
    """
    del wait_s  # production timing is fixed inside send_sms_via_bridge
    normalized = _normalize_sms_phone((phone or "").strip())
    body = (message or "").strip()
    if not normalized or not body:
        raise ValueError("phone and message required")
    lines = [
        _log_line("info", f"Production SMS path → {host}:{port}"),
        _log_line("out", "AT+CMGF=1"),
        _log_line("out", f'AT+CMGS="{normalized}"'),
        _log_line("out", body),
        _log_line("out", "<Ctrl+Z>"),
    ]
    ok = send_sms_via_bridge(host, int(port), normalized, body, timeout=15.0)
    if ok:
        lines.append(_log_line("in", "+CMGS / OK (modem accepted — check phone)"))
    else:
        lines.append(
            _log_line(
                "err",
                "Could not reach bridge — open Serial-Ethernet Bridge on this port.",
            )
        )
    return ok, "" if ok else "send_failed", lines
