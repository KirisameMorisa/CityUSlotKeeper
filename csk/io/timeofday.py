"""NTP time sync + nanosecond spin-wait.

Why NTP and not HTTP Date headers?
  HTTP Date headers (used by the old CityU-Booking) are precise to seconds
  only — meaning offset error is ±500ms typical. NTP gives sub-20ms
  precision, which lets us fire within 50ms of HKT midnight (vs the old
  system's 1-2s drift that cost slots to competitors).

Spin design:
  - Far (>1s remaining): time.sleep(0.1) — power-friendly
  - Mid (200ms..1s):     time.sleep(0.001) — Windows scheduler resolution
  - Hot (<200ms):        pure busy-wait — sub-millisecond accuracy
"""

import statistics
import time
from dataclasses import dataclass

import ntplib

from csk.tuning import (
    NTP_SAMPLE_INTERVAL_S,
    SPIN_FAR_SLEEP_S,
    SPIN_HOT_WINDOW_NS,
    SPIN_MID_SLEEP_S,
    SPIN_PROGRESS_INTERVAL_NS,
)


@dataclass(frozen=True)
class NtpResult:
    offset_ns: int            # server_time_ns - local_time_ns
    rtt_ns: int               # min RTT across samples
    source: str               # which NTP server provided the best sample
    sampled_at_ns: int        # local time when sample was taken


def sync_ntp_offset(
    servers: tuple[str, ...] = ("pool.ntp.org", "time.windows.com", "time.google.com"),
    samples_per_server: int = 4,
    timeout_s: float = 2.0,
    logger=None,
) -> NtpResult:
    """Query each NTP server `samples_per_server` times. Pick the sample
    with the smallest RTT (best precision).

    Raises RuntimeError if all servers fail.
    """
    client = ntplib.NTPClient()
    samples: list[tuple[str, float, float, float]] = []
    # (server, offset_s, rtt_s, sampled_at_local_s)

    for server in servers:
        for _ in range(samples_per_server):
            t0 = time.time()
            try:
                resp = client.request(server, version=3, timeout=timeout_s)
            except (ntplib.NTPException, OSError) as e:
                if logger:
                    logger.warning(f"NTP {server} failed: {type(e).__name__}: {e}")
                break  # next server
            samples.append((server, resp.offset, resp.delay, t0))
            time.sleep(NTP_SAMPLE_INTERVAL_S)

    if not samples:
        raise RuntimeError("All NTP servers failed")

    # Pick min RTT
    server, offset_s, rtt_s, sampled_at_s = min(samples, key=lambda s: s[2])

    # P1-G: cross-validate against median. If best-rtt sample is way off
    # from the median (>2× rtt), it's likely a network/server outlier —
    # use median offset instead. Best-rtt selection alone can pick a
    # latency-favored but offset-bad sample.
    offsets = [s[1] for s in samples]
    median_offset = statistics.median(offsets)
    used_median = False
    if abs(offset_s - median_offset) > rtt_s * 2:
        if logger:
            logger.warning(
                f"[NTP] outlier detected: best-rtt offset={offset_s*1000:+.1f}ms "
                f"vs median={median_offset*1000:+.1f}ms (rtt={rtt_s*1000:.1f}ms); "
                f"falling back to median offset"
            )
        offset_s = median_offset
        used_median = True

    result = NtpResult(
        offset_ns=int(offset_s * 1e9),
        rtt_ns=int(rtt_s * 1e9),
        source=server + ("+median" if used_median else ""),
        sampled_at_ns=int(sampled_at_s * 1e9),
    )
    if logger:
        logger.info(
            f"[NTP] offset={result.offset_ns/1e6:+.3f}ms "
            f"rtt={result.rtt_ns/1e6:.1f}ms src={result.source} "
            f"({len(samples)} samples)"
        )
    return result


def now_server_ns(offset_ns: int) -> int:
    """Server-aligned epoch nanoseconds."""
    return time.time_ns() + offset_ns


def spin_until_ns(target_ns: int, offset_ns: int,
                  hot_window_ns: int = SPIN_HOT_WINDOW_NS,
                  logger=None) -> int:
    """Block until server time >= target_ns. Returns actual fire time (ns, server).

    Tiered sleep:
      remaining > 1s        → sleep 100ms
      hot_window..1s        → sleep 1ms (~Windows timer resolution)
      <hot_window           → busy-wait (NO sleep, NO log, NO yield)

    If logger is given and remaining > 30s, prints a progress line every ~30s
    so long spins are visible in production logs.

    No mid-spin resync (offset is captured before entering this and stays
    fixed; clock drift over <5min is <3ms — well within tolerance).
    """
    last_log_ns = 0
    while True:
        rem = target_ns - now_server_ns(offset_ns)
        if rem <= 0:
            return now_server_ns(offset_ns)
        if logger is not None and rem > SPIN_PROGRESS_INTERVAL_NS:
            now = time.time_ns()
            if last_log_ns == 0 or (now - last_log_ns) > SPIN_PROGRESS_INTERVAL_NS:
                logger.info(f"  spin: {rem / 1e9:.0f}s remaining")
                last_log_ns = now
        if rem > 1_000_000_000:
            time.sleep(SPIN_FAR_SLEEP_S)
            continue
        if rem > hot_window_ns:
            time.sleep(SPIN_MID_SLEEP_S)
            continue
        break

    # Hot loop: pure busy-wait, no syscalls, no logging
    while now_server_ns(offset_ns) < target_ns:
        pass
    return now_server_ns(offset_ns)
