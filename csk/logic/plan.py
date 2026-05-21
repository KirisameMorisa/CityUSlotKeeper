"""P0' fire plan generator.

Per the architecture decision (math-verified, week peaks 19/19):

  target_weekday  | book hrs | refill split (A→B handover hrs)
  ----------------+----------+----------------------------------
  1-4 (Mon-Thu)   |    7     | 4 even   [14, 16, 18, 20]
  5 (Fri)         |    7     | 3 odd    [15, 17, 19]
  6 (Sat)         |    4     | 2 even   [14, 16]
  7 (Sun)         |    4     | 2 odd    [15, 17]

A is always the fire principal. B picks up the refill_split hours during the
02-05 swap. Reserved hours are subtracted from fire_hours (we don't book
slots that are platform-blocked).
"""

from dataclasses import dataclass
from datetime import date


@dataclass(frozen=True)
class FirePlan:
    target_date: date
    weekday: int                # ISO weekday 1..7
    fire_hours: tuple[int, ...]
    refill_split: tuple[int, ...]
    reserved_hours: tuple[int, ...]
    fallback_resources: tuple[str, ...]


# P0' rule table — fixed by architecture decision
_RULE = {
    1: {"book": 7, "refill": (14, 16, 18, 20)},  # Mon
    2: {"book": 7, "refill": (14, 16, 18, 20)},  # Tue
    3: {"book": 7, "refill": (14, 16, 18, 20)},  # Wed
    4: {"book": 7, "refill": (14, 16, 18, 20)},  # Thu
    5: {"book": 7, "refill": (15, 17, 19)},      # Fri  ← odd refill keeps B peak ≤ 19
    6: {"book": 4, "refill": (14, 16)},          # Sat
    7: {"book": 4, "refill": (15, 17)},          # Sun
}


def _bookable_hours(start_hour: int, end_hour: int,
                    reserved: set[int]) -> list[int]:
    """[start_hour, end_hour) minus reserved, sorted ascending."""
    return sorted(h for h in range(start_hour, end_hour) if h not in reserved)


def make_fire_plan(target_date: date,
                   reserved: set[int],
                   fallback_resources: tuple[str, ...],
                   start_hour: int = 14,
                   end_hour: int = 23) -> FirePlan:
    """Build the FirePlan for `target_date` given reserved hours.

    Behaviour:
      - Pick first N bookable hours per the P0' rule (where N is "book" count).
      - If bookable < N (e.g. extra reserved blocks), use what's available.
      - If bookable == 0 (full-day reserved), fire_hours = ().
      - refill_split is filtered to hours actually in fire_hours.
    """
    weekday = target_date.isoweekday()
    rule = _RULE[weekday]
    n_book = rule["book"]
    refill_template = rule["refill"]

    bookable = _bookable_hours(start_hour, end_hour, reserved)
    fire_hours = tuple(bookable[:n_book])

    # Only refill hours that are actually in the fire plan
    fire_set = set(fire_hours)
    refill_split = tuple(h for h in refill_template if h in fire_set)

    return FirePlan(
        target_date=target_date,
        weekday=weekday,
        fire_hours=fire_hours,
        refill_split=refill_split,
        reserved_hours=tuple(sorted(reserved)),
        fallback_resources=fallback_resources,
    )


def is_full_day_reserved(reserved: set[int],
                         start_hour: int = 14,
                         end_hour: int = 23) -> bool:
    return all(h in reserved for h in range(start_hour, end_hour))


def random_fire_ns_for_window(today: date,
                                window_start: str = "02:00",
                                window_end: str = "05:00") -> int:
    """Deterministic-but-unpredictable fire moment in [window_start, window_end] HKT.

    SHA-256(date.isoformat()) -> first 8 bytes mod span -> offset.
    Same value within a day, different value each day.
    Used by cancel_refill to pick a swap moment that's hard to game.
    """
    import hashlib
    from csk.logic.timewin import hkt_at_ns

    sh, sm = (int(x) for x in window_start.split(":"))
    eh, em = (int(x) for x in window_end.split(":"))
    start_ns = hkt_at_ns(today, sh, sm, 0)
    end_ns = hkt_at_ns(today, eh, em, 0)
    span = end_ns - start_ns

    digest = hashlib.sha256(today.isoformat().encode()).digest()
    raw = int.from_bytes(digest[:8], "big")
    return start_ns + (raw % span)


def adaptive_refill_swap(*, weekday: int,
                         a_current: list[dict],
                         b_current: list[dict]) -> list[dict]:
    """Compute which A holdings to swap to B based on actual current state.

    Replaces the hardcoded P0' refill_split with a dynamic computation:
    given the actual holdings of A and B for a target date (after BOOK +
    any manual補救), figure out how many hours A holds in excess of the
    P0' target, and pick those to hand over to B.

    P0' targets (post-refill):
        weekday  | A target | B target | refill_template
        ---------+----------+----------+--------------------------
        1-4      |    3     |    4     | even [14,16,18,20]
        5        |    4     |    3     | odd  [15,17,19]
        6        |    2     |    2     | even [14,16]
        7        |    2     |    2     | odd  [15,17]

    Note: 5 (Fri) flips: A keeps the odd-leftover (4 hrs: 14,16,18,20),
    B takes the odd refill (3 hrs).

    Args:
        weekday: ISO weekday 1..7
        a_current: list of A holdings on target_date (each {hour, resource_id, ...})
        b_current: list of B holdings on target_date (same shape)

    Returns:
        List of A holdings (subset of a_current) to swap to B. Each is a
        dict with all original fields. Caller cancel_refill iterates these,
        cancels each via A's JWT, then books the same hour via B's JWT.
    """
    rule = _RULE[weekday]
    refill_template = set(rule["refill"])
    n_book = rule["book"]
    n_refill = len(rule["refill"])
    a_target_count = n_book - n_refill   # how many A should keep after refill
    b_target_count = n_refill

    a_hours = sorted(int(h["hour"]) for h in a_current)
    b_hours = sorted(int(h["hour"]) for h in b_current)
    a_set = set(a_hours)
    b_set = set(b_hours)

    a_excess = max(0, len(a_hours) - a_target_count)
    b_deficit = max(0, b_target_count - len(b_hours))
    n_swap = min(a_excess, b_deficit)

    if n_swap == 0:
        return []

    # Prefer swapping A hours that are in P0' refill_template (B "should" hold).
    # Among A's holdings, the ones matching template come first, then the rest.
    in_template = [h for h in a_current if int(h["hour"]) in refill_template]
    not_in_template = [h for h in a_current if int(h["hour"]) not in refill_template]

    # Sort by hour for deterministic ordering
    in_template.sort(key=lambda h: int(h["hour"]))
    not_in_template.sort(key=lambda h: int(h["hour"]))

    # Don't swap an hour B already holds (defensive)
    candidates = [h for h in (in_template + not_in_template)
                  if int(h["hour"]) not in b_set]
    return candidates[:n_swap]


