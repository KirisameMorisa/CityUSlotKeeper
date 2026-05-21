"""Weekly quota simulation (verifies P0' rule keeps both peaks ≤ 19)."""

from dataclasses import dataclass
from datetime import date, timedelta

from csk.logic.plan import _RULE


@dataclass(frozen=True)
class QuotaTimeline:
    points: list[tuple[str, int, int]]    # (label, A_quota, B_quota)
    peak_A: int
    peak_B: int


def simulate_p0_prime_week(start_monday: date | None = None) -> QuotaTimeline:
    """Trace one full week of fire/refill/same-day-cancel events under P0'.

    Returns timeline with per-event A/B quota counts and the peaks.
    Used by test_quota.py to assert peaks ≤ 19.

    Convention: event sequence over a "target week" (Mon..Sun) is driven by
    seven fire events that produce that week's bookings. fire-N happens on
    (target_date - 4); same-day-cancel happens on target_date afternoon.
    """
    points: list[tuple[str, int, int]] = []
    a, b = 0, 0
    points.append(("start", a, b))

    # Helper: fire one day (book all + immediate refill swap of refill_split hours)
    def fire_and_refill(target_wd: int):
        nonlocal a, b
        rule = _RULE[target_wd]
        n_book = rule["book"]
        n_refill = len(rule["refill"])
        a += n_book
        points.append((f"fire-wd{target_wd}", a, b))
        a -= n_refill
        b += n_refill
        points.append((f"refill-wd{target_wd}", a, b))

    # Helper: same-day cancel on target_wd
    # A cancels A's holdings (= n_book - n_refill), B cancels B's except the one first slot
    def same_day_cancel(target_wd: int):
        nonlocal a, b
        rule = _RULE[target_wd]
        n_book = rule["book"]
        n_refill = len(rule["refill"])
        # A holds (n_book - n_refill); B holds n_refill
        # First slot (hour 14) is kept by whoever has it.
        # P0' refill table: weekdays 1-4 + 6 cancel even (incl. 14) → B holds 14 → B keeps 14
        #                   weekday 5 + 7 cancel odd (excl. 14)    → A holds 14 → A keeps 14
        b_keeps_14 = target_wd in (1, 2, 3, 4, 6)
        cancel_A = (n_book - n_refill) if b_keeps_14 else (n_book - n_refill - 1)
        cancel_B = (n_refill - 1) if b_keeps_14 else n_refill
        a -= cancel_A
        b -= cancel_B
        points.append((f"same-day-cancel-wd{target_wd}", a, b))

    # Sequence: 7 fires over 7 days; same-day cancel for fire-1 happens on day 5 (after fire-5)
    # Fires are events 1..7, target weekdays 1..7
    # Same-day cancel event for fire-N happens *after* fire-(N+4) (when day N arrives)

    # day 1 (last Thu): fire wd1
    fire_and_refill(1)
    # day 2 (last Fri): fire wd2
    fire_and_refill(2)
    # day 3 (last Sat): fire wd3
    fire_and_refill(3)
    # day 4 (last Sun): fire wd4
    fire_and_refill(4)
    # day 5 (this Mon): fire wd5, then same-day cancel wd1 (target=Mon)
    fire_and_refill(5)
    same_day_cancel(1)
    # day 6 (Tue): fire wd6, same-day cancel wd2
    fire_and_refill(6)
    same_day_cancel(2)
    # day 7 (Wed): fire wd7, same-day cancel wd3
    fire_and_refill(7)
    same_day_cancel(3)
    # day 8 (Thu): same-day cancel wd4
    same_day_cancel(4)
    # day 9 (Fri): same-day cancel wd5
    same_day_cancel(5)
    # day 10 (Sat): same-day cancel wd6
    same_day_cancel(6)
    # day 11 (Sun): same-day cancel wd7
    same_day_cancel(7)

    peak_A = max(p[1] for p in points)
    peak_B = max(p[2] for p in points)
    return QuotaTimeline(points=points, peak_A=peak_A, peak_B=peak_B)


def count_used_quota(holdings: list, week_start_monday: date) -> int:
    """Count holdings (any account) within [week_start, +7d). For verification."""
    week_end = week_start_monday + timedelta(days=7)
    return sum(
        1 for h in holdings
        if week_start_monday <= h <= week_end - timedelta(days=1)
    )
