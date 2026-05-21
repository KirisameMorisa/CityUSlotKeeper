"""REMIND — runs hourly in the morning.

Sends a reminder email at (earliest_today_hour - hours_before).

Runs at 06/08/10/12 each day; each run checks: is now within target window AND
haven't sent today yet? Then send.

Source of truth = state.holdings (today's actual booked hours). If holdings
is missing/stale, falls back to a live platform fetch (decoupling).
"""

from datetime import date, datetime
from typing import Any

from csk.config import Config
from csk.constants import RESOURCE_NAME_BY_ID
from csk.io.api import fetch_holdings_for_date, make_session, warm_up_connections
from csk.io.auth import get_jwt
from csk.io.mailer import send_alert
from csk.io.state import read_state, update_state, write_state
from csk.logic.timewin import HKT


def run(cfg: Config, logger) -> dict[str, Any]:
    state = read_state()
    today = datetime.now(HKT).date()
    today_str = today.isoformat()

    last_remind = state.get("last_remind") or {}
    if last_remind.get("date") == today_str and last_remind.get("result") == "sent":
        logger.info("[REMIND] already sent today, skipping")
        return {"result": "skipped", "reason": "already_sent_today",
                "time": datetime.now().isoformat(timespec="seconds")}

    # Fast path: read state.holdings for today's entries.
    holdings = state.get("holdings") or {"A": [], "B": []}
    today_holdings = [
        h for acc in ("A", "B")
        for h in holdings.get(acc, [])
        if h.get("target_date") == today_str
    ]

    # Slow path (decoupling P0-E): if holdings is empty for today, the cause
    # could be (1) no booking, (2) state lost data. Distinguish by fetching
    # from platform.
    if not today_holdings:
        logger.warning("[REMIND] holdings empty for today; fetching from platform (slow path)")
        try:
            jwt = get_jwt("A", logger, headless=cfg.headless)
            sess = make_session(pool_size=4)
            # Wake up Azure auth cache before bulk fetch. Fresh JWTs sometimes
            # silently return [] on the first few GETs (5-2 06:00 incident:
            # remind missed real bookings; same pattern in reconcile-holdings
            # at 02:16). This warm-up is best-effort — its job is to be the
            # first call after Playwright login so the real fetch is reliable.
            warm_up_connections(sess, jwt, n=2, logger=logger)
            account_map = {}
            if cfg.a_username:
                account_map["A"] = cfg.a_username
            if cfg.b_username:
                account_map["B"] = cfg.b_username
            today_holdings = fetch_holdings_for_date(
                sess, jwt, today,
                account_usernames=account_map,
                resource_ids=cfg.all_tracked_resources(),
                logger=logger,
            )
            # Reconcile state for next run
            if today_holdings:
                with update_state() as s:
                    s.setdefault("holdings", {"A": [], "B": []})
                    for acc in ("A", "B"):
                        kept = [h for h in s["holdings"].get(acc, [])
                                if h.get("target_date") != today_str]
                        new_for_acc = [h for h in today_holdings if h.get("account") == acc]
                        s["holdings"][acc] = kept + new_for_acc
                logger.info(f"[REMIND] reconciled state.holdings from platform "
                            f"({len(today_holdings)} entries today)")
        except Exception as e:
            logger.error(f"[REMIND] slow-path fetch failed: {type(e).__name__}: {e}")
            return {"result": "skipped", "reason": "fetch_failed",
                    "time": datetime.now().isoformat(timespec="seconds"),
                    "error": str(e)}

    if not today_holdings:
        logger.info("[REMIND] no booking today, skipping")
        return {"result": "skipped", "reason": "no_booking_today",
                "time": datetime.now().isoformat(timespec="seconds")}

    today_hours = sorted({int(h["hour"]) for h in today_holdings})
    earliest = today_hours[0]
    target_send_hour = earliest - cfg.remind_hours_before
    now_hkt = datetime.now(HKT)
    now_minutes = now_hkt.hour * 60 + now_hkt.minute
    target_minutes = target_send_hour * 60
    delta = now_minutes - target_minutes

    # Send if within window [target, target+60min] (triggers run hourly)
    if not (0 <= delta <= 60):
        logger.info(f"[REMIND] now {now_hkt.hour}:{now_hkt.minute:02d}, "
                    f"target_send {target_send_hour}:00 (delta={delta}min); skipping")
        return {"result": "skipped", "reason": "outside_window",
                "time": now_hkt.isoformat(timespec="seconds")}

    body = _format_remind_body(today, today_hours, today_holdings)
    sent = send_alert(
        subject=f"[CSK] today's booking: first slot at {earliest:02d}:00",
        body=body, logger=logger,
    )

    write_state({"last_remind": {
        "result": "sent" if sent else "smtp_failed",
        "time": now_hkt.isoformat(timespec="seconds"),
        "date": today_str,
        "earliest_hour": earliest,
        "all_hours": today_hours,
    }})

    return {
        "result": "sent" if sent else "smtp_failed",
        "time": now_hkt.isoformat(timespec="seconds"),
        "earliest_hour": earliest,
        "all_hours": today_hours,
    }


def _format_remind_body(today: date, hours: list[int],
                        today_holdings: list[dict]) -> str:
    """Format remind email body using holdings (resource + account per hour)."""
    by_hour = {int(h["hour"]): h for h in today_holdings}

    lines = [f"Today ({today.isoformat()}) you have {len(hours)} hour(s) booked:"]
    for h in hours:
        record = by_hour.get(h, {})
        rid = record.get("resource_id", "")
        rid_name = RESOURCE_NAME_BY_ID.get(rid, rid[:8] if rid else "?")
        account = record.get("account", "?")
        lines.append(f"  {h:02d}:00 - {h+1:02d}:00  {rid_name}  (account {account})")

    return "\n".join(lines)
