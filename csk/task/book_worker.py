"""Per-hour burst-retry worker for BOOK.

Decision tree:
  201                                   → ok, return
  400 + bookingresourceclashlock        → fallback chain (113 → 114 → 115)
  401                                   → abort hour (no SSO in hot path)
  429 / 5xx / network                   → 30ms back-off, retry next tick
  Other 4xx                             → don't retry, return failed
  Deadline reached                      → return timeout
"""

import time
from dataclasses import dataclass
from datetime import date

from csk.io.api import BookResult, submit_booking, verify_owned_on_resource
from csk.io.timeofday import now_server_ns, spin_until_ns
from csk.tuning import (
    BURST_RETRY_BACKOFF_S,
    BURST_TICK_SLEEP_MAX_S,
)


@dataclass
class HourResult:
    hour: int
    ok: bool
    status: int
    occurrence_id: str | None
    booking_id: str | None
    resource_id: str
    fallback_used: str | None
    attempts: int
    latency_ms: float
    error: str | None


def fire_one_hour(*, sess, jwt: str, hour: int, target_date: date,
                  target_ns: int, offset_ns: int,
                  primary_id: str, fallback_ids: tuple[str, ...],
                  title: str, owner_username: str,
                  burst_rate_hz: int,
                  burst_deadline_s: float, hot_window_ms: int,
                  pre_fire_offset_ns: int = 0,
                  logger=None) -> HourResult:
    """Spin to target_ns (or target_ns - pre_fire_offset_ns), then burst-retry."""
    if not owner_username and logger:
        logger.warning(f"  worker H{hour:02d}: owner_username empty; "
                        f"verify-before-fallback disabled")
    # logger=None: avoid 7 workers each printing the same "spin: Xs remaining"
    # line every 30s. Main thread logs progress instead (see book.py).
    spin_target_ns = target_ns - pre_fire_offset_ns
    spin_until_ns(spin_target_ns, offset_ns,
                  hot_window_ns=hot_window_ms * 1_000_000,
                  logger=None)

    fire_actual_ns = now_server_ns(offset_ns)
    if logger:
        logger.info(f"  worker H{hour:02d}: spin exit, server_now-target_ns="
                    f"{(fire_actual_ns - target_ns)/1e6:+.1f}ms")
    deadline_ns = now_server_ns(offset_ns) + int(burst_deadline_s * 1e9)
    interval_ns = int(1e9 / burst_rate_hz)
    next_fire_ns = now_server_ns(offset_ns)
    used = primary_id
    attempts = 0
    last: BookResult | None = None

    while now_server_ns(offset_ns) < deadline_ns:
        rem = next_fire_ns - now_server_ns(offset_ns)
        if rem > 0:
            if rem > 2_000_000:
                time.sleep(min(BURST_TICK_SLEEP_MAX_S, rem / 1e9))
            continue
        next_fire_ns += interval_ns
        attempts += 1

        r = submit_booking(sess, jwt, used, hour, target_date, title=title)
        last = r
        if logger and (attempts == 1 or r.ok or r.status >= 400):
            logger.info(f"  worker H{hour:02d}: attempt={attempts} status={r.status} "
                        f"latency={r.latency_ms:.0f}ms "
                        f"err={(r.error or '')[:80]!r}")

        if r.ok:
            return HourResult(
                hour=hour, ok=True, status=r.status,
                occurrence_id=r.occurrence_id, booking_id=r.booking_id,
                resource_id=used, fallback_used=None,
                attempts=attempts, latency_ms=r.latency_ms, error=None,
            )

        # status=0 (timeout) and status=400 (clash) are both AMBIGUOUS:
        #   - timeout may have committed server-side (we just lost the response)
        #   - 400 "clash" may be against our own prior committed POST
        # GET-verify on `used` before triggering fallback to avoid double-booking.
        # See Round 3 plan Stage 1: verify-before-fallback (5-2 incident root cause).
        if r.status in (0, 400):
            # Stage 6 (opt-in pre-fire): if we're still BEFORE target_ns, the
            # server likely rejected as "not yet open" (no commit, no real clash).
            # Retry primary on next tick; don't verify (haven't committed) and
            # don't fallback (other resources will reject identically and burn
            # the fallback chain before midnight even arrives).
            if now_server_ns(offset_ns) < target_ns:
                if logger and attempts <= 3:
                    logger.info(f"  worker H{hour:02d}: pre-fire rejected "
                                f"(status={r.status} attempts={attempts}); "
                                f"retry primary")
                time.sleep(BURST_RETRY_BACKOFF_S)
                continue

            occ = verify_owned_on_resource(
                sess, jwt, used, hour, target_date, owner_username,
                timeout=3.0,
            )
            if occ:
                if logger:
                    logger.info(f"  worker H{hour:02d}: recovered via verify "
                                f"(POST status={r.status}, owned on {used[:8]})")
                return HourResult(
                    hour=hour, ok=True, status=201,
                    occurrence_id=occ, booking_id=None,
                    resource_id=used, fallback_used=None,
                    attempts=attempts, latency_ms=r.latency_ms,
                    error="recovered_via_verify",
                )
            # Not owned. Real timeout-and-failed or real competitor clash.
            # Fallback chain (Stage 2: respect deadline so worker returns
            # before main thread joins).
            for fb in fallback_ids:
                if now_server_ns(offset_ns) >= deadline_ns:
                    if logger:
                        logger.info(f"  worker H{hour:02d}: deadline hit "
                                    f"before fb {fb[:8]}")
                    break
                rb = submit_booking(sess, jwt, fb, hour, target_date, title=title)
                if logger:
                    logger.info(f"  worker H{hour:02d}: fallback {fb[:8]} "
                                f"status={rb.status} latency={rb.latency_ms:.0f}ms")
                if rb.ok:
                    return HourResult(
                        hour=hour, ok=True, status=rb.status,
                        occurrence_id=rb.occurrence_id, booking_id=rb.booking_id,
                        resource_id=fb, fallback_used=fb,
                        attempts=attempts, latency_ms=rb.latency_ms, error=None,
                    )
            return HourResult(
                hour=hour, ok=False, status=r.status,
                occurrence_id=None, booking_id=None,
                resource_id=used, fallback_used="all_lost",
                attempts=attempts, latency_ms=r.latency_ms,
                error=(r.error or "")[:200],
            )

        if r.status >= 500 or r.status == 429:
            time.sleep(BURST_RETRY_BACKOFF_S)
            continue

        if r.status == 401:
            return HourResult(
                hour=hour, ok=False, status=401,
                occurrence_id=None, booking_id=None,
                resource_id=used, fallback_used=None,
                attempts=attempts, latency_ms=r.latency_ms,
                error="jwt_rejected_in_burst",
            )

        return HourResult(
            hour=hour, ok=False, status=r.status,
            occurrence_id=None, booking_id=None,
            resource_id=used, fallback_used=None,
            attempts=attempts, latency_ms=r.latency_ms,
            error=(r.error or "")[:200],
        )

    if logger:
        logger.info(f"  worker H{hour:02d}: deadline_reached attempts={attempts} "
                    f"last_status={last.status if last else 'none'}")
    return HourResult(
        hour=hour, ok=False,
        status=last.status if last else 0,
        occurrence_id=None, booking_id=None,
        resource_id=used, fallback_used=None,
        attempts=attempts,
        latency_ms=last.latency_ms if last else 0,
        error="deadline_reached",
    )
