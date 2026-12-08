/* 独立研判台工作台客户端依赖（契约版）。
 * 2.1.0 = 在 2.0.0 基础上仅升级客户端依赖：增加中断重试的幂等键透传与资源摘要核对。
 * 保持 1.x/2.0 入口所需的导出：$ / api / action / list / notify。 */
export const DESK_CLIENT_VERSION = "2.1.0";
export const DESK_CLIENT_CONTRACT = "desk-release-contract/v1";
export const DESK_CLIENT_FEATURES = [
  "session-header",
  "idempotency-key",
  "timeout-abort",
  "resource-digest",
  "download-report",
];

export const $ = (id) => document.getElementById(id);

export function notify(message, error = false) {
  const node = $("status");
  if (!node) return;
  node.textContent = message;
  node.classList.toggle("error", Boolean(error));
}

export function sessionId() {
  let id = sessionStorage.getItem("desk.sid");
  if (!id) {
    id = `desk-${crypto.randomUUID ? crypto.randomUUID() : `${Date.now()}-${Math.random().toString(16).slice(2)}`}`;
    sessionStorage.setItem("desk.sid", id);
  }
  return id;
}
export const DESK_SESSION_ID = sessionId();

export async function fetchDigest(url, { cache = "no-store" } = {}) {
  const resp = await fetch(url, { cache });
  if (!resp.ok) throw new Error(`摘要核对请求失败（${resp.status}）`);
  const buf = await resp.arrayBuffer();
  const digest = await crypto.subtle.digest("SHA-256", buf);
  return [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

async function parseError(response) {
  const body = await response.json().catch(() => ({}));
  if (typeof body.detail === "string") return body.detail;
  if (Array.isArray(body.detail)) {
    return body.detail.map((d) => d.msg || JSON.stringify(d)).join("；");
  }
  return `请求失败（${response.status}）`;
}

/**
 * 统一请求封装。
 * - api(path)            → GET
 * - api(path, payload)   → POST JSON（兼容旧 main 的调用方式）
 * - api(path, payload, opts) / apiGet(path, opts)
 * opts: { method, headers, idempotencyKey, timeoutMs, signal }
 */
export async function api(path, data, options = {}) {
  const isGet = data === undefined && options.method === undefined;
  const method = options.method || (data === undefined ? "GET" : "POST");
  const headers = { Accept: "application/json", ...(options.headers || {}) };
  let body;
  if (data !== undefined) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(data);
  }
  if (options.idempotencyKey) headers["Idempotency-Key"] = options.idempotencyKey;
  headers["X-Desk-Session"] = DESK_SESSION_ID;

  const controller = new AbortController();
  const timer = options.timeoutMs
    ? setTimeout(() => controller.abort(new Error("请求超时")), options.timeoutMs)
    : null;
  const signal = options.signal || controller.signal;
  try {
    const response = await fetch(path, { method, headers, body, signal });
    if (!response.ok) throw new Error(await parseError(response));
    if (response.status === 204) return null;
    return await response.json();
  } catch (err) {
    if (err?.name === "AbortError") throw new Error("网络中断：请求未完成，可按同一版本与幂等键重试");
    if (err instanceof TypeError) throw new Error("网络中断：无法连接发布契约服务，可重试（不会切换客户端版本）");
    throw err;
  } finally {
    if (timer) clearTimeout(timer);
  }
}

export const apiGet = (path, options) => api(path, undefined, options);
export const postJson = (path, payload, options) => api(path, payload, options);

export async function reportDownload(rec) {
  try {
    return await api("/api/desk/downloads", {
      session_id: DESK_SESSION_ID,
      source: "client-report",
      ...rec,
    });
  } catch {
    return null; // 诊断上报失败不阻断业务
  }
}

/** 带防重入的事件绑定（保留旧 action 语义）。 */
export function action(element, event, fn) {
  if (!element) return;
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

/**
 * 可重试提交：同一逻辑表单始终复用同一个幂等键；网络中断后重试不会换版、
 * 不会重复提交已保存的标签。onFailure 可把「重试」按钮挂到状态区。
 */
export function createRetryableSubmit(form, { keyFor, run, onSuccess, onError }) {
  let busy = false;
  let lastKey = null;
  async function submit(overrideKey) {
    if (busy) return;
    const key = overrideKey || keyFor();
    lastKey = key;
    busy = true;
    form.setAttribute("aria-busy", "true");
    try {
      const result = await run(key);
      await onSuccess?.(result, key);
      return result;
    } catch (err) {
      onError?.(err, key);
      throw err;
    } finally {
      busy = false;
      form.removeAttribute("aria-busy");
    }
  }
  form.addEventListener("submit", (e) => {
    e.preventDefault();
    submit().catch(() => {}); // 错误已在 onError/notify 中呈现
  });
  return { submit, getLastKey: () => lastKey, isBusy: () => busy };
}

export function list(items, render, empty) {
  const nodes = items.map((item) => {
    const article = document.createElement("article");
    render(article, item);
    return article;
  });
  const container = $("items");
  if (container) container.replaceChildren(...(nodes.length ? nodes : [document.createTextNode(empty)]));
}

export function el(tag, attrs = {}, children = []) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2), v);
    else if (v !== null && v !== undefined) node.setAttribute(k, v);
  }
  for (const child of [].concat(children)) {
    if (child == null) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}
