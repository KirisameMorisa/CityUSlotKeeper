"""SPIKE: 录一次完整登录的 HTTP 请求序列，导出为 HAR。

目的：分析能否用纯 requests 复现登录（绕过 Playwright + Chromium）。

输出：
- spike/login.har —— 完整 HTTP 请求/响应（含 headers、cookies、bodies）
- spike/login_requests.jsonl —— 关键请求摘要（method/url/status/重定向链）
"""
import json
import sys
from pathlib import Path

import keyring
from playwright.sync_api import sync_playwright

OUT_DIR = Path(__file__).parent
HAR_PATH = OUT_DIR / "login.har"
SUMMARY_PATH = OUT_DIR / "login_requests.jsonl"


def main():
    eid = keyring.get_password("cityu-booking", "eid")
    pwd = keyring.get_password("cityu-booking", "password")
    if not eid or not pwd:
        sys.exit("no credentials in keyring")

    summaries = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(record_har_path=str(HAR_PATH), record_har_content="embed")
        page = context.new_page()

        def on_response(response):
            try:
                summaries.append({
                    "method": response.request.method,
                    "url": response.url,
                    "status": response.status,
                    "redirected_from": response.request.redirected_from.url if response.request.redirected_from else None,
                    "is_doc": response.request.resource_type == "document",
                    "set_cookie_count": len(response.headers_array() if False else []),
                    "content_type": response.headers.get("content-type", ""),
                })
            except Exception as e:
                summaries.append({"error": str(e), "url": response.url})

        page.on("response", on_response)

        print("[1/8] goto booking.cityu.edu.hk")
        page.goto("https://booking.cityu.edu.hk", wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(2000)
        print(f"    URL after goto: {page.url}")
        (OUT_DIR / "page1_landing.html").write_text(page.content(), encoding="utf-8")

        print("[2/8] click landing Log in button(s)")
        # Page may have a disclaimer "Log in" button first then real "Log in"
        for attempt in range(3):
            try:
                btns = page.locator("button:has-text('Log in')")
                count = btns.count()
                print(f"    attempt {attempt}: found {count} 'Log in' buttons, url={page.url}")
                if count == 0:
                    break
                btns.first.click(timeout=5000)
                page.wait_for_timeout(2500)
                if "auth.cityu.edu.hk" in page.url or "scientia.com" in page.url:
                    print(f"    redirected to SSO: {page.url}")
                    break
            except Exception as e:
                print(f"    click attempt {attempt} failed: {type(e).__name__}")
                break

        # Dump whatever page we landed on
        (OUT_DIR / "page2_eid_form.html").write_text(page.content(), encoding="utf-8")
        all_inputs = page.evaluate("""
            () => Array.from(document.querySelectorAll('input,button')).map(e => ({
                tag: e.tagName, type: e.type, name: e.name, id: e.id,
                placeholder: e.placeholder, value_len: (e.value || '').length,
                outer: e.outerHTML.slice(0, 200)
            }))
        """)
        print(f"    found {len(all_inputs)} inputs/buttons:")
        for el in all_inputs:
            print(f"      {el}")

        print("[3/8] try fill EID via discovered selector")
        # Try multiple plausible selectors based on the screenshot
        eid_selectors = [
            "input[name='identifier']",
            "input[name='username']",
            "input[name='loginfmt']",
            "input[type='text']:visible",
            "input:visible:not([type=hidden])",
        ]
        eid_filled = False
        for sel in eid_selectors:
            try:
                el = page.locator(sel).first
                if el.count() > 0:
                    el.fill(eid, timeout=3000)
                    print(f"    EID filled via {sel!r}")
                    eid_filled = True
                    break
            except Exception:
                continue
        if not eid_filled:
            sys.exit("could not find EID input — check page2_eid_form.html")

        print("[4/8] click 下一步 / Next")
        page.locator(
            "button:has-text('下一步'), button:has-text('Next'), input[type='submit'], button[type='submit']"
        ).first.click()
        page.wait_for_timeout(3000)
        print(f"    URL after EID submit: {page.url}")
        (OUT_DIR / "page3_password_form.html").write_text(page.content(), encoding="utf-8")

        print("[5/8] fill password")
        pwd_selectors = [
            "input[type='password']",
            "input[name='credentials.passcode']",
            "input[name='password']",
        ]
        pwd_filled = False
        for sel in pwd_selectors:
            try:
                el = page.locator(sel).first
                if el.count() > 0:
                    el.fill(pwd, timeout=3000)
                    print(f"    password filled via {sel!r}")
                    pwd_filled = True
                    break
            except Exception:
                continue
        if not pwd_filled:
            sys.exit("could not find password input")

        print("[6/8] click 验证 / Verify")
        page.locator(
            "button:has-text('验证'), button:has-text('Verify'), button:has-text('Sign in'), input[type='submit'], button[type='submit']"
        ).first.click()

        print("[7/8] wait for booking app load")
        try:
            page.wait_for_selector("a[href='/app/booking-types']", timeout=60000)
        except Exception as e:
            print(f"    !!! login may have failed: {e}")
            (OUT_DIR / "page4_post_login.html").write_text(page.content(), encoding="utf-8")
            print(f"    URL: {page.url}")

        # 抓取 localStorage / sessionStorage（JWT 通常在这里）
        ls_dump = page.evaluate("""
            () => {
                const out = {};
                for (let i = 0; i < localStorage.length; i++) {
                    const k = localStorage.key(i);
                    out[k] = localStorage.getItem(k);
                }
                return out;
            }
        """)
        cookies = context.cookies()

        context.close()
        browser.close()

    SUMMARY_PATH.write_text("\n".join(json.dumps(s) for s in summaries), encoding="utf-8")

    # localStorage + cookies dump
    (OUT_DIR / "session_storage.json").write_text(
        json.dumps({"localStorage": ls_dump, "cookies": cookies}, indent=2),
        encoding="utf-8",
    )

    # 简要统计：列出文档类响应（可能涉及登录的关键步骤）
    doc_responses = [s for s in summaries if s.get("is_doc")]
    print(f"\n=== captured {len(summaries)} responses, {len(doc_responses)} document responses ===")
    for s in doc_responses:
        print(f"  {s['status']:>3} {s['method']:>4} {s['url']}")

    # 找 JWT
    print("\n=== localStorage keys ===")
    for k in ls_dump:
        v = ls_dump[k]
        preview = v[:60] if isinstance(v, str) else str(v)[:60]
        print(f"  {k!r}: {preview}...")

    print(f"\nHAR saved: {HAR_PATH}")
    print(f"Summary saved: {SUMMARY_PATH}")


if __name__ == "__main__":
    main()
