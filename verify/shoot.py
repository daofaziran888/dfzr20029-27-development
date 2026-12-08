from playwright.sync_api import sync_playwright
with sync_playwright() as p:
    b = p.chromium.launch(executable_path="/usr/bin/chromium",
                          args=["--no-sandbox","--disable-dev-shm-usage"])
    pg = b.new_page(viewport={"width":1360,"height":1000})
    pg.goto("http://127.0.0.1:5173/desk/diagnostic.html?case=CASE-824501107613", wait_until="domcontentloaded")
    pg.wait_for_selector('[data-testid="checklist"] li[data-status="pass"]', timeout=20000)
    pg.wait_for_timeout(2500)
    pg.screenshot(path="/workspace/verify/diagnostic-cjk.png", full_page=True)
    pg2 = b.new_page(viewport={"width":1360,"height":1000})
    pg2.goto("http://127.0.0.1:5173/desk/releases/v1.0.0/index.html", wait_until="domcontentloaded")
    pg2.wait_for_attribute('[data-testid="release-badge"]', "data-client-version", "1.0.0", timeout=20000) if hasattr(pg2,'wait_for_attribute') else pg2.wait_for_function("() => document.querySelector('[data-testid=release-badge]')?.dataset.clientVersion==='1.0.0'")
    pg2.wait_for_timeout(1500)
    pg2.screenshot(path="/workspace/verify/v1-cjk.png", full_page=True)
    b.close()
print("shots done")
