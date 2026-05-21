"""Tests for csk.logic.reserved using realistic API JSON shapes."""

from datetime import date

from csk.logic.reserved import (
    extract_reserved_hours,
    filter_owner_holdings,
    is_reserved_owner,
)


def test_is_reserved_owner():
    assert is_reserved_owner("Reserved")
    assert is_reserved_owner("libemt")
    assert not is_reserved_owner("testuser01")
    assert not is_reserved_owner(None)
    assert not is_reserved_owner("")


def test_extract_reserved_single_block():
    """Reserved 18:00-23:00 HKT on 2026-04-30 → hours {18,19,20,21,22}."""
    items = [{
        "Identity": "abc",
        "Owner": "Reserved",
        "StartDateTime": "2026-04-30T10:00:00+00:00",  # 18:00 HKT
        "EndDateTime":   "2026-04-30T15:00:00+00:00",  # 23:00 HKT
    }]
    assert extract_reserved_hours(items, date(2026, 4, 30)) == {18, 19, 20, 21, 22}


def test_extract_reserved_two_blocks_libemt():
    """Sun typical: 9-13 + 18-23 reserved."""
    items = [
        {
            "Owner": "libemt",
            "StartDateTime": "2026-05-03T01:00:00+00:00",  # 9:00 HKT
            "EndDateTime":   "2026-05-03T05:00:00+00:00",  # 13:00 HKT
        },
        {
            "Owner": "Reserved",
            "StartDateTime": "2026-05-03T10:00:00+00:00",  # 18:00 HKT
            "EndDateTime":   "2026-05-03T15:00:00+00:00",  # 23:00 HKT
        },
    ]
    expected = {9, 10, 11, 12, 18, 19, 20, 21, 22}
    assert extract_reserved_hours(items, date(2026, 5, 3)) == expected


def test_extract_ignores_non_reserved_users():
    items = [
        {"Owner": "testuser01",
         "StartDateTime": "2026-04-30T06:00:00+00:00",
         "EndDateTime":   "2026-04-30T07:00:00+00:00"},
    ]
    assert extract_reserved_hours(items, date(2026, 4, 30)) == set()


def test_extract_ignores_other_dates():
    items = [{
        "Owner": "Reserved",
        "StartDateTime": "2026-04-30T10:00:00+00:00",  # 18:00 HKT 4-30
        "EndDateTime":   "2026-04-30T15:00:00+00:00",
    }]
    assert extract_reserved_hours(items, date(2026, 4, 29)) == set()


def test_filter_owner_holdings_case_insensitive():
    items = [
        {"Owner": "testuser01",
         "StartDateTime": "2026-04-30T06:00:00+00:00",
         "EndDateTime":   "2026-04-30T07:00:00+00:00"},
        {"Owner": "OTHER",
         "StartDateTime": "2026-04-30T06:00:00+00:00",
         "EndDateTime":   "2026-04-30T07:00:00+00:00"},
    ]
    mine = filter_owner_holdings(items, date(2026, 4, 30), "TestUser01")
    assert len(mine) == 1
    assert mine[0]["Owner"] == "testuser01"


def test_filter_owner_holdings_empty_username_returns_empty():
    items = [{"Owner": "any", "StartDateTime": "2026-04-30T06:00:00+00:00",
              "EndDateTime": "2026-04-30T07:00:00+00:00"}]
    assert filter_owner_holdings(items, date(2026, 4, 30), "") == []
