#!/usr/bin/env python3
"""独立研判台「可验证版本发布契约」全场景 E2E（镜像任务书的验收叙事）。

用 /opt/fe29-browser/bin/python 运行：
    /opt/fe29-browser/bin/python /workspace/verify/e2e_desk_contract.py

覆盖：
A. 契约清单 / 同地址字节身份（文件名相同 ≠ 资源相同）
B. 旧版 v1 标签页完成预测 + 签回（保留标签页）
C. 新版页面 + 缓存旧客户端迟到响应 → 不兼容被拦截、无静默混用 → 锁定匹配版本恢复
D. 新版 v2.1.0 完成同一案件的预测 + 签回（入口 2.0.0 / 客户端 2.1.0 兼容）
E. 页面仲裁唯一名额：v1 凭受理进度胜出，v2 登记待接续；按签回号+请求字段核对义务
F. 旧会话重试签回不重复提交标签（幂等重放同一签回号）
G. 新版复核请求中断 → 重试条 → 同键重试成功，不产生重复凭证
H. 独立诊断页按会话/案件渲染
I. 后端回滚到 v1：同一书签地址字节切回 v1，:8000 书签页可完整预测签回；按会话查实际版本
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

FRONT = "http://127.0.0.1:5173"
BACK = "http://127.0.0.1:8000"
DESK_DIR = Path("/workspace/frontend/public/desk")
CHROMIUM = "/usr/bin/chromium"

T_COMMON = "登录页面收不到验证码，多次反馈仍然没有解决，客服处理缓慢态度差"
T_RETRY = "企业参加行业展会展示最新解决方案，欢迎客户现场交流"
T_ROLLBACK = "回滚后沿用旧书签的一条反馈：页面仍然可以预测和签回"

checks: list[tuple[str, bool, str]] = []
page_errors: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    checks.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def _request(method: str, path: str, base: str, payload, headers):
    url = base + path
    data = None
    hdrs = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, e.read()


def http(method: str, path: str, base: str = BACK, payload=None, headers=None):
    """JSON 调用：返回 (status, parsed_json)。"""
    st, _hdrs, body = _request(method, path, base, payload, headers)
    try:
        return st, json.loads(body.decode("utf-8"))
    except Exception:
        return st, body.decode("utf-8", "replace")


def http_fetch(method: str, path: str, base: str = BACK, payload=None):
    """原始资源调用：返回 (status, 小写响应头 dict, bytes)。"""
    return _request(method, path, base, payload, None)


def sha256_file(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def wait_text(page, selector: str, needle: str, timeout: int = 20000) -> str:
    deadline = time.time() + timeout / 1000
    last = ""
    while time.time() < deadline:
        try:
            last = page.locator(selector).first.text_content(timeout=1000) or ""
        except Exception:
            last = ""
        if needle in last:
            return last
        time.sleep(0.25)
    raise AssertionError(f"等待 {selector} 文本包含 {needle!r} 超时，最后文本：{last[:200]}")


def wait_attr(page, selector: str, attr: str, expected: str, timeout: int = 20000):
    deadline = time.time() + timeout / 1000
    last = None
    while time.time() < deadline:
        try:
            last = page.get_attribute(selector, attr)
        except Exception:
            last = None
        if last == expected:
            return last
        time.sleep(0.25)
    raise AssertionError(f"等待 {selector}@{attr}={expected!r} 超时，最后={last!r}")


def main() -> int:
    # ---------------- A. 契约与字节身份 ----------------
    st, contract = http("GET", "/api/desk/contract")
    check("A1 契约清单可获取", st == 200 and contract.get("contract") == "desk-release-contract/v1")
    versions = [r["version"] for r in contract["releases"]]
    check("A2 包含 v1.0.0/v2.0.0/v2.1.0 三个发布", versions == ["1.0.0", "2.0.0", "2.1.0"], str(versions))
    matrix = contract["matrix"]
    bad_mix = next((m for m in matrix if m["entry"] == "2.0.0" and m["client"] == "1.0.0"), None)
    good_patch = next((m for m in matrix if m["entry"] == "2.0.0" and m["client"] == "2.1.0"), None)
    check("A3 矩阵声明 新入口+旧客户端 不兼容", bad_mix and bad_mix["compatible"] is False)
    check("A4 矩阵声明 入口2.0.0+客户端2.1.0 兼容（仅依赖补丁）", good_patch and good_patch["compatible"] is True)

    st, h_stable, stable_client_bytes = http_fetch("GET", "/desk/client.js")
    d_stable = hashlib.sha256(stable_client_bytes).hexdigest()
    check("A5 稳定地址 /desk/client.js 响应头标注激活发布 2.1.0",
          st == 200 and h_stable.get("x-desk-release") == "2.1.0"
          and h_stable.get("x-desk-module-version") == "2.1.0",
          f"{h_stable.get('x-desk-release')}/{h_stable.get('x-desk-module-version')}")
    d_v1_client = sha256_file(DESK_DIR / "releases/v1.0.0/client.js")
    d_v21_client = sha256_file(DESK_DIR / "releases/v2.1.0/client.js")
    check("A6 稳定地址当前字节 == v2.1.0 制品摘要", d_stable == d_v21_client)
    check("A7 同文件名 /desk/client.js 的 v1 与 v2.1 字节摘要不同", d_v1_client != d_v21_client)
    st, h_v1, v1_bytes = http_fetch("GET", "/desk/releases/v1.0.0/client.js")
    check("A8 版本化不可变副本带 immutable 与 v1 头",
          st == 200 and h_v1.get("x-desk-release") == "1.0.0"
          and "immutable" in h_v1.get("cache-control", "")
          and hashlib.sha256(v1_bytes).hexdigest() == d_v1_client)
    st, ident = http("GET", "/api/desk/resource-identity?url=/desk/main.js")
    check("A9 资源身份接口区分发布版本与模块版本（发布2.1.0/入口2.0.0）",
          st == 200 and ident["release_version"] == "2.1.0" and ident["module_version"] == "2.0.0",
          json.dumps(ident, ensure_ascii=False)[:200])

    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=CHROMIUM,
                                    args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"])
        context = browser.new_context(viewport={"width": 1360, "height": 900})
        context.on("page", lambda pg: pg.on("pageerror", lambda err: page_errors.append(f"[pageerror] {err}")))

        # ---------------- B. 旧版 v1 标签页 ----------------
        page_old = context.new_page()
        page_old.on("pageerror", lambda err: page_errors.append(f"[old pageerror] {err}"))
        page_old.goto(FRONT + "/desk/releases/v1.0.0/index.html", wait_until="domcontentloaded")
        wait_attr(page_old, '[data-testid="release-badge"]', "data-client-version", "1.0.0")
        page_old.wait_for_function("() => document.querySelectorAll('#label option').length >= 4", timeout=15000)
        sid1 = page_old.get_attribute('[data-testid="release-badge"]', "data-session-id")
        check("B1 旧版页面徽章与会话标识", bool(sid1), sid1 or "")

        page_old.fill("#message", T_COMMON)
        page_old.click('#form button[type="submit"]')
        wait_text(page_old, "#status", "预测已保存")
        page_old.wait_for_selector("#result:not([hidden])", timeout=10000)
        page_old.select_option("#label", label="负面")
        page_old.click('#review button[type="submit"]')
        page_old.wait_for_function(
            "() => document.querySelector('#last-signback')?.dataset.signNo?.startsWith('SB-')",
            timeout=15000)
        c1 = page_old.get_attribute('[data-testid="last-signback"]', "data-sign-no")
        ck = page_old.get_attribute('[data-testid="last-signback"]', "data-case-key")
        check("B2 v1 完成预测与签回，取得签回号", bool(re.fullmatch(r"SB-\d{8}-\d{4}", c1 or "")), f"{c1} / {ck}")

        st, creds = http("GET", f"/api/desk/credentials?case_key={ck}")
        c1_cred = next((c for c in creds["items"] if c["sign_no"] == c1), None)
        check("B3 v1 凭证登记为 1.0.0/accepted/旧字典可映射，且记录实际请求字段",
              c1_cred and c1_cred["release_version"] == "1.0.0"
              and c1_cred["client_version"] == "1.0.0"
              and c1_cred["progress"] == "accepted"
              and c1_cred["dict_compat"] == "mapped"
              and "label" in c1_cred["request_fields_list"],
              json.dumps(c1_cred, ensure_ascii=False)[:300] if c1_cred else "missing")
        check("B4 旧标签页保持打开（对象仍在）", not page_old.is_closed())

        # ---------------- C. 新版页面 + 缓存旧客户端迟到 ----------------
        page_new = context.new_page()
        page_new.on("pageerror", lambda err: page_errors.append(f"[new pageerror] {err}"))
        predict_calls: list[str] = []
        page_new.on("request", lambda req: predict_calls.append(req.url) if "/api/desk/predict" in req.url else None)

        v1_client_bytes = (DESK_DIR / "releases/v1.0.0/client.js").read_bytes()
        stale_route = re.compile(r"^https?://[^/]+/desk/client\.js(\?.*)?$")

        def fulfill_stale(route):
            time.sleep(1.2)  # 让旧客户端依赖响应迟到
            route.fulfill(status=200, content_type="text/javascript; charset=utf-8", body=v1_client_bytes)

        page_new.route(stale_route, fulfill_stale)
        page_new.goto(FRONT + "/desk/index.html", wait_until="domcontentloaded")
        page_new.wait_for_selector('[data-testid="mismatch-gate"]', timeout=25000)
        page_new.wait_for_function(
            "() => window.__DESK__ && window.__DESK__.state.blocked === true", timeout=15000)
        blocked = page_new.evaluate("() => window.__DESK__.state.blocked")
        cv = page_new.get_attribute('[data-testid="release-badge"]', "data-client-version")
        badge_cls = page_new.get_attribute('[data-testid="release-badge"]', "class") or ""
        check("C1 迟到/缓存的旧 client 与新入口组合被识别为不兼容并显示闸门",
              blocked is True and cv == "1.0.0" and "bad" in badge_cls, f"blocked={blocked} client={cv}")
        time.sleep(0.5)
        check("C2 混用拦截期间没有发出任何契约预测请求",
              all("/api/desk/predict" not in u for u in predict_calls), str(predict_calls))

        page_new.fill("#message", "混用拦截测试文本至少两个字")
        page_new.click('#form button[type="submit"]')
        wait_text(page_new, "#status", "不兼容")
        time.sleep(0.5)
        check("C3 拦截状态下点击预测不会提交", len([u for u in predict_calls if "/api/desk/predict" in u]) == 0)

        sid2 = page_new.get_attribute('[data-testid="release-badge"]', "data-session-id")
        st, diag_mix = http("GET", f"/api/desk/diagnostic?session_id={sid2}")
        has_mismatch_event = any(e["type"] == "resource_mismatch" for e in diag_mix["events"])
        check("C4 不兼容事件进入诊断/审计记录（可按会话追查）", has_mismatch_event)

        # 解除缓存拦截，走「锁定匹配版本」恢复（同一会话钉选）
        page_new.unroute_all()
        page_new.click('[data-testid="load-matched"]')
        page_new.wait_for_load_state("domcontentloaded")
        wait_attr(page_new, '[data-testid="release-badge"]', "data-client-version", "2.1.0", timeout=25000)
        wait_attr(page_new, '[data-testid="release-badge"]', "data-compatible", "true", timeout=10000)
        page_new.wait_for_function("() => window.__DESK__ && window.__DESK__.state.compatible === true", timeout=15000)
        sid2_after = page_new.get_attribute('[data-testid="release-badge"]', "data-session-id")
        check("C5 锁定版本化 matched 集合后恢复为 入口2.0.0+客户端2.1.0 兼容组合",
              sid2_after == sid2, f"sid before={sid2} after={sid2_after}")
        page_new.wait_for_function("() => document.querySelectorAll('#label option').length >= 4", timeout=15000)

        # ---------------- D. 新版完成同一案件的预测与签回 ----------------
        page_new.fill("#message", T_COMMON)
        page_new.click('#form button[type="submit"]')
        wait_text(page_new, "#status", "预测已保存（发布 2.1.0")
        page_new.wait_for_selector("#result:not([hidden])", timeout=10000)
        page_new.select_option("#label", label="负面")
        page_new.click('#review button[type="submit"]')
        page_new.wait_for_function(
            "() => document.querySelector('#last-signback')?.dataset.signNo?.startsWith('SB-')", timeout=15000)
        c2 = page_new.get_attribute('[data-testid="last-signback"]', "data-sign-no")
        ck2 = page_new.get_attribute('[data-testid="last-signback"]', "data-case-key")
        check("D1 v2.1.0 完成预测与签回并取得签回号", bool(re.fullmatch(r"SB-\d{8}-\d{4}", c2 or "")), c2)
        check("D2 两版针对同一恢复文本 → 同一案件", ck2 == ck, f"{ck2} vs {ck}")

        st, creds2 = http("GET", f"/api/desk/credentials?case_key={ck}")
        c2_cred = next((c for c in creds2["items"] if c["sign_no"] == c2), None)
        check("D3 v2 凭证记录 发布2.1.0/入口2.0.0/客户端2.1.0/当前字典",
              c2_cred and c2_cred["release_version"] == "2.1.0"
              and c2_cred["entry_version"] == "2.0.0" and c2_cred["client_version"] == "2.1.0"
              and c2_cred["dict_compat"] == "current",
              json.dumps(c2_cred, ensure_ascii=False)[:300] if c2_cred else "missing")

        st, dl = http("GET", f"/api/desk/downloads?session_id={sid2}")
        recs = dl["items"]
        client_versions = {r.get("client_version") for r in recs if r.get("role") == "client"}
        check("D4 下载记录能分清所选版本（含被拦截的1.0.0与实际采用的2.1.0）",
              "2.1.0" in client_versions and "1.0.0" in client_versions, str(sorted(v for v in client_versions if v)))
        check("D5 下载记录含 sha256 摘要或摘要核对记录",
              any(r.get("sha256") for r in recs), f"{len(recs)} records")
        st, diag2 = http("GET", f"/api/desk/diagnostic?session_id={sid2}")
        usage_check = next(i for i in diag2["checklist"] if i["id"] == "prediction_dependency_recorded")
        check("D6 诊断清单记录本次预测实际采用的依赖", usage_check["status"] == "pass" and "客户端 2.1.0" in usage_check["detail"],
              usage_check["detail"][:160])

        # ---------------- E. 页面仲裁 + 唯一名额 + 待接续 + 核对 ----------------
        case_input = page_new.locator('[data-testid="case-key-input"]')
        if case_input.input_value() != ck:
            case_input.fill(ck)
        page_new.click('[data-testid="btn-arbitrate"]')
        page_new.wait_for_selector('[data-testid="arbitration-result"] tbody tr', timeout=10000)
        page_new.wait_for_function(
            f"() => {{ const t = document.querySelector('[data-testid=arbitration-result]')?.innerText || '';"
            f" return t.includes('{c1}') && t.includes('{c2}') && t.includes('受理进度'); }}",
            timeout=10000)
        arb_text = page_new.locator('[data-testid="arbitration-result"]').inner_text()
        winner_row = page_new.locator('[data-testid="arbitration-result"] tbody tr').first
        winner_sign = winner_row.get_attribute("data-sign")
        e1_clauses = {
            "winner_is_c1": winner_sign == c1,
            "card_has_c1": c1 in arb_text,
            "card_has_c2": c2 in arb_text,
            "shows_progress_rule": "受理进度" in arb_text,
        }
        check("E1 页面先判定名额归属（排序第一为受理进度更高的 v1 凭证）",
              all(e1_clauses.values()),
              f"winner={winner_sign} c1={c1} clauses={e1_clauses}")
        page_new.click('[data-testid="btn-resolve"]')
        page_new.wait_for_selector('[data-testid="settlement-result"]', timeout=10000)
        settle_text = page_new.locator('[data-testid="settlement-result"]').inner_text()
        check("E2 执行仲裁后本案由 v1 签回号结清（唯一名额只交付一次）", c1 in settle_text, settle_text[:160])
        page_new.wait_for_selector('[data-testid="pending-card"]', timeout=10000)
        pending_cards = page_new.locator('[data-testid="pending-card"]')
        n_pending = pending_cards.count()
        pending_sign = pending_cards.first.get_attribute("data-sign-no") if n_pending else None
        check("E3 另一份 v2 凭证登记为待接续且仍可查", n_pending == 1 and pending_sign == c2,
              f"n={n_pending} sign={pending_sign}")

        st, case_api = http("GET", f"/api/desk/cases/{ck}")
        check("E4 后端案件状态：consumed 且获胜者恰为 C1",
              case_api["slot_status"] == "consumed" and case_api["winner_sign_no"] == c1
              and len(case_api["credentials"]) == 2,
              f"{case_api.get('slot_status')} {case_api.get('winner_sign_no')}")
        st, pend_api = http("GET", f"/api/desk/pending?case_key={ck}")
        check("E5 待接续注册表恰有 C2 一条", pend_api["total"] == 1 and pend_api["items"][0]["sign_no"] == c2)

        page_new.locator('[data-testid="pending-card"] [data-testid="btn-reconcile"]').click()
        wait_text(page_new, "#status", "剩余义务")
        st, rec = http("POST", "/api/desk/reconcile", payload={"sign_no": c2})
        open_codes = [o["code"] for o in rec["obligations"] if o["status"] == "open"]
        check("E6 凭签回号与实际请求字段核对剩余义务（v2 仅余名额接续项）",
              rec["remaining_count"] == 1 and open_codes == ["continuation_slot"]
              and "label" in rec["actual_request_fields"],
              json.dumps(rec, ensure_ascii=False)[:300])

        # ---------------- F. 旧会话重试：不重复提交标签 ----------------
        page_old.select_option("#label", label="负面")
        page_old.click('#review button[type="submit"]')
        wait_text(page_old, "#status", "沿用原签回号", timeout=15000)
        st, creds_after = http("GET", f"/api/desk/credentials?case_key={ck}")
        signs = [c["sign_no"] for c in creds_after["items"]]
        check("F1 旧会话重试命中幂等：案件仍只有 C1/C2 两份凭证、C1 不变",
              sorted(signs) == sorted([c1, c2]) and len(signs) == 2, str(signs))

        # ---------------- G. v2 复核中断 → 重试条 → 同键重试 ----------------
        page_new.fill("#message", T_RETRY)
        page_new.click('#form button[type="submit"]')
        wait_text(page_new, "#status", "预测已保存")
        page_new.wait_for_selector("#result:not([hidden])", timeout=10000)
        page_new.select_option("#label", label="中性")
        page_new.route(re.compile(r".*/api/desk/review$"), lambda r: r.abort())
        page_new.click('#review button[type="submit"]')
        page_new.wait_for_selector("#retry-bar:not([hidden])", timeout=15000)
        check("G1 复核请求中断后出现同版重试条", page_new.locator("#retry-bar").is_visible())
        page_new.unroute_all()
        page_new.click('[data-testid="retry-action"]')
        # 重试成功后 #last-signback 会从 D 阶段残留的 C2 更新为新签回号 C3
        page_new.wait_for_function(
            f"() => {{ const s = document.querySelector('#last-signback')?.dataset.signNo;"
            f" return !!s && s.startsWith('SB-') && s !== '{c2}'; }}",
            timeout=20000)
        c3 = page_new.get_attribute('[data-testid="last-signback"]', "data-sign-no")
        ck3 = page_new.get_attribute('[data-testid="last-signback"]', "data-case-key")
        check("G2 重试后取得新签回号 C3", bool(re.fullmatch(r"SB-\d{8}-\d{4}", c3 or "")) and c3 not in (c1, c2), c3)
        st, creds3 = http("GET", f"/api/desk/credentials?case_key={ck3}")
        check("G3 中断重试未产生重复凭证（新案件仅 1 份签回）",
              creds3["total"] == 1 and creds3["items"][0]["sign_no"] == c3,
              str([c["sign_no"] for c in creds3["items"]]))

        # ---------------- H. 独立诊断页 ----------------
        page_diag = context.new_page()
        page_diag.goto(FRONT + f"/desk/diagnostic.html?sid={sid2}&case={ck}", wait_until="domcontentloaded")
        page_diag.wait_for_selector('[data-testid="checklist"] li[data-status="pass"]', timeout=15000)
        page_diag.wait_for_selector('[data-testid="credential-card"]', timeout=15000)
        diag_cred_count = page_diag.locator('[data-testid="credential-card"]').count()
        sid_row = page_diag.locator('#sessions-table tbody tr[data-sid]', has_text=sid2).count()
        check("H1 诊断页按会话渲染清单/凭证/会话实际版本行",
              diag_cred_count >= 2 and sid_row >= 1, f"cred_cards={diag_cred_count}")
        diag_check = page_diag.locator('[data-testid="check-prediction_dependency_recorded"]')
        check("H2 诊断页含「预测依赖已记录」检查项", diag_check.count() == 1 and "pass" in (diag_check.get_attribute("data-status") or ""))
        page_diag.screenshot(path="/workspace/verify/diagnostic-page.png", full_page=True)

        # ---------------- I. 回滚到 v1（后端同源书签） ----------------
        st, act = http("POST", "/api/desk/admin/activate", payload={"version": "1.0.0"})
        check("I1 发布切换/回滚接口激活 1.0.0", st == 200 and act["active_version"] == "1.0.0")
        st, h_rb_client, rb_client_bytes = http_fetch("GET", "/desk/client.js", base=BACK)
        _st2, h_rb_main, rb_main_bytes = http_fetch("GET", "/desk/main.js", base=BACK)
        check("I2 回滚后同一书签地址 /desk/client.js 字节切回 v1 且头标注 1.0.0",
              h_rb_client.get("x-desk-release") == "1.0.0"
              and hashlib.sha256(rb_client_bytes).hexdigest() == d_v1_client,
              f"{h_rb_client.get('x-desk-release')}")
        check("I3 回滚后 /desk/main.js 为入口 1.0.0 字节",
              h_rb_main.get("x-desk-release") == "1.0.0"
              and h_rb_main.get("x-desk-module-version") == "1.0.0"
              and hashlib.sha256(rb_main_bytes).hexdigest() == sha256_file(DESK_DIR / "releases/v1.0.0/main.js"))
        check("I4 回滚前后同地址字节确实变动（不能凭文件名判同资源）",
              hashlib.sha256(rb_client_bytes).hexdigest() != d_stable)

        page_rb = context.new_page()
        page_rb.on("pageerror", lambda err: page_errors.append(f"[rollback pageerror] {err}"))
        page_rb.goto(BACK + "/desk/", wait_until="domcontentloaded")
        wait_attr(page_rb, '[data-testid="release-badge"]', "data-client-version", "1.0.0", timeout=20000)
        page_rb.wait_for_function("() => document.querySelectorAll('#label option').length >= 4", timeout=15000)
        sid3 = page_rb.get_attribute('[data-testid="release-badge"]', "data-session-id")
        check("I5 回滚后沿用书签 http://127.0.0.1:8000/desk/ 打开的是 v1 研判台", bool(sid3), sid3 or "")
        # 回滚书签页完整走一次预测 + 签回
        page_rb.fill("#message", T_ROLLBACK)
        page_rb.click('#form button[type="submit"]')
        wait_text(page_rb, "#status", "预测已保存")
        page_rb.wait_for_selector("#result:not([hidden])", timeout=10000)
        page_rb.select_option("#label", label="中性")
        page_rb.click('#review button[type="submit"]')
        page_rb.wait_for_function(
            "() => document.querySelector('#last-signback')?.dataset.signNo?.startsWith('SB-')", timeout=15000)
        c4 = page_rb.get_attribute('[data-testid="last-signback"]', "data-sign-no")
        check("I6 回滚后的旧书签页仍能完成一次预测与签回", bool(re.fullmatch(r"SB-\d{8}-\d{4}", c4 or "")), c4 or "")

        # 按会话查实际响应版本（跨 5173/8000 同一后端状态库）
        st, s1 = http("GET", f"/api/desk/sessions/{sid1}")
        st, s2j = http("GET", f"/api/desk/sessions/{sid2}")
        st, s3j = http("GET", f"/api/desk/sessions/{sid3}")
        check("I7 按会话查出 B 页实际版本 1.0.0/1.0.0",
              s1.get("entry_version") == "1.0.0" and s1.get("client_version") == "1.0.0",
              f"{s1.get('entry_version')}/{s1.get('client_version')}")
        check("I8 按会话查出 C/D/G 页实际版本 2.0.0/2.1.0",
              s2j.get("entry_version") == "2.0.0" and s2j.get("client_version") == "2.1.0",
              f"{s2j.get('entry_version')}/{s2j.get('client_version')}")
        check("I9 按会话查出回滚页实际版本 1.0.0/1.0.0",
              s3j.get("entry_version") == "1.0.0" and s3j.get("client_version") == "1.0.0",
              f"{s3j.get('entry_version')}/{s3j.get('client_version')}")
        st, diag_s1 = http("GET", f"/api/desk/diagnostic?session_id={sid1}")
        trace = next(i for i in diag_s1["checklist"] if i["id"] == "session_version_trace")
        check("I10 诊断清单会话追溯项对旧会话判定兼容", trace["status"] == "pass" and "1.0.0" in trace["detail"],
              trace["detail"][:160])

        page_new.screenshot(path="/workspace/verify/new-desk.png", full_page=True)
        page_old.screenshot(path="/workspace/verify/old-desk.png", full_page=True)
        browser.close()

    # ---------------- 汇总 ----------------
    failed = [n for n, ok, _ in checks if not ok]
    print("\n" + "=" * 72)
    print(f"总计 {len(checks)} 项检查，通过 {len(checks) - len(failed)}，失败 {len(failed)}")
    if failed:
        print("失败项：")
        for n in failed:
            print("  -", n)
    if page_errors:
        print(f"\n页面未捕获异常 {len(page_errors)} 条：")
        for e in page_errors[:10]:
            print("  ", e[:200])
    result = {"total": len(checks), "passed": len(checks) - len(failed), "failed": failed,
              "page_errors": page_errors}
    Path("/workspace/verify/e2e-result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
