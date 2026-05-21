"""PROBE — runs at 23:30 daily.

1. Login A only (B's JWT will be refreshed during cancel_refill)
2. Compute target_date = today + advance_days
3. Fetch reserved hours on target_date (probe primary 119 only — fallback resources
   share the same reserved schedule)
4. Generate FirePlan via P0' rule
5. Fetch quota usage to confirm we still have room
6. Persist state.next_fire and per-account JWT cache
7. If full-day reserved → email and exit cleanly
"""

from datetime import datetime, timedelta
from typing import Any

from csk.config import Config
from csk.io.api import (
    fetch_resource_bookings,
    make_session,
)
from csk.io.auth import get_jwt
from csk.io.mailer import send_alert
from csk.io.state import write_state
from csk.logic.plan import is_full_day_reserved, make_fire_plan
from csk.logic.reserved import extract_reserved_hours, filter_owner_holdings
from csk.logic.timewin import (
    HKT,
    fire_ts_ns_for_target,
    target_date_for_fire,
    week_anchor_monday,
)


def run(cfg: Config, logger) -> dict[str, Any]:
    started = datetime.now()

    target_date = target_date_for_fire(datetime.now(HKT), cfg.advance_days)
    logger.info(f"PROBE start: target_date={target_date} weekday={target_date.isoweekday()}")

    # JWT for A (drive PROBE; B's JWT will be refreshed during cancel_refill)
    jwt_a = get_jwt("A", logger, headless=cfg.headless)
    sess = make_session(pool_size=4)

    # Fetch primary 119 bookings on target_date → get reserved hours
    primary_bookings = fetch_resource_bookings(
        sess, jwt_a, cfg.primary_id, target_date,
    )
    reserved = extract_reserved_hours(primary_bookings, target_date)
    logger.info(f"  reserved on {target_date} (119): {sorted(reserved)}")

    # Build FirePlan
    fire_plan = make_fire_plan(
        target_date=target_date,
        reserved=reserved,
        fallback_resources=cfg.fallback_resources(),
        start_hour=cfg.start_hour,
        end_hour=cfg.end_hour,
    )
    logger.info(f"  fire_hours={fire_plan.fire_hours} refill_split={fire_plan.refill_split}")

    # Quota usage in current target week (verify A and B still have headroom)
    quota_used = _count_quota_used_for_week(
        sess, jwt_a, cfg, target_date, logger,
    )
    logger.info(f"  quota_used (target week of {target_date}): {quota_used}")

    # Persist state. ts_hkt_midnight_ns is the BOOK fire moment, which is
    # HKT 00:00 of (target_date - advance_days), NOT target_date itself.
    fire_date = target_date - timedelta(days=cfg.advance_days)
    next_fire = {
        "target_date": target_date.isoformat(),
        "fire_date": fire_date.isoformat(),
        "weekday": target_date.isoweekday(),
        "fire_hours": list(fire_plan.fire_hours),
        "refill_split": list(fire_plan.refill_split),
        "fallback_resources": list(fire_plan.fallback_resources),
        "reserved_hours": list(fire_plan.reserved_hours),
        "ts_hkt_midnight_ns": fire_ts_ns_for_target(target_date, cfg.advance_days),
    }
    write_state({"next_fire": next_fire})

    duration_ms = int((datetime.now() - started).total_seconds() * 1000)

    if is_full_day_reserved(reserved, cfg.start_hour, cfg.end_hour):
        body = (f"Target date {target_date} is fully reserved.\n"
                f"BOOK will skip this day. Reserved hours: {sorted(reserved)}.\n"
                f"Quota used this week: {quota_used}.")
        send_alert(f"[CSK] {target_date} full reserved — BOOK skipped", body, logger)
        result = {
            "result": "full_reserved",
            "time": started.isoformat(timespec="seconds"),
            "target_date": target_date.isoformat(),
            "reserved": sorted(reserved),
            "duration_ms": duration_ms,
            "quota_used": quota_used,
        }
        write_state({"last_probe": result})
        return result

    result = {
        "result": "ok",
        "time": started.isoformat(timespec="seconds"),
        "target_date": target_date.isoformat(),
        "fire_hours": list(fire_plan.fire_hours),
        "refill_split": list(fire_plan.refill_split),
        "reserved": sorted(reserved),
        "duration_ms": duration_ms,
        "quota_used": quota_used,
    }
    write_state({"last_probe": result})
    return result


def _count_quota_used_for_week(sess, jwt: str, cfg: Config,
                               target_date, logger) -> dict[str, int]:
    """Sum hours owned by A and B across all tracked resources, scoped to the
    target week (Mon-Sun).

    Counts actual hours (not booking entries) — multi-hour bookings (e.g. a
    booking spanning 14:00-17:00) count 3 hours, not 1. The platform may
    enforce quota by hour count, not by booking count.
    """
    from csk.logic.timewin import hour_from_utc_iso
    week_start = week_anchor_monday(target_date)
    out = {"A": 0, "B": 0}
    seen_keys: set[tuple[str, str, str]] = set()

    all_resource_ids = cfg.all_tracked_resources()
    # Parallel fetch: 7 days x N resources can be slow if serial.
    # Use ThreadPoolExecutor to issue all GETs concurrently.
    from concurrent.futures import ThreadPoolExecutor

    fetch_jobs = []
    for offset in range(7):
        d = week_start + timedelta(days=offset)
        for rid in all_resource_ids:
            fetch_jobs.append((d, rid))

    pool = ThreadPoolExecutor(max_workers=min(16, len(fetch_jobs)))
    try:
        results = list(pool.map(
            lambda job: (job[0], job[1], fetch_resource_bookings(sess, jwt, job[1], job[0])),
            fetch_jobs,
        ))
    finally:
        pool.shutdown(wait=True)

    for d, rid, items in results:
        if not items:
            logger.debug(f"[PROBE quota] {d} rid={rid[:8]} returned 0 items")
        for username, account in (
            (cfg.a_username, "A"),
            (cfg.b_username, "B"),
        ):
            if not username:
                continue
            mine = filter_owner_holdings(items, d, username)
            for item in mine:
                # Dedupe by (booking_id, account, date) — same booking on
                # multiple resource_ids would be impossible but defensive.
                key = (item.get("Identity") or "", account, d.isoformat())
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                # Count actual hours spanned (not 1 per booking).
                start_h = hour_from_utc_iso(item.get("StartDateTime"))
                end_h = hour_from_utc_iso(item.get("EndDateTime"))
                if start_h is not None and end_h is not None:
                    if end_h <= start_h:
                        end_h += 24
                    out[account] += (end_h - start_h)
                else:
                    out[account] += 1   # fallback if we can't parse times
    return out
