"""Parse booking-API responses to find Reserved hours per resource.

The booking API returns a list of BookingRequest dicts. Hours owned by
"Reserved" / "libemt" are platform-blocked. We extract those into a
{resource_id: {hours}} map.

Also exposes RESERVED_HOURS_BY_WEEKDAY: a hardcoded fast-path table for
"hours that are always reserved on this weekday". Used by CANCEL fast-exit
to skip the full Playwright login when cancel_hour is structurally reserved.
Source of truth for live data is still extract_reserved_hours; this table
is only an optimization. Update it if the school changes the schedule.
"""

from datetime import date

from csk.constants import RESERVED_OWNER_MARKERS
from csk.logic.timewin import date_from_utc_iso, hour_from_utc_iso

# Hardcoded reserved hours per ISO weekday (1=Mon..7=Sun).
# Mon-Fri: 21-22 reserved.  Sat: 18-22.  Sun: 9-12 + 18-22.
RESERVED_HOURS_BY_WEEKDAY: dict[int, set[int]] = {
    1: {21, 22},
    2: {21, 22},
    3: {21, 22},
    4: {21, 22},
    5: {21, 22},
    6: {18, 19, 20, 21, 22},
    7: {9, 10, 11, 12, 18, 19, 20, 21, 22},
}


def is_reserved_owner(owner: str | None) -> bool:
    if not owner:
        return False
    return owner.strip() in RESERVED_OWNER_MARKERS


def extract_reserved_hours(booking_items: list[dict],
                           target_date: date) -> set[int]:
    """Reserved hours on `target_date` from one resource's booking list.

    Reserved entries can span multiple hours (e.g. StartDateTime 09:00,
    EndDateTime 13:00 → reserved hours = {9, 10, 11, 12}). We expand them.
    """
    out: set[int] = set()
    for item in booking_items:
        if not is_reserved_owner(item.get("Owner")):
            continue
        start_iso = item.get("StartDateTime")
        end_iso = item.get("EndDateTime")
        if date_from_utc_iso(start_iso) != target_date:
            continue
        start_h = hour_from_utc_iso(start_iso)
        end_h = hour_from_utc_iso(end_iso)
        if start_h is None or end_h is None:
            continue
        # end_h might be 0 if ending exactly at HKT midnight of next day → treat as 24
        if end_h <= start_h:
            end_h += 24
        for h in range(start_h, end_h):
            out.add(h % 24)
    return out


def filter_owner_holdings(booking_items: list[dict],
                          target_date: date,
                          owner_username: str) -> list[dict]:
    """Items where Owner matches owner_username (case-insensitive) on target_date."""
    if not owner_username:
        return []
    target_lc = owner_username.lower()
    out = []
    for item in booking_items:
        owner = (item.get("Owner") or "").lower()
        if owner != target_lc:
            continue
        start_iso = item.get("StartDateTime")
        if date_from_utc_iso(start_iso) != target_date:
            continue
        out.append(item)
    return out


