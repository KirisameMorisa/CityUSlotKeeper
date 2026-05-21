"""Spin precision regression test.

Marked `timing` because exact precision varies by host. CI should treat
flaky failures as a signal to re-run, not a hard fail.
"""

import time

import pytest

from csk.io.timeofday import now_server_ns, spin_until_ns


@pytest.mark.timing
def test_spin_short_distance_under_50ms():
    """spin_until_ns(now+500ms) should land within 50ms of target."""
    offset_ns = 0  # use local clock for the test
    target = time.time_ns() + 500_000_000
    actual = spin_until_ns(target, offset_ns)
    overshoot = actual - target
    assert 0 <= overshoot < 50_000_000, (
        f"overshoot={overshoot/1e6:.2f}ms outside [0, 50)ms"
    )


@pytest.mark.timing
def test_spin_already_past_returns_immediately():
    """Target already in past → return without delay."""
    offset_ns = 0
    target = time.time_ns() - 1_000_000_000  # 1s ago
    t0 = time.time_ns()
    spin_until_ns(target, offset_ns)
    elapsed = time.time_ns() - t0
    assert elapsed < 5_000_000  # <5ms wall time


@pytest.mark.timing
def test_spin_hot_window_under_5ms():
    """Hot loop only (target = now + 100ms, hot_window = 200ms)."""
    offset_ns = 0
    target = time.time_ns() + 100_000_000
    actual = spin_until_ns(target, offset_ns, hot_window_ns=200_000_000)
    overshoot = actual - target
    assert 0 <= overshoot < 5_000_000, (
        f"hot-loop overshoot={overshoot/1e6:.2f}ms outside [0, 5)ms"
    )


def test_now_server_ns_applies_offset():
    offset = 1_500_000_000  # +1.5s
    before = time.time_ns()
    server = now_server_ns(offset)
    assert server >= before + offset - 1_000_000  # ~1ms tolerance
    assert server <= before + offset + 1_000_000
