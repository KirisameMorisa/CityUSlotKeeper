"""CLI dispatcher: `python -m csk.cli <subcommand>`.

Subcommands:
  probe          — run PROBE (23:30 daily)
  book           — run BOOK (23:55 daily, spins to HKT 00:00:00)
  cancel-refill  — run CANCEL_REFILL (02:00 daily, spins to randomized fire moment)
  cancel         — run CANCEL (X:58, fires at X:59:55)
  remind         — send today's booking reminder (06/08/10/12 hourly)
  login          — login via Playwright + cache JWT (--account A or B)
  status         — print last_* state
  save-creds     — interactively save A/B credentials in keyring
  save-email     — interactively save SMTP creds in keyring
  test-email     — send a test email
"""

import argparse
import json
import sys
import traceback
from datetime import datetime
from getpass import getpass

from csk.config import (
    Config,
    load_config,
    set_account_credential,
    set_email_config,
)
from csk.io.mailer import send_alert, send_test_email
from csk.io.state import read_state, update_state, write_state
from csk.logging_setup import get_logger


def _wrap_task(name: str, fn, cfg: Config):
    """Run a task with try/finally: save last_<name> result, alert on failure."""
    import time as _time
    logger = get_logger(name, logs_dir=cfg.logs_dir)
    state_field = f"last_{name.replace('-', '_')}"
    started = datetime.now().isoformat(timespec="seconds")
    started_perf_ns = _time.time_ns()

    sep = "=" * 8
    logger.info(f"{sep} TASK START: {name} {sep}")
    try:
        try:
            result = fn(cfg, logger)
        except Exception as e:
            tb = traceback.format_exc()
            logger.error(f"{name} crashed: {e}\n{tb}")
            # update_state replaces last_<name> cleanly. write_state's deep_merge
            # would preserve fields from a prior successful run (e.g. fire_hours,
            # quota_used) inside an exception record — confusing for monitoring.
            with update_state() as s:
                s[state_field] = {
                    "result": "exception",
                    "time": started,
                    "error": f"{type(e).__name__}: {e}",
                    "traceback": tb[-1500:],
                }
            send_alert(
                subject=f"[CSK] {name} crashed",
                body=f"Task: {name}\nTime: {started}\nError: {e}\n\nTraceback:\n{tb}",
                logger=logger,
            )
            return 1

        # Task itself wrote state. Send alert if result is bad.
        bad_prefixes = ("partial", "failed", "exception", "ntp_too_loose",
                        "warmup_failed", "no_a_holdings")
        res = result.get("result", "") if isinstance(result, dict) else ""
        if any(res.startswith(p) for p in bad_prefixes):
            send_alert(
                subject=f"[CSK] {name} result={res}",
                body=f"Task: {name}\nTime: {started}\nResult: {json.dumps(result, indent=2)}",
                logger=logger,
            )
        return 0 if not res.startswith(("partial", "failed", "exception")) else 1
    finally:
        elapsed_s = (_time.time_ns() - started_perf_ns) / 1e9
        # Re-read result for end summary (not always available if crash happened)
        try:
            res_str = result.get("result", "?") if isinstance(result, dict) else "?"
        except (NameError, AttributeError):
            res_str = "exception"
        logger.info(f"{sep} TASK END: {name} result={res_str} dur={elapsed_s:.1f}s {sep}")


def cmd_probe(cfg: Config, _args) -> int:
    from csk.task import probe
    return _wrap_task("probe", probe.run, cfg)


def cmd_book(cfg: Config, _args) -> int:
    from csk.task import book
    return _wrap_task("book", book.run, cfg)


def cmd_cancel_refill(cfg: Config, args) -> int:
    from csk.task import cancel_refill
    immediate = getattr(args, "immediate", False)

    def run_with_args(c, l):
        return cancel_refill.run(c, l, immediate=immediate)

    return _wrap_task("cancel_refill", run_with_args, cfg)


def cmd_cancel(cfg: Config, _args) -> int:
    from csk.task import cancel
    return _wrap_task("cancel", cancel.run, cfg)


def cmd_remind(cfg: Config, _args) -> int:
    from csk.task import remind
    return _wrap_task("remind", remind.run, cfg)


def cmd_login(cfg: Config, args) -> int:
    """Force a login flow (refresh JWT cache)."""
    from csk.io.auth import login_and_extract_jwt
    logger = get_logger("login", logs_dir=cfg.logs_dir)
    account = args.account.upper()
    token = login_and_extract_jwt(account, logger, headless=cfg.headless)
    print(f"OK: cached JWT for account {account} (len={len(token)})")
    return 0


def cmd_list_resources(cfg: Config, _args) -> int:
    """Print known carrels + instructions to find UUIDs of new ones."""
    res = cfg.raw.get("resources", {})
    print(f"Primary:  Study Carrel - 119  {cfg.primary_id}")
    for name, uuid in (res.get("fallback_ids") or {}).items():
        print(f"Fallback: {name:<22} {uuid}")
    for name, uuid in (res.get("tracked_extra") or {}).items():
        print(f"Tracked:  {name:<22} {uuid}")
    print()
    print("To find a new Carrel's UUID:")
    print("  1. https://booking.cityu.edu.hk -> DevTools -> Network tab")
    print("  2. Click Make a booking -> Library Study Area -> the Carrel")
    print("  3. Find GET /api/Resources/<UUID>/BookingRequests, copy <UUID>")
    print("  4. Add to config.yml under resources.tracked_extra")
    return 0


def cmd_reconcile_holdings(cfg: Config, _args) -> int:
    """Sync state.holdings.{A,B} from booking platform reality.

    Useful after manual booking changes (e.g. you/partner manually booked
    slots that bypassed CSK). Reads next_fire.target_date and pulls all
    holdings on that day for both accounts across primary + fallback resources.
    """
    from csk.io.api import fetch_resource_bookings, make_session, warm_up_connections
    from csk.io.auth import get_jwt
    from csk.logic.reserved import filter_owner_holdings
    from csk.logic.timewin import hour_from_utc_iso
    from datetime import date

    logger = get_logger("reconcile", logs_dir=cfg.logs_dir)
    state = read_state()
    nf = state.get("next_fire") or {}
    target_date_str = nf.get("target_date")
    if not target_date_str:
        print("ERROR: no next_fire.target_date in state. Run `probe` first.")
        return 2
    target_date = date.fromisoformat(target_date_str)

    jwt_a = get_jwt("A", logger, headless=cfg.headless)
    sess = make_session(pool_size=4)
    # Wake up Azure auth cache before bulk fetch (5-2 02:16 incident: fresh
    # JWT silently returned [] on first reconcile pass).
    warm_up_connections(sess, jwt_a, n=2, logger=logger)

    holdings = {"A": [], "B": []}
    all_resources = cfg.all_tracked_resources()

    for rid in all_resources:
        items = fetch_resource_bookings(sess, jwt_a, rid, target_date)
        for username, account in (
            (cfg.a_username, "A"),
            (cfg.b_username, "B"),
        ):
            if not username:
                continue
            mine = filter_owner_holdings(items, target_date, username)
            for it in mine:
                h = hour_from_utc_iso(it.get("StartDateTime"))
                if h is None:
                    continue
                holdings[account].append({
                    "target_date": target_date.isoformat(),
                    "resource_id": rid,
                    "hour": h,
                    "occurrence_id": it.get("Identity"),
                    "account": account,
                })

    holdings["A"].sort(key=lambda x: x["hour"])
    holdings["B"].sort(key=lambda x: x["hour"])
    write_state({"holdings": holdings})

    print(f"Reconciled holdings for {target_date}:")
    print(f"  A ({cfg.a_username}): {[h['hour'] for h in holdings['A']]}")
    print(f"  B ({cfg.b_username}): {[h['hour'] for h in holdings['B']]}")
    return 0


def cmd_dedupe_holdings(cfg: Config, args) -> int:
    """Find and (optionally) cancel duplicate bookings on tracked carrels.

    A "duplicate" means the same (account, hour, target_date) is held on
    multiple resources — this can happen when a POST timed out client-side
    but committed server-side, then a fallback POST also succeeded. Such
    duplicates waste weekly quota and are invisible to state.holdings (which
    prefers primary).

    Strategy:
      - Fetch all bookings on tracked carrels for target_date (default:
        state.next_fire.target_date).
      - Group by (account, hour); identify groups with ≥ 2 entries.
      - Keep primary if present, else first-found; cancel the rest.
      - Dry-run by default; --apply actually issues cancel POSTs.

    Does NOT update state.holdings (avoids racing with concurrent BOOK /
    cancel_refill). Caller should run `reconcile-holdings` after --apply
    to refresh state.
    """
    from datetime import date
    from csk.io.api import (cancel_booking, fetch_holdings_for_date,
                            make_session, warm_up_connections)
    from csk.io.auth import get_jwt

    logger = get_logger("dedupe", logs_dir=cfg.logs_dir)
    sep = "=" * 8
    logger.info(f"{sep} TASK START: dedupe-holdings {sep}")

    state = read_state()
    target_date_str = args.date or (state.get("next_fire") or {}).get("target_date")
    if not target_date_str:
        logger.error("[DEDUPE] no --date and no state.next_fire.target_date; "
                     "run `probe` first or pass --date")
        logger.info(f"{sep} TASK END: dedupe-holdings result=no_date {sep}")
        return 1
    target_date = date.fromisoformat(target_date_str)

    jwt_a = get_jwt("A", logger, headless=cfg.headless)
    sess = make_session(pool_size=4)
    # Wake up Azure auth cache before bulk fetch (5-2 06:00 incident: REMIND
    # silently returned [] from fresh JWT). cmd_dedupe_holdings hits this same
    # cache-miss code path whenever JWT cache is stale.
    warm_up_connections(sess, jwt_a, n=2, logger=logger)

    account_map: dict[str, str] = {}
    if cfg.a_username:
        account_map["A"] = cfg.a_username
    if cfg.b_username:
        account_map["B"] = cfg.b_username

    fetched = fetch_holdings_for_date(
        sess, jwt_a, target_date,
        account_usernames=account_map,
        resource_ids=cfg.all_tracked_resources(),
        logger=logger,
    )

    by_key: dict[tuple[str, int], list[dict]] = {}
    for h in fetched:
        by_key.setdefault((h["account"], int(h["hour"])), []).append(h)
    duplicates = {k: v for k, v in by_key.items() if len(v) > 1}

    if not duplicates:
        logger.info(f"[DEDUPE] no duplicates on {target_date}")
        logger.info(f"{sep} TASK END: dedupe-holdings result=no_duplicates {sep}")
        return 0

    actions = []
    for (account, hour), items in duplicates.items():
        primary = [x for x in items if x["resource_id"] == cfg.primary_id]
        keep = primary[0] if primary else items[0]
        for x in items:
            if x["occurrence_id"] != keep["occurrence_id"]:
                actions.append({
                    "account": account, "hour": hour,
                    "cancel_occurrence_id": x["occurrence_id"],
                    "cancel_resource_id": x["resource_id"],
                    "keep_resource_id": keep["resource_id"],
                })

    logger.info(f"[DEDUPE] found {len(actions)} duplicate(s) to cancel:")
    for a in actions:
        logger.info(f"  account={a['account']} hour={a['hour']:02d} "
                    f"cancel rid={a['cancel_resource_id'][:8]} "
                    f"occ={a['cancel_occurrence_id']} "
                    f"(keeping {a['keep_resource_id'][:8]})")

    if not args.apply:
        logger.info(f"[DEDUPE] dry-run only: would cancel {len(actions)} duplicate(s); "
                    f"pass --apply to execute")
        logger.info(f"{sep} TASK END: dedupe-holdings result=dry_run {sep}")
        return 0

    jwt_b = None
    cancelled = 0
    for a in actions:
        if a["account"] == "A":
            jwt = jwt_a
        else:
            if jwt_b is None:
                jwt_b = get_jwt("B", logger, headless=cfg.headless)
            jwt = jwt_b
        cr = cancel_booking(sess, jwt, a["cancel_occurrence_id"])
        if cr.ok or cr.status == 404:
            logger.info(f"  cancelled occ={a['cancel_occurrence_id']} status={cr.status}")
            cancelled += 1
        else:
            logger.error(f"  cancel FAILED occ={a['cancel_occurrence_id']} "
                         f"status={cr.status} reason={cr.reason}")

    logger.info(f"[DEDUPE] cancelled {cancelled}/{len(actions)}")
    logger.info("[DEDUPE] tip: run 'python -m csk.cli reconcile-holdings' "
                "to refresh state.holdings")
    result_tag = "ok" if cancelled == len(actions) else f"partial:{cancelled}/{len(actions)}"
    logger.info(f"{sep} TASK END: dedupe-holdings result={result_tag} {sep}")
    return 0 if cancelled == len(actions) else 1


def cmd_status(cfg: Config, _args) -> int:
    state = read_state()
    print(json.dumps({
        "next_fire": state.get("next_fire"),
        "last_probe": state.get("last_probe"),
        "last_book": (state.get("last_book") or {}).get("result"),
        "last_cancel_refill": (state.get("last_cancel_refill") or {}).get("result"),
        "last_cancel": (state.get("last_cancel") or {}).get("result"),
        "last_remind": state.get("last_remind"),
        "jwt_cache": {
            k: {"exp": v.get("exp"), "cached_at": v.get("cached_at")}
            for k, v in (state.get("jwt_cache") or {}).items()
        },
    }, indent=2))
    return 0


def cmd_save_creds(_cfg: Config, args) -> int:
    account = args.account.upper()
    eid = input(f"EID for account {account}: ").strip()
    pwd = getpass(f"Password for {eid}: ")
    set_account_credential(account, eid, pwd)
    print(f"OK: saved keyring csk:eid_{account.lower()}/password_{account.lower()}")
    return 0


def cmd_save_email(_cfg: Config, _args) -> int:
    print("Saving SMTP credentials to keyring service `csk-email`")
    host = input("SMTP host [smtp.gmail.com]: ").strip() or "smtp.gmail.com"
    port = int(input("SMTP port [465]: ").strip() or "465")
    sender = input("From / login email: ").strip()
    password = getpass("App password (Gmail: 16-char app password): ")
    recipient = input(f"Recipient (default = {sender}): ").strip() or sender
    set_email_config(host, port, sender, password, recipient)
    print("OK: SMTP creds saved")
    return 0


def cmd_test_email(cfg: Config, _args) -> int:
    logger = get_logger("test-email", logs_dir=cfg.logs_dir)
    ok = send_test_email(logger)
    print("sent" if ok else "failed (see log)")
    return 0 if ok else 1


def build_parser():
    p = argparse.ArgumentParser(prog="csk", description="CityUSlotKeeper CLI")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("probe", help="Run PROBE")
    sub.add_parser("book", help="Run BOOK")
    p_cr = sub.add_parser("cancel-refill", help="Run CANCEL_REFILL")
    p_cr.add_argument("--immediate", action="store_true",
                      help="Fire ~120s from now instead of randomized 02-05 window (debug)")
    sub.add_parser("cancel", help="Run CANCEL")
    sub.add_parser("remind", help="Run REMIND")

    p_login = sub.add_parser("login", help="Force login + cache JWT")
    p_login.add_argument("--account", choices=["A", "B", "a", "b"], required=True)

    sub.add_parser("status", help="Print last_* state")
    sub.add_parser("reconcile-holdings",
                   help="Sync state.holdings from platform reality")
    p_dd = sub.add_parser("dedupe-holdings",
                          help="Cancel duplicate bookings on tracked carrels")
    p_dd.add_argument("--date",
                      help="ISO date (default: state.next_fire.target_date)")
    p_dd.add_argument("--apply", action="store_true",
                      help="Actually cancel; default is dry-run")
    sub.add_parser("list-resources",
                   help="List all carrels with their UUIDs (for config.yml)")

    p_creds = sub.add_parser("save-creds", help="Save EID/password to keyring")
    p_creds.add_argument("--account", choices=["A", "B", "a", "b"], required=True)

    sub.add_parser("save-email", help="Save SMTP creds to keyring")
    sub.add_parser("test-email", help="Send a test email")
    return p


def main():
    parser = build_parser()
    args = parser.parse_args()
    cfg = load_config()

    handlers = {
        "probe": cmd_probe,
        "book": cmd_book,
        "cancel-refill": cmd_cancel_refill,
        "cancel": cmd_cancel,
        "remind": cmd_remind,
        "login": cmd_login,
        "status": cmd_status,
        "reconcile-holdings": cmd_reconcile_holdings,
        "dedupe-holdings": cmd_dedupe_holdings,
        "list-resources": cmd_list_resources,
        "save-creds": cmd_save_creds,
        "save-email": cmd_save_email,
        "test-email": cmd_test_email,
    }
    return handlers[args.cmd](cfg, args)


if __name__ == "__main__":
    sys.exit(main())
