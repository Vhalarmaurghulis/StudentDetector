# Plan: 600 Students, Gate Taps, Queued SMS

Step-by-step plan so **many students can tap one-by-one** while **SMS sends safely** and **every tag still gets detected**.

**Goals:**
- **Near real-time:** Parent receives SMS within about **5–10 minutes** of tap (queue drains in that window during rush).
- **3 modems (3 SIMs):** You have **3× Wavecom Fastrack** — use all three so **3× throughput** while each SIM stays under carrier limits (no block).

---

## Phase 0 — Prerequisites

- [ ] **StudentDetector** already reads tags and enrolls (Daniel path working).
- [ ] **Serial-Ethernet Bridge** running; **one client** during SMS tests (or bridge patched with a lock).
- [ ] **3× Wavecom Fastrack** (3 modems, 3 SIMs) for Phase 1b; each on its own COM port; 3 bridge instances (or one multi-serial bridge) on ports e.g. 5000, 5001, 5002.
- [ ] **Git** (optional): if `git` is not recognized in PowerShell, install [Git for Windows](https://git-scm.com/download/win) and reopen the terminal. This plan does not require Git to run the system.

---

## Phase 1 — One queue + workers (no interleaving)

**Problem:** Each tap currently starts a **new thread** that talks to the modem. Two taps close together → two threads → bytes interleave → failed SMS.

**Goal:** One **queue**; workers send **one message at a time per modem** (no two threads on same modem). With **3 modems** (Phase 1b), 3× throughput.

| Step | Action |
|------|--------|
| 1.1 | In `reader_service.py`, add a **global `queue.Queue`** for SMS jobs: `(phone_number, message)`. |
| 1.2 | **Single modem first:** One daemon thread: `while True: job = q.get(); send_sms_via_bridge(...); sleep(delay); q.task_done()`. |
| 1.3 | In `on_tag_epc`, **replace** `threading.Thread(target=_send).start()` with **`sms_queue.put(...)`** only. |
| 1.4 | Optional: **max queue size** (e.g. 500). If full, log `[SMS] queue full, skipped` and still log tap. |
| 1.5 | Test: wave tag 5 times quickly → one clean `AT+CMGS` per message. Then add **Phase 1b (3 modems)**. |

**Done when:** No corruption; one modem gets one sequence at a time. Then Phase 1b adds 3 modems.

---

## Phase 1b — 3 modems (3× Wavecom Fastrack, 3 SIMs)

**Goal:** Use **3 modems** so queue drains ~**3× faster**; each SIM still has a **delay between sends** to avoid carrier block. Target: **~5–10 minutes** to clear a rush of 600 taps.

| Step | Action |
|------|--------|
| 1b.1 | **Hardware:** 3× Wavecom Fastrack → 3× USB/COM (e.g. COM3, COM5, COM7). Each modem has its own SIM. |
| 1b.2 | **3× Serial-Ethernet Bridge:** Run **3 instances** of the bridge app, each bound to a **different COM** and **different TCP port** (e.g. 5000, 5001, 5002). Or use one bridge that supports multiple serial ports if you have one. |
| 1b.3 | **Config:** In `config.yaml`, define **list of bridges** instead of single host/port, e.g. `sms_bridge.endpoints: [{host: "127.0.0.1", port: 5000}, {host: "127.0.0.1", port: 5001}, {host: "127.0.0.1", port: 5002}]`. |
| 1b.4 | **Worker logic:** One **queue**, one **worker thread** (or one per modem). Worker takes next job, picks **the modem that has been idle longest** (round-robin or “least recently used”), sends via that bridge, then records **last_send_time** for that modem and **sleeps** so the **same** modem doesn’t send again for `min_seconds_between_sms` (e.g. **5–10 seconds** per SIM). |
| 1b.5 | **Delay per SIM:** Set `min_seconds_between_sms: 5` (or 8–10 for extra safety). So: modem A sends → wait 5 s before A can send again; B and C can send in between. Result: up to **3 SMS every 5 s** = **36/min**; 600 in **~17 min**. With 8 s: 600 in ~27 min. Adjust to stay under carrier limits. |
| 1b.6 | **Real-time target:** With 3 modems and 5–10 s delay per SIM, 600 messages clear in **~10–20 min**. So “5–10 min delay” per tap during peak is achievable; worst case ~15–20 min if queue is full. |

**Done when:** One queue feeds 3 bridges; each SIM sends at most one SMS every `min_seconds_between_sms`; no SIM block; queue drains in target window.

### Can we reduce to 1–2 minutes? (trade-off: more prone to block)

| Target | Approx. delay per SIM | 600 messages in | Block risk |
|--------|------------------------|-----------------|------------|
| **5–10 min** (safe) | 5–10 s | ~10–20 min | Low |
| **3–5 min** (medium) | 2–3 s | ~5–7 min | Medium — test with your carrier |
| **1–2 min** (aggressive) | ~0.5–1 s | ~2–3 min | **High** — many carriers will throttle or block |

**Why 1–2 min is riskier:**  
To clear 600 in **2 min** you need **300/min total** = **100/min per SIM** with 3 modems ≈ **1.7 SMS per second per SIM**. That means `min_seconds_between_sms` around **0.5–1 s**. Carriers often treat **sustained >1/sec per SIM** as bulk/spam and may block or temporarily disable the number.

**Practical suggestion:**
- **Start with 5–10 s** (5–10 min delivery); confirm no block over a few days.
- **Then try 2–3 s** (3–5 min delivery) and watch for failed sends or carrier warnings.
- **1–2 min** is possible only if your carrier allows it (e.g. some business plans); use a **test SIM** first. If one SIM gets blocked, the other two keep working.

So: **yes, 1–2 min is possible** if you lower the delay, but **yes, it is more prone to blocking** unless your carrier explicitly allows high throughput. The plan keeps **5–10 min** as the safe default; you can tune `min_seconds_between_sms` down and accept the risk.

---

## Phase 2 — Contact for every student (600 numbers)

**Problem:** `sms_bridge.notify_student_id` + one number only works for Daniel.

**Pick one:**

### Option A — SQLite `enrollment` + `contact` column (simplest for StudentDetector-only)

| Step | Action |
|------|--------|
| 2A.1 | Add column `contact TEXT` to `enrollment` (migration script or `ALTER TABLE`). |
| 2A.2 | Extend `enroll.py` to accept optional phone: `python enroll.py <EPC> <student_id> "Name" --contact 09...` |
| 2A.3 | Or bulk import: CSV `epc,student_id,name,contact` → script inserts/updates SQLite. |
| 2A.4 | On tap, if enrolled and `contact` not empty → enqueue SMS with that number. |

### Option B — SQL Server `Students` (same as TAPnTEXT)

| Step | Action |
|------|--------|
| 2B.1 | Install **pyodbc** + ODBC Driver for SQL Server. |
| 2B.2 | Store connection string in `config.yaml` (or env var), not committed with password. |
| 2B.3 | After SQLite match, map **EPC → RFIDTag** in SQL Server (or map by `student_id` if aligned). |
| 2B.4 | `SELECT Contact FROM Students WHERE RFIDTag = ?` (or equivalent) → enqueue SMS to `Contact`. |

**Done when:** Every enrolled student has a **phone number source** and tap triggers **enqueue** with correct number.

---

## Phase 3 — Bulk enroll ~600 tags

| Step | Action |
|------|--------|
| 3.1 | **Stable EPC** per card: use current parser (27-byte + mask tail) so each physical tag maps to **one** hex string. |
| 3.2 | **Capture EPCs**: run `reader_service.py`, tap each card once, copy `[TAP] EPC=...` to a spreadsheet, or script that appends to CSV. |
| 3.3 | **Bulk script**: read CSV → `Storage.enroll(epc, student_id, name)` (+ contact if Phase 2A). |
| 3.4 | **Verify**: `python enroll.py` or SQLite browser — row count ≥ 600. |

**Done when:** All gate cards enrolled; each tap resolves to a student (and optional contact).

---

## Phase 4 — Throughput and policy

**Reality:** One GSM modem sends roughly **one SMS every several seconds**. 600 sequential SMS ≈ **tens of minutes to hours**.

| Step | Action |
|------|--------|
| 4.1 | **Decide policy:** (a) SMS every tap, (b) SMS only for subset, (c) digest/batch, (d) max queue then drop with log. |
| 4.2 | If (a): set expectations — queue will grow during rush; consider **second modem/bridge** later. |
| 4.3 | **Debounce** `debounce_ms`: keep **2–5 s** so one card in field doesn’t spam queue. |
| 4.4 | **Monitor**: log queue length periodically or on each enqueue when length > N. |

**Done when:** You accept backlog behavior or cap queue and document it.

---

## Phase 4b — Avoid SIM blocking (bulk / carrier limits)

**Problem:** Carriers often **block or throttle** SIMs that send too many SMS in a short time (anti-spam). 600 messages in a burst can get the SIM flagged.

**Goal:** Rate-limit sends and/or use a tool or gateway that is less likely to trigger blocks.

### Option 1 — Rate limiting per modem (recommended; use with 3 modems)

| Step | Action |
|------|--------|
| 4b.1 | **Per modem** (not global): each SIM has **min_seconds_between_sms** (e.g. **5–10 s**) before it can send again. With **3 modems**, 3 messages can go out in parallel every 5–10 s. |
| 4b.2 | Config: `sms_bridge.min_seconds_between_sms: 5` (or 8–10 for conservative). Worker tracks `last_send_time` per endpoint; before sending on modem M, sleep until `last_send_time[M] + min_seconds` has passed. |
| 4b.3 | **Near real-time:** 3 modems × 1 SMS per 5 s = **36/min** → 600 in **~17 min**. With 10 s: **18/min** → 600 in **~33 min**. So **5–10 min** to clear a full queue is in range if delay is 5–8 s. |
| 4b.4 | Optional **cap per SIM per hour** if carrier is strict (e.g. 60/hour per SIM); rest stay in queue. |

**Pros:** Simple, works with 3× Serial Bridge + 3 modems. **Cons:** During huge rush, queue can still grow; 5–10 min delivery is the target, not seconds.

---

### Option 2 — Gammu (tool for GSM modems)

**Gammu** is an open-source suite for modems (send SMS, read inbox, etc.) with **rate limiting and retries**. You can use it **instead of** raw AT over the bridge, or **alongside** (e.g. bridge for TAPnTEXT, Gammu for bulk from StudentDetector).

| Step | Action |
|------|--------|
| 4b.5 | Install: [Gammu](https://wammu.eu/gammu/) (Windows binaries) or `gammu` on Linux. |
| 4b.6 | Configure `gammurc` for your modem (COM port, baud). Gammu can send with **`--delay`** between messages. |
| 4b.7 | **Option A:** StudentDetector **enqueues**; a separate script/worker runs `gammu sendsms TEXT <number> "<message>"` (or use Gammu’s daemon/smsd) with a **delay loop**. |
| 4b.8 | **Option B:** Keep using your **Serial Bridge** for sending but **add the same delay** in the worker (Option 1). Gammu does not remove the need for rate limiting—it just gives another way to talk to the modem. |

**Suggestion:** If you already have the bridge + AT+CMGS working, **Option 1 (delay in worker)** is enough to avoid blocks. Use **Gammu** if you want a dedicated SMS daemon, inbox reading, or multiple modems later.

---

### Option 3 — SMS gateway / API (avoid SIM limits entirely)

Use an **SMS API** (Twilio, Semaphore, etc.) instead of the GSM modem for **bulk**; keep the modem for low-volume or backup.

| Step | Action |
|------|--------|
| 4b.9 | Sign up for an SMS API; get API key and (optionally) a sender ID. |
| 4b.10 | In `reader_service.py`, add a second path: if `config.sms_api_url` (or similar) is set, **HTTP POST** to the API instead of TCP to the bridge. |
| 4b.11 | Queue worker calls either **bridge** or **API** per job; API handles rate limits and delivery. |
| 4b.12 | **Cost:** Per-SMS fee; no SIM block risk; higher throughput. |

**Pros:** No SIM blocking; scales. **Cons:** Cost, internet dependency, different config.

---

### Recommended for your setup (3 modems, near real-time)

| Priority | What to do |
|----------|------------|
| **First** | **Phase 1** (queue) + **Phase 1b** (3 modems, 3 bridges). **`min_seconds_between_sms: 5`** (or 8–10) **per modem**. No Gammu required. |
| **Target** | Parent gets SMS within **~5–10 min** of tap during rush; 600 taps clear in **~10–20 min** with 3 SIMs. |
| **If any SIM still gets blocked** | Increase delay for that SIM (e.g. 10–15 s) or cap per-SIM per hour; consider **Gammu** only if you need its extra features. |
| **If you need thousands/day** | Add **SMS API** as an option; keep 3 modems for redundancy or low volume. |

**Done when:** Each SIM is throttled; 3 modems drain the queue in the 5–10 min window; no block.

---

## Phase 5 — Hardening

| Step | Action |
|------|--------|
| 5.1 | **Bridge lock** (optional): in `SerialBridgeServer.SendToSerial`, wrap `serialPort.WriteLine` in `lock (_serialLock)` so two clients can’t interleave. |
| 5.2 | **Retry**: on `send_sms_via_bridge` failure, optional re-queue once or log to file. |
| 5.3 | **Idempotency**: optional “same EPC within 60s → don’t enqueue second SMS” to reduce duplicates at gate. |
| 5.4 | **Run as service**: Task Scheduler / NSSM so `reader_service.py` restarts on boot. |

---

## Phase 6 — Checklist before go-live

- [ ] SMS queue + single worker implemented and tested.
- [ ] Contact source chosen (SQLite or SQL Server) and populated for all who should receive SMS.
- [ ] 600 (or expected) enrollments in SQLite with stable EPCs.
- [ ] Bridge on correct IP/port; firewall allows TCP from reader PC.
- [ ] Other PCs **disconnect** from bridge when this PC sends SMS, **or** bridge uses a lock.
- [ ] Queue policy documented (max size / drop / who gets SMS).
- [ ] **SIM block avoidance:** per-modem delay (e.g. `min_seconds_between_sms: 5–10`) and 3 modems wired (Phase 1b + 4b).

---

## File map (after implementation)

| What | Where |
|------|--------|
| Reader + tap + enqueue SMS | `reader_service.py` |
| SMS TCP sequence | `send_sms_via_bridge()` in `reader_service.py` |
| Enroll + optional contact | `enroll.py`, `storage.py` |
| Config (bridge, message template) | `config.yaml` |
| This plan | `docs/PLAN_SCALING_AND_SMS_QUEUE.md` |

---

## Order of work (summary)

1. **Phase 1** — One queue + one worker (single modem first).
2. **Phase 1b** — 3 modems (3× Wavecom Fastrack), 3 bridges, per-modem delay → **~5–10 min** to clear 600.
3. **Phase 2** — Contacts (SQLite or SQL Server).
4. **Phase 3** — Bulk enroll.
5. **Phase 4** — Policy + monitoring.
6. **Phase 4b** — Per-SIM rate limit (5–10 s between sends per modem); aligns with Phase 1b.
7. **Phase 5** — Lock / retry / service.

**Target:** Near real-time SMS (parent gets message within **5–10 min** of tap); **3 SIMs** so no single SIM is overloaded and no block.
