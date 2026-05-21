"""Tests for cancel.py fast-exit paths via RESERVED_HOURS_BY_WEEKDAY table.

These tests cover the data table only (the cancel.py runtime checks need
io stubs to exercise; we keep io-free unit tests here per CLAUDE.md "no mocks
for io" rule).
"""

from csk.logic.reserved import RESERVED_HOURS_BY_WEEKDAY


def test_weekdays_have_evening_reserved():
    for wd in (1, 2, 3, 4, 5):
        reserved = RESERVED_HOURS_BY_WEEKDAY[wd]
        assert 21 in reserved
        assert 22 in reserved
        # Daytime (14-20) should not be reserved
        for hour in range(14, 21):
            assert hour not in reserved


def test_saturday_reserved_evening_block():
    sat = RESERVED_HOURS_BY_WEEKDAY[6]
    # 18-22 reserved
    for hour in range(18, 23):
        assert hour in sat
    # 14-17 bookable
    for hour in range(14, 18):
        assert hour not in sat


def test_sunday_reserved_morning_and_evening():
    sun = RESERVED_HOURS_BY_WEEKDAY[7]
    # 9-12 morning reserved
    for hour in range(9, 13):
        assert hour in sun
    # 18-22 evening reserved
    for hour in range(18, 23):
        assert hour in sun
    # 14-17 bookable
    for hour in range(14, 18):
        assert hour not in sun


def test_reserved_table_covers_all_weekdays():
    """All 7 ISO weekdays must be present (no off-by-one risk in cancel.py)."""
    for wd in range(1, 8):
        assert wd in RESERVED_HOURS_BY_WEEKDAY
        assert isinstance(RESERVED_HOURS_BY_WEEKDAY[wd], set)


def test_cancel_hours_14_to_20_all_bookable_on_weekdays():
    """The cancel scheduler runs 13:58 .. 21:58, generating cancel_hour 14..22.
    On weekdays, hours 14-20 should NEVER be in the reserved table (otherwise
    we'd skip a legitimate cancel and lose a quota recovery)."""
    for wd in (1, 2, 3, 4, 5):
        for cancel_hour in range(14, 21):
            assert cancel_hour not in RESERVED_HOURS_BY_WEEKDAY[wd], \
                f"weekday {wd} cancel_hour {cancel_hour} unexpectedly reserved"
