# CSK — CityUSlotKeeper

Automated booking for CityU library Study Carrels (119 primary, 113/114/115 fallback).
Two-account (A + B) book-then-cancel strategy with quota recycling.

## Quick start

```powershell
# 1. Install dependencies
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
playwright install chromium

# 2. Configure
copy config.example.yml config.yml
# Edit config.yml: set owners.A_username and owners.B_username (CityU EIDs)

# 3. Save credentials (interactive prompts)
python -m csk.cli save-creds --account A
python -m csk.cli save-creds --account B
python -m csk.cli save-email
python -m csk.cli test-email   # confirm SMTP works

# 4. Try a manual login + probe to verify
python -m csk.cli login --account A
python -m csk.cli probe
python -m csk.cli status

# 5. Install Windows scheduled tasks
powershell -ExecutionPolicy Bypass -File deploy\win\install_tasks.ps1

# Inspect status
powershell -ExecutionPolicy Bypass -File deploy\win\status.ps1
```

## Architecture in one paragraph

Five tasks run on a Windows Task Scheduler:

- **PROBE** (23:30) — login, fetch reserved hours for `target = today + 4`,
  generate fire plan via the P0' rule (Mon-Thu: 7 hrs / refill 4 even; Fri:
  7 hrs / refill 3 odd; Sat: 4 hrs / refill 2 even; Sun: 4 hrs / refill 2 odd),
  write `state.next_fire`.
- **BOOK** (23:55) — NTP-sync the offset (sub-20ms precision), warm 8 TCP
  connections, spawn 1 thread per fire-hour barrier-gated, all spin to HKT
  midnight, then burst-retry POST at 100Hz with immediate fallback chain
  on `bookingresourceclashlock`. Verify via independent GET.
- **CANCEL_REFILL** (02:00 + spin to a deterministic-random moment in
  [02:00, 05:00] HKT) — for each `refill_split` hour: A cancels, B books
  same slot in the same process (gap ~50ms, far less than competitors'
  reaction time at 03:00).
- **CANCEL** (X:58 hourly, fires at X:59:55) — segments holdings A+B by
  resource and consecutive hours, keeps each segment's first hour; cancels
  the rest. Recovers quota.
- **REMIND** (06/08/10/12) — finds today's earliest hour and emails 2 hrs
  before. Self-deduplicates per day.

All state in `state.json` (atomic rewrites + cross-platform file lock). Logs
in `logs/YYYY-MM-DD.log`. No mocking in tests; pure-function logic in `csk.logic`
is fully unit-tested (see `pytest tests/`).

## Why this works (anti-shitcode notes)

- **NTP, not HTTP Date headers.** Date-header precision is seconds; NTP is
  sub-20ms. Old system fired at 00:00:01.5 average; CSK aims for <50ms after
  HKT midnight. (See `csk/io/timeofday.py`.)
- **HTTP/1.1 only.** Server doesn't speak h2 (verified). Per-hour
  independent TCP connections, pre-warmed, are the only way to fire 7
  POSTs simultaneously. (See `csk/io/api.py`.)
- **No L3 DOM fallback.** Spike confirmed REST 100Hz POSTs unrate-limited
  (200/200 OK). Falling back to clicking around in Playwright is the largest
  source of complexity in the old system; we drop it.
- **Two accounts via book-then-refill, not parallel-fire.** A always fires;
  B picks up the refill in the early-morning swap. Math-verified to keep
  both within the 20/week quota with 1 hour of headroom (see
  `tests/test_quota.py`).

## Layout

```
csk/
  cli.py             # subcommand dispatcher
  config.py          # config.yml + keyring loader
  constants.py       # UUIDs, API base, form payload constants
  logging_setup.py   # per-day rotating logger
  io/                # all side-effecting code
    api.py           # REST client (single-attempt; retries owned by tasks)
    auth.py          # Playwright login + JWT cache
    mailer.py        # SMTP
    state.py         # state.json + atomic rewrites + lock
    timeofday.py     # NTP sync + nanosecond spin
  logic/             # pure functions; never imports io/
    plan.py          # P0' rule
    quota.py         # weekly simulation
    reserved.py      # API JSON → reserved hour set
    segment.py       # segment + first-slot for cancel decisions
    timewin.py       # date math, HKT/UTC conversion
  task/              # orchestration; imports both io/ and logic/
    probe.py         # PROBE (23:30)
    book.py          # BOOK (23:55 → spin → 00:00:00)
    cancel_refill.py # CANCEL_REFILL (02-05 random)
    cancel.py        # CANCEL (X:58 → X:59:55)
    remind.py        # REMIND (morning)
deploy/win/
  tasks_config.json
  install_tasks.ps1
  uninstall_tasks.ps1
  status.ps1
tests/               # logic/* covered; no mocks for io/
```

## Common operations

```powershell
# Run one task ad-hoc
python -m csk.cli probe
python -m csk.cli book

# Inspect state
python -m csk.cli status
type state.json

# Tail today's log
Get-Content logs\$(Get-Date -Format 'yyyy-MM-dd').log -Wait

# Re-run probe if you (or your partner) manually changed bookings
python -m csk.cli probe

# Force fresh JWT (e.g. after password change)
python -m csk.cli login --account A
python -m csk.cli login --account B
```

## Limitations / known issues

- **Playwright + locked screen on Windows**: PROBE may fail if the screen
  is locked at 23:30 because Chromium can't render. BOOK uses cached JWT
  and is unaffected.
- **NTP UDP blocked**: rare; if all 3 servers fail, BOOK aborts and emails
  rather than firing with bad time. Re-run manually after fixing network.
- **Cancel-refill gap > 200ms**: emails an alert. The race is between A's
  cancel hitting server and B's book reaching it; 200ms is generous but
  not zero. So far seen <100ms in spike testing.
