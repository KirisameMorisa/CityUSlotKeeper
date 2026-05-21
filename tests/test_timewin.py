"""Tests for csk.logic.timewin."""

from datetime import date, datetime, timezone

from csk.logic.timewin import (
    HKT,
    date_from_utc_iso,
    fire_ts_ns_for_target,
    hkt_at_ns,
    hkt_day_range_utc_iso,
    hkt_midnight_ns,
    hour_from_utc_iso,
    hour_to_hkt_iso,
    target_date_for_fire,
    week_anchor_monday,
)


def test_target_date_pm_probe():
    # PROBE at 23:30 on 2026-04-25 → fire at 4-26 00:00 → target = 2026-04-30
    fire_clock = datetime(2026, 4, 25, 23, 30, 0, tzinfo=HKT)
    assert target_date_for_fire(fire_clock) == date(2026, 4, 30)


def test_target_date_am_fire_moment():
    # BOOK at exactly 00:00:01 on 2026-04-26 → target = 2026-04-30
    fire_clock = datetime(2026, 4, 26, 0, 0, 1, tzinfo=HKT)
    assert target_date_for_fire(fire_clock) == date(2026, 4, 30)


def test_target_date_continuity_across_midnight():
    # PROBE 23:30 today and BOOK 00:00 tomorrow must produce same target
    probe = target_date_for_fire(datetime(2026, 4, 27, 23, 30, tzinfo=HKT))
    book = target_date_for_fire(datetime(2026, 4, 28, 0, 0, 1, tzinfo=HKT))
    assert probe == book == date(2026, 5, 2)


def test_hour_to_hkt_iso():
    start, end = hour_to_hkt_iso(date(2026, 4, 30), 14)
    # 14:00 HKT == 06:00 UTC
    assert start == "2026-04-30T06:00:00.000Z"
    assert end == "2026-04-30T07:00:00.000Z"


def test_hour_to_hkt_iso_crosses_utc_midnight():
    """HKT 0:00 = UTC 16:00 prev day."""
    start, end = hour_to_hkt_iso(date(2026, 4, 30), 0)
    assert start == "2026-04-29T16:00:00.000Z"
    assert end == "2026-04-29T17:00:00.000Z"


def test_hkt_day_range_utc_iso():
    s, e = hkt_day_range_utc_iso(date(2026, 4, 30))
    # 00:00 HKT = 16:00 UTC prev day; 23:59:59.999 HKT = 15:59:59.999 UTC same day
    assert s.startswith("2026-04-29T16:00:00")
    assert e.startswith("2026-04-30T15:59:59")


def test_hkt_midnight_ns_round_trip():
    target = date(2026, 4, 30)
    ns = hkt_midnight_ns(target)
    dt = datetime.fromtimestamp(ns / 1e9, tz=HKT)
    assert dt == datetime(2026, 4, 30, 0, 0, 0, tzinfo=HKT)


def test_fire_ts_ns_is_target_minus_advance_days():
    """Regression: BOOK fires advance_days BEFORE target_date at HKT 00:00.

    Previously this was bugged — code used hkt_midnight_ns(target_date)
    which made spin wait 4 days too long, causing 0 POSTs to fire.
    """
    target = date(2026, 5, 2)         # Sat
    advance = 4
    ns = fire_ts_ns_for_target(target, advance)
    dt = datetime.fromtimestamp(ns / 1e9, tz=HKT)
    # Fire at 4-28 00:00 HKT, NOT 5-2 00:00 HKT
    assert dt == datetime(2026, 4, 28, 0, 0, 0, tzinfo=HKT)


def test_fire_ts_ns_differs_from_target_midnight_by_4_days():
    target = date(2026, 5, 2)
    diff_ns = hkt_midnight_ns(target) - fire_ts_ns_for_target(target, 4)
    assert diff_ns == 4 * 86400 * 10**9   # exactly 4 days


def test_hkt_at_ns_round_trip():
    ns = hkt_at_ns(date(2026, 4, 30), 13, 59, 55)
    dt = datetime.fromtimestamp(ns / 1e9, tz=HKT)
    assert dt == datetime(2026, 4, 30, 13, 59, 55, tzinfo=HKT)


def test_hour_from_utc_iso():
    # API typically returns "2026-04-30T06:00:00+00:00"
    assert hour_from_utc_iso("2026-04-30T06:00:00+00:00") == 14
    assert hour_from_utc_iso("2026-04-30T06:00:00Z") == 14
    assert hour_from_utc_iso("") is None


def test_date_from_utc_iso_handles_timezone_crossing():
    # 2026-04-30 16:00 UTC → 2026-05-01 00:00 HKT
    assert date_from_utc_iso("2026-04-30T16:00:00+00:00") == date(2026, 5, 1)


def test_week_anchor_monday():
    # 2026-04-30 = Thursday → Monday = 2026-04-27
    assert week_anchor_monday(date(2026, 4, 30)) == date(2026, 4, 27)
    # Monday → itself
    assert week_anchor_monday(date(2026, 4, 27)) == date(2026, 4, 27)
    # Sunday → previous Monday
    assert week_anchor_monday(date(2026, 5, 3)) == date(2026, 4, 27)
