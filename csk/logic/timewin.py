"""Time-window helpers (target date, HKT/UTC conversion, week boundaries).

All functions are pure: given inputs, no I/O, no clock reads (callers pass
the clock in explicitly).
"""

from datetime import date, datetime, timedelta, timezone

HKT = timezone(timedelta(hours=8))


def target_date_for_fire(fire_clock: datetime, advance_days: int = 4) -> date:
    """Compute target date given the moment we observe the clock.

    Platform rule: at HKT 00:00:00 on day D, we can book day D + advance_days.
      e.g. 4-26 00:00 → can book 4-30  (D + 4)
           4-27 00:00 → can book 5-1
           4-28 00:00 → can book 5-2

    PROBE runs at 23:30 the day before BOOK, then BOOK fires at the next-day
    midnight. So on PROBE's clock:
      - PM (hour >= 12): fire happens tonight → fire's date = base + 1
        → target = base + advance_days + 1
      - AM (hour < 12):  fire just happened/about-to at today 00:00
        → fire's date = base, target = base + advance_days

    Examples:
      4-27 23:30 (PROBE) → fire 4-28 00:00 → target 5-2  (= 4-27 + 5)
      4-28 00:00 (BOOK)  → fire happening now → target 5-2  (= 4-28 + 4)
    """
    base = fire_clock.date()
    if fire_clock.hour >= 12:
        return base + timedelta(days=advance_days + 1)
    return base + timedelta(days=advance_days)


def hour_to_hkt_iso(target_date: date, hour: int) -> tuple[str, str]:
    """Return (start_utc_iso, end_utc_iso) for HKT [hour:00, hour+1:00) on target_date.

    Output format matches the booking API: '2026-04-30T06:00:00.000Z'.
    """
    hkt_start = datetime(
        target_date.year, target_date.month, target_date.day,
        hour, 0, 0, tzinfo=HKT,
    )
    hkt_end = hkt_start + timedelta(hours=1)
    utc_start = hkt_start.astimezone(timezone.utc)
    utc_end = hkt_end.astimezone(timezone.utc)
    return (
        utc_start.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        utc_end.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
    )


def hkt_day_range_utc_iso(target_date: date) -> tuple[str, str]:
    """[00:00, 23:59:59.999] HKT → UTC ISO range strings (for GET queries)."""
    hkt_start = datetime(target_date.year, target_date.month, target_date.day,
                         0, 0, 0, tzinfo=HKT)
    hkt_end = hkt_start + timedelta(days=1) - timedelta(milliseconds=1)
    return (
        hkt_start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        hkt_end.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.999Z"),
    )


def hkt_midnight_ns(d: date) -> int:
    """Epoch nanoseconds for HKT 00:00:00 on date d."""
    midnight_hkt = datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=HKT)
    return int(midnight_hkt.timestamp() * 1_000_000_000)


def fire_ts_ns_for_target(target_date: date, advance_days: int = 4) -> int:
    """Epoch ns for the moment BOOK fires to grab `target_date`'s slots.

    The platform opens slots `advance_days` ahead at HKT 00:00. So to grab
    target_date's slots, BOOK fires at HKT 00:00 of (target_date - advance_days).

    Example: target_date=5-2, advance_days=4 → fire at 4-28 00:00 HKT.

    NOT to be confused with hkt_midnight_ns(target_date) which gives the
    midnight of the target date itself (4 days too late for the spin target).
    """
    fire_date = target_date - timedelta(days=advance_days)
    return hkt_midnight_ns(fire_date)


def hkt_at_ns(target_date: date, hour: int, minute: int, second: int) -> int:
    """Epoch ns for given HKT date+time."""
    dt = datetime(target_date.year, target_date.month, target_date.day,
                  hour, minute, second, tzinfo=HKT)
    return int(dt.timestamp() * 1_000_000_000)


def hour_from_utc_iso(utc_iso: str) -> int | None:
    """Extract HKT hour from a UTC ISO string like '2026-04-30T06:00:00+00:00'."""
    if not utc_iso:
        return None
    s = utc_iso.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(HKT).hour


def date_from_utc_iso(utc_iso: str) -> date | None:
    """Extract HKT date from a UTC ISO string."""
    if not utc_iso:
        return None
    s = utc_iso.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(HKT).date()


def week_anchor_monday(d: date) -> date:
    """Monday of the ISO week containing d (isoweekday=1)."""
    return d - timedelta(days=d.isoweekday() - 1)


def now_hkt() -> datetime:
    return datetime.now(HKT)
