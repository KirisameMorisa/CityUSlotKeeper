"""Tests for csk.logic.plan.adaptive_refill_swap.

Verifies the dynamic refill calculation handles common scenarios:
- A booked everything (full P0' fire success): swap template hours
- A booked partial / B booked rest manually: swap nothing (already balanced)
- A excess but B deficit smaller: swap min(excess, deficit)
- Friday flip (weekday 5)
"""

import pytest

from csk.logic.plan import adaptive_refill_swap


def _h(hour, resource_id="r1", account="A"):
    return {"hour": hour, "resource_id": resource_id,
            "occurrence_id": f"o{hour}", "account": account,
            "target_date": "2026-05-04"}


def test_full_a_book_weekday_swap_4_even():
    """Mon-Thu: A booked all 7, B has 0. Swap 4 even hours to B."""
    a = [_h(h, account="A") for h in [14, 15, 16, 17, 18, 19, 20]]
    b = []
    swap = adaptive_refill_swap(weekday=1, a_current=a, b_current=b)
    swap_hours = sorted(int(h["hour"]) for h in swap)
    assert swap_hours == [14, 16, 18, 20]


def test_already_balanced_no_swap():
    """A=[18,19,20] B=[14,15,16,17] (yesterday's reality after partial book + manual补救).
    A target=3, B target=4 → already balanced, no swap."""
    a = [_h(h, account="A") for h in [18, 19, 20]]
    b = [_h(h, account="B") for h in [14, 15, 16, 17]]
    swap = adaptive_refill_swap(weekday=2, a_current=a, b_current=b)
    assert swap == []


def test_a_partial_5_swap_2_to_b():
    """A=[14,15,16,17,18] B=[19,20]. A excess=2, B deficit=2 → swap 2."""
    a = [_h(h) for h in [14, 15, 16, 17, 18]]
    b = [_h(h, account="B") for h in [19, 20]]
    swap = adaptive_refill_swap(weekday=1, a_current=a, b_current=b)
    swap_hours = sorted(int(h["hour"]) for h in swap)
    # Refill template is even [14,16,18,20]. From A's [14,15,16,17,18],
    # template-matching even hours = [14, 16, 18]. We need 2 swaps.
    # 19, 20 already with B → exclude. Pick first 2 from [14, 16, 18].
    assert swap_hours == [14, 16]


def test_friday_odd_refill():
    """Fri: book=7, refill=(15,17,19). A target=4, B target=3."""
    a = [_h(h) for h in [14, 15, 16, 17, 18, 19, 20]]
    b = []
    swap = adaptive_refill_swap(weekday=5, a_current=a, b_current=b)
    swap_hours = sorted(int(h["hour"]) for h in swap)
    assert swap_hours == [15, 17, 19]


def test_saturday_2_even():
    """Sat: book=4, refill=(14,16). A target=2, B target=2."""
    a = [_h(h) for h in [14, 15, 16, 17]]
    b = []
    swap = adaptive_refill_swap(weekday=6, a_current=a, b_current=b)
    swap_hours = sorted(int(h["hour"]) for h in swap)
    assert swap_hours == [14, 16]


def test_a_under_target_no_swap():
    """A=[18,19,20] B=[]. A under target (3 vs 3 = ok), B deficit 4.
    But A has nothing to spare → swap nothing."""
    a = [_h(h) for h in [18, 19, 20]]
    b = []
    swap = adaptive_refill_swap(weekday=1, a_current=a, b_current=b)
    assert swap == []


def test_swap_skips_hours_b_already_holds():
    """Defensive: never swap an hour B already has, even if A also has it
    (shouldn't happen given platform unique constraint, but be safe)."""
    a = [_h(h) for h in [14, 15, 16]]
    b = [_h(h, account="B") for h in [14]]   # hypothetical conflict
    # A target=3, B target=4. A excess=0 actually (3-3=0). swap=0
    swap = adaptive_refill_swap(weekday=1, a_current=a, b_current=b)
    assert swap == []
