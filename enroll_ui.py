#!/usr/bin/env python3
"""Web UI to add and list student enrollments (EPC → student_id, name, grade, photo)."""
from __future__ import annotations

import os
import re
import time
from pathlib import Path
from urllib.parse import unquote

import yaml
from flask import Flask, abort, jsonify, redirect, render_template, request, send_file, url_for
from werkzeug.utils import secure_filename

from storage import Storage

app = Flask(__name__, template_folder="templates")
app.config["MAX_CONTENT_LENGTH"] = 6 * 1024 * 1024  # 6 MB uploads

_last_epc: str | None = None
_attendance_service = None
_attendance_service_error: str | None = None
_ingest_paused = False

_PHOTO_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif"}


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


def _attendance_forward_enabled(config: dict) -> bool:
    cscan = config.get("client_scanner") or {}
    return bool(cscan.get("forward_to_attendance", False))


def _dev_monitor_allowed() -> bool:
    """
    Optional protection for developer monitor page/API.
    Set DEV_MONITOR_KEY=your_secret and open with ?key=your_secret
    """
    key = (os.environ.get("DEV_MONITOR_KEY") or "").strip()
    if not key:
        return True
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

        _attendance_service = ReaderService(config)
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
    pending_cards = storage.list_pending_cards(include_assigned=True, limit=2000)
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
    pending_cards = storage.list_pending_cards(include_assigned=True, limit=2000)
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
    epc = _normalize_epc(request.form.get("epc") or "")
    student_id = (request.form.get("student_id") or "").strip()
    student_name = (request.form.get("student_name") or "").strip() or None
    contact = (request.form.get("contact") or "").strip() or None
    grade = (request.form.get("grade") or "").strip() or None
    person_role = (request.form.get("person_role") or "student").strip().lower()
    if person_role not in ("student", "teacher", "staff"):
        person_role = "student"
    if not epc or not student_id:
        return _redirect_index_with_form_state("EPC and ID are required.")

    existed = storage.get_enrollment(epc) is not None
    clear_photo = request.form.get("clear_photo") == "1"
    rel_photo: str | None = None
    file = request.files.get("photo")

    try:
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
        if existed:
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
    return send_file(path)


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
        global _ingest_paused
        data = request.get_json() or {}
        epc = _normalize_epc(data.get("epc") or "")
        if not epc:
            return jsonify({"ok": False, "error": "invalid_epc"}), 400
        if _ingest_paused:
            return jsonify(
                {
                    "ok": True,
                    "paused": True,
                    "epc": epc,
                    "note": "Ingestion is paused. Tag was ignored.",
                }
            )
        item = storage.add_pending_card(epc)
        forwarded = False
        processed = None
        forward_error = None
        svc = _get_attendance_service()
        if svc is not None:
            try:
                processed = bool(svc.on_tag_epc(epc, raw_line="<client_scanner>"))
                forwarded = True
            except Exception as e:
                forward_error = str(e)
                print(f"[WARN] attendance forward failed for {epc}: {e}", flush=True)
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
    items = storage.list_pending_cards(include_assigned=include_assigned, limit=2000)
    return jsonify({"ok": True, "items": items})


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

    recent_sms = storage.list_sms_outbox_recent(limit=80)
    counts = {"pending": 0, "retry": 0, "sending": 0, "sent": 0, "failed": 0}
    for row in recent_sms:
        st = (row.get("status") or "").strip().lower()
        if st in counts:
            counts[st] += 1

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
            "sms_counts": counts,
            "sms_recent": recent_sms,
        }
    )


@app.route("/api/dev/pause_ingest", methods=["POST"])
def api_dev_pause_ingest():
    if not _dev_monitor_allowed():
        return jsonify({"ok": False, "error": "forbidden"}), 403

    global _ingest_paused
    data = request.get_json(silent=True) or {}
    action = str(data.get("action") or "").strip().lower()
    if action == "pause":
        _ingest_paused = True
    elif action == "resume":
        _ingest_paused = False
    elif action == "toggle":
        _ingest_paused = not _ingest_paused
    else:
        return jsonify({"ok": False, "error": "invalid_action"}), 400

    svc = _get_attendance_service()
    if svc is not None:
        try:
            svc.set_ingest_paused(_ingest_paused)
        except Exception:
            pass

    return jsonify(
        {
            "ok": True,
            "ingest_paused": bool(_ingest_paused),
            "note": "Ingestion paused." if _ingest_paused else "Ingestion resumed.",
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
    html = f"""<!doctype html>
<html>
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>StudentDetector Dev Monitor</title>
  <style>
    * {{ box-sizing: border-box; }}
    body {{
      font-family: Segoe UI, Arial, sans-serif;
      background:#0b1220;
      color:#e2e8f0;
      margin:0;
      padding:12px;
    }}
    .wrap {{ width:100%; max-width:1100px; margin:0 auto; }}
    .card {{
      background:#111827;
      border:1px solid #253247;
      border-radius:10px;
      padding:10px;
      margin-bottom:10px;
      width:100%;
      overflow:hidden;
    }}
    .muted {{ color:#94a3b8; }}
    .table-wrap {{
      width:100%;
      overflow-x:auto;
      -webkit-overflow-scrolling: touch;
      border-radius:8px;
    }}
    table {{
      width:100%;
      min-width:720px;
      border-collapse:collapse;
      font-size:12px;
      table-layout:auto;
    }}
    th, td {{
      border-bottom:1px solid #233047;
      padding:6px;
      text-align:left;
      vertical-align:top;
      white-space:nowrap;
    }}
    td:last-child, th:last-child {{ white-space:normal; }}
    .ok {{ color:#34d399; }} .warn {{ color:#fbbf24; }} .bad {{ color:#fb7185; }}
    .pill {{
      display:inline-block;
      padding:2px 8px;
      border-radius:999px;
      font-size:11px;
      font-weight:700;
      border:1px solid transparent;
    }}
    .pill-cooling {{ color:#fbbf24; border-color:#7c5b17; background:#3a2d0d; }}
    .pill-ready {{ color:#34d399; border-color:#1f5a45; background:#0f2a22; }}

    @media (max-width: 700px) {{
      body {{ padding:8px; }}
      .card {{ padding:8px; border-radius:8px; }}
      .table-wrap {{ border:1px solid #1f2a3d; }}
      table {{ min-width:660px; font-size:11px; }}
      th, td {{ padding:5px; }}
    }}
  </style>
</head>
<body>
  <div class="wrap">
    <div class="card">
      <div><strong>StudentDetector Dev Monitor</strong> <span class="muted">(auto refresh 2s)</span></div>
      <div id="summary" class="muted">Loading…</div>
      <div style="margin-top:8px;">
        <button id="btnPause" style="background:#f59e0b;color:#111827;border:0;border-radius:7px;padding:8px 10px;font-weight:700;">
          Pause ingestion
        </button>
        <button id="btnResume" style="background:#22c55e;color:#06210f;border:0;border-radius:7px;padding:8px 10px;font-weight:700;">
          Resume ingestion
        </button>
        <span id="pauseMsg" class="muted" style="margin-left:8px;"></span>
      </div>
      <div style="margin-top:8px;">
        <button id="btnReset" style="background:#ef4444;color:#fff;border:0;border-radius:7px;padding:8px 10px;font-weight:700;">
          Reset tap/SMS runtime data
        </button>
        <span id="resetMsg" class="muted" style="margin-left:8px;"></span>
      </div>
      <div style="margin-top:8px; display:flex; gap:8px; flex-wrap:wrap; align-items:center;">
        <input id="epcInput" placeholder="EPC to reset (hex)" style="min-width:260px;max-width:100%;padding:8px;border-radius:7px;border:1px solid #334155;background:#0b1220;color:#e2e8f0;" />
        <button id="btnResetEpc" style="background:#2563eb;color:#fff;border:0;border-radius:7px;padding:8px 10px;font-weight:700;">
          Reset this EPC cooldown
        </button>
        <button id="btnResetAllEpc" style="background:#f59e0b;color:#111827;border:0;border-radius:7px;padding:8px 10px;font-weight:700;">
          Reset ALL EPC cooldowns
        </button>
        <span id="epcResetMsg" class="muted"></span>
      </div>
    </div>
    <div class="card">
      <div><strong>EPC Cooldowns (tap debounce)</strong></div>
      <div class="table-wrap">
        <table id="coolTbl"><thead><tr><th>EPC</th><th>Status</th><th>Age</th><th>Remaining</th></tr></thead><tbody></tbody></table>
      </div>
    </div>
    <div class="card">
      <div><strong>SMS Outbox (latest)</strong></div>
      <div class="table-wrap">
        <table id="smsTbl"><thead><tr><th>ID</th><th>Status</th><th>Student</th><th>Phone</th><th>Attempts</th><th>Updated</th><th>Error</th></tr></thead><tbody></tbody></table>
      </div>
    </div>
  </div>
  <script>
    function fmtSecs(sec) {{
      const s = Math.max(0, Math.floor(Number(sec || 0)));
      const hh = Math.floor(s / 3600);
      const mm = Math.floor((s % 3600) / 60);
      const ss = s % 60;
      if (hh > 0) return `${{hh}}h ${{String(mm).padStart(2,'0')}}m ${{String(ss).padStart(2,'0')}}s`;
      if (mm > 0) return `${{mm}}m ${{String(ss).padStart(2,'0')}}s`;
      return `${{ss}}s`;
    }}
    async function load() {{
      const res = await fetch('/api/dev/monitor?ts=' + Date.now() + '{key_q}');
      const d = await res.json();
      if (!d.ok) {{ document.getElementById('summary').textContent = d.error || 'error'; return; }}
      document.getElementById('summary').innerHTML =
        'ingest=' + (d.ingest_paused ? '<span class="warn">PAUSED</span>' : '<span class="ok">RUNNING</span>')
        + ' · '
        'forward=' + (d.attendance_forward_enabled ? '<span class="ok">ON</span>' : '<span class="bad">OFF</span>')
        + ' · debounce=' + d.debounce_ms + 'ms'
        + ' · sms(min/cooldown/same/day)=' + d.sms_min_seconds_between + '/' + d.sms_student_cooldown_seconds + '/' + d.sms_same_message_cooldown_seconds + '/' + d.sms_daily_limit_per_phone
        + ' · outbox p/r/s/f=' + d.sms_counts.pending + '/' + d.sms_counts.retry + '/' + d.sms_counts.sent + '/' + d.sms_counts.failed;

      const coolBody = document.querySelector('#coolTbl tbody');
      coolBody.innerHTML = '';
      (d.epc_cooldowns || []).slice(0, 25).forEach(x => {{
        const rem = Number(x.remaining_seconds || 0);
        const isCooling = rem > 0;
        const statusHtml = isCooling
          ? '<span class="pill pill-cooling">Cooling down</span>'
          : '<span class="pill pill-ready">Ready</span>';
        const tr = document.createElement('tr');
        tr.innerHTML = `<td>${{x.epc}}</td><td>${{statusHtml}}</td><td>${{fmtSecs(x.age_seconds)}}</td><td>${{fmtSecs(x.remaining_seconds)}}</td>`;
        coolBody.appendChild(tr);
      }});

      const smsBody = document.querySelector('#smsTbl tbody');
      smsBody.innerHTML = '';
      (d.sms_recent || []).slice(0, 25).forEach(x => {{
        const tr = document.createElement('tr');
        tr.innerHTML = `<td>${{x.id}}</td><td>${{x.status}}</td><td>${{x.student_id || '-'}}</td><td>${{x.phone}}</td><td>${{x.attempts}}</td><td>${{x.updated_at || '-'}}</td><td>${{(x.last_error || '').slice(0,80)}}</td>`;
        smsBody.appendChild(tr);
      }});
    }}
    async function setIngestPause(action) {{
      const res = await fetch('/api/dev/pause_ingest{reset_q}', {{
        method: 'POST',
        headers: {{ 'Content-Type': 'application/json' }},
        body: JSON.stringify({{ action }})
      }});
      const d = await res.json();
      const el = document.getElementById('pauseMsg');
      if (d.ok) {{
        el.textContent = d.note || (d.ingest_paused ? 'Paused.' : 'Resumed.');
        load();
      }} else {{
        el.textContent = 'Pause/Resume failed: ' + (d.error || 'unknown');
      }}
    }}
    async function resetRuntime() {{
      const ok = confirm('Reset tap logs, tap state, sms outbox, and cooldown memory?\\nEnrollment and pending cards will stay.');
      if (!ok) return;
      const res = await fetch('/api/dev/reset_runtime{reset_q}', {{
        method: 'POST',
        headers: {{ 'Content-Type': 'application/json' }},
        body: '{{}}'
      }});
      const d = await res.json();
      const el = document.getElementById('resetMsg');
      if (d.ok) {{
        el.textContent = 'Reset done.';
        load();
      }} else {{
        el.textContent = 'Reset failed: ' + (d.error || 'unknown');
      }}
    }}
    async function resetSingleEpcCooldown() {{
      const epcEl = document.getElementById('epcInput');
      const epc = (epcEl.value || '').trim();
      const msgEl = document.getElementById('epcResetMsg');
      if (!epc) {{
        msgEl.textContent = 'Enter EPC first.';
        return;
      }}
      const res = await fetch('/api/dev/reset_epc_cooldown{reset_q}', {{
        method: 'POST',
        headers: {{ 'Content-Type': 'application/json' }},
        body: JSON.stringify({{ epc }})
      }});
      const d = await res.json();
      if (d.ok) {{
        msgEl.textContent = d.note || 'EPC cooldown reset done.';
        load();
      }} else {{
        msgEl.textContent = 'Reset EPC failed: ' + (d.error || 'unknown');
      }}
    }}
    async function resetAllEpcCooldowns() {{
      const ok = confirm('Reset ALL EPC cooldowns now?\\nThis allows immediate retap for all cards.');
      if (!ok) return;
      const msgEl = document.getElementById('epcResetMsg');
      const res = await fetch('/api/dev/reset_epc_cooldown{reset_q}', {{
        method: 'POST',
        headers: {{ 'Content-Type': 'application/json' }},
        body: JSON.stringify({{ all: true }})
      }});
      const d = await res.json();
      if (d.ok) {{
        msgEl.textContent = (d.note || 'All cooldowns reset.') + ' Cleared=' + (d.cleared || 0);
        load();
      }} else {{
        msgEl.textContent = 'Reset ALL failed: ' + (d.error || 'unknown');
      }}
    }}
    document.getElementById('btnReset').addEventListener('click', resetRuntime);
    document.getElementById('btnPause').addEventListener('click', () => setIngestPause('pause'));
    document.getElementById('btnResume').addEventListener('click', () => setIngestPause('resume'));
    document.getElementById('btnResetEpc').addEventListener('click', resetSingleEpcCooldown);
    document.getElementById('btnResetAllEpc').addEventListener('click', resetAllEpcCooldowns);
    load();
    setInterval(load, 2000);
  </script>
</body>
</html>"""
    return html


@app.route("/delete/<path:epc>", methods=["POST"])
def delete(epc):
    storage = get_storage()
    epc_clean = unquote(epc).strip().upper()
    storage.delete_enrollment(epc_clean)
    return redirect(url_for("index", message="Enrollment removed."))


def main():
    import os

    host = os.environ.get("ENROLL_UI_HOST", "127.0.0.1")
    port = int(os.environ.get("ENROLL_UI_PORT", "5050"))
    print(f"Enroll UI: http://{host}:{port}")
    app.run(host=host, port=port, debug=False)


if __name__ == "__main__":
    main()
