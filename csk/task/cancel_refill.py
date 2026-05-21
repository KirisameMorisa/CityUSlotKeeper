"""CANCEL_REFILL — runs at 02:00 daily.

Strategy d: at one randomized moment in [02:00, 05:00] HKT, walk through
the refill_split hours; for each: A.cancel(occurrence_id) → B.book(same hour).

The two ops happen in sequence in the same process, minimizing the
"empty slot" race window (~50ms typical with warmed connections).

Robustness:
  - 4 phases (idle / NTP+login+warm / spin / fire) so JWT is always fresh
  - Process-level lockfile prevents multi-instance races
  - Decoupling: if state.holdings.A is missing, fetches from platform
"""

import time
from datetime import date, datetime
from typing import Any

from csk.config import Config
from csk.io.api import (
    BookResult,
    cancel_booking,
    fetch_holdings_for_date,
    make_session,
    submit_booking,
    verify_owned_on_resource,
    warm_up_connections,
)
from csk.io.auth import get_jwt, login_and_extract_jwt, login_both_accounts_if_needed
from csk.io.mailer import send_alert
from csk.io.state import read_state, task_lockfile, update_state, write_state
from csk.io.timeofday import (
    now_server_ns,
    spin_until_ns,
    sync_ntp_offset,
)
from csk.logic.plan import adaptive_refill_swap, random_fire_ns_for_window
from csk.logic.timewin import HKT
from csk.tuning import (
    REFILL_IMMEDIATE_FIRE_DELAY_S,
    REFILL_PRELOAD_LEAD_S,
    REFILL_PRELOAD_SLEEP_MAX_S,
)


def run(cfg: Config, logger, immediate: bool = False) -> dict[str, Any]:
    # Process lockfile prevents concurrent cancel_refill instances
    lock_path = cfg.state_path.parent / "cancel_refill.lock"
    with task_lockfile(lock_path, logger=logger) as acquired:
        if not acquired:
            return {"result": "skipped_already_running",
                    "time": datetime.now().isoformat(timespec="seconds")}
        return _run_locked(cfg, logger, immediate)


def _run_locked(cfg: Config, logger, immediate: bool) -> dict[str, Any]:
    state = read_state()
    nf = state.get("next_fire") or {}
    target_date_str = nf.get("target_date")
    weekday = nf.get("weekday")

    if not target_date_str or not weekday:
        logger.info("[REFILL] no plan in state.next_fire; skip")
        return {"result": "no_plan",
                "time": datetime.now().isoformat(timespec="seconds")}

    target_date = date.fromisoformat(target_date_str)
    holdings = state.get("holdings") or {}
    a_current = [h for h in (holdings.get("A") or [])
                 if h.get("target_date") == target_date_str]
    b_current = [h for h in (holdings.get("B") or [])
                 if h.get("target_date") == target_date_str]

    # Decoupling: if either side's holdings is missing for this target, fetch
    # from platform. This makes cancel_refill self-sufficient regardless of
    # whether BOOK / manual补救 left state in sync.
    fetched_used = False
    if not a_current and not b_current:
        logger.warning("[REFILL] holdings A+B empty for target; fetching from platform (slow path)")
        try:
            jwt_a_early = get_jwt("A", logger, headless=cfg.headless)
            sess_early = make_session(pool_size=2)
            account_map = {}
            if cfg.a_username:
                account_map["A"] = cfg.a_username
            if cfg.b_username:
                account_map["B"] = cfg.b_username
            fetched = fetch_holdings_for_date(
                sess_early, jwt_a_early, target_date,
                account_usernames=account_map,
                resource_ids=cfg.all_tracked_resources(),
                logger=logger,
            )
        except Exception as e:
            logger.error(f"[REFILL] slow-path fetch failed: {type(e).__name__}: {e}")
            return {"result": "fetch_failed",
                    "time": datetime.now().isoformat(timespec="seconds"),
                    "error": str(e)}

        a_current = [h for h in fetched if h.get("account") == "A"]
        b_current = [h for h in fetched if h.get("account") == "B"]
        fetched_used = True
        # Reconcile state so next run has correct fast-path data
        with update_state() as s:
            s.setdefault("holdings", {"A": [], "B": []})
            for acc, new_list in (("A", a_current), ("B", b_current)):
                kept = [h for h in (s["holdings"].get(acc) or [])
                        if h.get("target_date") != target_date_str]
                s["holdings"][acc] = kept + new_list
        logger.info(f"[REFILL] reconciled holdings from platform: "
                    f"A={sorted(int(h['hour']) for h in a_current)} "
                    f"B={sorted(int(h['hour']) for h in b_current)}")

    # Compute adaptive refill swap based on actual current holdings.
    # Replaces the hardcoded P0' refill_split — handles partial book + manual补救.
    swap_records = adaptive_refill_swap(
        weekday=weekday, a_current=a_current, b_current=b_current,
    )
    if not swap_records:
        a_hours_view = sorted(int(h["hour"]) for h in a_current)
        b_hours_view = sorted(int(h["hour"]) for h in b_current)
        logger.info(f"[REFILL] no swap needed (A={a_hours_view} B={b_hours_view} "
                    f"already balanced for weekday {weekday}); skip")
        write_state({"last_cancel_refill": {
            "result": "skipped_balanced",
            "time": datetime.now().isoformat(timespec="seconds"),
            "target_date": target_date.isoformat(),
            "weekday": weekday,
            "a_holdings": a_hours_view,
            "b_holdings": b_hours_view,
            "slow_path_used": fetched_used,
        }})
        return {"result": "skipped_balanced",
                "time": datetime.now().isoformat(timespec="seconds")}

    refill_split = sorted(int(h["hour"]) for h in swap_records)
    logger.info(f"[REFILL] adaptive swap: hours={refill_split} (from "
                f"A_current={sorted(int(h['hour']) for h in a_current)} "
                f"B_current={sorted(int(h['hour']) for h in b_current)})")

    # Compute fire moment
    if immediate:
        fire_ns = time.time_ns() + REFILL_IMMEDIATE_FIRE_DELAY_S * 1_000_000_000
        fire_dt = datetime.fromtimestamp(fire_ns / 1e9, tz=HKT)
        logger.info(f"[REFILL] --immediate; fire @ {fire_dt}")
    else:
        fire_ns = random_fire_ns_for_window(
            datetime.now(HKT).date(),
            window_start=cfg.cancel_refill.get("random_window_start", "02:00"),
            window_end=cfg.cancel_refill.get("random_window_end", "05:00"),
        )
        fire_dt = datetime.fromtimestamp(fire_ns / 1e9, tz=HKT)
        logger.info(f"[REFILL] refill={refill_split} target_date={target_date} "
                    f"fire @ {fire_dt}")

    # PHASE 1: idle-wait until (fire - PRELOAD_LEAD) using local clock
    preload_ns = fire_ns - REFILL_PRELOAD_LEAD_S * 1_000_000_000
    while time.time_ns() < preload_ns:
        rem_s = (preload_ns - time.time_ns()) / 1e9
        time.sleep(min(rem_s, REFILL_PRELOAD_SLEEP_MAX_S))
    logger.info(f"[REFILL:P1] preload phase done ({REFILL_PRELOAD_LEAD_S}s before fire)")

    # PHASE 2: NTP + login both accounts + warm both sessions
    ntp = sync_ntp_offset(
        servers=tuple(cfg.ntp.get("servers", ("pool.ntp.org",))),
        samples_per_server=cfg.ntp.get("samples_per_server", 4),
        timeout_s=cfg.ntp.get("timeout_s", 2.0),
        logger=logger,
    )
    # Reuse one Chromium for both accounts when login is needed.
    jwt_a, jwt_b = login_both_accounts_if_needed(logger, headless=cfg.headless)
    sess_a = make_session(pool_size=2)
    sess_b = make_session(pool_size=2)

    # P0-D: warm both sessions to eliminate first-POST handshake at fire.
    # 5-2 02:34 incident: transient SSL EOF can knock out warm-up entirely
    # (statuses=[0,0]). Old code only logged and kept spinning toward fire on
    # dead sessions. Now: re-login on 401, retry once after 2s on degraded,
    # abort cleanly if still failing instead of wasting 50s spin.
    warm_a = warm_up_connections(sess_a, jwt_a, n=2, logger=logger)
    warm_b = warm_up_connections(sess_b, jwt_b, n=2, logger=logger)

    if warm_a.get("jwt_rejected"):
        logger.warning("[REFILL] warm-up A hit 401 — re-logging in")
        jwt_a = login_and_extract_jwt("A", logger, headless=cfg.headless)
        warm_a = warm_up_connections(sess_a, jwt_a, n=2, logger=logger)
    if warm_b.get("jwt_rejected"):
        logger.warning("[REFILL] warm-up B hit 401 — re-logging in")
        jwt_b = login_and_extract_jwt("B", logger, headless=cfg.headless)
        warm_b = warm_up_connections(sess_b, jwt_b, n=2, logger=logger)

    if not (warm_a.get("ok") and warm_b.get("ok")):
        logger.warning(
            f"[REFILL] warm-up degraded: sess_a={warm_a['success']}/{warm_a['total']} "
            f"sess_b={warm_b['success']}/{warm_b['total']}; retry after 2s"
        )
        time.sleep(2)
        warm_a = warm_up_connections(sess_a, jwt_a, n=2, logger=logger)
        warm_b = warm_up_connections(sess_b, jwt_b, n=2, logger=logger)
        if warm_a.get("success", 0) == 0 or warm_b.get("success", 0) == 0:
            logger.error(
                f"[REFILL] warm-up still failing: "
                f"sess_a={warm_a['success']}/{warm_a['total']} "
                f"sess_b={warm_b['success']}/{warm_b['total']}; abort"
            )
            # update_state replaces last_cancel_refill cleanly. write_state's
            # deep_merge would leak previous run's swaps/verified into this
            # warmup_failed record (Round 3 stale-fields bug avoidance).
            with update_state() as s:
                s["last_cancel_refill"] = {
                    "result": "warmup_failed",
                    "time": datetime.now().isoformat(timespec="seconds"),
                    "target_date": target_date.isoformat(),
                    "warm_a_success": warm_a.get("success", 0),
                    "warm_b_success": warm_b.get("success", 0),
                }
            return {"result": "warmup_failed",
                    "warm_a_success": warm_a.get("success", 0),
                    "warm_b_success": warm_b.get("success", 0),
                    "time": datetime.now().isoformat(timespec="seconds")}
        logger.info(
            f"[REFILL] warm-up recovered: sess_a={warm_a['success']}/{warm_a['total']} "
            f"sess_b={warm_b['success']}/{warm_b['total']}"
        )

    logger.info(f"[REFILL:P2] warm sess_a={warm_a['success']}/{warm_a['total']} "
                f"sess_b={warm_b['success']}/{warm_b['total']}")

    # PHASE 3: NTP-aligned spin to fire
    spin_until_ns(fire_ns, ntp.offset_ns, hot_window_ns=200_000_000, logger=logger)
    logger.info(f"[REFILL:P3] fire at server "
                f"{datetime.fromtimestamp(now_server_ns(ntp.offset_ns)/1e9, tz=HKT)}")

    # PHASE 4: walk swap_records (from adaptive_refill_swap), cancel A → book B
    swaps = []
    max_gap_ns = cfg.cancel_refill.get("max_gap_ns", 200_000_000)

    for a_record in swap_records:
        hour = int(a_record["hour"])
        occ_id = a_record["occurrence_id"]
        rid = a_record["resource_id"]

        # P1-E: gap measured as time between sending cancel and sending book,
        # which approximates the server-side "empty slot" window.
        # 5-2 02:34 incident: transient SSL EOF can knock out individual POSTs.
        # Retry once on status=0 (network/TLS failure). On retry, server may
        # have committed first attempt — cancel returning 404 == "already
        # cancelled" (still success); book returning 400 might be self-clash
        # (we'd need verify but at 02-05 competition is near-zero, accept risk).
        t_cancel_started = time.perf_counter_ns()
        cr = cancel_booking(sess_a, jwt_a, occ_id)
        if cr.status == 0:
            logger.warning(f"  [REFILL:P4] hour={hour}: cancel attempt 1 status=0 "
                           f"({(cr.reason or '')[:80]}); retry after 1s")
            time.sleep(1.0)
            # Reset t_cancel_started so gap_ns reflects the LAST cancel attempt
            # (the one that actually freed the slot server-side), not the
            # 1s sleep + failed first attempt.
            t_cancel_started = time.perf_counter_ns()
            cr = cancel_booking(sess_a, jwt_a, occ_id)
            logger.info(f"  [REFILL:P4] hour={hour}: cancel attempt 2 status={cr.status}")
        t_book_started = time.perf_counter_ns()

        if not cr.ok and cr.status != 404:
            logger.error(f"  [REFILL:P4] hour={hour}: A.cancel failed status={cr.status} "
                         f"reason={cr.reason}")
            swaps.append({"hour": hour, "cancel_A_status": cr.status,
                          "cancel_A_reason": cr.reason, "book_B_status": None,
                          "gap_ns": None})
            continue

        br = submit_booking(sess_b, jwt_b, rid, hour, target_date,
                            title=cfg.booking_titles.get("B", "2"))
        if br.status == 0:
            # First book POST timed out — may have committed server-side.
            # Verify before retrying to avoid 400 self-clash on the retry path
            # (same pattern as book_worker.py burst loop, Round 3 Stage 1).
            occ = verify_owned_on_resource(
                sess_b, jwt_b, rid, hour, target_date, cfg.b_username,
                timeout=3.0,
            )
            if occ:
                logger.info(f"  [REFILL:P4] hour={hour}: book attempt 1 timeout "
                            f"but B owns slot (occ={occ[:8]}); recovered via verify")
                br = BookResult(ok=True, status=201, occurrence_id=occ,
                                booking_id=None,
                                error="recovered_via_verify",
                                latency_ms=br.latency_ms)
            else:
                logger.warning(f"  [REFILL:P4] hour={hour}: book attempt 1 status=0 "
                               f"({(br.error or '')[:80]}); retry after 1s")
                time.sleep(1.0)
                br = submit_booking(sess_b, jwt_b, rid, hour, target_date,
                                    title=cfg.booking_titles.get("B", "2"))
                logger.info(f"  [REFILL:P4] hour={hour}: book attempt 2 status={br.status}")
        gap_ns = t_book_started - t_cancel_started

        swap_record = {
            "hour": hour,
            "cancel_A_status": cr.status,
            "book_B_status": br.status,
            "book_B_ok": br.ok,
            "book_B_occurrence_id": br.occurrence_id,
            "resource_id": rid,
            "gap_ns": gap_ns,
            "cancel_latency_ms": cr.latency_ms,
            "book_latency_ms": br.latency_ms,
        }
        swaps.append(swap_record)
        logger.info(f"  [REFILL:P4] hour={hour}: cancel_A={cr.status} ({cr.latency_ms:.0f}ms) "
                    f"-> book_B={br.status} ({br.latency_ms:.0f}ms) gap={gap_ns/1e6:.1f}ms")

        if gap_ns > max_gap_ns:
            logger.warning(f"  [REFILL:P4] hour={hour}: gap {gap_ns/1e6:.0f}ms exceeded "
                           f"threshold {max_gap_ns/1e6:.0f}ms")

    # Update holdings atomically (P0-F + P1-D)
    successful_swaps = [s for s in swaps
                        if s.get("cancel_A_status") in (204, 404)
                        and s.get("book_B_ok")]
    with update_state() as s:
        h = s.setdefault("holdings", {"A": [], "B": []})
        # Remove A's swapped hours for this target_date
        swapped_hours = {sw["hour"] for sw in successful_swaps}
        h["A"] = [x for x in h.get("A", [])
                  if not (x.get("target_date") == target_date_str
                          and int(x.get("hour", -1)) in swapped_hours)]
        # Add B's new bookings
        for sw in successful_swaps:
            h.setdefault("B", []).append({
                "target_date": target_date.isoformat(),
                "resource_id": sw["resource_id"],
                "hour": sw["hour"],
                "occurrence_id": sw["book_B_occurrence_id"],
                "account": "B",
            })

    # Verify (scan all tracked carrels: primary + fallbacks + extras)
    verified = _verify_b_holdings(sess_b, jwt_b, target_date, refill_split,
                                  cfg.b_username, cfg.all_tracked_resources(),
                                  logger)

    failures = [s for s in swaps
                if s.get("cancel_A_status") not in (204, 404)
                or s.get("book_B_ok") is False
                or (s.get("hour") not in [v for v, ok in verified.items() if ok])]

    if failures:
        body = ("CANCEL_REFILL had failures or unverified swaps.\n\n"
                f"Target date: {target_date}\n"
                f"Failures: {failures}\n\n"
                f"Verified B holdings: {verified}")
        send_alert(f"[CSK] cancel_refill issues for {target_date}", body, logger)

    result = "ok" if not failures else f"partial:{len(refill_split)-len(failures)}/{len(refill_split)}"
    # update_state replaces last_cancel_refill cleanly. write_state's deep_merge
    # would let int↔str key mismatches in `verified` accumulate (read_state
    # parses str keys, _verify_b_holdings emits int keys, deep_merge treats
    # them as distinct → state.json grows duplicate keys every run).
    with update_state() as s:
        s["last_cancel_refill"] = {
            "result": result,
            "time": datetime.now().isoformat(timespec="seconds"),
            "target_date": target_date.isoformat(),
            "fire_at": fire_dt.isoformat(timespec="seconds"),
            "swaps": swaps,
            "verified": verified,
            "slow_path_used": fetched_used,
        }
    return {"result": result,
            "time": datetime.now().isoformat(timespec="seconds"),
            "swaps_count": len(swaps), "failures_count": len(failures)}


def _verify_b_holdings(sess, jwt: str, target_date: date,
                       hours: list[int], b_username: str,
                       resource_ids: tuple[str, ...], logger) -> dict[int, bool]:
    """Confirm each refill hour is now owned by B (across all tracked carrels)."""
    if not b_username:
        logger.warning("[REFILL] verify: no B_username configured")
        return {h: False for h in hours}
    fetched = fetch_holdings_for_date(
        sess, jwt, target_date,
        account_usernames={"B": b_username},
        resource_ids=resource_ids, logger=logger,
    )
    held = {int(h["hour"]) for h in fetched}
    return {h: (h in held) for h in hours}
