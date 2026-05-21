"""SPIKE B2: 高频 POST Cancel 速率测试（用 4-26 13-14 occurrence_id）。

策略：
- 第 1 次 POST Cancel → 204 (真取消)
- 后续 N 次 POST Cancel → 404 "already cancelled"
  → 不消耗 quota，不影响其他 booking，纯测 POST endpoint 速率上限

观察：
- 是否出现 429 / 403 / 5xx
- 服务器 504 / connection reset 行为
- 后续正常 GET 是否仍然成功
"""
import json
import time
import statistics
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections import Counter

import requests

OUT = Path(__file__).parent
sess = json.loads((OUT / "session_storage.json").read_text(encoding="utf-8"))
JWT = json.loads(sess["localStorage"]["scientia-session-authorization"])["access_token"]

API_BASE = "https://cyon-hk-v4-api-d2-01.azurewebsites.net"
OCCURRENCE_ID = "b67713ab-9a87-4f51-909e-806f2303b5b2"  # 4-26 13:00-14:00 Study Carrel - 119
ENDPOINT = f"{API_BASE}/api/BookingRequests/Cancel/{OCCURRENCE_ID}"
HEADERS = {
    "Authorization": f"Bearer {JWT}",
    "Origin": "https://booking.cityu.edu.hk",
    "Referer": "https://booking.cityu.edu.hk/",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36",
}

# 10 个独立 session 模拟并发
SESSIONS = []
for _ in range(10):
    s = requests.Session()
    adapter = requests.adapters.HTTPAdapter(pool_connections=2, pool_maxsize=2)
    s.mount("https://", adapter)
    s.headers.update(HEADERS)
    SESSIONS.append(s)


def post_cancel(idx: int) -> dict:
    s = SESSIONS[idx % len(SESSIONS)]
    t0 = time.perf_counter()
    try:
        r = s.post(ENDPOINT, timeout=15)
        return {
            "idx": idx,
            "status": r.status_code,
            "latency_ms": (time.perf_counter() - t0) * 1000,
            "body_preview": r.text[:120],
            "retry_after": r.headers.get("Retry-After"),
        }
    except Exception as e:
        return {
            "idx": idx,
            "status": 0,
            "latency_ms": (time.perf_counter() - t0) * 1000,
            "error": f"{type(e).__name__}: {e}",
        }


print("=== Step 1: First POST Cancel (real cancellation) ===")
r0 = post_cancel(0)
print(f"  {r0}")
time.sleep(1)

print("\n=== Step 2: 30Hz × 3s burst (90 POSTs) ===")
results = []
deadline = time.perf_counter() + 3.0
with ThreadPoolExecutor(max_workers=10) as ex:
    futures = []
    next_fire = time.perf_counter()
    submitted = 1  # already counted step 1
    interval = 1.0 / 30
    while time.perf_counter() < deadline:
        now = time.perf_counter()
        if now >= next_fire:
            futures.append(ex.submit(post_cancel, submitted))
            submitted += 1
            next_fire += interval
            if next_fire < now:
                next_fire = now
        else:
            time.sleep(min(0.001, next_fire - now))
    for fut in as_completed(futures, timeout=20):
        results.append(fut.result())

statuses = Counter(r["status"] for r in results)
latencies = [r["latency_ms"] for r in results]
print(f"  submitted={len(results)+1}, status={dict(statuses)}")
print(f"  latency p50={statistics.median(latencies):.0f}ms, "
      f"p90={statistics.quantiles(latencies, n=10)[8]:.0f}ms, max={max(latencies):.0f}ms")
print(f"  body samples (first 3):")
for r in results[:3]:
    print(f"    {r['status']} {r.get('body_preview', r.get('error', ''))[:100]}")

print("\n=== Step 3: 100Hz × 2s burst (200 POSTs) ===")
results2 = []
deadline = time.perf_counter() + 2.0
with ThreadPoolExecutor(max_workers=20) as ex:
    futures = []
    next_fire = time.perf_counter()
    submitted2 = 0
    interval = 1.0 / 100
    while time.perf_counter() < deadline:
        now = time.perf_counter()
        if now >= next_fire:
            futures.append(ex.submit(post_cancel, submitted2))
            submitted2 += 1
            next_fire += interval
            if next_fire < now:
                next_fire = now
        else:
            time.sleep(min(0.001, next_fire - now))
    for fut in as_completed(futures, timeout=25):
        results2.append(fut.result())

statuses2 = Counter(r["status"] for r in results2)
latencies2 = [r["latency_ms"] for r in results2]
print(f"  submitted={len(results2)}, status={dict(statuses2)}")
print(f"  latency p50={statistics.median(latencies2):.0f}ms, "
      f"p90={statistics.quantiles(latencies2, n=10)[8]:.0f}ms, max={max(latencies2):.0f}ms")
rate_limited2 = [r for r in results2 if r["status"] in (429, 403, 503)]
if rate_limited2:
    print(f"  ⚠️ rate-limit hits: {len(rate_limited2)}")
    for r in rate_limited2[:3]:
        print(f"    {r}")

print("\n=== Step 4: Post-check — account still works? ===")
time.sleep(2)
r = SESSIONS[0].get(f"{API_BASE}/api/UserProfile", timeout=10)
print(f"  GET /UserProfile: {r.status_code} body={r.text[:80]}")

# save raw
all_results = {
    "step1_first_cancel": r0,
    "step2_30hz_3s": results,
    "step3_100hz_2s": results2,
}
(OUT / "rate_limit_post_results.json").write_text(json.dumps(all_results, indent=2), encoding="utf-8")
print(f"\nraw saved to {OUT / 'rate_limit_post_results.json'}")
