"""Tests for csk.logic.plan: P0' rule + reserved edge cases."""

from datetime import date, timedelta

import pytest

from csk.logic.plan import (
    FirePlan,
    is_full_day_reserved,
    make_fire_plan,
)

FALLBACK = ("113-uuid", "114-uuid", "115-uuid")


def _date_for_weekday(wd: int) -> date:
    """Return some real date with isoweekday == wd."""
    # 2026-04-27 is Mon (wd=1); add wd-1 days for others
    return date(2026, 4, 27) + timedelta(days=wd - 1)


@pytest.mark.parametrize("wd,expected_book,expected_refill", [
    (1, 7, (14, 16, 18, 20)),  # Mon
    (2, 7, (14, 16, 18, 20)),  # Tue
    (3, 7, (14, 16, 18, 20)),  # Wed
    (4, 7, (14, 16, 18, 20)),  # Thu
    (5, 7, (15, 17, 19)),       # Fri — odd refill
    (6, 4, (14, 16)),           # Sat
    (7, 4, (15, 17)),           # Sun
])
def test_p0_prime_table(wd, expected_book, expected_refill):
    target = _date_for_weekday(wd)
    plan = make_fire_plan(target, reserved=set(), fallback_resources=FALLBACK)
    assert isinstance(plan, FirePlan)
    assert len(plan.fire_hours) == expected_book
    assert plan.refill_split == expected_refill


def test_mon_full_day_unreserved():
    # 2026-04-27 = Mon
    plan = make_fire_plan(date(2026, 4, 27), reserved=set(),
                          fallback_resources=FALLBACK)
    assert plan.fire_hours == (14, 15, 16, 17, 18, 19, 20)
    assert plan.refill_split == (14, 16, 18, 20)


def test_sat_reserved_evening():
    # 2026-05-02 = Sat, reserved 18-23 (typical)
    reserved = {18, 19, 20, 21, 22}
    plan = make_fire_plan(date(2026, 5, 2), reserved=reserved,
                          fallback_resources=FALLBACK)
    assert plan.fire_hours == (14, 15, 16, 17)
    assert plan.refill_split == (14, 16)


def test_sun_reserved_morning_and_evening():
    # 2026-05-03 = Sun, reserved 9-13 + 18-22
    reserved = {9, 10, 11, 12, 18, 19, 20, 21, 22}
    plan = make_fire_plan(date(2026, 5, 3), reserved=reserved,
                          fallback_resources=FALLBACK)
    assert plan.fire_hours == (14, 15, 16, 17)
    assert plan.refill_split == (15, 17)


def test_full_day_reserved():
    # 2026-05-01 (Fri) — full day reserved (per user's screenshot)
    reserved = set(range(0, 24))
    plan = make_fire_plan(date(2026, 5, 1), reserved=reserved,
                          fallback_resources=FALLBACK)
    assert plan.fire_hours == ()
    assert plan.refill_split == ()
    assert is_full_day_reserved(reserved)


def test_partial_reservation_drops_refill_hour():
    # Mon with 16 reserved (hypothetical) → refill_split should drop 16
    plan = make_fire_plan(date(2026, 4, 27), reserved={16},
                          fallback_resources=FALLBACK)
    # bookable = 14,15,17,18,19,20,21 → take first 7 = (14,15,17,18,19,20,21)
    assert 16 not in plan.fire_hours
    assert 16 not in plan.refill_split
    assert plan.refill_split == (14, 18, 20)


def test_is_full_day_reserved_partial_returns_false():
    assert not is_full_day_reserved({14, 15, 16})  # only morning reserved
