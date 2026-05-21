"""Timing/threshold knobs that are actually wired into the code.

Source-of-truth for values that get import'd from this module. If a knob
is hardcoded somewhere in the code (e.g. SMTP timeout = 15 in mailer.py),
do NOT add it here speculatively — only put a value here when at least
one callsite actually `from csk.tuning import X`.

Convention: <DOMAIN>_<UNIT>_<DESCRIPTION>. All durations include unit suffix
(_S = seconds, _MS = milliseconds, _NS = nanoseconds).
"""

# ---- spin / time precision ----
SPIN_FAR_SLEEP_S = 0.1            # remaining > 1s: coarse sleep
SPIN_MID_SLEEP_S = 0.001          # 200ms..1s: ~Windows timer resolution
SPIN_HOT_WINDOW_NS = 200_000_000  # < 200ms: pure busy-wait
SPIN_PROGRESS_INTERVAL_NS = 30_000_000_000  # log "Xs remaining" every 30s

# ---- NTP ----
NTP_SAMPLE_INTERVAL_S = 0.05

# ---- BOOK burst-retry ----
BURST_RETRY_BACKOFF_S = 0.03      # 5xx/429: wait this then retry
BURST_TICK_SLEEP_MAX_S = 0.001    # rate-limit busy-wait granularity

# ---- cancel_refill ----
REFILL_PRELOAD_LEAD_S = 90        # login this many seconds before fire
REFILL_PRELOAD_SLEEP_MAX_S = 30
REFILL_IMMEDIATE_FIRE_DELAY_S = 120

# ---- API ----
API_DEFAULT_TIMEOUT_S = 10.0      # was 8s pre-5-1 — server occasionally takes 9-10s
