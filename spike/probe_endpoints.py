"""SPIKE 2/3: 测试关键 API endpoint + 测 HTTP/2 支持 + 测 fire 时序模型。

读取上一步保存的 session_storage.json 拿 JWT，然后:
1. 测试 booking_type 级别能否过滤 owner（quota 计算的关键）
2. 测一下 RTT 和 HTTP/2 支持
3. 模拟 N 个并发 POST 的实际行为（不真 POST，用一个安全的 GET 模拟）
"""
import json
import time
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

import requests

OUT = Path(__file__).parent
sess_data = json.loads((OUT / "session_storage.json").read_text(encoding="utf-8"))
auth_blob = json.loads(sess_data["localStorage"]["scientia-session-authorization"])
JWT = auth_blob["access_token"]
print(f"JWT len={len(JWT)}, expires_at={auth_blob.get('expires_at')}")

API_BASE = "https://cyon-hk-v4-api-d2-01.azurewebsites.net"
HEADERS = {
    "Authorization": f"Bearer {JWT}",
    "Origin": "https://booking.cityu.edu.hk",
    "Referer": "https://booking.cityu.edu.hk/",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
}

BOOKING_TYPE_ID = "ccf058fe-ccd7-4da6-b8e0-7be52520d640"
RID_119 = "95f60c1e-f037-438f-afb0-5ed187145908"


def probe(name: str, method: str, url: str, **kwargs):
    t0 = time.perf_counter()
    try:
        r = requests.request(method, url, headers=HEADERS, timeout=10, **kwargs)
        dt = (time.perf_counter() - t0) * 1000
        ct = r.headers.get("content-type", "")
        body_preview = r.text[:200] if "json" in ct or "text" in ct else f"<{len(r.content)} bytes>"
        print(f"  {r.status_code} {dt:6.0f}ms  {name}")
        print(f"    headers: server={r.headers.get('server')}, vary={r.headers.get('vary')}")
        print(f"    body[:200]: {body_preview}")
        return r
    except Exception as e:
        dt = (time.perf_counter() - t0) * 1000
        print(f"  ERR  {dt:6.0f}ms  {name}  {type(e).__name__}: {e}")
        return None


print("\n=== 1. UserProfile (validate JWT) ===")
probe("UserProfile", "GET", f"{API_BASE}/api/UserProfile")

print("\n=== 2. Resource-level booking list (existing approach) ===")
probe(
    "Resource 119 BookingRequests",
    "GET",
    f"{API_BASE}/api/Resources/{RID_119}/BookingRequests",
    params={
        "StartDate": "2026-04-26T00:00:00+08:00",
        "EndDate": "2026-04-30T23:59:59+08:00",
    },
)

print("\n=== 3. BookingType-level list (probe new approach) ===")
probe(
    "BookingType all bookings",
    "GET",
    f"{API_BASE}/api/BookingTypes/{BOOKING_TYPE_ID}/BookingRequests",
    params={
        "StartDate": "2026-04-26T00:00:00+08:00",
        "EndDate": "2026-04-30T23:59:59+08:00",
    },
)

print("\n=== 4. Try common quota / 'me' endpoints ===")
for ep in [
    "/api/UserProfile/Bookings",
    "/api/Bookings",
    "/api/Bookings/Mine",
    "/api/MyBookings",
    f"/api/BookingTypes/{BOOKING_TYPE_ID}/Quota",
    f"/api/BookingTypes/{BOOKING_TYPE_ID}/UserQuota",
    "/api/Quota",
]:
    probe(ep, "GET", API_BASE + ep)

print("\n=== 5. HTTP/2 support test ===")
# requests doesn't do HTTP/2; we'll test via httpx if available
try:
    import httpx

    print("  testing httpx h2 support...")
    with httpx.Client(http2=True, headers=HEADERS, timeout=10.0) as client:
        t0 = time.perf_counter()
        r = client.get(f"{API_BASE}/api/UserProfile")
        dt = (time.perf_counter() - t0) * 1000
        print(f"  {r.status_code} {dt:6.0f}ms  http_version={r.http_version}")
        # Confirm h2 multiplex works: 5 parallel GETs sharing a connection
        with httpx.Client(http2=True, headers=HEADERS, timeout=10.0) as c2:
            t0 = time.perf_counter()
            results = []
            for i in range(5):
                t1 = time.perf_counter()
                r = c2.get(f"{API_BASE}/api/UserProfile")
                results.append(((time.perf_counter() - t1) * 1000, r.status_code, r.http_version))
            print(f"  5 sequential GETs total {(time.perf_counter()-t0)*1000:.0f}ms; per-req:")
            for dt, code, ver in results:
                print(f"    {code} {dt:.0f}ms {ver}")
except ImportError:
    print("  httpx not installed; pip install 'httpx[http2]' to test")

print("\n=== 6. Connection pool warm-up effect (requests, HTTP/1.1) ===")
session = requests.Session()
adapter = requests.adapters.HTTPAdapter(pool_connections=10, pool_maxsize=10)
session.mount("https://", adapter)
session.headers.update(HEADERS)
print("  cold: 1 GET (TCP+TLS handshake)")
t0 = time.perf_counter()
session.get(f"{API_BASE}/api/UserProfile", timeout=10)
print(f"    {(time.perf_counter()-t0)*1000:.0f}ms")
print("  warm: 5 sequential GETs (reuse connection)")
for i in range(5):
    t0 = time.perf_counter()
    session.get(f"{API_BASE}/api/UserProfile", timeout=10)
    print(f"    GET#{i+1}: {(time.perf_counter()-t0)*1000:.0f}ms")
print("  parallel: 5 GETs in thread pool")
def one_get(_):
    t0 = time.perf_counter()
    session.get(f"{API_BASE}/api/UserProfile", timeout=10)
    return (time.perf_counter() - t0) * 1000
with ThreadPoolExecutor(max_workers=5) as ex:
    t0 = time.perf_counter()
    times = list(ex.map(one_get, range(5)))
    total = (time.perf_counter() - t0) * 1000
print(f"    5-thread total: {total:.0f}ms; per-req: {[f'{t:.0f}' for t in times]}")

print("\n=== 7. Server time precision (Date header vs response) ===")
for i in range(5):
    t0_local = time.time()
    r = requests.head("https://booking.cityu.edu.hk/", timeout=5)
    t1_local = time.time()
    rtt = t1_local - t0_local
    date_hdr = r.headers.get("Date")
    print(f"  RTT={rtt*1000:5.0f}ms  Date={date_hdr}")
    time.sleep(0.5)
