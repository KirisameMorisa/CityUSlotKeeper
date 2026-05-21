"""CANCEL — runs at X:58 each hour from 13:58 to 21:58.

For the cancel of slot (X+1):00, fire at X:59:55 to leave a few seconds
margin before the slot becomes "active" (which would block cancellation).

Fast-exit paths (avoid expensive Playwright login when not needed):
  1. Late trigger (woken up too late) -> skip
  2. Reserved hour by weekday table  -> skip (no platform query needed)
  3. Insufficient time before fire   -> skip after JWT login
  4. Spin overshoot past hour start  -> skip without firing
"""

import time
from datetime import datetime
from typing import Any

from csk.config import Config
from csk.io.api import (
    cancel_booking,
    fetch_resource_bookings,
    make_session,
)
from csk.io.auth import login_and_extract_jwt, login_both_accounts_if_needed
from csk.io.mailer import send_alert
from csk.io.state import update_state, write_state
from csk.io.timeofday import (
    now_server_ns,
    spin_until_ns,
    sync_ntp_offset,
)
from csk.logic.reserved import (
    RESERVED_HOURS_BY_WEEKDAY,
    extract_reserved_hours,
    filter_owner_holdings,
)
from csk.logic.segment import Holding, segments_keep_first
from csk.logic.timewin import (
    HKT,
    hkt_at_ns,
    hour_from_utc_iso,
)


def run(cfg: Config, logger) -> dict[str, Any]:
    now = datetime.now(HKT)

    # --- Fast-exit 1: late trigger guard ---
    if now.minute < 58 or (now.minute == 59 and now.second > 30):
        # Scheduler triggers at X:58. If we got woken up later (resume from sleep)
        # or somehow ran past X:59:30, abort so the next-hour task can run cleanly.
        logger.info(f"[CANCEL] late trigger (now={now.strftime('%H:%M:%S')}); skip")
        return {"result": "late_trigger_skipped",
                "time": now.isoformat(timespec="seconds")}

    cancel_hour = (now.hour + 1) % 24
    today = now.date()
    weekday = today.isoweekday()
    logger.info(f"[CANCEL] now={now.strftime('%H:%M:%S')} cancel_hour={cancel_hour:02d}:00 "
                f"today={today} weekday={weekday}")

    # --- Fast-exit 2: cancel_hour structurally reserved on this weekday ---
    if cancel_hour in RESERVED_HOURS_BY_WEEKDAY.get(weekday, set()):
        logger.info(f"[CANCEL] cancel_hour={cancel_hour} is reserved on weekday "
                    f"{weekday}; fast-exit (no login)")
        write_state({"last_cancel": _make_state_record(
            "skipped_reserved_hour", now, cancel_hour,
            decision_summary={"keep": [], "cancel_A": [], "cancel_B": [],
                              "keep_count": 0, "cancel_A_count": 0, "cancel_B_count": 0},
            actions=[],
        )})
        return {"result": "skipped_reserved_hour",
                "cancel_hour": cancel_hour,
                "time": now.isoformat(timespec="seconds")}

    # NTP + sessions + JWTs
    ntp = sync_ntp_offset(
        servers=tuple(cfg.ntp.get("servers", ("pool.ntp.org",))),
        samples_per_server=cfg.ntp.get("samples_per_server", 4),
        timeout_s=cfg.ntp.get("timeout_s", 2.0),
        logger=logger,
    )
    # Reuse one Chromium for both accounts when login is needed (saves ~25s
    # vs sequential get_jwt(A) + get_jwt(B) when both miss cache).
    jwt_a, jwt_b = login_both_accounts_if_needed(logger, headless=cfg.headless)
    if not cfg.b_username:
        jwt_b = None
    sess = make_session(pool_size=4)

    # --- Fast-exit 3: insufficient time after login (NTP+login may eat 30+s) ---
    fire_offset_s = cfg.cancel_offset_s
    fire_ns = hkt_at_ns(today, now.hour, 59, 60 - fire_offset_s)
    rem_to_fire_s = (fire_ns - time.time_ns()) / 1e9
    if rem_to_fire_s < 5.0:
        logger.warning(f"[CANCEL] only {rem_to_fire_s:.1f}s until fire; insufficient time, skip")
        write_state({"last_cancel": _make_state_record(
            "insufficient_time", now, cancel_hour,
            decision_summary={"keep": [], "cancel_A": [], "cancel_B": [],
                              "keep_count": 0, "cancel_A_count": 0, "cancel_B_count": 0},
            actions=[],
            extra={"rem_to_fire_s": round(rem_to_fire_s, 2)},
        )})
        return {"result": "insufficient_time",
                "cancel_hour": cancel_hour,
                "time": now.isoformat(timespec="seconds")}

    # Candidates = primary + fallbacks + manually-tracked extras (e.g. 111).
    # Dynamic so users can add carrels they manually book without code changes.
    candidates = cfg.all_tracked_resources()
    all_items_by_rid = {rid: fetch_resource_bookings(sess, jwt_a, rid, today)
                        for rid in candidates}

    # Reserved hours per resource (segment break detection)
    reserved_per_resource = {
        rid: extract_reserved_hours(items, today)
        for rid, items in all_items_by_rid.items()
    }

    # Build holdings for A and B
    holdings_AB: list[Holding] = []
    for rid, items in all_items_by_rid.items():
        for owner_username, account in (
            (cfg.a_username, "A"),
            (cfg.b_username, "B"),
        ):
            if not owner_username:
                continue
            mine = filter_owner_holdings(items, today, owner_username)
            for item in mine:
                h = hour_from_utc_iso(item.get("StartDateTime"))
                if h is None:
                    continue
                holdings_AB.append(Holding(
                    account=account, resource_id=rid, hour=h,
                    occurrence_id=item.get("Identity") or "",
                    target_date=today.isoformat(),
                ))

    if not holdings_AB:
        logger.info("[CANCEL] no holdings today; nothing to cancel")
        write_state({"last_cancel": _make_state_record(
            "no_holdings", now, cancel_hour,
            decision_summary={"keep": [], "cancel_A": [], "cancel_B": [],
                              "keep_count": 0, "cancel_A_count": 0, "cancel_B_count": 0},
            actions=[],
        )})
        return {"result": "no_holdings",
                "cancel_hour": cancel_hour,
                "time": now.isoformat(timespec="seconds")}

    decision = segments_keep_first(holdings_AB, reserved_per_resource)
    decision_summary = _decision_to_summary(decision)

    # Filter to only this cancel_hour
    target_cancel_A = [h for h in decision.cancel_A if h.hour == cancel_hour]
    target_cancel_B = [h for h in decision.cancel_B if h.hour == cancel_hour]

    if not target_cancel_A and not target_cancel_B:
        keep_for_hour = [k for k in decision.keep if k.hour == cancel_hour]
        reason = "kept_as_first" if keep_for_hour else "not_held"
        logger.info(f"[CANCEL] cancel_hour={cancel_hour:02d}:00 reason={reason}; nothing to do")
        write_state({"last_cancel": _make_state_record(
            f"skipped_{reason}", now, cancel_hour,
            decision_summary=decision_summary, actions=[],
        )})
        return {"result": f"skipped_{reason}",
                "cancel_hour": cancel_hour,
                "time": now.isoformat(timespec="seconds")}

    # Spin to X:59:55
    spin_until_ns(fire_ns, ntp.offset_ns, hot_window_ns=200_000_000, logger=logger)

    # --- Fast-exit 4: spin overshoot past hour start ---
    hour_start_ns = hkt_at_ns(today, cancel_hour, 0, 0)
    if now_server_ns(ntp.offset_ns) > hour_start_ns:
        logger.warning(f"[CANCEL] fire window missed (server time past {cancel_hour}:00); skip")
        write_state({"last_cancel": _make_state_record(
            "fire_window_missed", now, cancel_hour,
            decision_summary=decision_summary, actions=[],
        )})
        return {"result": "fire_window_missed",
                "cancel_hour": cancel_hour,
                "time": now.isoformat(timespec="seconds")}

    # JWT holders (mutable for re-login on 401)
    jwt_a_holder = [jwt_a]
    jwt_b_holder = [jwt_b] if jwt_b else [None]

    actions = []
    for h in target_cancel_A:
        cr = _cancel_with_401_retry(sess, jwt_a_holder, "A", h.occurrence_id,
                                    cfg, logger)
        actions.append({"account": "A", "hour": h.hour,
                        "resource_id": h.resource_id,
                        "occurrence_id": h.occurrence_id,
                        "status": cr.status, "reason": cr.reason,
                        "latency_ms": cr.latency_ms})
        logger.info(f"  [CANCEL] A.cancel hour={h.hour} rid={h.resource_id[:8]} "
                    f"-> {cr.status} {cr.reason}")
    for h in target_cancel_B:
        if jwt_b_holder[0] is None:
            actions.append({"account": "B", "hour": h.hour,
                            "skipped": "no_b_jwt"})
            continue
        cr = _cancel_with_401_retry(sess, jwt_b_holder, "B", h.occurrence_id,
                                    cfg, logger)
        actions.append({"account": "B", "hour": h.hour,
                        "resource_id": h.resource_id,
                        "occurrence_id": h.occurrence_id,
                        "status": cr.status, "reason": cr.reason,
                        "latency_ms": cr.latency_ms})
        logger.info(f"  [CANCEL] B.cancel hour={h.hour} rid={h.resource_id[:8]} "
                    f"-> {cr.status} {cr.reason}")

    # 204 = success, 404 = already cancelled (idempotent OK), 403 = active (non-fatal)
    non_fatal = (204, 404, 403)
    failures = [a for a in actions
                if a.get("status") not in non_fatal and not a.get("skipped")]
    if failures:
        body = (f"CANCEL had {len(failures)} failure(s) at "
                f"{now.strftime('%H:%M')} for hour={cancel_hour}:00.\n\n"
                f"Failures: {failures}")
        send_alert(f"[CSK] cancel failures at {now.strftime('%H:%M')}",
                   body, logger)

    # Update holdings: remove cancelled occurrence_ids (P0-F)
    cancelled_oids = {a["occurrence_id"] for a in actions
                      if a.get("status") == 204 and a.get("occurrence_id")}
    if cancelled_oids:
        with update_state() as s:
            h = s.setdefault("holdings", {"A": [], "B": []})
            for acc in ("A", "B"):
                h[acc] = [x for x in h.get(acc, [])
                          if x.get("occurrence_id") not in cancelled_oids]

    result = "ok" if not failures else f"partial:{len(actions)-len(failures)}/{len(actions)}"
    write_state({"last_cancel": _make_state_record(
        result, now, cancel_hour,
        decision_summary=decision_summary, actions=actions,
    )})
    return {"result": result, "cancel_hour": cancel_hour,
            "time": now.isoformat(timespec="seconds"),
            "actions_count": len(actions), "failures_count": len(failures)}


def _cancel_with_401_retry(sess, jwt_holder: list, account: str,
                           occurrence_id: str, cfg: Config, logger):
    """Cancel; if 401 (jwt expired mid-fire), re-login once and retry.

    jwt_holder is a 1-element list so we can mutate the JWT in place.
    """
    cr = cancel_booking(sess, jwt_holder[0], occurrence_id)
    if cr.status == 401:
        logger.warning(f"[CANCEL] {account} fire got 401; re-login + retry")
        jwt_holder[0] = login_and_extract_jwt(account, logger, headless=cfg.headless)
        cr = cancel_booking(sess, jwt_holder[0], occurrence_id)
    return cr


def _decision_to_summary(decision) -> dict:
    """Build a self-consistent decision_summary with both lists and counts.

    Previous code wrote lists in skipped path and counts in ok path, leaving
    inconsistent skeleton fields under deep_merge. Always write both.
    """
    return {
        "keep": [(k.resource_id, k.hour) for k in decision.keep],
        "cancel_A": [(h.resource_id, h.hour) for h in decision.cancel_A],
        "cancel_B": [(h.resource_id, h.hour) for h in decision.cancel_B],
        "keep_count": len(decision.keep),
        "cancel_A_count": len(decision.cancel_A),
        "cancel_B_count": len(decision.cancel_B),
    }


def _make_state_record(result: str, now: datetime, cancel_hour: int,
                       *, decision_summary: dict, actions: list,
                       extra: dict | None = None) -> dict:
    """Standard last_cancel record. All paths write the same shape so deep_merge
    can't leave stale fields from an earlier cancel."""
    rec = {
        "result": result,
        "time": now.isoformat(timespec="seconds"),
        "cancel_hour": cancel_hour,
        "decision_summary": decision_summary,
        "actions": actions,
    }
    if extra:
        rec.update(extra)
    return rec
