import argparse
import sys
import time


def _require_pyserial():
    try:
        import serial  # type: ignore
    except ImportError:
        print("pyserial is required. Install with: pip install pyserial")
        sys.exit(1)
    return serial


def _read_until(serial_port, predicate, timeout_s: float = 10.0) -> str:
    start = time.time()
    chunks: list[str] = []
    buf = ""
    last_read = time.time()

    while time.time() - start < timeout_s:
        # Read whatever is available
        while getattr(serial_port, "in_waiting", 0) > 0:
            data = serial_port.read(serial_port.in_waiting)
            if not data:
                break
            text = data.decode("utf-8", errors="replace")
            chunks.append(text)
            buf += text
            last_read = time.time()
            if predicate(buf):
                return buf

        # If no new data for a moment, we can break early
        if time.time() - last_read > 0.5 and predicate(buf) is False:
            # Still allow full timeout if nothing ever comes in
            pass

        time.sleep(0.05)

    return buf


def main() -> None:
    ap = argparse.ArgumentParser(description="Send one SMS via SIM800 over a serial COM port (AT commands).")
    ap.add_argument("--port", required=True, help="COM port (e.g. COM7)")
    ap.add_argument("--baud", type=int, default=9600, help="Baud rate (SIM800 often uses 9600)")
    ap.add_argument("--phone", required=True, help="Destination phone number, include country code (e.g. +639xxxxxxxxx)")
    ap.add_argument("--message", required=True, help="SMS text message")
    ap.add_argument("--timeout", type=float, default=15.0, help="Overall timeout in seconds")
    args = ap.parse_args()

    serial = _require_pyserial()

    def normalize_phone(phone: str) -> str:
        phone = (phone or "").strip()
        # Expect international/E.164 for SIM800: +<country><number>
        if phone.startswith("+"):
            return phone
        if phone.startswith("00"):
            return "+" + phone[2:]
        # Philippines common local format: 09XXXXXXXXX -> +63XXXXXXXXX
        if phone.startswith("09"):
            return "+63" + phone[1:]
        if phone.startswith("9"):
            return "+63" + phone
        return phone

    normalized_phone = normalize_phone(args.phone)
    if normalized_phone != args.phone:
        print(f"[TEST] Normalized phone: '{args.phone}' -> '{normalized_phone}'")

    # Note: SIM800 baud/CRLF can vary by wiring. If you don't get responses, change --baud.
    with serial.Serial(args.port, args.baud, timeout=0.2) as ser:
        time.sleep(0.8)

        def send_line(line: str) -> None:
            ser.write((line + "\r").encode("utf-8"))
            ser.flush()

        def read_all_for(t: float = 1.0) -> str:
            end = time.time() + t
            out = ""
            while time.time() < end:
                waiting = getattr(ser, "in_waiting", 0)
                if waiting and waiting > 0:
                    data = ser.read(waiting)
                    out += data.decode("utf-8", errors="replace")
                else:
                    time.sleep(0.05)
            return out

        print("[TEST] Sending AT ...")
        ser.reset_input_buffer()
        send_line("AT")
        resp = _read_until(ser, lambda s: "OK" in s or "ERROR" in s, timeout_s=2.0)
        print(resp.strip())

        # Diagnostics (helps explain why SMS not received even if +CMGS returned OK)
        def diag(cmd: str, label: str, wait_s: float = 2.0) -> None:
            print(f"[DIAG] {label} ({cmd}) ...")
            ser.reset_input_buffer()
            send_line(cmd)
            out = _read_until(ser, lambda s: "OK" in s or "ERROR" in s, timeout_s=wait_s)
            if not out.strip():
                out = read_all_for(1.0)
            print(out.strip())

        def read_all_for(t: float = 1.0) -> str:
            end = time.time() + t
            out = ""
            while time.time() < end:
                waiting = getattr(ser, "in_waiting", 0)
                if waiting and waiting > 0:
                    data = ser.read(waiting)
                    out += data.decode("utf-8", errors="replace")
                else:
                    time.sleep(0.05)
            return out

        diag("AT+CPIN?", "SIM status")
        diag("AT+CREG?", "Network registration")
        diag("AT+CSQ", "Signal quality")
        diag("AT+CSCA?", "SMSC number")

        print("[TEST] Enabling verbose errors (AT+CMEE=2) ...")
        ser.reset_input_buffer()
        send_line("AT+CMEE=2")
        verbose = _read_until(ser, lambda s: "OK" in s or "ERROR" in s, timeout_s=2.0)
        print(verbose.strip())

        print("[TEST] Disabling echo (ATE0) ...")
        send_line("ATE0")
        print(read_all_for(1.0).strip())

        print("[TEST] Setting SMS text mode (AT+CMGF=1) ...")
        send_line("AT+CMGF=1")
        resp = _read_until(ser, lambda s: "OK" in s or "ERROR" in s, timeout_s=3.0)
        print(resp.strip())

        # Some modules benefit from network registration check, but it's not required for AT+CMGS.
        # print("[TEST] Network registration (AT+CREG?) ...")
        # send_line("AT+CREG?")
        # print(read_all_for(1.0).strip())

        print(f"[TEST] Requesting SMS send to {normalized_phone} ...")
        ser.reset_input_buffer()
        send_line(f'AT+CMGS="{normalized_phone}"')

        # Wait for '>' prompt
        prompt = _read_until(ser, lambda s: ">" in s, timeout_s=args.timeout)
        if ">" not in prompt:
            print("[ERROR] Did not receive '>' prompt. Response was:")
            print(prompt.strip())
            return

        print("[TEST] Sending message text + Ctrl+Z ...")
        # Ctrl+Z ends SMS input
        ser.write((args.message + "\x1a").encode("utf-8"))
        ser.flush()

        final = _read_until(
            ser,
            lambda s: "OK" in s or "+CMGS" in s or "ERROR" in s or "+CMS ERROR" in s or ">",
            timeout_s=args.timeout,
        )
        print(final.strip())

        # Wait longer for async delivery status reports (may show up as +CDS)
        print("[TEST] Waiting longer for async reports (+CDS / +CMS ERROR) ...")
        end = time.time() + 30.0
        async_out = ""
        printed = False
        while time.time() < end:
            waiting = getattr(ser, "in_waiting", 0)
            if waiting and waiting > 0:
                data = ser.read(waiting)
                text = data.decode("utf-8", errors="replace")
                async_out += text
                if any(tok in text for tok in ["+CDS", "+CMS", "+CME", "ERROR"]):
                    print(text.strip())
                    printed = True
            else:
                time.sleep(0.1)

        if not printed and async_out.strip():
            print(async_out.strip())

        # Post-check: network/operator + what SMS is stored (if any)
        print("[TEST] Post-check network registration (AT+CREG?) ...")
        ser.reset_input_buffer()
        send_line("AT+CREG?")
        print(_read_until(ser, lambda s: "OK" in s or "ERROR" in s, timeout_s=2.0).strip())

        print("[TEST] Post-check operator (AT+COPS?) ...")
        ser.reset_input_buffer()
        send_line("AT+COPS?")
        print(_read_until(ser, lambda s: "OK" in s or "ERROR" in s, timeout_s=2.0).strip())

        print("[TEST] Stored SMS (AT+CMGL=\"ALL\") ...")
        ser.reset_input_buffer()
        send_line('AT+CMGL="ALL"')
        stored = _read_until(
            ser,
            lambda s: "OK" in s or "ERROR" in s or "+CMGL" in s,
            timeout_s=6.0,
        )
        if stored.strip():
            print(stored.strip())
        else:
            # Some modules take longer; read whatever comes
            maybe = read_all_for(2.0)
            if maybe.strip():
                print(maybe.strip())

        print("[TEST] Stored SMS (AT+CMGL=\"STO UNSENT\") ...")
        ser.reset_input_buffer()
        send_line('AT+CMGL="STO UNSENT"')
        unsent = _read_until(
            ser,
            lambda s: "OK" in s or "ERROR" in s or "+CMGL" in s,
            timeout_s=6.0,
        )
        if unsent.strip():
            print(unsent.strip())
        else:
            maybe = read_all_for(2.0)
            if maybe.strip():
                print(maybe.strip())

        print("[TEST] Stored SMS (AT+CMGL=\"STO SENT\") ...")
        ser.reset_input_buffer()
        send_line('AT+CMGL="STO SENT"')
        sent = _read_until(
            ser,
            lambda s: "OK" in s or "ERROR" in s or "+CMGL" in s,
            timeout_s=6.0,
        )
        if sent.strip():
            print(sent.strip())
        else:
            maybe = read_all_for(2.0)
            if maybe.strip():
                print(maybe.strip())

        print("[DONE] Check if SMS was actually delivered (module may not confirm delivery).")


if __name__ == "__main__":
    main()

