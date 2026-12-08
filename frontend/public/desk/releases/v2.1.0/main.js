/* 独立研判台契约入口（entry 2.0.0，被发布 2.0.0 / 2.1.0 共用）。
 *
 * 架构要点（发布契约）：
 * - 入口脚本自身只依赖 DOM 基础函数；客户端依赖 ./client.js 通过动态 import 以命名空间
 *   载入，这样即使缓存/迟到/被拦截的是旧版 client（缺少新导出），也不会在模块链接期
 *   白屏，而是进入版本握手并给出「不兼容已拦截」闸门；
 * - 握手用契约兼容矩阵核对 (entry 版本, 实际执行的 client 版本)，不兼容绝不静默混用；
 * - 会话/下载上报、契约预测与签回均带实际采用的版本与确定性幂等键；
 * - 诊断清单、下载记录、签回凭证、仲裁续办、待接续核对都在本页可见。 */

export const DESK_ENTRY_VERSION = "2.0.0";
const SID = window.__DESK_SID__ || sessionStorage.getItem("desk.sid")
  || `desk-${crypto.randomUUID ? crypto.randomUUID() : Date.now() + "-" + Math.random().toString(16).slice(2)}`;
if (!sessionStorage.getItem("desk.sid")) sessionStorage.setItem("desk.sid", SID);

// 由模块自身 URL 判断本次文档实际属于哪个发布（稳定根地址取契约 active）。
const modulePath = new URL(import.meta.url).pathname;
const releaseMatch = modulePath.match(/\/desk\/releases\/([^/]+)\/main\.js/);
const SERVED_DIR = releaseMatch ? decodeURIComponent(releaseMatch[1]) : null; // 目录段，如 v2.1.0
const SERVED_VERSION = SERVED_DIR ? SERVED_DIR.replace(/^v(?=\d)/, "") : null; // 语义版本，如 2.1.0
const SERVED_RELEASE = SERVED_DIR; // 兼容展示用

/* ---------------- 入口自带的 DOM 基础（不依赖客户端版本） ---------------- */
const $ = (id) => document.getElementById(id);

function notify(message, error = false) {
  const node = $("status");
  if (!node) return;
  node.textContent = message;
  node.classList.toggle("error", Boolean(error));
}

function el(tag, attrs = {}, children = []) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v == null) continue;
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else if (k === "html") node.innerHTML = v;
    else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v === true ? "" : String(v));
  }
  for (const child of [].concat(children)) {
    if (child == null) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

function bindAction(element, fn) {
  if (!element) return;
  let busy = false;
  element.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (busy) return;
    busy = true;
    element.setAttribute("aria-busy", "true");
    try {
      await fn();
    } catch (err) {
      notify(err.message || String(err), true);
    } finally {
      busy = false;
      element.removeAttribute("aria-busy");
    }
  });
}

function renderList(items, render, empty) {
  const box = $("items");
  if (!box) return;
  const nodes = items.map((item) => {
    const article = document.createElement("article");
    render(article, item);
    return article;
  });
  box.replaceChildren(...(nodes.length ? nodes : [document.createTextNode(empty)]));
}

function tag(text, cls = "muted") { return el("span", { class: `tag ${cls}`, text }); }
function fmtTime(ts) { return ts ? String(ts).replace("T", " ").slice(0, 19) : ""; }
function hash32(text) {
  let h = 2166136261;
  for (let i = 0; i < text.length; i++) { h ^= text.charCodeAt(i); h = Math.imul(h, 16777619); }
  return (h >>> 0).toString(16);
}
function getCaseKey() {
  const v = ($("case-key-input")?.value || "").trim();
  return v || sessionStorage.getItem("desk.lastCase") || "";
}
function showRetryBar(message, retryFn) {
  const bar = $("retry-bar");
  $("retry-text").textContent = message;
  bar.hidden = false;
  $("retry-action").onclick = () => { bar.hidden = true; retryFn?.(); };
}
function hideRetryBar() { const bar = $("retry-bar"); if (bar) bar.hidden = true; }
async function attempt(name, fn) {
  hideRetryBar();
  try { await fn(); }
  catch (err) {
    notify(err.message || String(err), true);
    showRetryBar(`${name}未完成：${err.message || err}（重试沿用同一会话版本与幂等键，不会换版）`,
      () => { attempt(name, fn).catch(() => {}); });
  }
}

/* ---------------- 运行期状态 ---------------- */
const state = {
  C: null,                 // 实际加载的客户端依赖命名空间
  clientVersion: null,     // 实际执行的客户端版本（可能为 unknown）
  clientLoadError: null,
  contract: null,
  activeVersion: null,
  releaseVersion: null,
  releaseDir: null,
  dictCurrent: "dict-2026.12",
  rule: null,
  compatible: false,
  blocked: false,
  selected: null,
  diag: null,
};

/* ---------------- 客户端依赖动态载入（版本握手的对象） ---------------- */
async function loadClientDependency() {
  const clientUrl = new URL("./client.js", import.meta.url);
  try {
    return await import(clientUrl.href);
  } catch (err) {
    const e = new Error(`客户端依赖脚本加载失败（${err?.message || err}）`);
    e.cause = err;
    throw e;
  }
}

// 统一请求：优先用契约客户端的封装；旧客户端只有 (path, data) 形态时也兼容。
async function reqGet(path) {
  const C = state.C;
  if (C?.apiGet) return C.apiGet(path);
  return C.api(path); // data === undefined → 旧封装也走 GET
}
async function reqPost(path, payload) {
  return state.C.api(path, payload);
}
async function reportDownload(rec) {
  try {
    if (state.C?.reportDownload) return await state.C.reportDownload(rec);
    return await state.C.api("/api/desk/downloads", { session_id: SID, source: "entry-report", ...rec });
  } catch { return null; }
}
async function safeDigest(url) {
  try {
    if (state.C?.fetchDigest) return await state.C.fetchDigest(url);
  } catch { /* 摘要核对失败不阻断 */ }
  return null;
}

/* ---------------- 发布契约 ---------------- */
async function loadContract() {
  try {
    return await reqGet("/api/desk/contract");
  } catch {
    const resp = await fetch("/desk/desk-release.json", { cache: "no-store" });
    if (!resp.ok) throw new Error("发布契约不可用");
    const desc = await resp.json();
    return { ...desc, active_version: desc.releases[desc.releases.length - 1].version };
  }
}

function handshake() {
  const cv = state.clientVersion;
  state.rule = (state.contract.matrix || []).find(
    (r) => String(r.entry) === DESK_ENTRY_VERSION && String(r.client) === String(cv),
  );
  if (!state.rule && cv && cv !== "unknown") {
    state.rule = { entry: DESK_ENTRY_VERSION, client: cv, compatible: false,
      reason: `兼容矩阵未声明入口 ${DESK_ENTRY_VERSION} 与客户端 ${cv} 的组合` };
  }
  if (!state.rule) {
    state.rule = { entry: DESK_ENTRY_VERSION, client: cv || "unknown", compatible: false,
      reason: "实际执行的客户端依赖未声明版本（疑似缓存/迟到的旧 client.js），无法证明与入口 2.0.0 兼容" };
  }
  state.compatible = state.rule.compatible !== false;
  state.blocked = !state.compatible;
}

function paintBadge() {
  const badge = $("release-badge");
  const text = $("release-badge-text");
  if (!badge || !text) return;
  badge.classList.toggle("bad", state.blocked);
  document.documentElement.dataset.deskContract = "desk-release-contract/v1";
  document.documentElement.dataset.deskRelease = state.releaseVersion || "";
  document.documentElement.dataset.deskEntry = DESK_ENTRY_VERSION;
  document.documentElement.dataset.deskClient = String(state.clientVersion || "unknown");
  document.documentElement.dataset.deskSession = SID;
  badge.dataset.release = state.releaseVersion || "";
  badge.dataset.entryVersion = DESK_ENTRY_VERSION;
  badge.dataset.clientVersion = String(state.clientVersion || "unknown");
  badge.dataset.sessionId = SID;
  badge.dataset.compatible = String(state.compatible);
  if (state.blocked) {
    text.textContent = `已拦截不兼容混用：入口 ${DESK_ENTRY_VERSION} + 客户端 ${state.clientVersion || "未知"}（${state.rule?.reason || ""}）`;
  } else {
    text.textContent = `发布 ${state.releaseVersion} · 入口 ${DESK_ENTRY_VERSION} · 客户端 ${state.clientVersion} · 字典 ${state.dictCurrent} · 兼容 ✓ · 会话 ${SID.slice(0, 20)}`;
  }
}

function renderContractSummary() {
  const box = $("contract-summary");
  if (!box) return;
  box.replaceChildren(
    el("div", { class: "kv" }, [el("b", { text: "当前激活发布（稳定地址）" }),
      el("span", { text: `${state.activeVersion}${SERVED_RELEASE ? `（本页来自版本化副本 ${SERVED_RELEASE}）` : ""}` })]),
    el("div", { class: "kv" }, [el("b", { text: "本文档实际组合" }),
      el("span", {}, [tag(`入口 main@${DESK_ENTRY_VERSION}`, "v2"), " ",
        tag(`客户端 client@${state.clientVersion || "未知"}`, state.compatible ? "pass" : "bad")])]),
    el("div", { class: "kv" }, [el("b", { text: "标签字典" }), el("span", { text: state.dictCurrent })]),
    el("div", { class: "kv" }, [el("b", { text: "会话（按此可查实际响应版本）" }),
      el("span", {}, [el("code", { text: SID }), " ",
        el("a", { href: `/desk/diagnostic.html?sid=${encodeURIComponent(SID)}`, text: "打开诊断页" })])]),
    el("div", { class: "kv" }, [el("b", { text: "兼容判定" }),
      el("span", {}, state.compatible
        ? [tag("兼容组合，允许预测与签回", "pass"),
           el("div", { class: "muted", style: "font-size:12px", text: state.rule?.reason || "" })]
        : [tag("不兼容：已阻止提交", "bad"),
           el("div", { class: "muted", style: "font-size:12px", text: state.rule?.reason || "" })])]),
  );
}

function renderMismatchGate() {
  const panel = $("contract-panel");
  if (!panel || state.compatible || $("mismatch-gate")) return;
  const gate = el("div", { class: "banner error", id: "mismatch-gate", "data-testid": "mismatch-gate" }, [
    el("strong", { text: "同一轮加载检测到不兼容资源，已阻断业务提交（不会静默混用）。" }),
    el("div", { text: `入口脚本 ${DESK_ENTRY_VERSION} 与实际执行的客户端依赖 ${state.clientVersion || "未知"} 不属于兼容组合。常见原因：发布后同地址 /desk/client.js 字节已变，而浏览器缓存或迟到响应仍送达旧依赖。` }),
    el("div", { class: "cred-actions" }, [
      el("button", {
        type: "button", class: "secondary", "data-testid": "load-matched",
        onclick: () => { sessionStorage.setItem("desk.pin", state.releaseDir || `v${state.activeVersion}`); location.reload(); },
        text: `锁定并加载匹配的 ${state.activeVersion || "2.1.0"} 版本化集合（/desk/releases/${state.releaseDir || "v2.1.0"}/）`,
      }),
      el("button", {
        type: "button", class: "secondary", "data-testid": "retry-client",
        onclick: () => location.reload(), text: "重试当前加载（仍按本会话钉选版本）",
      }),
      el("a", { class: "button secondary", href: "/api/desk/contract", target: "_blank", text: "查看契约清单" }),
    ]),
  ]);
  panel.prepend(gate);
}

async function reportRuntimeTelemetry() {
  const clientUrlPath = new URL("./client.js", import.meta.url).pathname;
  await reportDownload({
    url: modulePath, role: "entry", release_version: state.releaseVersion,
    entry_version: DESK_ENTRY_VERSION, client_version: state.clientVersion,
    compatible: state.compatible, note: "入口模块实际执行",
  });
  await reportDownload({
    url: clientUrlPath, role: "client", release_version: state.releaseVersion,
    entry_version: DESK_ENTRY_VERSION, client_version: state.clientVersion,
    compatible: state.compatible, note: "客户端依赖模块实际执行",
  });
  const digest = await safeDigest(new URL("./client.js", import.meta.url).href);
  if (digest) {
    await reportDownload({
      url: clientUrlPath, role: "client", release_version: state.releaseVersion,
      client_version: state.clientVersion, sha256: digest, compatible: state.compatible,
      source: "digest-verify", note: "浏览器对当前地址字节重算 sha256",
    });
  }
  try {
    await reqPost("/api/desk/sessions", {
      session_id: SID,
      pin_release: sessionStorage.getItem("desk.pin") || state.releaseVersion,
      user_agent: navigator.userAgent,
    });
    await reqPost(`/api/desk/sessions/${encodeURIComponent(SID)}/observe`, {
      release_version: state.releaseVersion,
      entry_version: DESK_ENTRY_VERSION,
      client_version: state.clientVersion === "unknown" ? null : state.clientVersion,
      dict_version: state.dictCurrent,
      compatible: state.compatible,
      mix_blocked: state.blocked,
    });
  } catch { /* 诊断通道失败不阻断 */ }
}

/* ---------------- 近期反馈与核心业务 ---------------- */
function select(item) {
  state.selected = item.id;
  $("result").hidden = false;
  $("prediction").textContent =
    `${item.suggested || "证据不足，待人工复核"} · 样本相似度 ${Math.round((item.score || 0) * 100)}%`;
  $("example").textContent = item.example ? `相近样本：${item.example}` : "没有相同的文本特征";
  $("label").value = item.reviewed || item.suggested || "";
}

async function refresh() {
  const data = await reqGet("/api/triage/recent");
  if (!$("label").options.length) {
    $("label").replaceChildren(new Option("请选择主题", ""), ...data.labels.map((t) => new Option(t, t)));
  }
  renderList(data.items, (box, row) => {
    const text = document.createElement("p");
    text.textContent = row.text;
    const open = document.createElement("button");
    open.type = "button";
    open.className = "secondary";
    open.textContent = row.reviewed ? `查看复核 · ${row.reviewed}` : `复核 · ${row.suggested || "待判断"}`;
    open.onclick = () => select(row);
    box.append(text, open);
  }, "尚无反馈。");
}

function bindBusinessForms() {
  bindAction($("form"), async () => {
    if (state.blocked) throw new Error("资源版本不兼容已被拦截：请先加载匹配版本，不能用当前文档提交");
    const text = $("message").value;
    if (text.trim().length < 2) throw new Error("请至少输入两个字符");
    await attempt("预测提交", async () => {
      const idemKey = `pred:${SID}:${hash32(text.trim())}`;
      const item = await reqPost("/api/desk/predict", {
        text, session_id: SID,
        release_version: state.releaseVersion,
        entry_version: DESK_ENTRY_VERSION,
        client_version: state.clientVersion,
        dict_version: state.dictCurrent,
        idempotency_key: idemKey,
      });
      sessionStorage.setItem("desk.lastCase", item.case_key);
      if ($("case-key-input")) $("case-key-input").value = item.case_key;
      await refresh();
      select(item);
      notify(`预测已保存（发布 ${state.releaseVersion} · 客户端 ${state.clientVersion}），实际依赖已写入诊断清单`);
      await refreshDiagnostic();
    });
  });

  bindAction($("review"), async () => {
    if (state.blocked) throw new Error("资源版本不兼容已被拦截：请先加载匹配版本");
    const label = $("label").value;
    if (!label) throw new Error("请选择确认的主题");
    await attempt("复核签回", async () => {
      const idemKey = `review:${SID}:${state.selected}:${label}`;
      const res = await reqPost("/api/desk/review", {
        item_id: state.selected, label, session_id: SID,
        release_version: state.releaseVersion,
        entry_version: DESK_ENTRY_VERSION,
        client_version: state.clientVersion,
        dict_version: state.dictCurrent,
        request_fields: ["item_id", "label", "session_id", "release_version",
          "entry_version", "client_version", "dict_version", "idempotency_key"],
        idempotency_key: idemKey,
      });
      await refresh();
      const last = $("last-signback");
      last.hidden = false;
      last.textContent = `本页签回凭证：${res.sign_no}（案件 ${res.case_key}）${res.duplicate ? " · 重试命中幂等，沿用原签回号" : ""}；实际依赖 入口 ${DESK_ENTRY_VERSION} / 客户端 ${state.clientVersion}`;
      last.dataset.signNo = res.sign_no;
      last.dataset.caseKey = res.case_key;
      sessionStorage.setItem("desk.lastCase", res.case_key);
      if ($("case-key-input")) $("case-key-input").value = res.case_key;
      notify(`复核已保存，签回号 ${res.sign_no}；版本选择已同步诊断清单`);
      await refreshDiagnostic();
    });
  });
}

/* ---------------- 诊断渲染 ---------------- */
function renderChecklist(items) {
  const ul = $("checklist");
  if (!ul) return;
  const icon = { pass: "✓", warn: "!", fail: "×", pending: "…" };
  ul.replaceChildren(...items.map((it) => el("li", {
    "data-status": it.status, "data-check-id": it.id, "data-testid": `check-${it.id}`,
  }, [
    el("span", { class: "check-icon", text: icon[it.status] || "…" }),
    el("div", {}, [el("div", { class: "check-title", text: it.title }),
      el("div", { class: "check-detail", text: it.detail })]),
  ])));
}
function renderDownloads(records) {
  const box = $("download-list");
  const count = $("download-count");
  if (!box) return;
  if (count) count.textContent = `${records.length} 条`;
  if (!records.length) { box.replaceChildren(el("div", { class: "muted", text: "暂无下载记录" })); return; }
  box.replaceChildren(...records.slice(0, 40).map((r) => el("div", { class: "record", "data-testid": "download-record" }, [
    el("div", { class: "row" }, [
      tag(r.role || "resource", "v2"),
      tag(r.release_version ? `发布 ${r.release_version}` : "未知发布", "v1"),
      r.client_version ? tag(`client ${r.client_version}`, r.compatible === 0 ? "bad" : "pass") : null,
      r.entry_version ? tag(`entry ${r.entry_version}`, "muted") : null,
      r.compatible === 0 ? tag("不兼容", "bad") : tag("兼容", "pass"),
    ]),
    el("div", { class: "row meta", style: "margin-top:4px" }, [
      el("code", { text: r.url }),
      r.sha256 ? el("span", { text: `sha256 ${String(r.sha256).slice(0, 16)}…` }) : null,
      el("span", { text: `${r.source || ""} · ${fmtTime(r.ts)}` }),
    ]),
  ])));
}
function renderCredentials(creds) {
  const box = $("credential-list");
  if (!box) return;
  if (!creds.length) {
    box.replaceChildren(el("div", { class: "muted", text: "暂无签回凭证：完成一次预测与「保存复核（签回）」后，这里会出现带签回号的凭证。" }));
    return;
  }
  box.replaceChildren(...creds.map((c) => el("div", {
    class: `cred-card ${c.continuation_state === "winner" ? "winner" : c.continuation_state === "pending" ? "pending" : ""}`,
    "data-testid": "credential-card", "data-sign-no": c.sign_no,
  }, [
    el("div", { class: "row" }, [
      el("strong", { text: c.sign_no }),
      tag(`发布 ${c.release_version}`, c.release_version === "1.0.0" ? "v1" : "v2"),
      tag(`入口 ${c.entry_version}`, "muted"),
      tag(`客户端 ${c.client_version}`, "muted"),
      tag(`进度 ${c.progress}`, c.progress === "accepted" ? "warn" : "muted"),
      tag(`字典 ${c.dict_compat}`, c.dict_compat === "current" ? "pass" : "warn"),
    ]),
    el("div", { class: "meta", style: "font-size:13px;color:var(--muted);margin-top:4px",
      text: `案件 ${c.case_key} · 标签「${c.label}」· 会话 ${c.sid || "-"} · 字段 ${(c.request_fields_list || []).join("/")} · ${fmtTime(c.signed_at)}` }),
    el("div", { class: "cred-actions" }, [
      el("button", { type: "button", class: "secondary", "data-testid": "btn-recover-cred",
        "data-recover": c.sign_no, "data-case": c.case_key, text: `以 ${c.sign_no} 提交恢复请求` }),
    ]),
  ])));
}
function obligationNodes(obligations) {
  return (obligations || []).map((o) => el("div", { class: "obligation", "data-obligation": o.code }, [
    el("strong", { text: o.title }),
    tag(o.status === "done" ? "已核对" : "待办", o.status === "done" ? "pass" : "warn"),
    el("div", { class: "detail", text: o.detail }),
  ]));
}
function renderPending(pending) {
  const box = $("pending-list");
  if (!box) return;
  if (!pending.length) {
    box.replaceChildren(el("div", { class: "muted", text: "暂无待接续凭据。仲裁后未取得唯一名额的有效凭证会登记到这里。" }));
    return;
  }
  box.replaceChildren(...pending.map((p) => el("div", {
    class: "pend-card", "data-testid": "pending-card", "data-sign-no": p.sign_no,
  }, [
    el("div", { class: "row" }, [el("strong", { text: p.sign_no }), tag("待接续", "warn"),
      tag(`发布 ${p.credential_obj?.release_version || "?"}`, "v2")]),
    el("div", { style: "font-size:13px;margin:6px 0", text: p.reason }),
    el("div", { class: "record-list" }, obligationNodes(p.obligations_obj || [])),
    el("div", { class: "cred-actions" }, [
      el("button", { type: "button", class: "secondary", "data-testid": "btn-reconcile",
        "data-reconcile": p.sign_no, text: "按请求字段与签回号核对剩余义务" }),
    ]),
  ])));
}
function renderArbitration(decision) {
  const card = $("arbitration-card");
  if (!card || !decision) return;
  const w = decision.winner;
  card.replaceChildren(el("div", { class: "arb-card", "data-testid": "arbitration-result" }, [
    el("h3", { style: "margin-top:0", text: "页面判定：名额先交给以下版本" }),
    el("p", { text: decision.rationale }),
    el("div", { class: "table-wrap" }, [el("table", { class: "data" }, [
      el("thead", {}, el("tr", {}, ["签回号", "发布/入口/客户端", "受理进度(rank)", "字典兼容(rank)", "判定"].map((t) => el("th", { text: t })))),
      el("tbody", {}, decision.candidates.map((s) => el("tr", { "data-sign": s.sign_no }, [
        el("td", {}, el("code", { text: s.sign_no })),
        el("td", { text: `${s.release_version} / ${s.entry_version} / ${s.client_version}` }),
        el("td", { text: `${s.progress}（${s.acceptance_progress_rank}）` }),
        el("td", { text: `${s.dict_compat}（${s.dictionary_compatibility_rank}）` }),
        el("td", {}, s.sign_no === w.sign_no ? tag("取得名额", "pass") : tag("登记待接续", "warn")),
      ]))),
    ])]),
  ]));
}
function renderSettlement(res) {
  const card = $("settlement-card");
  if (!card) return;
  const s = res?.settlement;
  if (!s) { card.replaceChildren(); return; }
  card.replaceChildren(el("div", { class: "arb-card", "data-testid": "settlement-result" }, [
    el("h3", { style: "margin-top:0", text: res.outcome === "already_resolved" ? "本案已结清（沿用既有仲裁）" : "本案已结清（唯一名额已交付）" }),
    el("div", { class: "grid-2" }, [
      el("div", { class: "kv" }, [el("b", { text: "获胜签回号" }), el("code", { text: s.winner_sign_no })]),
      el("div", { class: "kv" }, [el("b", { text: "接手版本" }),
        el("span", { text: `${s.winner_release}（入口 ${s.entry_version} / 客户端 ${s.client_version}）` })]),
      el("div", { class: "kv" }, [el("b", { text: "实际请求字段" }), el("span", { text: (s.actual_request_fields || []).join("、") })]),
      el("div", { class: "kv" }, [el("b", { text: "结清时间" }), el("span", { text: s.settled_at })]),
    ]),
    el("p", { class: "muted", style: "font-size:13px", text: s.note }),
  ]));
}
async function refreshDiagnostic() {
  try {
    const diag = await reqGet(`/api/desk/diagnostic?session_id=${encodeURIComponent(SID)}`);
    state.diag = diag;
    renderChecklist(diag.checklist || []);
    renderDownloads(diag.downloads || []);
    renderCredentials(diag.credentials || []);
    renderPending(diag.pending || []);
    if (!$("case-key-input")?.value) {
      const lastCase = sessionStorage.getItem("desk.lastCase");
      if (lastCase) $("case-key-input").value = lastCase;
      else if (diag.cases?.length) $("case-key-input").value = diag.cases[0].case_key;
    }
  } catch (err) {
    renderChecklist([{ id: "diagnostic-unavailable", title: "诊断清单暂不可用", status: "warn", detail: err.message || String(err) }]);
  }
}

/* ---------------- 控制台事件 ---------------- */
function bindConsole() {
  $("btn-refresh-diagnostic")?.addEventListener("click", () => refreshDiagnostic());
  $("btn-arbitrate")?.addEventListener("click", async () => {
    const caseKey = getCaseKey();
    if (!caseKey) return notify("请先填写本案标识（完成一次预测后会自动带入）", true);
    try {
      renderArbitration(await reqPost("/api/desk/arbitrate", { case_key: caseKey, session_id: SID }));
      notify("已按确定性规则判定名额归属，点击「执行仲裁并续办结清」生效");
    } catch (err) { notify(err.message, true); }
  });
  $("btn-resolve")?.addEventListener("click", async () => {
    const caseKey = getCaseKey();
    if (!caseKey) return notify("请先填写本案标识", true);
    try {
      const res = await reqPost("/api/desk/continuation/resolve", {
        case_key: caseKey, session_id: SID, idempotency_key: `resolve:${SID}:${caseKey}`,
      });
      renderArbitration(res.decision);
      renderSettlement(res);
      notify(res.message || "仲裁续办完成");
      await refreshDiagnostic();
    } catch (err) { notify(err.message, true); }
  });
  $("credential-list")?.addEventListener("click", async (e) => {
    const btn = e.target.closest("button[data-recover]");
    if (!btn) return;
    const signNo = btn.dataset.recover, caseKey = btn.dataset.case;
    btn.disabled = true;
    try {
      const res = await reqPost("/api/desk/recovery", {
        case_key: caseKey, sign_no: signNo, session_id: SID,
        idempotency_key: `recovery:${SID}:${signNo}`,
      });
      if (res.outcome === "settled") { renderSettlement({ settlement: res.settlement, outcome: "resolved" }); notify(`凭证 ${signNo} 取得唯一名额，本案已结清`); }
      else if (res.outcome === "pending") { notify(`名额已由 ${res.slot_winner} 取得；${signNo} 已登记为待接续`); }
      else notify(`凭证 ${signNo} 的恢复请求此前已结清，未重复提交`);
      await refreshDiagnostic();
    } catch (err) { notify(err.message, true); btn.disabled = false; }
  });
  $("pending-list")?.addEventListener("click", async (e) => {
    const btn = e.target.closest("button[data-reconcile]");
    if (!btn) return;
    const signNo = btn.dataset.reconcile;
    btn.disabled = true;
    try {
      const res = await reqPost("/api/desk/reconcile", { sign_no: signNo });
      const box = btn.closest(".pend-card")?.querySelector(".record-list");
      if (box) box.replaceChildren(...obligationNodes(res.obligations));
      notify(`已按签回号 ${signNo} 与实际请求字段核对：剩余义务 ${res.remaining_count} 项`);
    } catch (err) { notify(err.message, true); }
    finally { btn.disabled = false; }
  });
}

/* ---------------- 启动 ---------------- */
async function start() {
  try {
    state.C = await loadClientDependency();
    state.clientVersion = state.C?.DESK_CLIENT_VERSION || "unknown";
  } catch (err) {
    state.C = null;
    state.clientLoadError = err.message;
    state.clientVersion = "load-failed";
  }
  try {
    state.contract = await loadContract();
    state.activeVersion = state.contract.active_version || state.contract.active_release?.version
      || state.contract.releases?.at(-1)?.version || "2.1.0";
    state.dictCurrent = state.contract.dictionary?.current || "dict-2026.12";
    state.releaseVersion = SERVED_VERSION || state.activeVersion;
    // 钉选目录段优先取模块 URL（v2.1.0）；稳定根地址则从契约 active 资源 URL 解析。
    const dirFromUrl = (u) => {
      const m = String(u || "").match(/\/releases\/([^/]+)\//);
      return m ? decodeURIComponent(m[1]) : null;
    };
    const activeRel = state.contract.active_release
      || state.contract.releases?.find((r) => r.version === state.activeVersion);
    state.releaseDir = SERVED_DIR || dirFromUrl(activeRel?.resources?.entry?.url)
      || `v${state.activeVersion}`;
  } catch (err) {
    state.contract = { matrix: [], dictionary: { current: "dict-2026.12" }, releases: [] };
    state.activeVersion = SERVED_VERSION || "2.1.0";
    state.releaseVersion = state.activeVersion;
    state.releaseDir = SERVED_DIR || `v${state.activeVersion}`;
  }

  if (state.C) handshake();
  else {
    state.rule = { entry: DESK_ENTRY_VERSION, client: "load-failed", compatible: false,
      reason: state.clientLoadError || "客户端依赖未能加载" };
    state.compatible = false; state.blocked = true;
  }

  paintBadge();
  renderContractSummary();
  renderMismatchGate();
  if (state.compatible) sessionStorage.setItem("desk.pin", state.releaseDir);

  if (state.C) await reportRuntimeTelemetry().catch(() => {});

  bindBusinessForms();
  bindConsole();
  window.__deskReady = true;
  const bootBanner = $("boot-banner");
  if (bootBanner) bootBanner.hidden = true;
  const bootRetryWrap = $("boot-retry-wrap");
  if (bootRetryWrap) bootRetryWrap.hidden = true;

  if (state.compatible) {
    await refresh().catch((e) => notify(e.message, true));
  }
  await refreshDiagnostic();

  window.__DESK__ = {
    sid: SID, state,
    contract: () => state.contract,
    refreshDiagnostic,
    arbitrate: (caseKey) => reqPost("/api/desk/arbitrate", { case_key: caseKey || getCaseKey(), session_id: SID }),
    resolve: (caseKey) => reqPost("/api/desk/continuation/resolve", { case_key: caseKey || getCaseKey(), session_id: SID }),
  };
}
start();
