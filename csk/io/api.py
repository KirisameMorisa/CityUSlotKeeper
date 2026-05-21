"""REST API client for the booking platform.

All HTTP-level behaviour lives here. Logic about WHEN to retry / fallback /
verify lives in csk.task.book — this module is single-attempt only.
"""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date
from typing import Any

import requests
from requests.adapters import HTTPAdapter

from csk.constants import (
    API_BASE,
    APP_BASE,
    BOOKING_FORM_ID,
    BOOKING_TYPE_ID,
    FORM_FIELD_CONFIRM_ID,
    FORM_FIELD_REFERENCE_ID,
    FORM_REFERENCE_VALUES,
    FORM_SECTION_REMARKS_ID,
    RESOURCE_RESTRICTION_ID,
    USER_AGENT,
)
from csk.logic.reserved import filter_owner_holdings
from csk.logic.timewin import hkt_day_range_utc_iso, hour_from_utc_iso, hour_to_hkt_iso
from csk.tuning import API_DEFAULT_TIMEOUT_S as DEFAULT_TIMEOUT_S


@dataclass(frozen=True)
class BookResult:
    ok: bool
    status: int
    occurrence_id: str | None
    booking_id: str | None
    error: str | None
    latency_ms: float


@dataclass(frozen=True)
class CancelResult:
    ok: bool
    status: int        # 204 / 404 / 400 / 0(network) / others
    reason: str        # ok / not_found / expired / network: ... / http_<n>
    latency_ms: float


# ---------------------------------------------------------------------------
# Session factory
# ---------------------------------------------------------------------------

def make_session(pool_size: int = 8) -> requests.Session:
    """Session with HTTP/1.1 keep-alive and a sized connection pool.

    HTTP/2 is *not* supported by the server (verified in spike), so concurrent
    requests need separate TCP connections. pool_size sets the upper bound.
    """
    s = requests.Session()
    adapter = HTTPAdapter(
        pool_connections=pool_size,
        pool_maxsize=pool_size,
        max_retries=0,
    )
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    s.headers.update({
        "Accept": "*/*",
        "Accept-Language": "en-US",
        "User-Agent": USER_AGENT,
        "Referer": f"{APP_BASE}/",
        "Origin": APP_BASE,
    })
    return s


def _auth_headers(jwt: str, extra: dict | None = None) -> dict:
    h = {"Authorization": f"Bearer {jwt}"}
    if extra:
        h.update(extra)
    return h


# ---------------------------------------------------------------------------
# Connection pool warm-up: fire N parallel GETs so urllib3 keeps N connections
# ---------------------------------------------------------------------------

def warm_up_connections(session: requests.Session, jwt: str, n: int,
                        logger, timeout: float = 5.0) -> dict:
    """Open `n` keep-alive connections via parallel UserProfile GETs.

    Returns {ok, success, total, jwt_status} where jwt_status indicates
    whether any GET hit 401 (caller should re-login if so).
    """
    def one():
        return _user_profile_status(session, jwt, timeout)

    with ThreadPoolExecutor(max_workers=n) as ex:
        futures = [ex.submit(one) for _ in range(n)]
        results = [f.result() for f in futures]

    success = sum(1 for s in results if s == 200)
    has_401 = any(s == 401 for s in results)
    logger.info(f"warm_up_connections: {success}/{n} ok (statuses={results})")
    return {
        "ok": success >= n // 2 and not has_401,
        "success": success,
        "total": n,
        "jwt_rejected": has_401,
    }


def _user_profile_status(session: requests.Session, jwt: str,
                         timeout: float = DEFAULT_TIMEOUT_S) -> int:
    try:
        r = session.get(f"{API_BASE}/api/UserProfile",
                        headers=_auth_headers(jwt), timeout=timeout)
        return r.status_code
    except requests.RequestException:
        return 0


def fetch_user_profile(session: requests.Session, jwt: str,
                       timeout: float = DEFAULT_TIMEOUT_S) -> dict | None:
    try:
        r = session.get(f"{API_BASE}/api/UserProfile",
                        headers=_auth_headers(jwt), timeout=timeout)
        if r.status_code == 200:
            return r.json()
    except requests.RequestException:
        pass
    return None


# ---------------------------------------------------------------------------
# Booking body builder (constants from CityU-Booking/booking_rest.py:524-577)
# ---------------------------------------------------------------------------

def build_booking_body(resource_id: str, hour: int, target_date: date,
                       title: str) -> dict[str, Any]:
    start_iso, end_iso = hour_to_hkt_iso(target_date, hour)
    return {
        "Name": title,
        "Description": "",
        "StartDateTime": start_iso,
        "EndDateTime": end_iso,
        "Timezone": "+08:00",
        "Resources": [{
            "Identity": resource_id,
            "ResourceRestrictionIdentity": RESOURCE_RESTRICTION_ID,
            "IsPrimary": True,
        }],
        "BookingRequestFormValue": {
            "Identity": BOOKING_FORM_ID,
            "Name": "Library Study Area Booking Form",
            "Sections": [{
                "Identity": FORM_SECTION_REMARKS_ID,
                "Name": "Remarks",
                "Rank": 1,
                "Fields": [
                    {
                        "Identity": FORM_FIELD_REFERENCE_ID,
                        "Rank": 1,
                        "Description": "Reference for Booking Title:",
                        "FieldType": 6,
                        "Values": list(FORM_REFERENCE_VALUES),
                    },
                    {
                        "Identity": FORM_FIELD_CONFIRM_ID,
                        "Rank": 2,
                        "Description": None,
                        "FieldType": 2,
                        "ShortDescription": "Confirm",
                        "Values": [{
                            "value": "Confirm",
                            "text": ("Please confirm to input ( 1 / 2 / 3 ) the "
                                     "Booking Title and choose the correct booking period."),
                            "checked": True,
                        }],
                    },
                ],
            }],
        },
        "Source": "RB",
    }


# ---------------------------------------------------------------------------
# Core: submit / cancel / fetch (single attempts, no retries)
# ---------------------------------------------------------------------------

def submit_booking(session: requests.Session, jwt: str, resource_id: str,
                   hour: int, target_date: date, title: str,
                   timeout: float = DEFAULT_TIMEOUT_S) -> BookResult:
    """POST one booking. Single attempt — burst-retry framework lives in task.book."""
    url = f"{API_BASE}/api/BookingTypes/{BOOKING_TYPE_ID}/BookingRequests"
    body = build_booking_body(resource_id, hour, target_date, title)
    headers = _auth_headers(jwt, {"Content-Type": "application/json"})
    t0 = time.perf_counter()
    try:
        r = session.post(url, headers=headers, data=json.dumps(body),
                         timeout=timeout)
    except requests.RequestException as e:
        return BookResult(ok=False, status=0, occurrence_id=None, booking_id=None,
                          error=f"network: {e}",
                          latency_ms=(time.perf_counter() - t0) * 1000)

    latency_ms = (time.perf_counter() - t0) * 1000
    if r.status_code in (200, 201):
        try:
            data = r.json()
            occs = data.get("Occurrences") or []
            occ_id = occs[0].get("Identity") if occs else None
            return BookResult(ok=True, status=r.status_code,
                              occurrence_id=occ_id,
                              booking_id=data.get("Identity"),
                              error=None, latency_ms=latency_ms)
        except (ValueError, KeyError) as e:
            return BookResult(ok=False, status=r.status_code,
                              occurrence_id=None, booking_id=None,
                              error=f"parse: {e}", latency_ms=latency_ms)

    body_text = (r.text or "")[:500]
    return BookResult(ok=False, status=r.status_code,
                      occurrence_id=None, booking_id=None,
                      error=body_text, latency_ms=latency_ms)


def cancel_booking(session: requests.Session, jwt: str, occurrence_id: str,
                   timeout: float = DEFAULT_TIMEOUT_S) -> CancelResult:
    """POST cancel. Single attempt. 204 / 404 / 400-expired all mapped explicitly."""
    url = f"{API_BASE}/api/BookingRequests/Cancel/{occurrence_id}"
    t0 = time.perf_counter()
    try:
        r = session.post(url, headers=_auth_headers(jwt), timeout=timeout)
    except requests.RequestException as e:
        return CancelResult(ok=False, status=0, reason=f"network: {e}",
                            latency_ms=(time.perf_counter() - t0) * 1000)

    latency_ms = (time.perf_counter() - t0) * 1000
    if r.status_code == 204:
        return CancelResult(ok=True, status=204, reason="ok", latency_ms=latency_ms)
    if r.status_code == 404:
        return CancelResult(ok=False, status=404, reason="not_found",
                            latency_ms=latency_ms)
    if r.status_code == 403:
        # Platform returns 403 when slot is already active (hour started).
        # Treat as non-fatal: nothing the caller can do, no need to alert.
        return CancelResult(ok=False, status=403, reason="forbidden_or_active",
                            latency_ms=latency_ms)
    if r.status_code == 400:
        body = (r.text or "").lower()
        if "expired" in body or "past" in body or "already" in body:
            return CancelResult(ok=False, status=400, reason="expired",
                                latency_ms=latency_ms)
    return CancelResult(ok=False, status=r.status_code,
                        reason=f"http_{r.status_code}: {(r.text or '')[:200]}",
                        latency_ms=latency_ms)


def fetch_resource_bookings(session: requests.Session, jwt: str,
                            resource_id: str, target_date: date,
                            timeout: float = DEFAULT_TIMEOUT_S) -> list[dict]:
    """GET all bookings on `target_date` for one resource (no client-side filter)."""
    start, end = hkt_day_range_utc_iso(target_date)
    url = f"{API_BASE}/api/Resources/{resource_id}/BookingRequests"
    try:
        r = session.get(url, headers=_auth_headers(jwt),
                        params={"StartDate": start, "EndDate": end},
                        timeout=timeout)
    except requests.RequestException:
        return []
    if r.status_code != 200:
        return []
    try:
        return r.json() or []
    except ValueError:
        return []


def verify_owned_on_resource(sess, jwt: str, resource_id: str, hour: int,
                              target_date: date, owner_username: str,
                              timeout: float = 3.0) -> str | None:
    """Returns occurrence_id if `owner_username` already owns `hour` on
    `resource_id` for `target_date`. Used by burst loop to detect
    timeout-but-committed POSTs before triggering fallback (which would
    double-book and waste weekly quota).

    Short timeout (3s) prevents a slow GET from eating the burst window.
    `fetch_resource_bookings` returns [] on RequestException, so this
    safely degrades to None on network failure (caller proceeds to
    fallback — at worst a duplicate, but only on double-fault).
    """
    if not owner_username:
        return None
    items = fetch_resource_bookings(sess, jwt, resource_id, target_date,
                                     timeout=timeout)
    for item in filter_owner_holdings(items, target_date, owner_username):
        if hour_from_utc_iso(item.get("StartDateTime")) == hour:
            return item.get("Identity")
    return None


def fetch_holdings_for_date(sess, jwt: str, target_date: date,
                            account_usernames: dict[str, str],
                            resource_ids: tuple[str, ...],
                            logger=None) -> list[dict]:
    """Fetch all bookings owned by any of the given accounts on target_date,
    across all given resources. Used as the slow path when state.holdings is
    missing or stale (decoupling: tasks should be self-sufficient).

    account_usernames: {"A": "<EID_A>", "B": "<EID_B>"} — account label → CityU EID.
    Returns list of holding dicts ready for state.holdings.
    """
    out: list[dict] = []
    for rid in resource_ids:
        items = fetch_resource_bookings(sess, jwt, rid, target_date)
        if not items and logger:
            logger.debug(f"[fetch_holdings] rid={rid[:8]} returned 0 items")
        for account, username in account_usernames.items():
            if not username:
                continue
            mine = filter_owner_holdings(items, target_date, username)
            for item in mine:
                h = hour_from_utc_iso(item.get("StartDateTime"))
                if h is None:
                    continue
                out.append({
                    "target_date": target_date.isoformat(),
                    "resource_id": rid,
                    "hour": h,
                    "occurrence_id": item.get("Identity") or "",
                    "account": account,
                })
    return out
