/* 独立研判台 v1.0.0 客户端依赖（旧书签版本，迁移契约中的 legacy matched 集合）。
 * 行为与迁移前一致：只封装 fetch，请求不带契约会话头；版本身份用于发布契约核对。 */
export const DESK_CLIENT_VERSION = "1.0.0";
export const DESK_CLIENT_CONTRACT = "desk-release-contract/v1";

export const $ = (id) => document.getElementById(id);
export function notify(message, error = false) {
  $("status").textContent = message;
  $("status").classList.toggle("error", error);
}
export async function api(path, data) {
  const response = await fetch(
    path,
    data === undefined
      ? {}
      : {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(data),
        },
  );
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw new Error(
      typeof body.detail === "string"
        ? body.detail
        : `请求失败（${response.status}）`,
    );
  }
  return response.json();
}
export function action(element, event, fn) {
  let busy = false;
  element.addEventListener(event, async (e) => {
    e.preventDefault();
    if (busy) return;
    busy = true;
    element.setAttribute("aria-busy", "true");
    try {
      await fn();
    } catch (err) {
      notify(err.message, true);
    } finally {
      busy = false;
      element.removeAttribute("aria-busy");
    }
  });
}
export function list(items, render, empty) {
  const nodes = items.map((item) => {
    const article = document.createElement("article");
    render(article, item);
    return article;
  });
  $("items").replaceChildren(...(nodes.length ? nodes : [empty]));
}

/* ---- 迁移契约附加的最小可观测钩子（不改变旧请求字段） ---- */
function sid() {
  let id = sessionStorage.getItem("desk.sid");
  if (!id) {
    id = `desk-v1-${crypto.randomUUID ? crypto.randomUUID() : Date.now() + "-" + Math.random()}`;
    sessionStorage.setItem("desk.sid", id);
  }
  return id;
}
export const DESK_SESSION_ID = sid();

export function reportLoad(extra = {}) {
  try {
    fetch("/api/desk/downloads", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        session_id: DESK_SESSION_ID,
        url: "/desk/releases/v1.0.0/client.js",
        role: "client",
        release_version: "1.0.0",
        entry_version: "1.0.0",
        client_version: DESK_CLIENT_VERSION,
        compatible: true,
        source: "v1-client-report",
        ...extra,
      }),
    }).catch(() => {});
  } catch {
    /* 诊断上报失败不影响旧版业务 */
  }
}
