"""Playwright login + JWT extraction.

Login flow (verified in spike/record_login.py):
  1. goto booking.cityu.edu.hk
  2. click "Log in" landing button (may appear twice; click first)
  3. fill EID input[name=identifier] and submit
  4. fill password input[type=password] and submit
  5. wait for /app/booking-types link
  6. read localStorage['scientia-session-authorization'].access_token
"""

import base64
import json
import time
from datetime import datetime
from typing import Any

from csk.config import get_account_credential
from csk.constants import APP_LOGIN_URL, JWT_STORAGE_KEY
from csk.io.state import read_state, write_state


def jwt_remaining_sec(jwt: str) -> int:
    """Decode JWT.exp; return seconds remaining, or -1 if unparseable."""
    parts = jwt.split(".")
    if len(parts) != 3:
        return -1
    payload_b64 = parts[1] + "=" * ((4 - len(parts[1]) % 4) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(payload_b64))
    except (ValueError, json.JSONDecodeError):
        return -1
    exp = payload.get("exp")
    if not isinstance(exp, (int, float)):
        return -1
    return int(exp) - int(time.time())


def load_cached_jwt(account: str, min_remaining: int = 60) -> str | None:
    """Read cached JWT for account if it has at least `min_remaining` seconds left.

    Default lowered from 300s to 60s (cancel runs at hourly cadence; JWT TTL
    is 3600s; with 300s buffer cache was *guaranteed* to miss every cancel
    after PROBE+5min). 60s default keeps cache useful for the typical
    cancel run (~5s), while still avoiding edge-of-expiry surprises.
    Callers requiring a wider safety margin (BOOK pre-fire) can override.
    """
    state = read_state()
    cache = (state.get("jwt_cache") or {}).get(account.upper())
    if not cache or not cache.get("jwt"):
        return None
    if jwt_remaining_sec(cache["jwt"]) < min_remaining:
        return None
    return cache["jwt"]


def save_cached_jwt(account: str, jwt: str) -> None:
    exp = jwt_remaining_sec(jwt) + int(time.time())
    write_state({"jwt_cache": {account.upper(): {
        "jwt": jwt,
        "exp": exp,
        "cached_at": datetime.now().isoformat(timespec="seconds"),
    }}})


def _login_in_context(browser, account: str, logger, timeout_s: int = 60) -> str:
    """Execute the SSO login dance in a fresh browser context. Returns JWT.

    Each account gets its own context so cookies/localStorage don't bleed
    between A and B. Caller manages the browser lifecycle.
    """
    eid, pwd = get_account_credential(account)
    logger.info(f"login: account={account} eid={eid}")

    context = browser.new_context()
    try:
        page = context.new_page()
        page.goto(APP_LOGIN_URL, wait_until="domcontentloaded", timeout=timeout_s * 1000)
        page.wait_for_timeout(2000)
        logger.info(f"  goto -> {page.url}")

        # Click "Log in" landing button(s); page may have a disclaimer one first
        for attempt in range(3):
            btns = page.locator("button:has-text('Log in')")
            if btns.count() == 0:
                break
            try:
                btns.first.click(timeout=5000)
            except Exception as e:
                logger.warning(f"  landing click attempt {attempt}: {type(e).__name__}")
                break
            page.wait_for_timeout(2500)
            if "auth.cityu.edu.hk" in page.url or "scientia.com" in page.url:
                logger.info(f"  → SSO redirect: {page.url[:80]}")
                break

        # Step 1: EID
        page.wait_for_selector("input[name='identifier']", timeout=20000)
        page.fill("input[name='identifier']", eid)
        page.locator(
            "button:has-text('Next'), button:has-text('下一步'), "
            "input[type='submit'], button[type='submit']"
        ).first.click()
        logger.info(f"  [{account}] EID submitted")

        # Step 2: password
        page.wait_for_selector("input[type='password']", timeout=20000)
        page.locator("input[type='password']").first.fill(pwd)
        page.locator(
            "button:has-text('Verify'), button:has-text('验证'), "
            "input[type='submit'], button[type='submit']"
        ).first.click()
        logger.info(f"  [{account}] password submitted")

        # Wait for app to be ready
        page.wait_for_selector("a[href='/app/booking-types']", timeout=timeout_s * 1000)

        # Read JWT from localStorage
        raw = page.evaluate(f"localStorage.getItem({JWT_STORAGE_KEY!r})")
        if not raw:
            raise RuntimeError(f"localStorage[{JWT_STORAGE_KEY!r}] is empty after login")
        try:
            blob: Any = json.loads(raw)
        except json.JSONDecodeError as e:
            raise RuntimeError(f"localStorage JWT blob not JSON: {e}")
        token = blob.get("access_token")
        if not token:
            raise RuntimeError("localStorage blob missing access_token")

        save_cached_jwt(account, token)
        logger.info(f"  [{account}] JWT extracted, len={len(token)} "
                    f"exp_in={jwt_remaining_sec(token)}s")
        return token
    finally:
        context.close()


def login_and_extract_jwt(account: str, logger,
                          headless: bool = True,
                          timeout_s: int = 60) -> str:
    """Login one account; opens & closes its own Chromium.

    Use login_both_accounts_if_needed when you may need both A and B —
    it reuses one Chromium and saves ~25s.
    """
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        try:
            return _login_in_context(browser, account, logger, timeout_s=timeout_s)
        finally:
            browser.close()


def login_both_accounts_if_needed(logger, headless: bool = True,
                                  min_remaining: int = 60,
                                  timeout_s: int = 60) -> tuple[str, str | None]:
    """Get JWTs for both A and B, reusing one Chromium when login is needed.

    Cache hits avoid Chromium entirely. If only one account misses, only that
    one logs in (in a fresh Chromium). If both miss, one Chromium handles both.

    Returns (jwt_a, jwt_b). jwt_b can be None if B is not configured.
    """
    from playwright.sync_api import sync_playwright

    jwt_a_cached = load_cached_jwt("A", min_remaining=min_remaining)
    jwt_b_cached = load_cached_jwt("B", min_remaining=min_remaining)

    # Try B-presence quickly — if no B credentials, skip B work entirely.
    try:
        get_account_credential("B")
        b_configured = True
    except RuntimeError:
        b_configured = False

    a_needs_login = jwt_a_cached is None
    b_needs_login = b_configured and jwt_b_cached is None

    if not a_needs_login and not b_needs_login:
        logger.info("get_jwt(A,B): both cache hit (no Chromium)")
        return jwt_a_cached, jwt_b_cached

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        try:
            jwt_a = (jwt_a_cached if not a_needs_login
                     else _login_in_context(browser, "A", logger, timeout_s=timeout_s))
            jwt_b = (jwt_b_cached if not b_needs_login
                     else _login_in_context(browser, "B", logger, timeout_s=timeout_s)
                     if b_configured else None)
            return jwt_a, jwt_b
        finally:
            browser.close()


def get_jwt(account: str, logger, min_remaining: int = 60,
            headless: bool = True) -> str:
    """L1 → L2: cached JWT first; if missing/expired → login."""
    cached = load_cached_jwt(account, min_remaining=min_remaining)
    if cached:
        logger.info(f"get_jwt({account}): cache hit, "
                    f"exp_in={jwt_remaining_sec(cached)}s")
        return cached
    logger.info(f"get_jwt({account}): cache miss, running login")
    return login_and_extract_jwt(account, logger, headless=headless)
