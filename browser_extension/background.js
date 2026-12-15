try {
  importScripts("i18n.js");
} catch (_e) {}

const DEFAULT_PORT = 17865;
const _bgI18n = typeof globalThis !== "undefined" && globalThis.VTPulseI18n ? globalThis.VTPulseI18n : null;
const _t = (key, vars) => (_bgI18n ? _bgI18n.t(key, vars) : key);

async function syncBgLangFromStorage() {
  if (!_bgI18n) return;
  try {
    const st = await chrome.storage.local.get({ uiLang: "zh-TW" });
    if (st && st.uiLang) _bgI18n.setLang(st.uiLang);
  } catch (_e) {}
}
syncBgLangFromStorage();

async function broadcastUiLanguage(rawLang) {
  const lang = typeof rawLang === "string" ? rawLang.trim() : "";
  if (!lang) return;
  const prevLang = _bgI18n ? _bgI18n.getLang() : "";
  const normLang = _bgI18n ? _bgI18n.setLang(lang) : lang;
  if (prevLang !== normLang) {
    createMenus();
  }
  try {
    const prev = await chrome.storage.local.get({ uiLang: "" });
    if (prev.uiLang !== normLang) {
      await chrome.storage.local.set({ uiLang: normLang });
    }
  } catch (_e) {}
  try {
    const tabs = await chrome.tabs.query({});
    for (const tab of tabs) {
      if (tab && typeof tab.id === "number") {
        chrome.tabs.sendMessage(tab.id, { type: "vtpulse.langChanged", uiLang: normLang }).catch(() => {});
      }
    }
  } catch (_e) {}
}

async function readPairingFile() {
  const response = await fetch(chrome.runtime.getURL("bridge_config.json"), { cache: "no-store" });
  if (!response.ok) throw new Error(_t("pairing_not_ready"));
  const pairing = await response.json();
  const port = Number.parseInt(pairing.port, 10);
  if (!Number.isInteger(port) || port < 1024 || port > 65535 || typeof pairing.token !== "string" || !pairing.token) {
    throw new Error(_t("pairing_invalid"));
  }
  if (typeof pairing.ui_language === "string" && pairing.ui_language.trim()) {
    broadcastUiLanguage(pairing.ui_language.trim()).catch(() => {});
  }
  return { port, token: pairing.token, ui_language: pairing.ui_language || "", manualOverride: false };
}

async function getConfig(forceFile = false) {
  if (forceFile) {
    return await readPairingFile();
  }
  const stored = await chrome.storage.local.get({
    port: DEFAULT_PORT,
    token: "",
    manualOverride: false
  });
  if (stored.manualOverride) return stored;
  try {
    return await readPairingFile();
  } catch (_error) {
    return stored;
  }
}

function bridgeBase(port) {
  const parsed = Number.parseInt(port, 10);
  const safePort = Number.isInteger(parsed) && parsed >= 1024 && parsed <= 65535 ? parsed : DEFAULT_PORT;
  return `http://127.0.0.1:${safePort}`;
}

async function bridgeRequest(path, payload, needsToken = true, retryToken = true) {
  await syncBgLangFromStorage();
  const config = await getConfig(!retryToken);
  const headers = { "Content-Type": "application/json" };
  if (needsToken) {
    if (!config.token) {
      const err = new Error(_t("need_open_app"));
      err.isOffline = true;
      throw err;
    }
    headers["X-Clipper-Token"] = config.token;
  }
  const response = await fetch(`${bridgeBase(config.port)}${path}`, {
    method: payload ? "POST" : "GET",
    headers,
    body: payload ? JSON.stringify(payload) : undefined,
    cache: "no-store"
  });
  let body = {};
  try {
    body = await response.json();
  } catch (_error) {
    body = {};
  }
  if (response.status === 403 && needsToken && retryToken) {
    try {
      await chrome.storage.local.set({ manualOverride: false });
      return await bridgeRequest(path, payload, needsToken, false);
    } catch (_retryErr) {
      // 沿用下方原始錯誤
    }
  }
  if (!response.ok || body.ok === false) {
    throw new Error(body.error || _t("bridge_resp_err", { status: response.status }));
  }
  return body;
}

async function getPing() {
  await syncBgLangFromStorage();
  const config = await getConfig();
  if (!config.token) {
    const err = new Error(_t("no_pairing_info"));
    err.isOffline = true;
    throw err;
  }
  return await bridgeRequest("/api/ping", null, false);
}

async function getDetailedStatus() {
  const res = await bridgeRequest("/api/status", null, true);
  if (res && typeof res.ui_language === "string" && res.ui_language.trim()) {
    broadcastUiLanguage(res.ui_language.trim()).catch(() => {});
  }
  return res;
}

async function stopTask(payload) {
  return await bridgeRequest("/api/stop", payload || { target: "all" }, true);
}

async function setAppLanguage(uiLang) {
  const config = await getConfig(false);
  if (!config.token) {
    return { ok: false, offline: true, ui_language: uiLang };
  }
  const response = await fetch(`${bridgeBase(config.port)}/api/set_language`, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Clipper-Token": config.token },
    body: JSON.stringify({ ui_language: uiLang }),
    cache: "no-store"
  });
  let body = {};
  try {
    body = await response.json();
  } catch (_e) {
    body = {};
  }
  if (response.ok && body.ok !== false && body.ui_language) {
    await broadcastUiLanguage(body.ui_language);
  }
  return body;
}

async function launchMainAppAndWait(timeoutMs = 20000, alreadyTriggered = false) {
  let helperTabId = null;
  if (!alreadyTriggered) {
    try {
      const tab = await chrome.tabs.create({ url: "vtpulse://open", active: true });
      if (tab && tab.id) helperTabId = tab.id;
    } catch (_error) {
      // 忽略建立協定分頁錯誤，交由後續輪詢判定
    }
  }
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    await new Promise((resolve) => setTimeout(resolve, 600));
    try {
      const ping = await getPing();
      if (ping && ping.ok !== false) {
        if (helperTabId !== null) {
          chrome.tabs.remove(helperTabId).catch(() => {});
        }
        return { ok: true, connected: true, state: ping };
      }
    } catch (_error) {
      // 繼續等待主程式啟動
    }
  }
  throw new Error(_t("launch_timeout"));
}

async function requestWithAutoLaunch(fn, autoLaunch = true) {
  try {
    return await fn();
  } catch (error) {
    const msg = String((error && error.message) || "");
    const looksOffline = Boolean(error && error.isOffline) || msg.includes("Failed to fetch") || msg.includes("NetworkError") || msg.includes("開啟 VTPulse");
    if (autoLaunch && looksOffline) {
      await launchMainAppAndWait(12000);
      return await fn();
    }
    throw error;
  }
}

async function sendAction(payload) {
  return await requestWithAutoLaunch(() => bridgeRequest("/api/send_url", payload, true), true);
}

async function sendRange(payload) {
  return await requestWithAutoLaunch(() => bridgeRequest("/api/send_range", payload, true), true);
}

async function sendBatch(payload) {
  return await requestWithAutoLaunch(() => bridgeRequest("/api/send_urls_batch", payload, true), true);
}

async function sendMarker(payload) {
  return await bridgeRequest("/api/add_marker", payload, true);
}

async function openSettings() {
  return await requestWithAutoLaunch(() => bridgeRequest("/api/open_settings", {}, true), true);
}

async function focusApp() {
  return await requestWithAutoLaunch(() => bridgeRequest("/api/focus", {}, true), true);
}

function createMenus() {
  chrome.contextMenus.removeAll(() => {
    chrome.contextMenus.create({
      id: "clipper-load-stream",
      title: _t("menu_load_stream"),
      contexts: ["page", "link"]
    });
    chrome.contextMenus.create({
      id: "clipper-download-video",
      title: _t("menu_download_video"),
      contexts: ["page", "link"]
    });
    chrome.contextMenus.create({
      id: "clipper-download-media",
      title: _t("menu_download_media"),
      contexts: ["page", "link", "image"]
    });
  });
}

chrome.runtime.onInstalled.addListener(createMenus);
chrome.runtime.onStartup.addListener(createMenus);

chrome.contextMenus.onClicked.addListener((info, tab) => {
  const url = info.srcUrl || info.linkUrl || info.pageUrl || (tab && tab.url) || "";
  const actions = {
    "clipper-load-stream": "load_stream",
    "clipper-download-video": "download_video",
    "clipper-download-media": "download_media"
  };
  const action = actions[info.menuItemId];
  if (!url || !action) return;
  sendAction({ url, action, mode: "direct", title: (tab && tab.title) || "" }).catch((error) => {
    console.warn("VTPulse bridge:", error.message);
  });
});

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (!message || typeof message.type !== "string") return false;
  if (message.type === "bridge.ping") {
    getPing().then(sendResponse).catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }
  if (message.type === "bridge.status") {
    getDetailedStatus().then(sendResponse).catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }
  if (message.type === "bridge.stop") {
    stopTask(message.payload || { target: "all" }).then(sendResponse).catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }
  if (message.type === "bridge.launch_app") {
    launchMainAppAndWait(20000, Boolean(message.alreadyTriggered)).then(sendResponse).catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }
  if (message.type === "bridge.focus") {
    focusApp().then(sendResponse).catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }
  if (message.type === "bridge.send_url") {
    sendAction(message.payload || {}).then(sendResponse).catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }
  if (message.type === "bridge.send_range") {
    sendRange(message.payload || {}).then(sendResponse).catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }
  if (message.type === "bridge.send_urls_batch") {
    sendBatch(message.payload || {}).then(sendResponse).catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }
  if (message.type === "bridge.open_settings") {
    openSettings().then(sendResponse).catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }
  if (message.type === "bridge.broadcast_lang") {
    broadcastUiLanguage(message.uiLang || "").then(() => sendResponse({ ok: true })).catch(() => sendResponse({ ok: false }));
    return true;
  }
  if (message.type === "bridge.set_language") {
    setAppLanguage(message.uiLang || "").then(sendResponse).catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }
  if (message.type === "bridge.add_marker") {
    sendMarker(message.payload || {}).then(sendResponse).catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }
  return false;
});

chrome.tabs.onActivated.addListener(() => {
  getDetailedStatus().catch(() => {});
});
