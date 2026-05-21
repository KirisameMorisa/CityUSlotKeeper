"""BOOK — runs at 23:55, spins to HKT 00:00:00 on target day.

Strategy:
  1. Read FirePlan from state.next_fire (PROBE wrote it at 23:30)
  2. NTP-sync the offset (precision-critical)
  3. Login A (cached JWT preferred)
  4. Pre-warm N TCP connections (HTTP/1.1; server doesn't speak h2)
  5. One thread per fire_hour, all gated on a Barrier — fire simultaneously
  6. burst-retry per hour at burst_rate_hz until 201, fallback, or deadline
     (logic in book_worker.fire_one_hour)
  7. Verify holdings via independent GET (don't trust POST returns)
  8. Persist last_book + holdings.A
"""

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from typing import Any

from csk.config import Config
from csk.constants import RESOURCE_NAME_BY_ID
from csk.io.api import (
    fetch_resource_bookings,
    make_session,
    warm_up_connections,
)
from csk.io.auth import get_jwt, login_and_extract_jwt
from csk.io.state import read_state, update_state, write_state
from csk.io.timeofday import now_server_ns, sync_ntp_offset
from csk.logic.plan import make_fire_plan
from csk.logic.reserved import extract_reserved_hours, filter_owner_holdings
from csk.logic.timewin import (
    HKT,
    fire_ts_ns_for_target,
    hour_from_utc_iso,
    target_date_for_fire,
)
from csk.task.book_worker import HourResult, fire_one_hour


def _compute_inline_plan(sess, jwt: str, cfg: Config, logger) -> dict:
    """Compute next_fire from scratch by fetching reserved data live.

    Used as a slow-path fallback when state.next_fire is missing or stale.
    Mirrors core PROBE logic so BOOK is self-sufficient.
    """
    target_date = target_date_for_fire(datetime.now(HKT), cfg.advance_days)
    fire_date = target_date - timedelta(days=cfg.advance_days)
    logger.info(f"[plan] computing inline: target={target_date} fire_date={fire_date}")

    primary_bookings = fetch_resource_bookings(sess, jwt, cfg.primary_id, target_date)
    reserved = extract_reserved_hours(primary_bookings, target_date)
    logger.info(f"[plan] reserved on {target_date} (primary): {sorted(reserved)}")

    fire_plan = make_fire_plan(
        target_date=target_date,
        reserved=reserved,
        fallback_resources=cfg.fallback_resources(),
        start_hour=cfg.start_hour,
        end_hour=cfg.end_hour,
    )
    return {
        "target_date": target_date.isoformat(),
        "fire_date": fire_date.isoformat(),
        "weekday": target_date.isoweekday(),
        "fire_hours": list(fire_plan.fire_hours),
        "refill_split": list(fire_plan.refill_split),
        "fallback_resources": list(fire_plan.fallback_resources),
        "reserved_hours": list(fire_plan.reserved_hours),
        "ts_hkt_midnight_ns": fire_ts_ns_for_target(target_date, cfg.advance_days),
    }


def run(cfg: Config, logger) -> dict[str, Any]:
    state = read_state()
    nf = state.get("next_fire") or {}
    expected_target = target_date_for_fire(datetime.now(HKT), cfg.advance_days)

    # Decoupling P0-H: if next_fire is missing OR stale (target_date doesn't
    # match what we'd compute now), recompute inline. This makes BOOK
    # self-sufficient even if PROBE failed last night.
    needs_recompute = (
        not nf.get("fire_hours")
        or not nf.get("target_date")
        or not nf.get("ts_hkt_midnight_ns")
        or date.fromisoformat(nf["target_date"]) != expected_target
    )
    if needs_recompute:
        logger.warning(
            "[BOOK] next_fire missing/stale (target_date stale or fields incomplete); "
            "computing inline (slow path)"
        )
        try:
            jwt_inline = get_jwt("A", logger, headless=cfg.headless)
            sess_inline = make_session(pool_size=2)
            nf = _compute_inline_plan(sess_inline, jwt_inline, cfg, logger)
        except Exception as e:
            logger.error(f"[BOOK] inline plan failed: {type(e).__name__}: {e}")
            return {"result": "inline_plan_failed",
                    "time": datetime.now().isoformat(timespec="seconds"),
                    "error": str(e)}
        if not nf.get("fire_hours"):
            logger.warning("[BOOK] inline plan: no fire hours (full day reserved?)")
            return {"result": "no_plan_full_reserved",
                    "time": datetime.now().isoformat(timespec="seconds")}
        # Persist so next run has fast-path data
        write_state({"next_fire": nf})
        logger.info(f"[BOOK] inline plan ready: target={nf['target_date']} "
                    f"hours={nf['fire_hours']}")

    fire_hours = nf["fire_hours"]
    target_date_str = nf["target_date"]
    target_ns = nf["ts_hkt_midnight_ns"]
    fallback_ids = tuple(nf.get("fallback_resources") or cfg.fallback_resources())

    target_date = date.fromisoformat(target_date_str)
    logger.info(f"BOOK start: target={target_date} hours={fire_hours}")

    # DIAG: dump fire moment so we can spot bad ts_hkt_midnight_ns
    target_dt = datetime.fromtimestamp(target_ns / 1e9, tz=HKT)
    fire_date_str = nf.get("fire_date")
    now_local_dt = datetime.now(HKT)
    until_fire_s = (target_ns - time.time_ns()) / 1e9
    logger.info(f"BOOK diag: target_ns={target_ns} → {target_dt.isoformat()} "
                f"(state.fire_date={fire_date_str}); now_local={now_local_dt.isoformat()}; "
                f"until_fire={until_fire_s:.1f}s")

    # NTP sync
    abort_threshold = cfg.ntp.get("abort_if_rtt_ns_above", 100_000_000)
    ntp = sync_ntp_offset(
        servers=tuple(cfg.ntp.get("servers", ("pool.ntp.org",))),
        samples_per_server=cfg.ntp.get("samples_per_server", 4),
        timeout_s=cfg.ntp.get("timeout_s", 2.0),
        logger=logger,
    )
    if ntp.rtt_ns > abort_threshold:
        logger.error(f"BOOK abort: NTP rtt {ntp.rtt_ns/1e6:.0f}ms > "
                     f"{abort_threshold/1e6:.0f}ms threshold")
        return {"result": "ntp_too_loose", "ntp_rtt_ns": ntp.rtt_ns,
                "time": datetime.now().isoformat(timespec="seconds")}

    # JWT for A
    jwt = get_jwt("A", logger, headless=cfg.headless)
    sess = make_session(pool_size=cfg.book.get("pool_size", 8))

    # Warm up connections
    warm_count = cfg.book.get("warm_up_count", 8)
    warm = warm_up_connections(sess, jwt, n=warm_count, logger=logger)
    if warm.get("jwt_rejected"):
        logger.warning("[BOOK] warm-up hit 401 — re-logging in")
        jwt = login_and_extract_jwt("A", logger, headless=cfg.headless)
        warm = warm_up_connections(sess, jwt, n=warm_count, logger=logger)

    # P1-B: catch all warm-up failures, not just jwt_rejected.
    # 4-28 saw warm 0/8 (all status=0 = network errors, no 401), code fell
    # through to fire and got partial:0/4 because every POST went over a
    # broken connection. Retry once with brief sleep, then abort if still bad.
    if not warm.get("ok"):
        logger.warning(f"[BOOK] warm-up degraded: {warm.get('success', 0)}/{warm_count}; "
                       f"retrying once after 2s")
        time.sleep(2)
        warm = warm_up_connections(sess, jwt, n=warm_count, logger=logger)
        if warm.get("success", 0) == 0:
            logger.error(f"[BOOK] warm-up still failing 0/{warm_count}; abort")
            return {"result": "warmup_failed",
                    "warm_success": warm.get("success", 0),
                    "warm_total": warm_count,
                    "time": datetime.now().isoformat(timespec="seconds")}
        logger.info(f"[BOOK] warm-up recovered: {warm.get('success')}/{warm_count}")

    # Spawn worker threads — gated on Barrier so all enter hot loop together
    barrier = threading.Barrier(parties=len(fire_hours))
    results: dict[int, HourResult] = {}
    lock = threading.Lock()

    def worker(hour: int):
        try:
            barrier.wait()
        except threading.BrokenBarrierError:
            return
        try:
            result = fire_one_hour(
                sess=sess, jwt=jwt, hour=hour, target_date=target_date,
                target_ns=target_ns, offset_ns=ntp.offset_ns,
                primary_id=cfg.primary_id, fallback_ids=fallback_ids,
                title=cfg.booking_titles.get("A", "1"),
                owner_username=cfg.a_username,
                burst_rate_hz=cfg.book.get("burst_rate_hz", 100),
                burst_deadline_s=cfg.book.get("burst_deadline_s", 1.5),
                hot_window_ms=cfg.book.get("hot_window_ms", 200),
                pre_fire_offset_ns=cfg.book.get("pre_fire_offset_ms", 0) * 1_000_000,
                logger=logger,
            )
        except Exception as e:
            import traceback
            tb = traceback.format_exc()
            logger.error(f"fire-{hour:02d} CRASHED: {type(e).__name__}: {e}\n{tb}")
            result = HourResult(
                hour=hour, ok=False, status=-1,
                occurrence_id=None, booking_id=None,
                resource_id=cfg.primary_id, fallback_used=None,
                attempts=0, latency_ms=0,
                error=f"crash: {type(e).__name__}: {e}",
            )
        with lock:
            results[hour] = result

    threads = [threading.Thread(target=worker, args=(h,), name=f"fire-{h:02d}",
                                daemon=True)
               for h in fire_hours]
    for t in threads:
        t.start()

    # Main thread must wait until well past fire_ns + burst_deadline before joining.
    # Otherwise main gives up while workers are still spinning waiting for fire_ns,
    # daemon workers get killed, and 0 POSTs go out.
    burst_deadline_s = cfg.book.get("burst_deadline_s", 1.5)
    target_done_ns = target_ns + int((burst_deadline_s + 5) * 1e9)
    spin_entered_ns = now_server_ns(ntp.offset_ns)
    spin_remaining_s = (target_done_ns - spin_entered_ns) / 1e9
    logger.info(f"BOOK diag: main spin entered, server_now={spin_entered_ns} "
                f"({datetime.fromtimestamp(spin_entered_ns/1e9, tz=HKT).isoformat()}); "
                f"target_done in {spin_remaining_s:.1f}s")
    last_progress_ns = 0
    while now_server_ns(ntp.offset_ns) < target_done_ns:
        rem_to_fire = target_ns - now_server_ns(ntp.offset_ns)
        now = time.time_ns()
        if rem_to_fire > 30_000_000_000 and (
                last_progress_ns == 0 or
                (now - last_progress_ns) > 30_000_000_000):
            logger.info(f"  spin: {rem_to_fire / 1e9:.0f}s remaining")
            last_progress_ns = now
        time.sleep(0.5)
    spin_exit_ns = now_server_ns(ntp.offset_ns)
    logger.info(f"BOOK diag: main spin exited, server_now={spin_exit_ns} "
                f"({datetime.fromtimestamp(spin_exit_ns/1e9, tz=HKT).isoformat()}); "
                f"spent={(spin_exit_ns-spin_entered_ns)/1e9:.1f}s")
    # Workers should have returned by now; tiny buffer for the lock write.
    for t in threads:
        t.join(timeout=2.0)
    alive = [t.name for t in threads if t.is_alive()]
    if alive:
        logger.warning(f"BOOK diag: workers still alive after join: {alive}")
    logger.info(f"BOOK diag: results captured for hours={sorted(results.keys())} "
                f"(expected {fire_hours})")

    # Verify via independent GET (don't trust POST returns)
    verified = _verify_via_get(sess, jwt, target_date, fire_hours,
                               cfg.primary_id, fallback_ids,
                               cfg.a_username, logger)

    # Reconcile: prefer verify result for ok flag, but keep fire metadata
    holdings_A = []
    per_hour_summary = {}
    for hour in fire_hours:
        r = results.get(hour)
        v = verified.get(hour) or {}
        if v.get("ok"):
            holdings_A.append({
                "target_date": target_date.isoformat(),
                "resource_id": v["resource_id"],
                "hour": hour,
                "occurrence_id": v["occurrence_id"],
                "account": "A",
            })
        per_hour_summary[str(hour)] = {
            "date": target_date.isoformat(),
            "ok": bool(v.get("ok")),
            "verified_resource": v.get("resource_id"),
            "verified_occurrence_id": v.get("occurrence_id"),
            "fire_status": r.status if r else None,
            "fire_attempts": r.attempts if r else 0,
            "fire_latency_ms": r.latency_ms if r else 0,
            "fire_resource_id": r.resource_id if r else None,
            "fire_resource_name": (RESOURCE_NAME_BY_ID.get(r.resource_id, r.resource_id)
                                   if r else None),
            "fallback_used": r.fallback_used if r else None,
            "fire_error": r.error if r else None,
            "account": "A",
            "resource_name": (RESOURCE_NAME_BY_ID.get(v.get("resource_id"))
                              if v.get("resource_id") else None),
        }

    success = sum(1 for v in verified.values() if v and v.get("ok"))
    total = len(fire_hours)
    result = "ok" if success == total else f"partial:{success}/{total}"
    logger.info(f"BOOK done: {result}")

    # P0-F: merge holdings by target_date instead of replacing the whole A list.
    # Previous code used write_state({"holdings": {"A": holdings_A}}) which
    # deep_merge wiped out other target_dates' entries.
    write_state({
        "last_book": {
            "result": result,
            "time": datetime.now().isoformat(timespec="milliseconds"),
            "target_date": target_date.isoformat(),
            "ntp_offset_ns": ntp.offset_ns,
            "ntp_rtt_ns": ntp.rtt_ns,
            "ntp_source": ntp.source,
            "per_hour": per_hour_summary,
        },
    })
    with update_state() as s:
        h = s.setdefault("holdings", {"A": [], "B": []})
        kept = [x for x in h.get("A", [])
                if x.get("target_date") != target_date.isoformat()]
        h["A"] = kept + holdings_A

    return {
        "result": result,
        "time": datetime.now().isoformat(timespec="seconds"),
        "target_date": target_date.isoformat(),
        "success": success, "total": total,
    }


def _verify_via_get(sess, jwt: str, target_date: date,
                    fire_hours: list[int], primary_id: str,
                    fallback_ids: tuple[str, ...],
                    a_username: str, logger) -> dict[int, dict]:
    """GET each candidate resource, look for our booking on each fire_hour."""
    out: dict[int, dict] = {h: {"ok": False, "resource_id": None,
                                "occurrence_id": None}
                            for h in fire_hours}
    all_ids = (primary_id, *fallback_ids)
    with ThreadPoolExecutor(max_workers=len(all_ids)) as ex:
        futures = {rid: ex.submit(fetch_resource_bookings, sess, jwt, rid, target_date)
                   for rid in all_ids}
        per_resource = {rid: f.result() for rid, f in futures.items()}

    for rid, items in per_resource.items():
        mine = filter_owner_holdings(items, target_date, a_username)
        for item in mine:
            h = hour_from_utc_iso(item.get("StartDateTime"))
            if h is None or h not in out:
                continue
            if out[h]["ok"]:
                # Already recorded one carrel for this hour; finding another
                # means duplicate booking (primary + fallback both committed).
                # Stage 1 verify-before-fallback usually prevents this, but
                # rare cases (verify GET itself times out) can still produce
                # duplicates. State will only reflect one — alert the user.
                logger.warning(
                    f"[BOOK] DUPLICATE detected: hour={h:02d} held on both "
                    f"{out[h]['resource_id'][:8]} and {rid[:8]}; "
                    f"run `python -m csk.cli dedupe-holdings --apply` to clean"
                )
            if not out[h]["ok"] or rid == primary_id:
                out[h] = {
                    "ok": True,
                    "resource_id": rid,
                    "occurrence_id": item.get("Identity"),
                }
    return out
