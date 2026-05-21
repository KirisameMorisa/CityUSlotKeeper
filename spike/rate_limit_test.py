"""SPIKE: 探测 server 对高频请求的容忍度。

策略：用安全的 GET（不创建/修改任何东西）模拟 burst polling。
- Phase 1: 100Hz GET /api/UserProfile 持续 5 秒（500 reqs，10 个并发连接）
- Phase 2: 200Hz 持续 3 秒（600 reqs）
- Phase 3: 全力 5 秒（无节流，看能跑多快）

观察：
- 是否出现 429 / 403 / 5xx
- 响应延迟分布
- 连接是否被强制关闭
- 后续正常 GET 是否仍然成功（确认账号没被拉黑）
"""
import json
import time
import threading
import statistics
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections import Counter

import requests

OUT = Path(__file__).parent
sess_data = json.loads((OUT / "session_storage.json").read_text(encoding="utf-8"))
auth_blob = json.loads(sess_data["localStorage"]["scientia-session-authorization"])
JWT = auth_blob["access_token"]

API_BASE = "https://cyon-hk-v4-api-d2-01.azurewebsites.net"
ENDPOINT = f"{API_BASE}/api/UserProfile"
HEADERS = {
    "Authorization": f"Bearer {JWT}",
    "Origin": "https://booking.cityu.edu.hk",
    "Referer": "https://booking.cityu.edu.hk/",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36",
}

# 10 个独立 session 模拟 10 个并发连接
SESSIONS = []
for _ in range(10):
    s = requests.Session()
    adapter = requests.adapters.HTTPAdapter(pool_connections=2, pool_maxsize=2)
    s.mount("https://", adapter)
    s.headers.update(HEADERS)
    SESSIONS.append(s)


def fire_one(idx: int) -> dict:
    s = SESSIONS[idx % len(SESSIONS)]
    t0 = time.perf_counter()
    try:
        r = s.get(ENDPOINT, timeout=10)
        return {
            "idx": idx,
            "status": r.status_code,
            "latency_ms": (time.perf_counter() - t0) * 1000,
            "body_len": len(r.content),
            "ratelimit_hdr": r.headers.get("X-RateLimit-Remaining") or r.headers.get("Retry-After"),
        }
    except Exception as e:
        return {
            "idx": idx,
            "status": 0,
            "latency_ms": (time.perf_counter() - t0) * 1000,
            "error": f"{type(e).__name__}: {e}",
        }


def warmup():
    print("warmup: 10 parallel GETs to establish TLS sessions")
    with ThreadPoolExecutor(max_workers=10) as ex:
        results = list(ex.map(fire_one, range(10)))
    statuses = Counter(r["status"] for r in results)
    print(f"  results: {dict(statuses)}")


def phase(name: str, target_hz: int, duration_s: float, max_workers: int):
    print(f"\n=== {name}: target {target_hz}Hz for {duration_s}s, {max_workers} workers ===")
    interval = 1.0 / target_hz if target_hz > 0 else 0
    deadline = time.perf_counter() + duration_s
    results = []
    submitted = [0]
    lock = threading.Lock()

    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futures = []
        next_fire = time.perf_counter()
        while time.perf_counter() < deadline:
            now = time.perf_counter()
            if now >= next_fire:
                with lock:
                    idx = submitted[0]
                    submitted[0] += 1
                fut = ex.submit(fire_one, idx)
                futures.append(fut)
                if interval > 0:
                    next_fire += interval
                    if next_fire < now:  # 落后了，对齐到现在
                        next_fire = now
            else:
                time.sleep(min(0.001, next_fire - now))

        # 等所有 futures 完成
        wait_start = time.perf_counter()
        for fut in as_completed(futures, timeout=15):
            results.append(fut.result())
        wait_dt = time.perf_counter() - wait_start

    statuses = Counter(r["status"] for r in results)
    latencies = [r["latency_ms"] for r in results if r["status"] == 200]
    errors = [r for r in results if r["status"] != 200]

    print(f"  submitted: {submitted[0]}, completed: {len(results)}, wait_after: {wait_dt:.1f}s")
    print(f"  status counts: {dict(statuses)}")
    if latencies:
        print(f"  200-latency ms: p50={statistics.median(latencies):.0f}, "
              f"p90={statistics.quantiles(latencies, n=10)[8]:.0f}, "
              f"max={max(latencies):.0f}")
    rate_limited = [r for r in results if r["status"] in (429, 403, 503)]
    if rate_limited:
        print(f"  ⚠️ rate-limit hits: {len(rate_limited)}")
        for r in rate_limited[:3]:
            print(f"    {r}")
    if errors and not rate_limited:
        print(f"  errors (first 3): {errors[:3]}")
    return results


def post_check():
    print("\n=== Post-check: account still works? ===")
    time.sleep(2)
    r = SESSIONS[0].get(ENDPOINT, timeout=10)
    print(f"  status={r.status_code}, body_starts={r.text[:80]}")


if __name__ == "__main__":
    warmup()
    p1 = phase("Phase 1: gentle 100Hz×5s", 100, 5.0, max_workers=10)
    time.sleep(2)
    p2 = phase("Phase 2: aggressive 200Hz×3s", 200, 3.0, max_workers=20)
    time.sleep(2)
    p3 = phase("Phase 3: max-throughput 5s", 0, 5.0, max_workers=20)
    post_check()

    # save raw
    all_results = {"phase1": p1, "phase2": p2, "phase3": p3}
    (OUT / "rate_limit_results.json").write_text(json.dumps(all_results, indent=2), encoding="utf-8")
    print(f"\nraw saved to {OUT / 'rate_limit_results.json'}")
