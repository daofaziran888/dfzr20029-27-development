/* 独立研判台 v1.0.0 入口（旧书签版本）。
 * 业务流程与迁移前完全一致：/api/triage/predict + /api/triage/{id}/review；
 * 仅在签回后向发布契约登记一份带签回号的有效凭证，并上报实际加载版本。 */
import {
  $,
  api,
  list,
  action,
  notify,
  DESK_CLIENT_VERSION,
  DESK_SESSION_ID,
  reportLoad,
} from "./client.js";

export const DESK_ENTRY_VERSION = "1.0.0";

let selected;

function paintBadge() {
  const badge = $("release-badge");
  if (badge) {
    badge.textContent = `旧版研判台 v1.0.0 · 入口 ${DESK_ENTRY_VERSION} · 客户端 ${DESK_CLIENT_VERSION} · 字典 dict-2025.12`;
    badge.dataset.release = "1.0.0";
    badge.dataset.entryVersion = DESK_ENTRY_VERSION;
    badge.dataset.clientVersion = DESK_CLIENT_VERSION;
    badge.dataset.sessionId = DESK_SESSION_ID;
  }
  document.documentElement.dataset.deskRelease = "1.0.0";
  document.documentElement.dataset.deskEntry = DESK_ENTRY_VERSION;
  document.documentElement.dataset.deskClient = DESK_CLIENT_VERSION;
  reportLoad({ url: "/desk/releases/v1.0.0/main.js", role: "entry",
               client_version: DESK_CLIENT_VERSION, note: "v1 entry loaded" });
  // 旧版入口同样纳入契约会话追踪：回滚后凭会话即可查到实际响应的 1.0.0 版本。
  api("/api/desk/sessions", {
    session_id: DESK_SESSION_ID, pin_release: "1.0.0", user_agent: navigator.userAgent,
  }).catch(() => {});
  api(`/api/desk/sessions/${encodeURIComponent(DESK_SESSION_ID)}/observe`, {
    release_version: "1.0.0", entry_version: DESK_ENTRY_VERSION,
    client_version: DESK_CLIENT_VERSION, dict_version: "dict-2025.12", compatible: true,
  }).catch(() => {});
}

function select(item) {
  selected = item.id;
  $("result").hidden = false;
  $("prediction").textContent =
    `${item.suggested || "证据不足，待人工复核"} · 样本相似度 ${Math.round(item.score * 100)}%`;
  $("example").textContent = item.example
    ? `相近样本：${item.example}`
    : "没有相同的文本特征";
  $("label").value = item.reviewed || item.suggested || "";
}

async function refresh() {
  const data = await api("/api/triage/recent");
  if (!$("label").options.length)
    $("label").replaceChildren(
      new Option("请选择主题", ""),
      ...data.labels.map((t) => new Option(t, t)),
    );
  list(
    data.items,
    (el, row) => {
      const text = document.createElement("p");
      text.textContent = row.text;
      const open = document.createElement("button");
      open.type = "button";
      open.className = "secondary";
      open.textContent = row.reviewed
        ? `查看复核 · ${row.reviewed}`
        : `复核 · ${row.suggested || "待判断"}`;
      open.onclick = () => select(row);
      el.append(text, open);
    },
    "尚无反馈。",
  );
}

action($("form"), "submit", async () => {
  const text = $("message").value;
  const item = await api("/api/triage/predict", { text });
  await refresh();
  select(item);
  notify("预测已保存（v1 旧版请求字段：{text}）");
});

action($("review"), "submit", async () => {
  const label = $("label").value;
  if (!label) throw new Error("请选择确认的主题");
  await api(`/api/triage/${selected}/review`, { label });
  // 旧入口用旧请求字段完成签回后，把实际采用的字段与版本登记进发布契约，换取签回号。
  const idemKey = `register:${DESK_SESSION_ID}:${selected}:${label}`;
  const reg = await api("/api/desk/credentials/register", {
    item_id: selected,
    label,
    session_id: DESK_SESSION_ID,
    release_version: "1.0.0",
    entry_version: DESK_ENTRY_VERSION,
    client_version: DESK_CLIENT_VERSION,
    dict_version: "dict-2025.12",
    request_fields: ["text", "label"],
    idempotency_key: idemKey,
    progress: "accepted",
    via: "legacy-triage-review",
  });
  await refresh();
  notify(
    `复核已保存（v1），签回号 ${reg.sign_no}${reg.duplicate ? "（重试，沿用原签回号）" : ""}；后续判断将使用该样本`,
  );
  const last = $("last-signback");
  if (last) {
    last.hidden = false;
    last.textContent = `本页 v1 签回凭证：${reg.sign_no}（${reg.case_key}）`;
    last.dataset.signNo = reg.sign_no;
    last.dataset.caseKey = reg.case_key;
  }
});

paintBadge();
refresh().catch((e) => notify(e.message, true));
