// CNNC Token Bridge (local)
// 仅读取 one.cnncecp.com 的 token cookie，并 POST 到本机 Dashboard。
// 不写入任何外部网络；不在 storage 中保存 token 明文（只存 SHA-256 去重）。
const DASHBOARD = "http://127.0.0.1:8765";
const PORTAL = "https://one.cnncecp.com/";
const LAST_HASH_KEY = "cnnc_last_imported_token_hash";

function badge(text, color) {
  try {
    chrome.action.setBadgeText({ text });
    chrome.action.setBadgeBackgroundColor({ color });
    if (text) {
      setTimeout(() => chrome.action.setBadgeText({ text: "" }), 8000);
    }
  } catch (_) { /* service worker 被回收时忽略 */ }
}

async function sha256(text) {
  const data = new TextEncoder().encode(text);
  const digest = await crypto.subtle.digest("SHA-256", data);
  return Array.from(new Uint8Array(digest))
    .map((b) => b.toString(16).padStart(2, "0")).join("");
}

async function importToken(token, force) {
  if (!token || !token.startsWith("AT-") || token.startsWith("TEMP-")) {
    return { ok: false, reason: "bad_token", tokenFound: Boolean(token) };
  }
  const tokenLen = token.length;
  try {
    const hash = await sha256(token);
    const stored = await chrome.storage.local.get(LAST_HASH_KEY);
    if (!force && stored[LAST_HASH_KEY] === hash) {
      return { ok: true, skipped: true, tokenLen };
    }

    const ctxRes = await fetch(DASHBOARD + "/dashboard/api/operator-context",
                               { cache: "no-store" });
    if (!ctxRes.ok) {
      return { ok: false, reason: "operator_context_http",
               httpStatus: ctxRes.status, tokenLen };
    }
    const ctx = await ctxRes.json();
    const action = String((ctx && ctx.action_token) || "");
    if (!action) {
      return { ok: false, reason: "action_token_missing", tokenLen };
    }

    const res = await fetch(DASHBOARD + "/dashboard/api/cnnc-auth/import-token", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Dashboard-Action-Token": action,
      },
      body: JSON.stringify({ token }),
    });
    if (!res.ok) {
      return { ok: false, reason: "import_http", httpStatus: res.status, tokenLen };
    }
    await chrome.storage.local.set({ [LAST_HASH_KEY]: hash });
    badge("OK", "#0a7d32");
    return { ok: true, tokenLen };
  } catch (e) {
    return { ok: false, reason: "fetch_failed", tokenLen,
             detail: String((e && e.message) || e).slice(0, 200) };
  }
}

async function captureDetailed(force) {
  try {
    const cookie = await chrome.cookies.get({ url: PORTAL, name: "token" });
    if (!cookie || !cookie.value) {
      return { ok: false, reason: "no_token", tokenFound: false };
    }
    return await importToken(cookie.value, force);
  } catch (e) {
    return { ok: false, reason: "cookie_read_failed",
             detail: String((e && e.message) || e).slice(0, 200) };
  }
}

async function capture(force) {
  const result = await captureDetailed(force);
  if (!result.ok) badge("ERR", "#b00020");
  return result;
}

// popup 里的“抓取当前 token 并导入”走这里。
chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (msg && msg.type === "capture") {
    captureDetailed(Boolean(msg.force)).then(sendResponse);
    return true; // 异步 sendResponse
  }
  return false;
});

// 登录成功/刷新 token 时自动捕获；发送到本机 Dashboard。
chrome.cookies.onChanged.addListener((info) => {
  try {
    if (info.removed || !info.cookie) return;
    const c = info.cookie;
    if (c.name !== "token") return;
    if (!String(c.domain || "").includes("cnncecp")) return;
    if (!c.value || c.value.startsWith("TEMP-")) return;
    importToken(c.value, false).then((r) => {
      if (!r.ok) badge("ERR", "#b00020");
    });
  } catch (_) { /* 忽略 */ }
});

chrome.runtime.onInstalled.addListener(() => capture(true));
chrome.runtime.onStartup.addListener(() => capture(true));
