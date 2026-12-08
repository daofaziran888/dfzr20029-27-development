import re, time, sys
from pathlib import Path
from playwright.sync_api import sync_playwright

FRONT = "http://127.0.0.1:5173"
V1_CLIENT = Path("/workspace/frontend/public/desk/releases/v1.0.0/client.js").read_bytes()

with sync_playwright() as p:
    b = p.chromium.launch(executable_path="/usr/bin/chromium",
                          args=["--no-sandbox", "--disable-dev-shm-usage"])
    ctx = b.new_context(viewport={"width": 1360, "height": 900})
    pg = ctx.new_page()
    pg.on("console", lambda m: print(f"[console.{m.type}] {m.text[:200]}") if m.type in ("error","warning") else None)
    pg.on("pageerror", lambda e: print(f"[pageerror] {e}"))
    reqs = []
    pg.on("request", lambda r: reqs.append((r.method, r.url)))
    pg.route(re.compile(r"^https?://[^/]+/desk/client\.js(\?.*)?$"),
             lambda route: (time.sleep(0.8), route.fulfill(status=200,
                content_type="text/javascript; charset=utf-8", body=V1_CLIENT)))
    pg.goto(FRONT + "/desk/index.html", wait_until="domcontentloaded")
    pg.wait_for_selector('[data-testid="mismatch-gate"]', timeout=25000)
    time.sleep(3)  # 等 start() 尾部挂载 __DESK__
    print("blocked:", pg.evaluate("() => window.__DESK__?.state?.blocked"))
    print("sid:", pg.get_attribute('[data-testid=release-badge]', 'data-session-id'))
    print("pin before:", pg.evaluate("() => sessionStorage.getItem('desk.pin')"))
    pg.unroute_all()
    pg.click('[data-testid="load-matched"]')
    print("clicked load-matched, waiting...")
    try:
        pg.wait_for_load_state("domcontentloaded", timeout=10000)
    except Exception as e:
        print("loadstate err", e)
    time.sleep(6)
    print("url after:", pg.url)
    print("pin after:", pg.evaluate("() => sessionStorage.getItem('desk.pin')"))
    print("badge attr client:", pg.get_attribute('[data-testid=release-badge]', 'data-client-version'))
    print("badge text:", pg.locator('#release-badge-text').inner_text()[:160])
    print("boot banner hidden:", pg.evaluate("() => document.getElementById('boot-banner')?.hidden"))
    print("boot banner text:", pg.evaluate("() => document.getElementById('boot-banner')?.textContent?.slice(0,200)"))
    print("boot error hidden:", pg.evaluate("() => document.getElementById('boot-error')?.hidden"))
    print("boot error text:", pg.evaluate("() => document.getElementById('boot-error')?.textContent?.slice(0,300)"))
    print("retry wrap hidden:", pg.evaluate("() => document.getElementById('boot-retry-wrap')?.hidden"))
    print("__DESK__:", pg.evaluate("() => !!window.__DESK__"))
    print("label options:", pg.evaluate("() => document.querySelectorAll('#label option').length"))
    print("--- module-ish requests after reload ---")
    for m, u in reqs[-25:]:
        if "/desk/" in u or "/api/desk" in u:
            print(m, u[:140])
    pg.screenshot(path="/workspace/verify/debug-c.png", full_page=True)
    b.close()
