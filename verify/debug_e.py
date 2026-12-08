from playwright.sync_api import sync_playwright

CK = "CASE-824501107613"
with sync_playwright() as p:
    b = p.chromium.launch(executable_path="/usr/bin/chromium",
                          args=["--no-sandbox", "--disable-dev-shm-usage"])
    pg = b.new_page(viewport={"width": 1360, "height": 900})
    pg.on("pageerror", lambda e: print("[pageerror]", e))
    pg.on("console", lambda m: print(f"[console.{m.type}]", m.text[:160]) if m.type == "error" else None)
    pg.goto("http://127.0.0.1:5173/desk/index.html", wait_until="domcontentloaded")
    pg.wait_for_function("() => window.__DESK__ && window.__DESK__.state.compatible === true", timeout=20000)
    print("badge:", pg.get_attribute('[data-testid=release-badge]', 'data-client-version'),
          pg.get_attribute('[data-testid=release-badge]', 'data-compatible'))
    pg.fill('[data-testid="case-key-input"]', CK)
    pg.click('[data-testid="btn-arbitrate"]')
    pg.wait_for_selector('[data-testid="arbitration-result"] tbody tr', timeout=10000)
    pg.wait_for_timeout(1500)
    info = pg.evaluate("""() => {
      const card = document.querySelector('[data-testid=arbitration-result]');
      return {
        exists: !!card,
        innerText: card ? card.innerText : null,
        textContentLen: card ? card.textContent.length : 0,
        rows: [...card.querySelectorAll('tbody tr')].map(tr => ({
          sign: tr.getAttribute('data-sign'),
          cells: [...tr.querySelectorAll('td')].map(td => td.innerText)
        })),
        hasJindu: card ? card.innerText.includes('受理进度') : false,
      };
    }""")
    print("has 受理进度:", info["hasJindu"])
    print("rows:", info["rows"])
    print("INNERTEXT:\n", info["innerText"])
    b.close()
