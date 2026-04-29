# Step 1 done — How to test (Phase 1)

Phase 1 is applied: **one SMS queue** + **one worker** + **5 second delay** after each send. No more "new thread per tap" so the modem never gets mixed bytes.

---

## What we changed

1. **reader_service.py**
   - Added a **queue** (max 500 jobs). When Daniel taps, we **put** `(number, message)` in the queue instead of starting a new thread.
   - A **single background thread** takes one job → sends via bridge → waits **5 seconds** → takes the next. So only one SMS is "in flight" at a time.
   - You’ll see `[SMS] queued (q=1)` when a tap is queued, then `[SMS] sent to 09288334687` when it’s sent.

2. **config.yaml**
   - Added `min_seconds_between_sms: 5`. You can change it (e.g. 8 or 10) to be gentler on the SIM.

---

## How to test

1. **Start the Serial-Ethernet Bridge** (one modem on COM3, port 5000). Disconnect any other client (e.g. TAPnTEXT) so only StudentDetector talks to the bridge.

2. **Run the reader** (no need to activate venv):
   ```bat
   cd C:\Users\admin\Desktop\StudentDetector
   run.bat
   ```
   Or directly: `.venv\Scripts\python.exe reader_service.py`

3. **Wave Daniel’s tag 3–4 times fairly quickly** (within a few seconds).

   - You should see **one** `[TAP]` per wave (debounce may merge some).
   - You should see **`[SMS] queued (q=1)`**, then **`[SMS] queued (q=2)`**, etc., as taps are queued.
   - Then about **every 5 seconds** you should see **`[SMS] sent to 09288334687`** — one at a time, no overlapping.
   - The phone should receive **one SMS per tap** (or per debounced tap), each a few seconds apart.

4. **Check the bridge log:** You should see one clean `AT+CMGS="09288334687"` sequence, then the next one only after the previous finished. No mixed lines.

---

## If something’s wrong

| What you see | What to check |
|--------------|----------------|
| No `[SMS] queued` | Daniel’s tag and enrollment (student_id 2024-001); `sms_bridge` in config and bridge running. |
| `[SMS] send failed` | Bridge IP/port (e.g. 192.168.1.110:5000); other PC disconnected from bridge. |
| Queue grows but no `[SMS] sent` | Bridge not running or wrong port; check `[WARN] SMS bridge failed`. |
| Two SMS mixed in one | Should not happen anymore; if it does, we may have started two workers by mistake. |

---

## Next (when Step 1 looks good)

- **Phase 2:** Add contact for every student (so any enrolled student gets SMS to their number, not only Daniel).
- **Phase 1b:** Add 3 modems (3 bridges); worker picks the modem that was idle longest.

You can mark **Phase 1** as done in `docs/PLAN_SCALING_AND_SMS_QUEUE.md` and move on when you’re ready.
