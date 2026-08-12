#!/usr/bin/env python3
"""Deprecated — SMS test UI is integrated into enroll_ui at /sms-test."""
from __future__ import annotations

import os
import sys
import webbrowser

ROOT = __import__("pathlib").Path(__file__).resolve().parent


def main() -> None:
    port = os.environ.get("ENROLL_UI_PORT", "5050")
    url = f"http://127.0.0.1:{port}/sms-test"
    print("SMS Modem Test moved into Enroll UI (production-safe).", flush=True)
    print(f"Open: {url}", flush=True)
    print("Start run_enroll_ui.bat first if Enroll UI is not running.", flush=True)
    try:
        webbrowser.open(url)
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
