"""Tests for csk.logic.segment.segments_keep_first."""

from csk.logic.segment import CancelDecision, Holding, segments_keep_first


def _h(account, rid, hour):
    return Holding(account=account, resource_id=rid, hour=hour, occurrence_id=f"{rid}-{hour}")


def test_user_example_119_split_with_114_fallback():
    """User's canonical example:
       A: 119[14,15,16] + 119[18,19,20], B: 114[17]
       → 119 segments [14-16] and [18-20], 114 segment [17]
       → keep [119@14, 119@18, 114@17]
       → cancel_A = [119@15, 119@16, 119@19, 119@20], cancel_B = []
    """
    holdings = [
        _h("A", "119", 14), _h("A", "119", 15), _h("A", "119", 16),
        _h("B", "114", 17),
        _h("A", "119", 18), _h("A", "119", 19), _h("A", "119", 20),
    ]
    decision = segments_keep_first(holdings, reserved_per_resource={})

    assert isinstance(decision, CancelDecision)
    keep_hours = sorted((h.resource_id, h.hour) for h in decision.keep)
    assert keep_hours == [("114", 17), ("119", 14), ("119", 18)]

    cancel_A_hours = sorted(h.hour for h in decision.cancel_A)
    assert cancel_A_hours == [15, 16, 19, 20]
    assert decision.cancel_B == ()


def test_merged_view_AB_consecutive_same_resource():
    """A: 119[14], B: 119[15] → merged [14,15] one segment, keep 14, cancel B@15."""
    holdings = [_h("A", "119", 14), _h("B", "119", 15)]
    decision = segments_keep_first(holdings, reserved_per_resource={})
    assert [h.hour for h in decision.keep] == [14]
    assert decision.cancel_A == ()
    assert [h.hour for h in decision.cancel_B] == [15]


def test_single_hour_segment_kept():
    holdings = [_h("A", "119", 14)]
    decision = segments_keep_first(holdings, reserved_per_resource={})
    assert [h.hour for h in decision.keep] == [14]
    assert decision.cancel_A == ()
    assert decision.cancel_B == ()


def test_reserved_in_middle_splits_segment():
    """Hypothetical: A holds 119[14,15,17,18], hour 16 reserved.
       Even though we don't physically hold 16, reserved 16 acts as a
       segment break → segments [14,15] and [17,18], keep both firsts.
    """
    holdings = [
        _h("A", "119", 14), _h("A", "119", 15),
        _h("A", "119", 17), _h("A", "119", 18),
    ]
    decision = segments_keep_first(
        holdings, reserved_per_resource={"119": {16}}
    )
    keep_hours = sorted(h.hour for h in decision.keep)
    assert keep_hours == [14, 17]
    assert sorted(h.hour for h in decision.cancel_A) == [15, 18]


def test_gap_in_holdings_creates_two_segments():
    """A: 119[14,15] + 119[17,18] (no 16) — without reserved info, gap
    naturally splits segments.
    """
    holdings = [
        _h("A", "119", 14), _h("A", "119", 15),
        _h("A", "119", 17), _h("A", "119", 18),
    ]
    decision = segments_keep_first(holdings, reserved_per_resource={})
    keep_hours = sorted(h.hour for h in decision.keep)
    assert keep_hours == [14, 17]
    assert sorted(h.hour for h in decision.cancel_A) == [15, 18]


def test_separate_resources_independent():
    """A: 119[14,15], B: 113[16,17] → two separate segments, each keep first."""
    holdings = [
        _h("A", "119", 14), _h("A", "119", 15),
        _h("B", "113", 16), _h("B", "113", 17),
    ]
    decision = segments_keep_first(holdings, reserved_per_resource={})
    keep = sorted((h.resource_id, h.hour) for h in decision.keep)
    assert keep == [("113", 16), ("119", 14)]
    assert [h.hour for h in decision.cancel_A] == [15]
    assert [h.hour for h in decision.cancel_B] == [17]
