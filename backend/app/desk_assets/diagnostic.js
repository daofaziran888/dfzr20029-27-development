/* 诊断清单页：聚合契约、会话实际版本、下载记录、预测依赖、凭证/仲裁/待接续/事件。 */
import { api, apiGet, el, $ } from "./client.js";

const params = new URLSearchParams(location.search);
const qSid = params.get("sid") || "";
const qCase = params.get("case") || "";
$("q-sid").value = qSid;
$("q-case").value = qCase;

let autoTimer = null;
let lastDiag = null;

function tag(text, cls = "muted") { return el("span", { class: `tag ${cls}`, text }); }
function fmt(ts) { return ts ? String(ts).replace("T", " ").slice(0, 19) : ""; }
function msg(text, kind = "") {
  const m = $("diag-message");
  m.textContent = text;
  m.className = "banner " + kind;
  m.hidden = !text;
}

function renderChecklist(items) {
  const icon = { pass: "✓", warn: "!", fail: "×", pending: "…" };
  $("checklist").replaceChildren(...(items || []).map((it) => el("li", {
    "data-status": it.status, "data-check-id": it.id, "data-testid": `check-${it.id}`,
  }, [
    el("span", { class: "check-icon", text: icon[it.status] || "…" }),
    el("div", {}, [el("div", { class: "check-title", text: it.title }),
      el("div", { class: "check-detail", text: it.detail })]),
  ])));
}

function renderSessions(sessions) {
  const tbody = $("sessions-table").querySelector("tbody");
  tbody.replaceChildren(...(sessions || []).map((s) => el("tr", { "data-sid": s.sid }, [
    el("td", {}, el("code", { text: s.sid })),
    el("td", { text: s.pin_release || "-" }),
    el("td", { text: s.release_version || "-" }),
    el("td", { text: s.entry_version || "-" }),
    el("td", { text: s.client_version || "-" }),
    el("td", { text: s.dict_version || "-" }),
    el("td", {}, s.compatible === 1 ? tag("兼容", "pass")
      : s.compatible === 0 ? tag("不兼容/已拦截", "bad") : tag("未握手", "muted")),
    el("td", { text: fmt(s.last_seen) }),
  ])));
}

function renderDownloads(records) {
  const box = $("download-list");
  box.replaceChildren(...(records || []).slice(0, 100).map((r) => el("div", { class: "record", "data-testid": "download-record" }, [
    el("div", { class: "row" }, [
      tag(r.role || "resource", "v2"),
      tag(r.release_version ? `发布 ${r.release_version}` : "未标注", "v1"),
      r.entry_version ? tag(`entry ${r.entry_version}`, "muted") : null,
      r.client_version ? tag(`client ${r.client_version}`, r.compatible === 0 ? "bad" : "pass") : null,
      r.compatible === 0 ? tag("不兼容", "bad") : (r.compatible === 1 ? tag("兼容", "pass") : null),
      el("span", { class: "meta", text: `${r.source || ""} · ${fmt(r.ts)}` }),
    ]),
    el("div", { class: "row meta", style: "margin-top:4px" }, [
      el("code", { text: r.url }),
      r.sha256 ? el("span", { text: `sha256 ${String(r.sha256).slice(0, 20)}…` }) : null,
      r.size ? el("span", { text: `${r.size} B` }) : null,
    ]),
  ])));
  if (!records?.length) box.replaceChildren(el("div", { class: "muted", text: "暂无下载记录" }));
}

function renderUsage(rows) {
  const tbody = $("usage-table").querySelector("tbody");
  tbody.replaceChildren(...(rows || []).map((u) => el("tr", {}, [
    el("td", { text: `#${u.item_id}` }),
    el("td", {}, el("code", { text: u.sid || "-" })),
    el("td", { text: u.release_version || "-" }),
    el("td", { text: u.entry_version || "-" }),
    el("td", { text: u.client_version || "-" }),
    el("td", { text: u.dict_version || "-" }),
    el("td", { text: (u.text || "").slice(0, 40) }),
    el("td", { text: fmt(u.created_at) }),
  ])));
  if (!rows?.length) tbody.append(el("tr", {}, el("td", { colspan: "8", class: "muted", text: "暂无预测依赖记录" })));
}

function obligationNodes(obligations) {
  return (obligations || []).map((o) => el("div", { class: "obligation" }, [
    el("strong", { text: o.title }),
    tag(o.status === "done" ? "已核对" : "待办", o.status === "done" ? "pass" : "warn"),
    el("div", { class: "detail", text: o.detail }),
  ]));
}

function renderCredentials(creds) {
  const box = $("credential-list");
  box.replaceChildren(...(creds || []).map((c) => el("div", {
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
      c.continuation_state !== "none" ? tag(c.continuation_state, c.continuation_state === "winner" ? "pass" : "warn") : null,
    ]),
    el("div", { style: "font-size:13px;color:var(--muted);margin:4px 0",
      text: `案件 ${c.case_key} · 标签「${c.label}」· 字段 ${(c.request_fields_list || []).join("/")} · ${fmt(c.signed_at)}` }),
    el("div", { class: "cred-actions" }, [
      el("button", { type: "button", class: "secondary", "data-recover": c.sign_no, "data-case": c.case_key,
        text: `以此凭证恢复（${c.sign_no}）` }),
      el("button", { type: "button", class: "secondary", "data-reconcile": c.sign_no,
        text: "核对剩余义务" }),
    ]),
  ])));
  if (!creds?.length) box.replaceChildren(el("div", { class: "muted", text: "暂无签回凭证" }));
}

function renderCases(cases) {
  const box = $("cases-list");
  box.replaceChildren(...(cases || []).map((c) => el("div", { class: "record", "data-testid": "case-card" }, [
    el("div", { class: "row" }, [
      el("strong", {}, el("code", { text: c.case_key })),
      tag(c.slot_status === "consumed" ? "名额已交付·已结清" : "名额空闲", c.slot_status === "consumed" ? "pass" : "warn"),
      c.winner_sign_no ? tag(`获胜 ${c.winner_sign_no}`, "v2") : null,
      el("span", { class: "meta", text: `更新 ${fmt(c.updated_at)}` }),
    ]),
    c.settlement_obj ? el("div", { class: "meta", style: "font-size:13px;margin-top:4px",
      text: `结清采用：${c.settlement_obj.winner_release} / 入口 ${c.settlement_obj.entry_version} / 客户端 ${c.settlement_obj.client_version}；字段 ${(c.settlement_obj.actual_request_fields || []).join("、")}` }) : null,
  ])));
  if (!cases?.length) box.replaceChildren(el("div", { class: "muted", text: "暂无案件" }));
}

function renderPending(pending) {
  const box = $("pending-list");
  box.replaceChildren(...(pending || []).map((p) => el("div", { class: "pend-card", "data-testid": "pending-card", "data-sign-no": p.sign_no }, [
    el("div", { class: "row" }, [el("strong", { text: p.sign_no }), tag("待接续", "warn"),
      tag(`案件 ${p.case_key}`, "muted")]),
    el("div", { style: "font-size:13px;margin:6px 0", text: p.reason }),
    el("div", { class: "record-list" }, obligationNodes(p.obligations_obj)),
    el("div", { class: "cred-actions" }, [
      el("button", { type: "button", class: "secondary", "data-reconcile": p.sign_no,
        text: "重新核对剩余义务" }),
    ]),
  ])));
  if (!pending?.length) box.replaceChildren(el("div", { class: "muted", text: "暂无待接续凭据" }));
}

function renderEvents(events) {
  const box = $("events-list");
  box.replaceChildren(...(events || []).slice(0, 80).map((e) => el("div", { class: "record" }, [
    el("div", { class: "row" }, [tag(e.type, "muted"), el("span", { class: "meta", text: fmt(e.ts) }),
      e.case_key ? el("code", { text: e.case_key }) : null, e.sid ? el("code", { text: String(e.sid).slice(0, 20) }) : null]),
    el("div", { class: "meta", style: "font-size:12px", text: e.detail }),
  ])));
}

function renderArbitration(d) {
  const card = $("arbitration-card");
  if (!d) { card.replaceChildren(); return; }
  card.replaceChildren(el("div", { class: "arb-card", "data-testid": "arbitration-result" }, [
    el("p", { text: d.rationale }),
    el("div", { class: "table-wrap" }, [el("table", { class: "data" }, [
      el("thead", {}, el("tr", {}, ["签回号", "版本组合", "进度 rank", "字典 rank", "判定"].map((t) => el("th", { text: t })))),
      el("tbody", {}, d.candidates.map((s) => el("tr", {}, [
        el("td", {}, el("code", { text: s.sign_no })),
        el("td", { text: `${s.release_version} / ${s.entry_version} / ${s.client_version}` }),
        el("td", { text: `${s.progress}（${s.acceptance_progress_rank}）` }),
        el("td", { text: `${s.dict_compat}（${s.dictionary_compatibility_rank}）` }),
        el("td", {}, s.sign_no === d.winner.sign_no ? tag("取得名额", "pass") : tag("待接续", "warn")),
      ]))),
    ])]),
  ]));
}
function renderSettlement(res) {
  const card = $("settlement-card");
  const s = res?.settlement;
  if (!s) { card.replaceChildren(); return; }
  card.replaceChildren(el("div", { class: "arb-card", "data-testid": "settlement-result" }, [
    el("h3", { style: "margin-top:0", text: res.outcome === "already_resolved" ? "本案已结清" : "仲裁续办完成，本案结清" }),
    el("p", {}, [el("strong", { text: s.winner_sign_no }), ` 接手（${s.winner_release}，入口 ${s.entry_version}/客户端 ${s.client_version}）`]),
    el("p", { class: "muted", text: s.note }),
  ]));
}

async function query() {
  const sid = $("q-sid").value.trim();
  const caseKey = $("q-case").value.trim();
  const qs = new URLSearchParams();
  if (sid) qs.set("session_id", sid);
  try {
    const diag = await apiGet(`/api/desk/diagnostic?${qs.toString()}`);
    lastDiag = diag;
    $("diag-badge-text").textContent = `契约 ${diag.contract} · 激活发布 ${diag.active_version} · 当前字典 ${diag.dictionary_current}`;
    renderChecklist(diag.checklist);
    renderSessions(diag.sessions);
    renderDownloads(diag.downloads);
    renderUsage(diag.prediction_usage);
    renderCredentials(diag.credentials);
    renderCases(diag.cases);
    renderPending(diag.pending);
    renderEvents(diag.events);
    if (caseKey) {
      try {
        const d = await api("/api/desk/arbitrate", { case_key: caseKey, session_id: sid || null });
        renderArbitration(d);
      } catch { /* 案件尚无凭证时忽略 */ }
    }
    msg(`诊断清单已更新：${diag.checklist.length} 项检查，下载 ${diag.downloads.length} 条，凭证 ${diag.credentials.length} 份，待接续 ${diag.pending.length} 条。`, "ok");
  } catch (err) {
    msg(`诊断查询失败：${err.message}`, "error");
  }
}

$("btn-query").addEventListener("click", query);
$("btn-autorefresh").addEventListener("click", function () {
  if (autoTimer) { clearInterval(autoTimer); autoTimer = null; this.textContent = "自动刷新 5s：关"; }
  else { autoTimer = setInterval(query, 5000); this.textContent = "自动刷新 5s：开"; query(); }
});
$("btn-arbitrate").addEventListener("click", async () => {
  const caseKey = $("q-case").value.trim();
  if (!caseKey) return msg("请先填写本案标识", "error");
  try { renderArbitration(await api("/api/desk/arbitrate", { case_key: caseKey, session_id: $("q-sid").value.trim() || null })); msg("仲裁判定已生成（只读，未占用名额）。", "ok"); }
  catch (e) { msg(e.message, "error"); }
});
$("btn-resolve").addEventListener("click", async () => {
  const caseKey = $("q-case").value.trim();
  if (!caseKey) return msg("请先填写本案标识", "error");
  try {
    const res = await api("/api/desk/continuation/resolve", { case_key: caseKey, session_id: $("q-sid").value.trim() || null, idempotency_key: `diag-resolve:${caseKey}` });
    renderArbitration(res.decision); renderSettlement(res); msg(res.message || "仲裁续办完成", "ok");
    await query();
  } catch (e) { msg(e.message, "error"); }
});
$("credential-list").addEventListener("click", async (e) => {
  const recBtn = e.target.closest("button[data-recover]");
  const recBtn2 = e.target.closest("button[data-reconcile]");
  try {
    if (recBtn) {
      const res = await api("/api/desk/recovery", { case_key: recBtn.dataset.case, sign_no: recBtn.dataset.recover,
        session_id: $("q-sid").value.trim() || null, idempotency_key: `diag-recovery:${recBtn.dataset.recover}` });
      msg(res.outcome === "settled" ? `凭证 ${res.sign_no} 已取得名额并结清` : `凭证 ${res.sign_no} 转为待接续（名额 Winner ${res.slot_winner}）`, res.outcome === "settled" ? "ok" : "warn");
      await query();
    } else if (recBtn2) {
      const res = await api("/api/desk/reconcile", { sign_no: recBtn2.dataset.reconcile });
      msg(`核对 ${res.sign_no}：剩余义务 ${res.remaining_count} 项`, res.remaining_count ? "warn" : "ok");
      await query();
    }
  } catch (err) { msg(err.message, "error"); }
});
$("pending-list").addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-reconcile]");
  if (!btn) return;
  try {
    const res = await api("/api/desk/reconcile", { sign_no: btn.dataset.reconcile });
    msg(`核对 ${res.sign_no}：剩余义务 ${res.remaining_count} 项；依据字段 ${(res.actual_request_fields || []).join("、")}`, res.remaining_count ? "warn" : "ok");
    await query();
  } catch (err) { msg(err.message, "error"); }
});

query();
