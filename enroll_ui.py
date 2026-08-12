#!/usr/bin/env python3
"""Web UI to add and list student enrollments (EPC → student_id, name, grade, photo)."""
from __future__ import annotations

import os
import re
import csv
import io
import sys
import time
import json
import secrets
import hashlib
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, unquote

import yaml
from flask import (
    Flask,
    Response,
    abort,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from werkzeug.utils import secure_filename

from storage import Storage
from sms_modem import endpoints_from_config, run_at_on_tcp, run_sms_on_tcp


def _load_dotenv_from_project() -> None:
    try:
        from dotenv import load_dotenv

        load_dotenv(Path(__file__).resolve().parent / ".env")
    except ImportError:
        pass


_load_dotenv_from_project()

app = Flask(__name__, template_folder="templates")
app.config["TEMPLATES_AUTO_RELOAD"] = True
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0
app.config["MAX_CONTENT_LENGTH"] = 6 * 1024 * 1024  # 6 MB uploads
# Pick up template edits without restarting the process (debug=False still caches by default).
app.config["TEMPLATES_AUTO_RELOAD"] = True
app.permanent_session_lifetime = timedelta(hours=12)


@app.context_processor
def _inject_monitor_flags():
    return {
        "attendance_monitor_protected": bool((os.environ.get("DEV_MONITOR_KEY") or "").strip()),
        "auth_enabled": _auth_enabled(),
        "auth_user": session.get("enroll_ui_user") if _session_logged_in() else None,
    }


_last_epc: str | None = None
_attendance_service = None
_attendance_service_error: str | None = None
_ingest_paused = False
_last_pause_ignore_log = 0.0
_recent_client_taps: list[tuple[float, str]] = []

_sms_test_log: list[dict] = []
_sms_test_log_lock = threading.Lock()

_PHOTO_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif"}

# Machine endpoints used by client_scanner / reader_service (no browser session).
# /photo — display app on client PC fetches enrollment photos from Enroll UI (no login cookie).
_AUTH_PUBLIC_PREFIXES = (
    "/static",
    "/api/pending_scan",
    "/api/last_epc",
    "/photo",
)


def _auth_enabled() -> bool:
    return bool(_enroll_ui_password())


def _enroll_ui_password() -> str:
    return (os.environ.get("ENROLL_UI_PASSWORD") or "").strip()


def _enroll_ui_username() -> str:
    return (os.environ.get("ENROLL_UI_USERNAME") or "admin").strip()


def _flask_secret_key() -> str:
    explicit = (os.environ.get("ENROLL_UI_SECRET_KEY") or "").strip()
    if explicit:
        return explicit
    pwd = _enroll_ui_password()
    if pwd:
        return hashlib.sha256(f"studentdetector-session:{pwd}".encode()).hexdigest()
    return "studentdetector-dev-insecure"


app.secret_key = _flask_secret_key()


def _session_logged_in() -> bool:
    if not _auth_enabled():
        return True
    return bool(session.get("enroll_ui_auth"))


def _auth_public_path(path: str) -> bool:
    p = (path or "").rstrip("/") or "/"
    if p in ("/login", "/logout"):
        return True
    for prefix in _AUTH_PUBLIC_PREFIXES:
        if p == prefix or p.startswith(prefix + "/"):
            return True
    return False


def _wants_json_response() -> bool:
    if request.path.startswith("/api/"):
        return True
    accept = (request.headers.get("Accept") or "").lower()
    return "application/json" in accept and "text/html" not in accept


@app.before_request
def _require_login():
    if not _auth_enabled() or _session_logged_in():
        return None
    path = request.path or ""
    if _auth_public_path(path):
        return None
    if _wants_json_response():
        return jsonify({"ok": False, "error": "login_required"}), 401
    nxt = request.full_path if request.query_string else request.path
    if nxt.startswith("/?"):
        nxt = nxt[2:] or "/"
    return redirect(url_for("login", next=nxt))


def _classify_tap_source(raw_hint: str | None) -> str:
    """Human-readable channel for correlating phantom vs real reads."""
    if not raw_hint or not str(raw_hint).strip():
        return "unknown"
    r = str(raw_hint).lower()
    if "client_scanner" in r:
        return "client_queue"
    if "mock" in r:
        return "mock"
    if r.startswith("<binary") or "binary parse" in r:
        return "serial_binary"
    s = str(raw_hint)
    if s.startswith("<") and s.endswith(">"):
        return "serial_tagged"
    return "serial_text"


def _tap_row_for_monitor(row: dict) -> dict:
    raw = None
    http_client = ""
    http_ua = ""
    event = ""
    pl = row.get("payload") or ""
    j: dict | None = None
    if pl:
        try:
            parsed = json.loads(pl)
            if isinstance(parsed, dict):
                j = parsed
                raw = j.get("raw")
                http_client = (j.get("http_client") or "").strip()
                http_ua = (j.get("http_ua") or "").strip()
                event = (j.get("event") or "").strip().lower()
        except (json.JSONDecodeError, TypeError):
            raw = None
    raw_s = str(raw) if raw is not None else ""
    return {
        "epc": row.get("epc") or "",
        "student_id": row.get("student_id") or "",
        "student_name": row.get("student_name") or "",
        "person_role": (row.get("person_role") or "student").strip().lower(),
        "created_at": row.get("created_at") or "",
        "event": event,
        "raw_line": raw_s[:800],
        "source_channel": _classify_tap_source(raw_s),
        "http_client": http_client[:120],
        "http_ua": http_ua[:200],
    }


def _live_tap_row(row: dict, person_index: dict[str, dict]) -> dict:
    """Tap row for gate live monitor: full name, role, photo URL."""
    tap = _tap_row_for_monitor(row)
    epc = (tap.get("epc") or "").strip().upper()
    person = _person_for_epc(person_index, epc)
    name = (person.get("student_name") or "").strip()
    if not name:
        name = (tap.get("student_name") or "").strip()
    if not name:
        name = (person.get("display_label") or "").strip() or "Unknown card"
    sid = (person.get("student_id") or tap.get("student_id") or "").strip()
    role = (person.get("person_role") or tap.get("person_role") or "student").strip().lower()
    if role not in ("student", "teacher", "staff"):
        role = "student"
    enrolled = epc in person_index and bool(
        (person_index[epc].get("student_name") or "").strip()
        or (person_index[epc].get("student_id") or "").strip()
    )
    photo_url = None
    if person_index.get(epc, {}).get("has_photo"):
        photo_url = url_for("enrollment_photo", epc_raw=epc)
    tap.update(
        {
            "display_name": name,
            "student_id": sid,
            "person_role": role,
            "grade": (person_index.get(epc, {}) or {}).get("grade") or "",
            "enrolled": enrolled,
            "photo_url": photo_url,
        }
    )
    return tap


def _enroll_config_path() -> Path:
    # Same file as reader/client in dev: set ENROLL_UI_CONFIG=config.development.yaml
    raw = (os.environ.get("ENROLL_UI_CONFIG") or "config.yaml").strip()
    return Path(raw) if raw else Path("config.yaml")


def get_storage() -> Storage:
    config_path = _enroll_config_path()
    if not config_path.exists():
        return Storage("data/studentdetector.db")
    with open(config_path, encoding="utf-8") as f:
        config = yaml.safe_load(f) or {}
    return Storage(config.get("database_path", "data/studentdetector.db"))


def _load_enroll_config() -> dict:
    config_path = _enroll_config_path()
    if not config_path.exists():
        return {}
    with open(config_path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _sms_bridge_endpoints() -> list[dict]:
    return endpoints_from_config(_load_enroll_config())


def _parse_sms_endpoint(data: dict) -> tuple[str, int]:
    host = (data.get("host") or "").strip()
    port = int(data.get("port") or 0)
    if not host or port <= 0:
        raise ValueError("host and port required")
    return host, port


def _merge_sms_test_log(lines: list[dict]) -> list[dict]:
    with _sms_test_log_lock:
        _sms_test_log.extend(lines)
        if len(_sms_test_log) > 500:
            del _sms_test_log[: len(_sms_test_log) - 500]
        return list(_sms_test_log)


def _clear_sms_test_log() -> None:
    with _sms_test_log_lock:
        _sms_test_log.clear()


def _portal_people_search_settings() -> tuple[bool, str | None, str | None]:
    """Return (enabled, search_url, api_key) for bcs-edu.com person picker."""
    portal = _load_enroll_config().get("portal_sync") or {}
    if not portal.get("enabled"):
        return False, None, None
    search_url = (portal.get("people_search_url") or "").strip()
    if not search_url:
        pull = (portal.get("enroll_pull_url") or "").strip()
        if pull.endswith("/rfid_enroll_export"):
            search_url = pull[: -len("/rfid_enroll_export")] + "/rfid_people_search"
        elif pull:
            base = pull.rsplit("/", 1)[0]
            search_url = f"{base}/rfid_people_search"
    api_key = (
        (portal.get("api_key") or "").strip()
        or (os.environ.get("PORTAL_SYNC_API_KEY") or "").strip()
        or None
    )
    if not search_url or not api_key:
        return False, None, None
    return True, search_url, api_key


def _portal_enroll_push_url() -> tuple[str | None, str | None]:
    """Return (push_url, api_key) for immediate RFID Enroll write on Hostinger."""
    portal = _load_enroll_config().get("portal_sync") or {}
    if not portal.get("enabled"):
        return None, None
    api_key = (
        (portal.get("api_key") or "").strip()
        or (os.environ.get("PORTAL_SYNC_API_KEY") or "").strip()
        or None
    )
    push_url = (portal.get("enroll_push_url") or "").strip()
    if not push_url:
        for key in ("people_search_url", "enroll_pull_url", "full_sync_url", "url"):
            base = (portal.get(key) or "").strip()
            if not base:
                continue
            if base.endswith("/rfid_people_search"):
                push_url = base[: -len("/rfid_people_search")] + "/rfid_enroll_push"
                break
            if base.endswith("/rfid_enroll_export"):
                push_url = base[: -len("/rfid_enroll_export")] + "/rfid_enroll_push"
                break
            if base.endswith("/rfid_sync"):
                push_url = base[: -len("/rfid_sync")] + "/rfid_enroll_push"
                break
            if base.endswith("/rfid_attendance"):
                push_url = base[: -len("/rfid_attendance")] + "/rfid_enroll_push"
                break
            if "/api/" in base:
                push_url = base.rsplit("/", 1)[0] + "/rfid_enroll_push"
                break
    if not push_url or not api_key:
        return None, None
    return push_url, api_key


def _push_enrollment_to_portal(
    *,
    epc: str,
    student_id: str,
    student_name: str | None,
    contact: str | None,
    grade: str | None,
    person_role: str,
    is_update: bool = False,
) -> dict:
    """
    Push one local assign into Hostinger RFID Enroll (sets rfid_gate_enrollment + Admin rfid_tag).
    Never raises — returns {ok, message, skipped?}.
    """
    push_url, api_key = _portal_enroll_push_url()
    if not push_url or not api_key:
        return {"ok": False, "skipped": True, "message": "portal_enroll_push_not_configured"}
    payload = {
        "epc": epc,
        "student_id": student_id,
        "student_name": student_name or student_id,
        "contact": contact or "",
        "grade": grade or "",
        "person_role": person_role or "student",
        "is_update": bool(is_update),
        "enrollment_source": "windows",
    }
    timeout = float((_load_enroll_config().get("portal_sync") or {}).get("timeout_seconds") or 30)
    try:
        import urllib.error
        import urllib.request

        req = urllib.request.Request(
            push_url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "X-API-Key": api_key,
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
            data = json.loads(body) if body else {}
            ok = bool(data.get("ok"))
            return {
                "ok": ok,
                "message": str(data.get("message") or ("pushed" if ok else "portal_rejected")),
                "http_status": getattr(resp, "status", 200),
            }
    except urllib.error.HTTPError as e:
        try:
            err_body = e.read().decode("utf-8", "replace")
            data = json.loads(err_body) if err_body else {}
            msg = str(data.get("message") or err_body or e.reason)
        except Exception:
            msg = str(e.reason or e)
        return {"ok": False, "message": msg, "http_status": int(getattr(e, "code", 0) or 0)}
    except Exception as e:
        return {"ok": False, "message": str(e)}


def _bulk_mode_enabled() -> bool:
    """True when launched via run_enroll_ui_bulk.bat (port 5052 / ENROLL_UI_BULK_MODE)."""
    if (os.environ.get("ENROLL_UI_BULK_MODE") or "").strip() in ("1", "true", "True", "yes"):
        return True
    try:
        return int(os.environ.get("ENROLL_UI_PORT") or "5050") == 5052
    except ValueError:
        return False


def _attendance_forward_enabled(config: dict) -> bool:
    cscan = config.get("client_scanner") or {}
    return bool(cscan.get("forward_to_attendance", False))


def _note_client_tap_accepted(epc: str, processed) -> None:
    """Log when multiple client_queue taps are accepted within a short window."""
    if processed is False:
        return
    global _recent_client_taps
    now = time.time()
    _recent_client_taps = [(t, e) for t, e in _recent_client_taps if now - t < 15.0]
    _recent_client_taps.append((now, epc))
    if len(_recent_client_taps) >= 3:
        epcs = [e for _, e in _recent_client_taps[-12:]]
        print(
            f"[BURST] server accepted {len(_recent_client_taps)} client tap(s) within 15s "
            f"(debounce may have expired or Enroll UI restarted): {', '.join(epcs)}",
            flush=True,
        )


def _request_client_ip() -> str:
    """Best-effort caller IP (first X-Forwarded-For hop when behind a reverse proxy)."""
    xff = (request.headers.get("X-Forwarded-For") or "").strip()
    if xff:
        part = xff.split(",")[0].strip()
        if part:
            return part
    return (request.remote_addr or "").strip() or "unknown"


def _dev_monitor_allowed() -> bool:
    """
    Dev monitor access: logged-in Enroll UI session, or DEV_MONITOR_KEY query/header.
    Set DEV_MONITOR_KEY=your_secret when not using Enroll UI login.
    """
    if _session_logged_in() and _auth_enabled():
        return True
    key = (os.environ.get("DEV_MONITOR_KEY") or "").strip()
    if not key:
        return not _auth_enabled()
    provided = (request.args.get("key") or request.headers.get("X-Dev-Monitor-Key") or "").strip()
    return provided == key


def _get_attendance_service():
    """
    Optional bridge:
    If enabled, route client scanner queue taps through ReaderService.on_tag_epc()
    so webhook/SMS/display behavior matches run_dev.bat attendance flow.
    """
    global _attendance_service, _attendance_service_error
    if _attendance_service is not None or _attendance_service_error:
        return _attendance_service

    config_path = _enroll_config_path()
    if not config_path.exists():
        return None
    with open(config_path, encoding="utf-8") as f:
        config = yaml.safe_load(f) or {}
    if not _attendance_forward_enabled(config):
        return None
    try:
        from reader_service import ReaderService

        _attendance_service = ReaderService(config, config_path=str(config_path))
        print("[CLIENT_SCAN] attendance forwarding enabled via ReaderService.on_tag_epc()", flush=True)
    except Exception as e:
        _attendance_service_error = str(e)
        print(f"[WARN] attendance forward init failed: {e}", flush=True)
        _attendance_service = None
    return _attendance_service


def _save_enrollment_photo(storage: Storage, epc: str, file_storage) -> str:
    """Save upload under data/enrollment_photos/. Returns relative path from data/ directory."""
    if not file_storage or not file_storage.filename:
        raise ValueError("No photo file")
    ext = Path(secure_filename(file_storage.filename)).suffix.lower()
    if ext not in _PHOTO_EXT:
        raise ValueError("Photo must be .jpg, .jpeg, .png, .webp, or .gif")
    epc_clean = epc.strip().upper()
    if not re.fullmatch(r"[0-9A-F]+", epc_clean):
        raise ValueError("Invalid EPC before saving photo")
    base = storage.db_path.resolve().parent
    dir_p = base / "enrollment_photos"
    dir_p.mkdir(parents=True, exist_ok=True)
    dest = dir_p / f"{epc_clean}{ext}"
    file_storage.save(dest)
    return f"enrollment_photos/{epc_clean}{ext}"


def _ext_from_photo_response(url: str, content_type: str, content: bytes) -> str:
    """Pick a safe image extension from URL / Content-Type / magic bytes."""
    ct = (content_type or "").split(";")[0].strip().lower()
    by_ct = {
        "image/jpeg": ".jpg",
        "image/jpg": ".jpg",
        "image/png": ".png",
        "image/webp": ".webp",
        "image/gif": ".gif",
    }
    if ct in by_ct:
        return by_ct[ct]
    path = url.split("?", 1)[0]
    ext = Path(path).suffix.lower()
    if ext in _PHOTO_EXT:
        return ext
    if content.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if content.startswith(b"GIF87a") or content.startswith(b"GIF89a"):
        return ".gif"
    if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return ".webp"
    return ".jpg"


def _portal_lookup_photo_url(student_id: str, person_role: str = "student") -> str | None:
    """Ask Hostinger people-search for this student's photo_url (if any)."""
    sid = (student_id or "").strip()
    if not sid:
        return None
    enabled, search_url, api_key = _portal_people_search_settings()
    if not enabled or not search_url or not api_key:
        return None
    role = (person_role or "student").strip().lower()
    if role not in ("student", "teacher", "staff"):
        role = "student"
    try:
        import httpx
    except ImportError:
        return None
    try:
        r = httpx.get(
            search_url,
            params={"role": role, "q": sid, "limit": 10},
            headers={"X-API-Key": api_key},
            timeout=20.0,
        )
        if r.status_code != 200:
            return None
        data = r.json()
        if not isinstance(data, dict):
            return None
        for item in data.get("results") or []:
            person = (item or {}).get("person") if isinstance(item, dict) else None
            if not isinstance(person, dict):
                continue
            if str(person.get("id") or "").strip() != sid:
                continue
            url = (person.get("photo_url") or "").strip()
            if url:
                return url
        return None
    except Exception as e:
        print(f"[PHOTO] portal lookup failed for {sid}: {e}", file=sys.stderr)
        return None


def _download_enrollment_photo_from_url(storage: Storage, epc: str, photo_url: str) -> str | None:
    """Download portal student/teacher photo into data/enrollment_photos/. Returns rel path or None."""
    url = (photo_url or "").strip()
    if not url:
        return None
    if not (url.startswith("https://") or url.startswith("http://")):
        return None
    # Only allow school portal hosts (avoid SSRF to arbitrary URLs).
    allowed_hosts = {
        "bcs-edu.com",
        "www.bcs-edu.com",
        "bcs-edu.online",
        "www.bcs-edu.online",
    }
    try:
        from urllib.parse import urlparse

        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return None
    if host not in allowed_hosts:
        print(f"[PHOTO] refused download from host={host!r}", file=sys.stderr)
        return None
    epc_clean = epc.strip().upper()
    if not re.fullmatch(r"[0-9A-F]+", epc_clean):
        return None
    try:
        import httpx
    except ImportError:
        print("[PHOTO] httpx not installed; cannot download portal photo", file=sys.stderr)
        return None
    try:
        r = httpx.get(url, timeout=25.0, follow_redirects=True)
        if r.status_code != 200 or not r.content:
            print(
                f"[PHOTO] download failed HTTP {r.status_code} for {url}",
                file=sys.stderr,
            )
            return None
        content = bytes(r.content)
        if len(content) < 64 or len(content) > 8 * 1024 * 1024:
            print(f"[PHOTO] unexpected size {len(content)} for {url}", file=sys.stderr)
            return None
        ext = _ext_from_photo_response(url, r.headers.get("content-type") or "", content)
        base = storage.db_path.resolve().parent
        dir_p = base / "enrollment_photos"
        dir_p.mkdir(parents=True, exist_ok=True)
        # Remove any previous extension for this EPC
        for old in dir_p.glob(f"{epc_clean}.*"):
            try:
                old.unlink()
            except OSError:
                pass
        dest = dir_p / f"{epc_clean}{ext}"
        dest.write_bytes(content)
        print(f"[PHOTO] saved portal photo -> {dest.name}", flush=True)
        return f"enrollment_photos/{epc_clean}{ext}"
    except Exception as e:
        print(f"[PHOTO] download error: {e}", file=sys.stderr)
        return None


def _list_query_from_request() -> dict:
    """Preserve directory filters when linking to edit / cancel."""
    d: dict = {}
    tab = (request.args.get("tab") or "").strip().lower()
    if tab in ("enroll", "directory"):
        d["tab"] = tab
    q = (request.args.get("q") or "").strip()
    if q:
        d["q"] = q
    if request.args.get("page"):
        d["page"] = request.args.get("page")
    if request.args.get("per_page"):
        d["per_page"] = request.args.get("per_page")
    return d


def _parse_directory_params() -> tuple[str, int, int]:
    q = (request.args.get("q") or "").strip()
    try:
        page = max(1, int(request.args.get("page") or 1))
    except ValueError:
        page = 1
    try:
        per_page = int(request.args.get("per_page") or 50)
    except ValueError:
        per_page = 50
    per_page = max(10, min(per_page, 200))
    return q, page, per_page


def _parse_active_tab(default: str = "enroll") -> str:
    tab = (request.args.get("tab") or "").strip().lower()
    if tab in ("enroll", "directory"):
        return tab
    return default


def _monitor_display_label(name: str, student_id: str, epc: str, tag_label: str = "") -> str:
    name = (name or "").strip()
    student_id = (student_id or "").strip()
    if name and student_id:
        return f"{name} ({student_id})"
    if name:
        return name
    if student_id:
        return student_id
    if tag_label:
        return tag_label
    tail = (epc or "").strip().upper()
    if len(tail) > 10:
        return f"Unknown tag …{tail[-8:]}"
    return tail or "Unknown tag"


def _build_monitor_person_index(storage: Storage) -> dict[str, dict]:
    index: dict[str, dict] = {}
    for row in storage.list_enrollments(limit=5000, offset=0):
        epc = (row.get("epc") or "").strip().upper()
        if not epc:
            continue
        name = (row.get("student_name") or "").strip()
        sid = (row.get("student_id") or "").strip()
        index[epc] = {
            "student_id": sid,
            "student_name": name,
            "person_role": row.get("person_role") or "student",
            "grade": (row.get("grade") or "").strip(),
            "has_photo": bool((row.get("photo_path") or "").strip()),
            "display_label": _monitor_display_label(name, sid, epc),
        }
    for pc in storage.list_pending_cards(include_assigned=True, limit=2000):
        epc = (pc.get("epc") or "").strip().upper()
        if not epc or epc in index:
            continue
        tag = (pc.get("tag_label") or "").strip()
        sid = (pc.get("assigned_student_id") or "").strip()
        index[epc] = {
            "student_id": sid,
            "student_name": "",
            "person_role": "student",
            "display_label": _monitor_display_label("", sid, epc, tag_label=tag),
        }
    return index


def _person_for_epc(index: dict[str, dict], epc: str) -> dict:
    epc_u = (epc or "").strip().upper()
    if epc_u in index:
        return dict(index[epc_u])
    return {
        "student_id": "",
        "student_name": "",
        "person_role": "student",
        "display_label": _monitor_display_label("", "", epc_u),
    }


def _previous_use_label(item: dict) -> str:
    """Human label for a tag that was previously assigned."""
    sid = (item.get("previous_student_id") or "").strip()
    sname = (item.get("previous_student_name") or "").strip()
    if sname and sid:
        return f"{sname} ({sid})"
    return sname or sid


def _format_export_timestamp(iso: str) -> str:
    if not iso or not str(iso).strip():
        return ""
    try:
        dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone()
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return str(iso)


def _queued_at(row: dict) -> str:
    """First time this EPC entered the queue (wave order; ignores re-scans)."""
    return (row.get("created_at") or "").strip()


def _queue_position_label(ts: str, first_ts: str, last_ts: str) -> str:
    """First/last by created_at among the exported set."""
    if not ts:
        return ""
    if first_ts and last_ts and ts == first_ts and ts == last_ts:
        return "FIRST AND LAST QUEUED (by first-time date)"
    parts: list[str] = []
    if first_ts and ts == first_ts:
        parts.append("FIRST QUEUED (by first-time date)")
    if last_ts and ts == last_ts:
        parts.append("LAST QUEUED (by first-time date)")
    return " / ".join(parts)


def _enrich_pending_cards(storage: Storage, items: list[dict]) -> list[dict]:
    """Attach enrollment fields so assigned queue rows support edit/delete in the UI."""
    out: list[dict] = []
    for item in items:
        row = dict(item)
        enr = storage.get_enrollment(row.get("epc") or "")
        if enr:
            row["enrollment"] = {
                "student_id": enr["student_id"] or "",
                "student_name": enr["student_name"] or "",
                "grade": enr["grade"] or "",
                "contact": enr["contact"] or "",
                "person_role": enr.get("person_role") or "student",
                "has_photo": bool(enr.get("photo_path")),
            }
            row["status"] = "assigned"
            row["assigned_student_id"] = enr["student_id"] or row.get("assigned_student_id") or ""
        else:
            row["enrollment"] = None
            if (row.get("status") or "").lower() == "assigned":
                row["status"] = "pending"
                row["assigned_student_id"] = ""
        prev = _previous_use_label(row)
        row["previous_use_label"] = prev
        row["previously_used"] = bool(prev) and (row.get("status") or "pending").lower() == "pending"
        out.append(row)
    return out


def _redirect_index_with_form_state(message: str):
    args: dict[str, str] = {"message": message}
    tab = (request.form.get("return_tab") or "").strip().lower()
    if tab in ("enroll", "directory"):
        args["tab"] = tab
    q = (request.form.get("return_q") or "").strip()
    if q:
        args["q"] = q
    try:
        page = int(request.form.get("return_page") or 1)
        if page > 0:
            args["page"] = str(page)
    except ValueError:
        pass
    try:
        per_page = int(request.form.get("return_per_page") or 50)
        if 10 <= per_page <= 200:
            args["per_page"] = str(per_page)
    except ValueError:
        pass
    return redirect(url_for("index", **args))


@app.route("/login", methods=["GET", "POST"])
def login():
    if not _auth_enabled():
        return redirect(url_for("index"))
    if _session_logged_in():
        return redirect(url_for("index"))

    error = None
    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        expected_user = _enroll_ui_username()
        expected_pass = _enroll_ui_password()
        if secrets.compare_digest(username, expected_user) and secrets.compare_digest(
            password, expected_pass
        ):
            session.permanent = True
            session["enroll_ui_auth"] = True
            session["enroll_ui_user"] = username
            print(
                f"[AUTH] Login OK user={username} from {_request_client_ip()}",
                flush=True,
            )
            nxt = (request.form.get("next") or request.args.get("next") or "").strip()
            if not nxt or not nxt.startswith("/") or nxt.startswith("//"):
                nxt = url_for("index")
            return redirect(nxt)
        error = "Invalid username or password."
        print(
            f"[AUTH] Login FAILED user={username or '?'} from {_request_client_ip()}",
            flush=True,
        )

    nxt = (request.args.get("next") or "").strip()
    return render_template("login.html", error=error, next=nxt)


@app.route("/logout", methods=["GET", "POST"])
def logout():
    user = session.get("enroll_ui_user") or "?"
    session.pop("enroll_ui_auth", None)
    session.pop("enroll_ui_user", None)
    if _auth_enabled():
        print(f"[AUTH] Logout user={user} from {_request_client_ip()}", flush=True)
    return redirect(url_for("login"))


def _render_enroll_page(
    *,
    enrollments,
    pending_cards,
    message,
    prefill,
    editing: bool,
    pagination: dict,
    list_query: dict,
    cancel_list_url: str,
    edit_entry_url,
    active_tab: str,
    enroll_tab_url: str,
    directory_tab_url: str,
):
    portal_people_enabled, _, _ = _portal_people_search_settings()
    return render_template(
        "enroll_index.html",
        enrollments=enrollments,
        pending_cards=pending_cards,
        message=message,
        prefill=prefill,
        editing=editing,
        pagination=pagination,
        list_query=list_query,
        cancel_list_url=cancel_list_url,
        edit_entry_url=edit_entry_url,
        active_tab=active_tab,
        enroll_tab_url=enroll_tab_url,
        directory_tab_url=directory_tab_url,
        portal_people_enabled=portal_people_enabled,
    )


@app.route("/")
def index():
    storage = get_storage()
    active_tab = _parse_active_tab(default="enroll")
    q, page, per_page = _parse_directory_params()
    total = storage.count_enrollments(q or None)
    total_pages = max(1, (total + per_page - 1) // per_page) if total else 1
    if page > total_pages:
        page = total_pages
    offset = (page - 1) * per_page
    enrollments = storage.list_enrollments(
        limit=per_page,
        offset=offset,
        search=q or None,
    )
    pending_cards = _enrich_pending_cards(
        storage, storage.list_pending_cards(include_assigned=True, limit=2000)
    )
    msg = request.args.get("message")
    message = None
    if msg:
        text = unquote(msg)
        message = {"type": "error" if text.startswith("Error:") else "success", "text": text}

    list_query = _list_query_from_request()
    cancel_list_url = url_for("index", **list_query)
    enroll_tab_url = url_for("index", **{**list_query, "tab": "enroll"})
    directory_tab_url = url_for("index", **{**list_query, "tab": "directory"})

    def edit_entry_url(epc: str) -> str:
        return url_for("edit_entry", epc=epc, **list_query)

    prev_url = url_for("index", **{**list_query, "page": page - 1}) if page > 1 else None
    next_url = url_for("index", **{**list_query, "page": page + 1}) if page < total_pages else None

    pagination = {
        "q": q,
        "page": page,
        "per_page": per_page,
        "total": total,
        "total_pages": total_pages,
        "prev_url": prev_url,
        "next_url": next_url,
    }

    return _render_enroll_page(
        enrollments=enrollments,
        pending_cards=pending_cards,
        message=message,
        prefill=None,
        editing=False,
        pagination=pagination,
        list_query=list_query,
        cancel_list_url=cancel_list_url,
        edit_entry_url=edit_entry_url,
        active_tab=active_tab,
        enroll_tab_url=enroll_tab_url,
        directory_tab_url=directory_tab_url,
    )


@app.route("/edit/<path:epc>")
def edit_entry(epc):
    epc_clean = _normalize_epc(epc)
    if not epc_clean:
        return redirect(url_for("index", message="Error: Invalid EPC."))
    storage = get_storage()
    row = storage.get_enrollment(epc_clean)
    if not row:
        return redirect(url_for("index", message="Error: No enrollment found for that EPC."))
    q, page, per_page = _parse_directory_params()
    total = storage.count_enrollments(q or None)
    total_pages = max(1, (total + per_page - 1) // per_page) if total else 1
    if page > total_pages:
        page = total_pages
    offset = (page - 1) * per_page
    enrollments = storage.list_enrollments(
        limit=per_page,
        offset=offset,
        search=q or None,
    )
    pending_cards = _enrich_pending_cards(
        storage, storage.list_pending_cards(include_assigned=True, limit=2000)
    )
    prefill = {
        "epc": row["epc"],
        "student_id": row["student_id"] or "",
        "student_name": row["student_name"] or "",
        "grade": row["grade"] or "",
        "contact": row["contact"] or "",
        "has_photo": bool(row.get("photo_path")),
        "person_role": row.get("person_role") or "student",
    }
    list_query = _list_query_from_request()
    cancel_list_url = url_for("index", **list_query)
    enroll_tab_url = url_for("index", **{**list_query, "tab": "enroll"})
    directory_tab_url = url_for("index", **{**list_query, "tab": "directory"})

    def edit_entry_url(target_epc: str) -> str:
        return url_for("edit_entry", epc=target_epc, **list_query)

    prev_url = url_for("index", **{**list_query, "page": page - 1}) if page > 1 else None
    next_url = url_for("index", **{**list_query, "page": page + 1}) if page < total_pages else None
    pagination = {
        "q": q,
        "page": page,
        "per_page": per_page,
        "total": total,
        "total_pages": total_pages,
        "prev_url": prev_url,
        "next_url": next_url,
    }
    return _render_enroll_page(
        enrollments=enrollments,
        pending_cards=pending_cards,
        message=None,
        prefill=prefill,
        editing=True,
        pagination=pagination,
        list_query=list_query,
        cancel_list_url=cancel_list_url,
        edit_entry_url=edit_entry_url,
        active_tab="enroll",
        enroll_tab_url=enroll_tab_url,
        directory_tab_url=directory_tab_url,
    )


def _normalize_epc(raw: str) -> str:
    s = unquote(raw).strip().upper()
    return re.sub(r"[^0-9A-Fa-f]", "", s)


@app.route("/enroll", methods=["POST"])
def enroll():
    storage = get_storage()
    original_epc = _normalize_epc(request.form.get("epc") or "")
    new_epc = _normalize_epc(request.form.get("new_epc") or "")
    student_id = (request.form.get("student_id") or "").strip()
    student_name = (request.form.get("student_name") or "").strip() or None
    contact = (request.form.get("contact") or "").strip() or None
    grade = (request.form.get("grade") or "").strip() or None
    person_role = (request.form.get("person_role") or "student").strip().lower()
    if person_role not in ("student", "teacher", "staff"):
        person_role = "student"
    if not original_epc or not student_id:
        return _redirect_index_with_form_state("EPC and ID are required.")

    replacing_tag = bool(new_epc and new_epc != original_epc)
    old_card_lost = (request.form.get("old_card_disposition") or "reuse").strip().lower() == "lost"
    if replacing_tag and storage.get_enrollment(original_epc) is None:
        return _redirect_index_with_form_state(
            f"Error: No enrollment found for EPC {original_epc}."
        )

    epc = new_epc if replacing_tag else original_epc
    existed = storage.get_enrollment(original_epc) is not None
    clear_photo = request.form.get("clear_photo") == "1"
    rel_photo: str | None = None
    file = request.files.get("photo")

    try:
        if replacing_tag:
            storage.reassign_enrollment_epc(
                original_epc, new_epc, old_card_lost=old_card_lost
            )
        if clear_photo:
            storage.clear_enrollment_photo(epc)
            rel_photo = None
        elif file and file.filename:
            rel_photo = _save_enrollment_photo(storage, epc, file)
        else:
            existing = storage.get_enrollment(epc)
            if existing and existing.get("photo_path"):
                rel_photo = existing["photo_path"]
    except ValueError as e:
        return _redirect_index_with_form_state(f"Error: {e}")

    try:
        storage.enroll(
            epc,
            student_id,
            student_name,
            contact=contact,
            grade=grade,
            photo_path=rel_photo,
            person_role=person_role,
        )
        storage.mark_pending_assigned(epc, student_id)
        if replacing_tag:
            msg = f"Replaced tag for {student_id}" + (
                f" ({student_name})" if student_name else ""
            )
            msg += f" — new EPC {new_epc}"
            if old_card_lost:
                msg += "; old tag blocked (lost/stolen)"
            else:
                msg += "; old tag returned to queue for reuse"
        elif existed:
            msg = f"Updated {student_id}" + (f" ({student_name})" if student_name else "")
        else:
            msg = f"Enrolled {student_id}" + (f" ({student_name})" if student_name else "")
        return _redirect_index_with_form_state(msg)
    except Exception as e:
        return _redirect_index_with_form_state(f"Error: {e}")


@app.route("/photo/<path:epc_raw>")
def enrollment_photo(epc_raw):
    epc = unquote(epc_raw).strip().upper()
    epc = re.sub(r"[^0-9A-Fa-f]", "", epc)
    if not epc:
        abort(404)
    storage = get_storage()
    row = storage.get_enrollment(epc)
    if not row or not (row.get("photo_path") or "").strip():
        abort(404)
    rel = row["photo_path"].strip().replace("\\", "/")
    base = storage.db_path.resolve().parent
    path = (base / rel).resolve()
    root = base.resolve()
    if not str(path).startswith(str(root)) or not path.is_file():
        abort(404)
    resp = send_file(path)
    resp.headers["Cache-Control"] = "no-store, max-age=0"
    return resp


@app.route("/api/portal_people_search", methods=["GET"])
def api_portal_people_search():
    """Proxy bcs-edu.com Students/Teachers search for the enroll form person picker."""
    enabled, search_url, api_key = _portal_people_search_settings()
    if not enabled or not search_url or not api_key:
        return jsonify({"ok": False, "message": "Portal people search not configured.", "results": []}), 503
    role = (request.args.get("role") or "student").strip().lower()
    if role not in ("student", "teacher", "staff"):
        role = "student"
    q = (request.args.get("q") or request.args.get("term") or "").strip()
    grade = (request.args.get("grade") or "").strip()
    params: dict = {
        "role": role,
        "q": q,
        "page": request.args.get("page") or 1,
    }
    if grade:
        params["grade"] = grade
    class_id = (request.args.get("class_id") or "").strip()
    if class_id:
        params["class_id"] = class_id
    academic_year = (request.args.get("academic_year") or request.args.get("year") or "").strip()
    if academic_year:
        params["academic_year"] = academic_year
    limit_raw = (request.args.get("limit") or "").strip()
    if limit_raw:
        params["limit"] = limit_raw
    if str(request.args.get("unassigned_only") or "").strip() in ("1", "true", "True", "yes"):
        params["unassigned_only"] = "1"
    if str(request.args.get("list_grades") or "").strip() in ("1", "true", "True", "yes"):
        params["list_grades"] = "1"
    if str(request.args.get("list_classes") or "").strip() in ("1", "true", "True", "yes"):
        params["list_classes"] = "1"
    try:
        import httpx
    except ImportError:
        return jsonify({"ok": False, "message": "httpx not installed.", "results": []}), 500
    try:
        r = httpx.get(
            search_url,
            params=params,
            headers={"X-API-Key": api_key},
            timeout=30.0,
        )
        if r.status_code != 200:
            body_hint = ""
            try:
                body_hint = (r.text or "")[:200]
            except Exception:
                pass
            return jsonify(
                {
                    "ok": False,
                    "message": f"Portal search failed ({r.status_code})."
                    + (f" {body_hint}" if body_hint else ""),
                    "results": [],
                }
            ), 502
        data = None
        try:
            data = r.json()
        except Exception:
            # Hostinger sometimes prepends PHP warning HTML before JSON
            text = r.text or ""
            start = text.find("{")
            end = text.rfind("}")
            if start >= 0 and end > start:
                try:
                    data = json.loads(text[start : end + 1])
                except Exception:
                    data = None
        if not isinstance(data, dict):
            return jsonify({"ok": False, "message": "Invalid portal response.", "results": []}), 502
        return jsonify(data)
    except Exception as e:
        return jsonify({"ok": False, "message": str(e), "results": []}), 502


@app.route("/api/last_epc", methods=["GET"])
def api_last_epc_get():
    global _last_epc
    return jsonify({"epc": _last_epc})


@app.route("/api/last_epc", methods=["POST"])
def api_last_epc_post():
    global _last_epc
    try:
        data = request.get_json() or {}
        _last_epc = (data.get("epc") or "").strip().upper() or None
        return jsonify({"ok": True, "epc": _last_epc})
    except Exception:
        return jsonify({"ok": False}), 400


@app.route("/api/pending_scan", methods=["GET", "POST"])
def api_pending_scan():
    # GET: lets you sanity-check the URL in a browser (POST is what client_scanner uses).
    if request.method == "GET":
        return jsonify(
            {
                "ok": True,
                "endpoint": "/api/pending_scan",
                "hint": "Queue scans with POST and JSON body: {\"epc\": \"YOUR_EPC_HEX\"}. "
                "Opening this page in a browser only checks that the server is running.",
            }
        )

    storage = get_storage()
    try:
        global _ingest_paused, _last_epc
        data = request.get_json() or {}
        epc = _normalize_epc(data.get("epc") or "")
        if not epc:
            return jsonify({"ok": False, "error": "invalid_epc"}), 400
        if _ingest_paused:
            global _last_pause_ignore_log
            now = time.time()
            if now - _last_pause_ignore_log >= 10.0:
                _last_pause_ignore_log = now
                print(
                    f"[INGEST] Scans PAUSED — tag ignored epc={epc} from {_request_client_ip()}",
                    flush=True,
                )
            return jsonify(
                {
                    "ok": True,
                    "paused": True,
                    "epc": epc,
                    "note": "Ingestion is paused. Tag was ignored.",
                }
            )
        if storage.is_epc_revoked(epc):
            print(
                f"[CLIENT_SCAN] revoked epc={epc} from {_request_client_ip()} — not queued",
                flush=True,
            )
            return jsonify(
                {
                    "ok": True,
                    "revoked": True,
                    "epc": epc,
                    "note": "This tag was reported lost/stolen and is blocked.",
                }
            )
        item = None
        forwarded = False
        processed = None
        forward_error = None
        svc = _get_attendance_service()
        if svc is not None:
            try:
                print(
                    f"[CLIENT_SCAN] forward epc={epc} from {_request_client_ip()}",
                    flush=True,
                )
                processed = svc.on_tag_epc(
                    epc,
                    raw_line="<client_scanner>",
                    tap_meta={
                        "http_client": _request_client_ip(),
                        "http_ua": (request.headers.get("User-Agent") or "")[:240],
                    },
                )
                _note_client_tap_accepted(epc, processed)
                if processed is False:
                    debounce_ms = int(getattr(svc, "debounce_ms", 0) or 0)
                    print(
                        f"[CLIENT_SCAN] debounced epc={epc} (server debounce_ms={debounce_ms})",
                        flush=True,
                    )
                forwarded = True
                # False = server debounced this EPC (no tap log / SMS / webhook); do not queue pending.
                if processed is not False:
                    item = storage.add_pending_card(epc)
            except Exception as e:
                forward_error = str(e)
                print(f"[WARN] attendance forward failed for {epc}: {e}", flush=True)
                item = storage.add_pending_card(epc)
        else:
            item = storage.add_pending_card(epc)
        # Always remember last EPC so /test UI can verify enrolled cards.
        _last_epc = epc
        return jsonify(
            {
                "ok": True,
                "paused": False,
                "item": item,
                "attendance_forwarded": forwarded,
                "attendance_processed": processed,
                "attendance_error": forward_error,
            }
        )
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/pending_cards", methods=["GET"])
def api_pending_cards_get():
    storage = get_storage()
    include_assigned = str(request.args.get("include_assigned", "1")).strip() not in ("0", "false", "False")
    items = _enrich_pending_cards(
        storage, storage.list_pending_cards(include_assigned=include_assigned, limit=2000)
    )
    return jsonify({"ok": True, "items": items})


@app.route("/api/pending_cards/export", methods=["GET"])
def api_pending_cards_export():
    """CSV for Excel: sorted by first queued (created_at), not re-scan time."""
    storage = get_storage()
    status = (request.args.get("status") or "pending").strip().lower()
    items = _enrich_pending_cards(
        storage, storage.list_pending_cards(include_assigned=True, limit=10000)
    )
    if status == "pending":
        items = [x for x in items if (x.get("status") or "").lower() == "pending"]
    elif status == "assigned":
        items = [x for x in items if (x.get("status") or "").lower() == "assigned"]

    items.sort(key=lambda x: (_queued_at(x), x.get("epc") or ""), reverse=True)
    times = [_queued_at(x) for x in items if _queued_at(x)]
    first_ts = min(times) if times else ""
    last_ts = max(times) if times else ""

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "Queue order (newest first)",
            "Queue position",
            "Tag label",
            "EPC",
            "Status",
            "First queued at",
            "Last scanned at (re-taps only)",
            "Previously assigned to",
            "Assigned ID",
            "Assigned name",
        ]
    )
    for i, row in enumerate(items):
        enr = row.get("enrollment") or {}
        q_at = _queued_at(row)
        writer.writerow(
            [
                i + 1,
                _queue_position_label(q_at, first_ts, last_ts),
                row.get("tag_label") or "",
                row.get("epc") or "",
                (row.get("status") or "").lower(),
                _format_export_timestamp(q_at),
                _format_export_timestamp(row.get("last_scanned_at") or q_at),
                _previous_use_label(row),
                (enr.get("student_id") or row.get("assigned_student_id") or ""),
                enr.get("student_name") or "",
            ]
        )

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    fname = f"tag_queue_{status}_{stamp}.csv"
    payload = "\ufeff" + buf.getvalue()
    return Response(
        payload.encode("utf-8"),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@app.route("/api/enrollment/delete", methods=["POST"])
def api_enrollment_delete():
    storage = get_storage()
    try:
        data = request.get_json() or {}
        epc = _normalize_epc(data.get("epc") or "")
        if not epc:
            return jsonify({"ok": False, "error": "invalid_epc"}), 400
        enr = storage.get_enrollment(epc)
        deleted = storage.delete_enrollment(epc)
        if deleted:
            storage.reset_pending_card(
                epc,
                previous_student_id=(enr or {}).get("student_id"),
                previous_student_name=(enr or {}).get("student_name"),
            )
        return jsonify({"ok": bool(deleted)})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/pending_cards/delete", methods=["POST"])
def api_pending_cards_delete():
    storage = get_storage()
    try:
        data = request.get_json() or {}
        epc = _normalize_epc(data.get("epc") or "")
        if not epc:
            return jsonify({"ok": False, "error": "invalid_epc"}), 400
        deleted = storage.delete_pending_card(epc)
        return jsonify({"ok": bool(deleted)})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/pending_cards/clear", methods=["POST"])
def api_pending_cards_clear():
    storage = get_storage()
    try:
        data = request.get_json(silent=True) or {}
        include_assigned = bool(data.get("include_assigned", False))
        cleared = storage.clear_pending_cards(include_assigned=include_assigned)
        return jsonify({"ok": True, "cleared": int(cleared), "include_assigned": include_assigned})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/bulk", methods=["GET"])
def bulk_enroll_page():
    """Desk bulk enroll: capture class tags, then assign from Hostinger roster."""
    portal_people_enabled, _, _ = _portal_people_search_settings()
    cfg = _load_enroll_config()
    forward_on = _attendance_forward_enabled(cfg)
    return render_template(
        "bulk_enroll.html",
        portal_people_enabled=portal_people_enabled,
        bulk_mode=_bulk_mode_enabled(),
        attendance_forward_enabled=forward_on,
        classic_enroll_url=url_for("index", tab="enroll"),
        enroll_test_url=url_for("enroll_test_page"),
    )


@app.route("/test", methods=["GET"])
def enroll_test_page():
    """Wave enrolled cards on the desk Ethernet scanner — verify name / photo (no SMS)."""
    port = int(os.environ.get("ENROLL_UI_PORT", "5050"))
    return render_template(
        "enroll_test.html",
        classic_enroll_url=url_for("index", tab="enroll"),
        port=port,
    )


@app.route("/sms-test", methods=["GET"])
def sms_test_page():
    """Manual GSM / SMS test — short-lived bridge connections (safe while gate is running)."""
    return render_template(
        "sms_test.html",
        classic_enroll_url=url_for("index", tab="enroll"),
        production_safe=True,
    )


@app.route("/day-control", methods=["GET"])
def day_control_page():
    """Daily IN/OUT control: Allow OUT per class + short double-scan presets."""
    cfg = _load_enroll_config()
    flow = (cfg.get("attendance_flow") or "toggle").strip().lower()
    try:
        initial_state = _day_control_state()
    except Exception as e:
        print(f"[DAY] initial state failed: {e}", flush=True)
        initial_state = {
            "ok": False,
            "error": str(e),
            "attendance_flow": flow,
            "classes": [],
            "students_can_out": False,
            "staff_can_out": False,
            "early_out": [],
            "staff": [],
            "portal_message": f"Could not load classes: {e}",
        }
    flash_message = session.pop("day_control_flash", None)
    resp = make_response(
        render_template(
            "day_control.html",
            classic_enroll_url=url_for("index", tab="enroll"),
            gate_monitor_url=url_for("dev_monitor_page"),
            attendance_flow=flow,
            debounce_ms=int(cfg.get("debounce_ms") or 5000),
            initial_state=initial_state,
            flash_message=flash_message,
        )
    )
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


_DEBOUNCE_PRESETS_MS = {
    "5s": 5_000,
    "15s": 15_000,
    "30s": 30_000,
    "1m": 60_000,
    "5m": 300_000,
}


def _day_control_class_row(
    *,
    class_id: str,
    name: str,
    code: str,
    label: str,
    enrolled: int,
    portal_students: int,
    day_counts: dict,
    unlocks: dict,
    source: str = "",
) -> dict:
    cid = str(class_id or "").strip()
    counts = day_counts.get(cid) or {}
    u = unlocks.get(cid) or {}
    row = {
        "class_id": cid,
        "name": name or "",
        "code": code or "",
        "label": label or name or code or cid,
        "portal_students": int(portal_students or 0),
        "enrolled": int(enrolled or 0),
        "in_today": int(counts.get("in") or 0),
        "out_today": int(counts.get("out") or 0),
        "can_out": cid in unlocks,
        "unlocked_at": u.get("unlocked_at") or "",
    }
    if source:
        row["source"] = source
    return row


def _day_control_state() -> dict:
    """Build Day Control JSON from local SQLite only (no Hostinger HTTP)."""
    storage = get_storage()
    cfg = _load_enroll_config()
    svc = _attendance_service  # already-started instance only — never init here (can block)
    flow = (cfg.get("attendance_flow") or "toggle").strip().lower()
    if svc is not None:
        flow = getattr(svc, "_attendance_flow", flow) or flow
        debounce_ms = int(getattr(svc, "debounce_ms", 0) or cfg.get("debounce_ms") or 5000)
        paused = bool(svc.is_ingest_paused()) if hasattr(svc, "is_ingest_paused") else False
    else:
        debounce_ms = int(cfg.get("debounce_ms") or 5000)
        paused = bool(_ingest_paused)

    today = datetime.now().date().isoformat()
    enrolled_by_class = storage.count_enrollments_by_class()
    day_counts = storage.count_day_events_by_class(today)
    unlocks = {u["class_id"]: u for u in storage.list_class_out_unlocks()}

    classes_by_id: dict[str, dict] = {}
    for loc in storage.list_local_classes():
        cid = loc["class_id"]
        classes_by_id[cid] = _day_control_class_row(
            class_id=cid,
            name=loc.get("name") or "",
            code=loc.get("code") or "",
            label=loc.get("label") or cid,
            enrolled=int(loc.get("enrolled") or 0),
            portal_students=0,
            day_counts=day_counts,
            unlocks=unlocks,
            source="local",
        )

    portal_ok = True
    portal_msg = "Classes from local RFID enrollments."

    for cid, u in unlocks.items():
        if cid in classes_by_id:
            continue
        classes_by_id[cid] = _day_control_class_row(
            class_id=cid,
            name=u.get("class_name") or "",
            code=u.get("class_code") or "",
            label=u.get("class_name") or u.get("class_code") or cid,
            enrolled=int(enrolled_by_class.get(cid) or 0),
            portal_students=0,
            day_counts=day_counts,
            unlocks=unlocks,
        )

    classes = sorted(
        classes_by_id.values(),
        key=lambda c: ((c.get("label") or c.get("name") or "").lower(), c.get("class_id") or ""),
    )
    if not classes:
        portal_ok = False
        portal_msg = "No classes on RFID tags yet. Click Match students to classes, or assign classes in Bulk Enroll."

    return {
        "ok": True,
        "attendance_flow": flow,
        "debounce_ms": debounce_ms,
        "presets": _DEBOUNCE_PRESETS_MS,
        "ingest_paused": paused,
        "today": today,
        "portal_ok": portal_ok,
        "portal_message": portal_msg,
        "classes": classes,
        "enrolled_without_class": int(enrolled_by_class.get("") or 0),
        "students_can_out": storage.is_students_out_unlocked(),
        "students_unlock": storage.get_students_out_unlock() or {},
        "staff_can_out": storage.is_staff_out_unlocked(),
        "staff_unlock": storage.get_staff_out_unlock() or {},
        "staff": _day_control_staff_rows(storage, today),
        "early_out": storage.list_person_out_unlocks(),
    }


@app.route("/api/day-control", methods=["GET"])
def api_day_control():
    return jsonify(_day_control_state())


def _day_control_flash(msg: str) -> None:
    session["day_control_flash"] = msg


@app.route("/day-control/students-out", methods=["POST"])
def day_control_students_out_form():
    enabled = str(request.form.get("enabled") or "").strip() in ("1", "true", "True", "yes")
    storage = get_storage()
    storage.set_students_out_unlock(
        enabled=enabled,
        unlocked_by=session.get("enroll_ui_user") or "day-control",
    )
    _day_control_flash("All students can tap OUT now." if enabled else "All-students OUT locked.")
    print(f"[DAY] students → {'Allow all OUT' if enabled else 'Lock all OUT'}", flush=True)
    return redirect(url_for("day_control_page"))


@app.route("/day-control/staff-out", methods=["POST"])
def day_control_staff_out_form():
    enabled = str(request.form.get("enabled") or "").strip() in ("1", "true", "True", "yes")
    storage = get_storage()
    storage.set_staff_out_unlock(
        enabled=enabled,
        unlocked_by=session.get("enroll_ui_user") or "day-control",
    )
    _day_control_flash("Teachers/staff can tap OUT now." if enabled else "Teachers/staff OUT locked.")
    print(f"[DAY] teachers/staff → {'Allow all OUT' if enabled else 'Lock all OUT'}", flush=True)
    return redirect(url_for("day_control_page"))


@app.route("/day-control/class-out", methods=["POST"])
def day_control_class_out_form():
    class_id = str(request.form.get("class_id") or "").strip()
    enabled = str(request.form.get("enabled") or "").strip() in ("1", "true", "True", "yes")
    if not class_id:
        _day_control_flash("Missing class.")
        return redirect(url_for("day_control_page"))
    storage = get_storage()
    storage.set_class_out_unlock(
        class_id,
        enabled=enabled,
        class_code=(request.form.get("class_code") or "").strip() or None,
        class_name=(request.form.get("class_name") or "").strip() or None,
        unlocked_by=session.get("enroll_ui_user") or "day-control",
    )
    _day_control_flash("Class can tap OUT now." if enabled else "Class OUT locked.")
    print(f"[DAY] class_id={class_id} → {'Allow OUT' if enabled else 'Lock OUT'}", flush=True)
    return redirect(url_for("day_control_page"))


@app.route("/day-control/person-out", methods=["POST"])
def day_control_person_out_form():
    epc = _normalize_epc(request.form.get("epc") or "")
    enabled = str(request.form.get("enabled") or "").strip() in ("1", "true", "True", "yes")
    if not epc:
        _day_control_flash("Missing person tag.")
        return redirect(url_for("day_control_page"))
    storage = get_storage()
    storage.set_person_out_unlock(
        epc,
        enabled=enabled,
        reason=(request.form.get("reason") or "").strip() or None,
        unlocked_by=session.get("enroll_ui_user") or "day-control",
    )
    enr = storage.get_enrollment(epc) or {}
    name = enr.get("student_name") or enr.get("student_id") or epc
    _day_control_flash(f"{name} can leave early now." if enabled else f"{name} early OUT locked.")
    return redirect(url_for("day_control_page"))


@app.route("/day-control/backfill-classes", methods=["POST"])
def day_control_backfill_form():
    resp = api_day_control_backfill_classes()
    if isinstance(resp, tuple):
        payload = resp[0]
        data = payload.get_json(silent=True) if hasattr(payload, "get_json") else {}
    else:
        data = resp.get_json(silent=True) if hasattr(resp, "get_json") else {}
    data = data or {}
    if data.get("ok"):
        extra = ""
        if data.get("still_unmatched"):
            extra = f" · still without class: {data.get('still_unmatched')}"
        _day_control_flash(f"Updated {data.get('enrollments_updated') or 0} enrollment(s){extra}.")
    else:
        _day_control_flash(data.get("error") or data.get("message") or "Backfill failed.")
    return redirect(url_for("day_control_page"))


def _day_control_staff_rows(storage: Storage, today: str) -> list[dict]:
    person_unlocks = {u["epc"]: u for u in storage.list_person_out_unlocks()}
    staff_group = storage.is_staff_out_unlocked()
    rows = []
    for enr in storage.list_enrollments_by_role(["teacher", "staff"]):
        epc = enr.get("epc") or ""
        meta = storage.get_tap_state_meta(epc) or {}
        last = (meta.get("last_event") or "").strip()
        updated = (meta.get("updated_at") or "").strip()
        today_event = ""
        # Prefer local calendar day; UTC ISO dates may differ near midnight — still show last tap if recent.
        if updated.startswith(today) or (len(updated) >= 10 and updated[0:10] == today):
            today_event = last
        elif last:
            today_event = last
        rows.append(
            {
                "epc": epc,
                "student_id": enr.get("student_id") or "",
                "student_name": enr.get("student_name") or "",
                "person_role": enr.get("person_role") or "",
                "today_event": today_event,
                "early_out": epc in person_unlocks,
                "can_out_via_group": staff_group,
            }
        )
    return rows


@app.route("/api/day-control/class-out", methods=["POST"])
def api_day_control_class_out():
    data = request.get_json(silent=True) or {}
    class_id = str(data.get("class_id") or "").strip()
    enabled = bool(data.get("enabled"))
    if not class_id:
        return jsonify({"ok": False, "error": "class_id_required"}), 400
    storage = get_storage()
    storage.set_class_out_unlock(
        class_id,
        enabled=enabled,
        class_code=(data.get("class_code") or "").strip() or None,
        class_name=(data.get("class_name") or "").strip() or None,
        unlocked_by=session.get("enroll_ui_user") or "day-control",
    )
    state = "Allow OUT" if enabled else "Lock OUT"
    print(f"[DAY] class_id={class_id} → {state}", flush=True)
    return jsonify({"ok": True, "class_id": class_id, "enabled": enabled})


@app.route("/api/day-control/staff-out", methods=["POST"])
def api_day_control_staff_out():
    """Allow / lock OUT for all teachers and staff (separate from students)."""
    data = request.get_json(silent=True) or {}
    enabled = bool(data.get("enabled"))
    storage = get_storage()
    storage.set_staff_out_unlock(
        enabled=enabled,
        unlocked_by=session.get("enroll_ui_user") or "day-control",
    )
    state = "Allow all OUT" if enabled else "Lock all OUT"
    print(f"[DAY] teachers/staff → {state}", flush=True)
    return jsonify({"ok": True, "enabled": enabled})


@app.route("/api/day-control/students-out", methods=["POST"])
def api_day_control_students_out():
    """Allow / lock OUT for all students (separate from teachers/staff)."""
    data = request.get_json(silent=True) or {}
    enabled = bool(data.get("enabled"))
    storage = get_storage()
    storage.set_students_out_unlock(
        enabled=enabled,
        unlocked_by=session.get("enroll_ui_user") or "day-control",
    )
    state = "Allow all students OUT" if enabled else "Lock all students OUT"
    print(f"[DAY] all students → {state}", flush=True)
    return jsonify({"ok": True, "enabled": enabled})


@app.route("/api/day-control/person-out", methods=["POST"])
def api_day_control_person_out():
    """Individual early / half-day OUT unlock (student, teacher, or staff)."""
    data = request.get_json(silent=True) or {}
    enabled = bool(data.get("enabled"))
    epc = _normalize_epc(data.get("epc") or "")
    student_id = (data.get("student_id") or "").strip()
    storage = get_storage()
    enr = None
    if epc:
        enr = storage.get_enrollment(epc)
    elif student_id:
        matches = storage.list_enrollments_by_student_id(student_id)
        if len(matches) == 1:
            enr = matches[0]
            epc = matches[0]["epc"]
        elif len(matches) > 1:
            return jsonify(
                {
                    "ok": False,
                    "error": "multiple_epcs",
                    "message": "More than one tag for this ID — pick the EPC.",
                    "matches": matches,
                }
            ), 400
    if not enr or not epc:
        return jsonify({"ok": False, "error": "person_not_found"}), 404
    reason = (data.get("reason") or "").strip() or ("early/half-day" if enabled else None)
    storage.set_person_out_unlock(
        epc,
        enabled=enabled,
        student_id=enr.get("student_id"),
        student_name=enr.get("student_name"),
        person_role=enr.get("person_role"),
        reason=reason,
        unlocked_by=session.get("enroll_ui_user") or "day-control",
    )
    state = "early OUT allowed" if enabled else "early OUT locked"
    print(
        f"[DAY] person {enr.get('student_name') or ''} ({enr.get('student_id')}) epc={epc} → {state}",
        flush=True,
    )
    return jsonify(
        {
            "ok": True,
            "enabled": enabled,
            "epc": epc,
            "student_id": enr.get("student_id"),
            "student_name": enr.get("student_name"),
        }
    )


@app.route("/api/day-control/people-search", methods=["GET"])
def api_day_control_people_search():
    """Search enrolled people for early/half-day OUT picker."""
    q = (request.args.get("q") or "").strip()
    if len(q) < 1:
        return jsonify({"ok": True, "results": []})
    storage = get_storage()
    rows = storage.list_enrollments(limit=40, offset=0, search=q)
    person_unlocks = {u["epc"] for u in storage.list_person_out_unlocks()}
    results = []
    for enr in rows:
        results.append(
            {
                "epc": enr.get("epc") or "",
                "student_id": enr.get("student_id") or "",
                "student_name": enr.get("student_name") or "",
                "person_role": enr.get("person_role") or "student",
                "grade": enr.get("grade") or "",
                "class_name": enr.get("class_name") or "",
                "early_out": (enr.get("epc") or "") in person_unlocks,
            }
        )
    return jsonify({"ok": True, "results": results})


@app.route("/api/day-control/debounce", methods=["POST"])
def api_day_control_debounce():
    data = request.get_json(silent=True) or {}
    preset = (data.get("preset") or "").strip()
    ms = data.get("debounce_ms")
    if preset and preset in _DEBOUNCE_PRESETS_MS:
        ms = _DEBOUNCE_PRESETS_MS[preset]
    try:
        ms = int(ms)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "invalid_debounce"}), 400
    svc = _get_attendance_service()
    if svc is None or not hasattr(svc, "set_debounce_ms"):
        return jsonify(
            {
                "ok": False,
                "error": "attendance_service_unavailable",
                "message": "Start Enroll UI with attendance forwarding (production) so debounce can change live.",
            }
        ), 503
    applied = svc.set_debounce_ms(ms)
    return jsonify({"ok": True, "debounce_ms": applied})


@app.route("/api/day-control/backfill-classes", methods=["POST"])
def api_day_control_backfill_classes():
    """Match enrolled student_id (then unique name) to portal class rosters."""
    enabled, search_url, api_key = _portal_people_search_settings()
    if not enabled or not search_url or not api_key:
        return jsonify({"ok": False, "error": "portal_not_configured"}), 503
    storage = get_storage()
    try:
        import httpx
    except ImportError:
        return jsonify({"ok": False, "error": "httpx_missing"}), 500

    def _norm_name(s: str) -> str:
        import re

        s = (s or "").upper()
        s = re.sub(r"[^A-Z0-9\s]", " ", s)
        s = re.sub(r"\s+", " ", s).strip()
        return " ".join(p for p in s.split() if len(p) > 1)

    try:
        r = httpx.get(
            search_url,
            params={"list_classes": "1", "role": "student"},
            headers={"X-API-Key": api_key},
            timeout=30.0,
        )
        data = r.json()
        classes = data.get("classes") or [] if isinstance(data, dict) else []
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 502

    by_id: dict[str, dict] = {}
    by_name: dict[str, list[dict]] = {}
    scanned = 0
    for c in classes:
        cid = str(c.get("id") or "").strip()
        if not cid:
            continue
        try:
            rr = httpx.get(
                search_url,
                params={"role": "student", "class_id": cid, "limit": 2000},
                headers={"X-API-Key": api_key},
                timeout=60.0,
            )
            roster = rr.json() if rr.status_code == 200 else {}
        except Exception:
            continue
        for item in (roster.get("results") or []) if isinstance(roster, dict) else []:
            person = (item or {}).get("person") if isinstance(item, dict) else None
            if not isinstance(person, dict):
                continue
            scanned += 1
            info = {
                "class_id": cid,
                "class_code": person.get("class_code") or c.get("code") or "",
                "class_name": person.get("class_name") or c.get("name") or "",
                "grade": person.get("grade") or "",
            }
            sid = str(person.get("id") or "").strip().upper()
            if sid:
                by_id[sid] = info
            nn = _norm_name(str(person.get("name") or ""))
            if nn:
                by_name.setdefault(nn, []).append(info)

    updated = 0
    updated_by_name = 0
    unmatched = 0
    for enr in storage.list_enrollments(limit=100000, offset=0):
        if (enr.get("person_role") or "student") != "student":
            continue
        if str(enr.get("class_id") or "").strip():
            continue
        sid = str(enr.get("student_id") or "").strip().upper()
        info = by_id.get(sid)
        via_name = False
        if not info:
            cands = by_name.get(_norm_name(str(enr.get("student_name") or ""))) or []
            if len(cands) == 1:
                info = cands[0]
                via_name = True
        if not info:
            unmatched += 1
            continue
        if storage.update_enrollment_class(
            enr["epc"],
            class_id=info["class_id"],
            class_code=info["class_code"],
            class_name=info["class_name"],
            grade=info["grade"] or enr.get("grade"),
        ):
            updated += 1
            if via_name:
                updated_by_name += 1

    return jsonify(
        {
            "ok": True,
            "roster_students_scanned": scanned,
            "enrollments_updated": updated,
            "updated_by_name": updated_by_name,
            "still_unmatched": unmatched,
        }
    )


@app.route("/api/sms-test/status", methods=["GET"])
def api_sms_test_status():
    with _sms_test_log_lock:
        log_copy = list(_sms_test_log)
    return jsonify(
        {
            "ok": True,
            "production_safe": True,
            "endpoints": _sms_bridge_endpoints(),
            "lines": log_copy,
        }
    )


@app.route("/api/sms-test/log", methods=["GET", "DELETE"])
def api_sms_test_log():
    if request.method == "DELETE":
        _clear_sms_test_log()
        return jsonify({"ok": True, "lines": []})
    with _sms_test_log_lock:
        return jsonify({"ok": True, "lines": list(_sms_test_log)})


@app.route("/api/sms-test/at", methods=["POST"])
def api_sms_test_at():
    data = request.get_json(silent=True) or {}
    command = (data.get("command") or "").strip()
    wait_s = float(data.get("wait_seconds") or 3.0)
    if not command:
        return jsonify({"ok": False, "error": "command_required"}), 400
    try:
        host, port = _parse_sms_endpoint(data)
        response, lines = run_at_on_tcp(host, port, command, wait_s=wait_s)
        merged = _merge_sms_test_log(lines)
        return jsonify({"ok": True, "response": response, "lines": merged})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/sms-test/sms", methods=["POST"])
def api_sms_test_sms():
    data = request.get_json(silent=True) or {}
    phone = (data.get("phone") or "").strip()
    message = (data.get("message") or "").strip()
    wait_s = float(data.get("wait_seconds") or 35.0)
    if not phone or not message:
        return jsonify({"ok": False, "error": "phone_and_message_required"}), 400
    try:
        host, port = _parse_sms_endpoint(data)
        ok, response, lines = run_sms_on_tcp(host, port, phone, message, wait_s=wait_s)
        merged = _merge_sms_test_log(lines)
        return jsonify({"ok": ok, "response": response, "lines": merged})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


def _friendly_modem_status(at_responses: dict[str, str]) -> dict:
    """Turn raw AT replies into plain-language status for the test UI."""
    sim = "Unknown"
    cpin = at_responses.get("cpin") or ""
    if "READY" in cpin.upper():
        sim = "SIM card OK"
    elif "PIN" in cpin.upper():
        sim = "SIM needs PIN"
    elif "NOT INSERTED" in cpin.upper() or "NOT INSERT" in cpin.upper():
        sim = "No SIM card"
    elif "ERROR" in cpin.upper():
        sim = "SIM error"

    network = "Unknown"
    creg = at_responses.get("creg") or ""
    if ",1" in creg or ",5" in creg or ",0,1" in creg or ",0,5" in creg:
        network = "Connected to mobile network"
    elif ",2" in creg:
        network = "Searching for network…"
    elif ",3" in creg:
        network = "Registration denied"
    elif "ERROR" in creg.upper():
        network = "Not registered"

    signal = "Unknown"
    csq = at_responses.get("csq") or ""
    import re

    m = re.search(r"\+CSQ:\s*(\d+)", csq)
    if m:
        val = int(m.group(1))
        if val == 99:
            signal = "No signal"
        elif val >= 20:
            signal = f"Strong ({val}/31)"
        elif val >= 12:
            signal = f"Good ({val}/31)"
        elif val >= 8:
            signal = f"Fair ({val}/31)"
        else:
            signal = f"Weak ({val}/31)"

    ok = "READY" in cpin.upper() and (
        ",1" in creg or ",5" in creg or ",0,1" in creg or ",0,5" in creg
    )
    return {"ok": ok, "sim": sim, "network": network, "signal": signal}


@app.route("/api/sms-test/check", methods=["POST"])
def api_sms_test_check():
    """Quick modem health check — plain language for non-technical users."""
    data = request.get_json(silent=True) or {}
    try:
        host, port = _parse_sms_endpoint(data)
        from sms_modem import _bridge_at_command

        checks = [
            ("ping", "AT", 0.5),
            ("cpin", "AT+CPIN?", 0.8),
            ("creg", "AT+CREG?", 0.8),
            ("csq", "AT+CSQ", 0.8),
        ]
        raw: dict[str, str] = {}
        all_lines: list[dict] = []
        for key, cmd, wait in checks:
            all_lines.append({"ts": time.time(), "direction": "out", "text": cmd})
            try:
                resp = _bridge_at_command(host, port, cmd, wait_after=wait)
            except OSError as e:
                resp = str(e)
            raw[key] = resp
            if resp.strip():
                all_lines.append({"ts": time.time(), "direction": "in", "text": resp.strip()})
        merged = _merge_sms_test_log(all_lines)
        status = _friendly_modem_status(raw)
        return jsonify({"ok": True, "status": status, "lines": merged})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/test/stats", methods=["GET"])
def api_test_stats():
    storage = get_storage()
    rows = storage.list_enrollments(limit=10000, offset=0)
    with_photo = sum(1 for r in rows if (r.get("photo_path") or "").strip())
    return jsonify(
        {
            "ok": True,
            "enrolled_count": len(rows),
            "with_photo": with_photo,
            "without_photo": max(0, len(rows) - with_photo),
            "last_epc": _last_epc,
        }
    )


@app.route("/api/test/lookup", methods=["GET"])
def api_test_lookup():
    """Lookup enrollment for a waved EPC (desk enroll-test UI)."""
    epc = _normalize_epc(request.args.get("epc") or "")
    if not epc:
        return jsonify({"ok": False, "error": "invalid_epc"}), 400
    storage = get_storage()
    if storage.is_epc_revoked(epc):
        return jsonify(
            {
                "ok": True,
                "epc": epc,
                "enrolled": False,
                "revoked": True,
                "student_id": "",
                "student_name": "Revoked / lost-stolen tag",
                "has_photo": False,
                "photo_url": None,
            }
        )
    enr = storage.get_enrollment(epc)
    if not enr:
        return jsonify(
            {
                "ok": True,
                "epc": epc,
                "enrolled": False,
                "revoked": False,
                "student_id": "",
                "student_name": "",
                "contact": "",
                "grade": "",
                "person_role": "",
                "has_photo": False,
                "photo_url": None,
            }
        )
    has_photo = bool((enr.get("photo_path") or "").strip())
    photo_url = None
    if has_photo:
        photo_url = url_for("enrollment_photo", epc_raw=epc, _external=False)
        # bust caches in the test UI
        try:
            base = storage.db_path.resolve().parent
            rel = enr["photo_path"].strip().replace("\\", "/")
            path = (base / rel).resolve()
            if path.is_file():
                photo_url = f"{photo_url}?v={int(path.stat().st_mtime)}"
        except OSError:
            photo_url = f"{photo_url}?v=1"
    return jsonify(
        {
            "ok": True,
            "epc": epc,
            "enrolled": True,
            "revoked": False,
            "student_id": enr.get("student_id") or "",
            "student_name": enr.get("student_name") or "",
            "contact": enr.get("contact") or "",
            "grade": enr.get("grade") or "",
            "person_role": (enr.get("person_role") or "student"),
            "has_photo": has_photo,
            "photo_url": photo_url,
        }
    )


@app.route("/api/test/photo", methods=["POST"])
def api_test_photo():
    """Attach a photo to an already-enrolled EPC from the enroll-test UI."""
    storage = get_storage()
    epc = _normalize_epc(request.form.get("epc") or "")
    if not epc:
        return jsonify({"ok": False, "error": "invalid_epc"}), 400
    enr = storage.get_enrollment(epc)
    if not enr:
        return jsonify({"ok": False, "error": "not_enrolled"}), 404
    file = request.files.get("photo")
    if not file or not getattr(file, "filename", None):
        return jsonify({"ok": False, "error": "photo_required"}), 400
    try:
        rel_photo = _save_enrollment_photo(storage, epc, file)
        storage.enroll(
            epc,
            enr.get("student_id") or "",
            enr.get("student_name"),
            contact=enr.get("contact"),
            grade=enr.get("grade"),
            photo_path=rel_photo,
            person_role=enr.get("person_role") or "student",
        )
        return jsonify({"ok": True, "epc": epc, "photo_path": rel_photo})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.route("/api/bulk/session", methods=["GET"])
def api_bulk_session():
    """Pending (and optional assigned) queue for Bulk Enroll Capture/Assign tables."""
    storage = get_storage()
    include_assigned = str(request.args.get("include_assigned", "0")).strip() not in (
        "0",
        "false",
        "False",
    )
    items = _enrich_pending_cards(
        storage, storage.list_pending_cards(include_assigned=True, limit=5000)
    )
    pending = [x for x in items if (x.get("status") or "").lower() == "pending"]
    assigned = [x for x in items if (x.get("status") or "").lower() == "assigned"]
    pending.sort(key=lambda x: (_queued_at(x), x.get("epc") or ""), reverse=True)
    out_items = pending if not include_assigned else pending + assigned
    global _last_epc
    return jsonify(
        {
            "ok": True,
            "last_epc": _last_epc,
            "pending_count": len(pending),
            "assigned_count": len(assigned),
            "items": out_items,
            "portal_people_enabled": _portal_people_search_settings()[0],
            "attendance_forward_enabled": _attendance_forward_enabled(_load_enroll_config()),
        }
    )


@app.route("/api/bulk/enroll", methods=["POST"])
def api_bulk_enroll():
    """Enroll one EPC → student (Bulk Assign UI). JSON or multipart (optional photo file)."""
    storage = get_storage()
    uploaded = request.files.get("photo")
    if uploaded and uploaded.filename:
        data = request.form or {}
    else:
        data = request.get_json(silent=True) or {}
        uploaded = None
    epc = _normalize_epc(data.get("epc") or "")
    student_id = (data.get("student_id") or "").strip()
    student_name = (data.get("student_name") or "").strip() or None
    contact = (data.get("contact") or "").strip() or None
    grade = (data.get("grade") or "").strip() or None
    person_role = (data.get("person_role") or "student").strip().lower()
    photo_url = (data.get("photo_url") or "").strip()
    class_id = (data.get("class_id") or "").strip() or None
    class_code = (data.get("class_code") or "").strip() or None
    class_name = (data.get("class_name") or "").strip() or None
    if person_role not in ("student", "teacher", "staff"):
        person_role = "student"
    if not epc or not student_id:
        return jsonify({"ok": False, "error": "epc_and_student_id_required"}), 400
    try:
        existed = storage.get_enrollment(epc) is not None
        existing = storage.get_enrollment(epc)
        rel_photo = None
        if existing and existing.get("photo_path"):
            rel_photo = existing["photo_path"]
        photo_fetched = False
        photo_uploaded = False
        # Desk upload wins when provided during assign.
        if uploaded and uploaded.filename:
            rel_photo = _save_enrollment_photo(storage, epc, uploaded)
            photo_uploaded = True
        # Else pull from portal when student has Admin → Students photo on file.
        if not rel_photo:
            if not photo_url:
                photo_url = (_portal_lookup_photo_url(student_id, person_role) or "").strip()
            if photo_url:
                fetched = _download_enrollment_photo_from_url(storage, epc, photo_url)
                if fetched:
                    rel_photo = fetched
                    photo_fetched = True
        storage.enroll(
            epc,
            student_id,
            student_name,
            contact=contact,
            grade=grade,
            photo_path=rel_photo,
            person_role=person_role,
            class_id=class_id,
            class_code=class_code,
            class_name=class_name,
        )
        storage.mark_pending_assigned(epc, student_id)
        portal_push = _push_enrollment_to_portal(
            epc=epc,
            student_id=student_id,
            student_name=student_name,
            contact=contact,
            grade=grade,
            person_role=person_role,
            is_update=existed,
        )
        return jsonify(
            {
                "ok": True,
                "epc": epc,
                "student_id": student_id,
                "student_name": student_name,
                "person_role": person_role,
                "updated": existed,
                "has_photo": bool(rel_photo),
                "photo_fetched": photo_fetched,
                "photo_uploaded": photo_uploaded,
                "portal_push_ok": bool(portal_push.get("ok")),
                "portal_push_skipped": bool(portal_push.get("skipped")),
                "portal_push_message": portal_push.get("message") or "",
            }
        )
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/dev/monitor", methods=["GET"])
def api_dev_monitor():
    if not _dev_monitor_allowed():
        return jsonify({"ok": False, "error": "forbidden"}), 403

    storage = get_storage()
    svc = _get_attendance_service()

    now_mono_ms = time.monotonic() * 1000.0
    epc_cooldowns = []
    if svc is not None:
        seen = getattr(svc, "_epc_last_seen_ms", {}) or {}
        debounce_ms = int(getattr(svc, "debounce_ms", 0) or 0)
        for epc, last_seen in seen.items():
            age_ms = max(0.0, now_mono_ms - float(last_seen))
            rem_ms = max(0.0, debounce_ms - age_ms)
            epc_cooldowns.append(
                {
                    "epc": epc,
                    "age_seconds": round(age_ms / 1000.0, 1),
                    "remaining_seconds": round(rem_ms / 1000.0, 1),
                }
            )
        epc_cooldowns.sort(key=lambda x: x["remaining_seconds"], reverse=True)
        epc_cooldowns = epc_cooldowns[:120]

    person_index = _build_monitor_person_index(storage)
    for item in epc_cooldowns:
        person = _person_for_epc(person_index, item.get("epc") or "")
        item.update(person)

    recent_sms = storage.list_sms_outbox_recent(limit=80)
    for row in recent_sms:
        person = _person_for_epc(person_index, row.get("epc") or "")
        row["student_name"] = person.get("student_name") or ""
        if not (row.get("student_id") or "").strip() and person.get("student_id"):
            row["student_id"] = person["student_id"]
        row["display_label"] = person.get("display_label") or ""

    recent_people: list[dict] = []
    seen_epc: set[str] = set()
    for item in epc_cooldowns:
        epc = (item.get("epc") or "").strip().upper()
        if epc and epc not in seen_epc:
            seen_epc.add(epc)
            recent_people.append(
                {
                    "epc": epc,
                    "display_label": item.get("display_label") or epc,
                    "student_id": item.get("student_id") or "",
                    "student_name": item.get("student_name") or "",
                }
            )
    for row in recent_sms:
        epc = (row.get("epc") or "").strip().upper()
        if epc and epc not in seen_epc:
            seen_epc.add(epc)
            recent_people.append(
                {
                    "epc": epc,
                    "display_label": row.get("display_label") or epc,
                    "student_id": row.get("student_id") or "",
                    "student_name": row.get("student_name") or "",
                }
            )
        if len(recent_people) >= 20:
            break

    counts = {"pending": 0, "retry": 0, "sending": 0, "sent": 0, "failed": 0}
    for row in recent_sms:
        st = (row.get("status") or "").strip().lower()
        if st in counts:
            counts[st] += 1

    recent_taps = [
        _live_tap_row(r, person_index)
        for r in storage.list_recent_taps_enriched(limit=80)
    ]

    return jsonify(
        {
            "ok": True,
            "ingest_paused": bool(_ingest_paused),
            "attendance_forward_enabled": svc is not None,
            "attendance_error": _attendance_service_error,
            "debounce_ms": int(getattr(svc, "debounce_ms", 0) or 0) if svc is not None else 0,
            "sms_min_seconds_between": float(getattr(svc, "_sms_delay", 0.0) or 0.0) if svc is not None else 0.0,
            "sms_student_cooldown_seconds": float(getattr(svc, "_sms_student_cooldown_s", 0.0) or 0.0)
            if svc is not None
            else 0.0,
            "sms_same_message_cooldown_seconds": float(getattr(svc, "_sms_same_msg_cooldown_s", 0.0) or 0.0)
            if svc is not None
            else 0.0,
            "sms_daily_limit_per_phone": int(getattr(svc, "_sms_daily_limit_per_phone", 0) or 0) if svc is not None else 0,
            "epc_cooldowns": epc_cooldowns,
            "recent_people": recent_people,
            "recent_taps": recent_taps,
            "sms_counts": counts,
            "sms_recent": recent_sms,
        }
    )


@app.route("/api/attendance-monitor", methods=["GET"])
def api_attendance_monitor():
    """JSON feed for taps + SMS outbox (same auth as dev monitor)."""
    if not _dev_monitor_allowed():
        return jsonify({"ok": False, "error": "forbidden"}), 403
    try:
        lim = int(request.args.get("limit") or 150)
    except ValueError:
        lim = 150
    lim = max(1, min(lim, 500))
    storage = get_storage()
    taps_in = storage.list_recent_taps_enriched(limit=lim)
    taps = [_tap_row_for_monitor(r) for r in taps_in]
    sms = storage.list_sms_outbox_recent(limit=lim)
    return jsonify(
        {
            "ok": True,
            "limit": lim,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "taps": taps,
            "sms_outbox": sms,
        }
    )


@app.route("/attendance-monitor")
def attendance_monitor_page():
    """Operator view: who tapped, from which path, and exact SMS text."""
    if not _dev_monitor_allowed():
        abort(403)
    svc = _get_attendance_service()
    monitor_key = (request.args.get("key") or "").strip()
    dev_monitor_query = f"?key={quote(monitor_key, safe='')}" if monitor_key else ""
    return render_template(
        "attendance_monitor.html",
        monitor_key=monitor_key,
        dev_monitor_query=dev_monitor_query,
        attendance_forward_enabled=svc is not None,
    )


@app.route("/templates/attendance_monitor.html")
def attendance_monitor_template_mistaken_path():
    """Templates are not static files; redirect to the real route."""
    base = url_for("attendance_monitor_page")
    if request.query_string:
        return redirect(f"{base}?{request.query_string.decode()}", code=302)
    return redirect(base, code=302)


@app.route("/api/dev/pause_ingest", methods=["POST"])
def api_dev_pause_ingest():
    if not _dev_monitor_allowed():
        return jsonify({"ok": False, "error": "forbidden"}), 403

    global _ingest_paused
    data = request.get_json(silent=True) or {}
    action = str(data.get("action") or "").strip().lower()
    was_paused = _ingest_paused
    if action == "pause":
        _ingest_paused = True
    elif action == "resume":
        _ingest_paused = False
    elif action == "toggle":
        _ingest_paused = not _ingest_paused
    else:
        return jsonify({"ok": False, "error": "invalid_action"}), 400

    svc = _get_attendance_service()
    reader_synced = False
    if svc is not None:
        try:
            svc.set_ingest_paused(_ingest_paused)
            reader_synced = True
        except Exception as e:
            print(f"[INGEST] ReaderService pause sync failed: {e}", flush=True)

    state = "PAUSED" if _ingest_paused else "RESUMED"
    client = _request_client_ip()
    print(
        f"[INGEST] Scanner ingest {state} "
        f"(action={action}, was_paused={was_paused}, client={client}, "
        f"enroll_ui=True, reader_service={'synced' if reader_synced else 'not_connected'})",
        flush=True,
    )

    return jsonify(
        {
            "ok": True,
            "ingest_paused": bool(_ingest_paused),
            "note": "Ingestion paused." if _ingest_paused else "Ingestion resumed.",
            "action": action,
            "reader_service_synced": reader_synced,
        }
    )


@app.route("/api/dev/reset_runtime", methods=["POST"])
def api_dev_reset_runtime():
    if not _dev_monitor_allowed():
        return jsonify({"ok": False, "error": "forbidden"}), 403

    storage = get_storage()
    stats = storage.reset_runtime_data()

    svc = _get_attendance_service()
    if svc is not None:
        try:
            getattr(svc, "_epc_last_seen_ms", {}).clear()
        except Exception:
            pass
        try:
            getattr(svc, "_sms_next_allowed_by_key", {}).clear()
        except Exception:
            pass
        try:
            getattr(svc, "_sms_daily_count_by_phone", {}).clear()
        except Exception:
            pass
        try:
            getattr(svc, "_sms_last_template_by_key", {}).clear()
        except Exception:
            pass

    return jsonify(
        {
            "ok": True,
            "cleared": stats,
            "note": "Enrollment and pending_cards were kept.",
        }
    )


@app.route("/api/dev/reset_epc_cooldown", methods=["POST"])
def api_dev_reset_epc_cooldown():
    if not _dev_monitor_allowed():
        return jsonify({"ok": False, "error": "forbidden"}), 403

    svc = _get_attendance_service()
    if svc is None:
        return jsonify({"ok": False, "error": "attendance_forward_disabled"}), 400

    try:
        data = request.get_json(silent=True) or {}
    except Exception:
        data = {}
    epc_raw = (data.get("epc") or "").strip().upper()
    epc = re.sub(r"[^0-9A-F]", "", epc_raw)
    reset_all = bool(data.get("all"))

    seen = getattr(svc, "_epc_last_seen_ms", None)
    if not isinstance(seen, dict):
        return jsonify({"ok": False, "error": "cooldown_store_unavailable"}), 500

    if reset_all:
        cleared = len(seen)
        seen.clear()
        return jsonify(
            {
                "ok": True,
                "mode": "all",
                "cleared": int(cleared),
                "note": "All EPC debounce cooldowns were cleared.",
            }
        )

    if not epc:
        return jsonify({"ok": False, "error": "invalid_epc"}), 400
    existed = epc in seen
    if existed:
        seen.pop(epc, None)
    return jsonify(
        {
            "ok": True,
            "mode": "single",
            "epc": epc,
            "cleared": bool(existed),
            "note": "EPC cooldown was cleared." if existed else "EPC was not in cooldown list.",
        }
    )


@app.route("/dev/monitor", methods=["GET"])
def dev_monitor_page():
    if not _dev_monitor_allowed():
        abort(403)
    key = (request.args.get("key") or "").strip()
    key_q = f"&key={key}" if key else ""
    reset_q = f"?key={key}" if key else ""
    att_args = {"key": key} if key else {}
    return render_template(
        "dev_monitor.html",
        key_q=key_q,
        reset_q=reset_q,
        enroll_url=url_for("index", tab="enroll"),
        directory_url=url_for("index", tab="directory"),
        attendance_monitor_url=url_for("attendance_monitor_page", **att_args),
        day_control_url=url_for("day_control_page"),
    )


@app.route("/delete/<path:epc>", methods=["POST"])
def delete(epc):
    storage = get_storage()
    epc_clean = _normalize_epc(epc)
    if epc_clean:
        enr = storage.get_enrollment(epc_clean)
        storage.delete_enrollment(epc_clean)
        storage.reset_pending_card(
            epc_clean,
            previous_student_id=(enr or {}).get("student_id"),
            previous_student_name=(enr or {}).get("student_name"),
        )
    return redirect(url_for("index", message="Enrollment removed."))


def main():
    import os

    host = os.environ.get("ENROLL_UI_HOST", "127.0.0.1")
    port = int(os.environ.get("ENROLL_UI_PORT", "5050"))
    print(f"Enroll UI: http://{host}:{port}")
    print(f"Day control: http://{host}:{port}/day-control (Allow OUT per class)", flush=True)
    print(f"SMS modem test: http://{host}:{port}/sms-test (short connections — gate can stay running)", flush=True)
    if _bulk_mode_enabled():
        print(f"Bulk Enroll UI: http://127.0.0.1:{port}/bulk (no SMS / no gate display)", flush=True)
        print(f"Enrollment test: http://127.0.0.1:{port}/test (wave enrolled cards)", flush=True)
    if _auth_enabled():
        print(
            f"[AUTH] Login required — username={_enroll_ui_username()} "
            f"(set ENROLL_UI_PASSWORD / ENROLL_UI_USERNAME / ENROLL_UI_SECRET_KEY)",
            flush=True,
        )
    else:
        print(
            "[AUTH] WARNING: ENROLL_UI_PASSWORD not set — anyone on the network can use the UI. "
            "Set ENROLL_UI_PASSWORD before production.",
            flush=True,
        )
    # Start SMS + portal auto-sync (push/pull bcs-edu.com) without needing Reader Service (option 7).
    svc = _get_attendance_service()
    if svc is not None:
        print("[ENROLL_UI] Portal auto-sync active while this window is open.", flush=True)
    elif _bulk_mode_enabled():
        print("[BULK] Attendance forwarding OFF — desk scans queue only.", flush=True)
    # threaded=True so Day Control / gate APIs stay responsive during portal sync + SMS.
    app.run(host=host, port=port, debug=False, threaded=True, use_reloader=False)


if __name__ == "__main__":
    main()
