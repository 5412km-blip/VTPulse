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
    chrome.storage.local.get({ uiLang: "", uiLangManual: false }).then((st) => {
      if (!st.uiLangManual && !st.uiLang) {
        broadcastUiLanguage(pairing.ui_language.trim()).catch(() => {});
      }
    }).catch(() => {});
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
  if (response.status === 403 && needsToken && retryToken && !body.local_only_blocked) {
    try {
      await chrome.storage.local.set({ manualOverride: false });
      return await bridgeRequest(path, payload, needsToken, false);
    } catch (_retryErr) {
      // 沿用下方原始錯誤
    }
  }
  if (!response.ok || body.ok === false) {
    const err = new Error(body.error || _t("bridge_resp_err", { status: response.status }));
    err.status = response.status;
    err.localOnlyBlocked = Boolean(body.local_only_blocked);
    throw err;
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

const IMAGE_FOLDERS_CACHE_KEY = "vtpulseImageFoldersCache";
const IMAGE_FOLDER_COLORS_CACHE_KEY = "vtpulseImageFolderColorsCache";
const SAFE_HEX_COLOR_RE = /^#[0-9a-fA-F]{6}$/;

function sanitizeFolderColorsMap(raw) {
  const out = {};
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return out;
  let count = 0;
  for (const [rawKey, rawVal] of Object.entries(raw)) {
    const key = typeof rawKey === "string" ? rawKey.trim() : "";
    const val = typeof rawVal === "string" ? rawVal.trim() : "";
    if (!key || !SAFE_HEX_COLOR_RE.test(val)) continue;
    out[key] = val.toUpperCase();
    count += 1;
    if (count >= 500) break;
  }
  return out;
}

async function fetchMediaFolders(scope = "image") {
  const safeScope = String(scope || "image").trim().toLowerCase() === "video" ? "video" : "image";
  try {
    const res = await bridgeRequest(`/api/media_folders?scope=${encodeURIComponent(safeScope)}`, null, true);
    const folders = Array.isArray(res && res.folders)
      ? res.folders.filter((item) => typeof item === "string" && item.trim())
      : [];
    const folderColors = sanitizeFolderColorsMap(res && res.folder_colors);
    if (safeScope === "image") {
      try {
        await chrome.storage.local.set({
          [IMAGE_FOLDERS_CACHE_KEY]: folders,
          [IMAGE_FOLDER_COLORS_CACHE_KEY]: folderColors
        });
      } catch (_e) {}
    }
    return { ok: true, scope: safeScope, count: folders.length, folders, folder_colors: folderColors };
  } catch (error) {
    const msg = String((error && error.message) || "");
    const isOffline = Boolean(error && error.isOffline) || msg.includes("Failed to fetch") || msg.includes("NetworkError");
    let cached = [];
    let cachedColors = {};
    if (safeScope === "image") {
      try {
        const st = await chrome.storage.local.get({
          [IMAGE_FOLDERS_CACHE_KEY]: [],
          [IMAGE_FOLDER_COLORS_CACHE_KEY]: {}
        });
        if (Array.isArray(st && st[IMAGE_FOLDERS_CACHE_KEY])) {
          cached = st[IMAGE_FOLDERS_CACHE_KEY].filter((item) => typeof item === "string" && item.trim());
        }
        cachedColors = sanitizeFolderColorsMap(st && st[IMAGE_FOLDER_COLORS_CACHE_KEY]);
      } catch (_e) {}
    }
    return {
      ok: false,
      offline: isOffline,
      scope: safeScope,
      folders: cached,
      folder_colors: cachedColors,
      error: msg || _t("need_open_app")
    };
  }
}

async function createMediaFolder(scope = "image", folder = "") {
  const safeScope = String(scope || "image").trim().toLowerCase() === "video" ? "video" : "image";
  const rawFolder = typeof folder === "string" ? folder.trim() : "";
  try {
    const res = await bridgeRequest("/api/media_folders", { scope: safeScope, folder: rawFolder }, true);
    const folders = Array.isArray(res && res.folders)
      ? res.folders.filter((item) => typeof item === "string" && item.trim())
      : [];
    const hasColors = Boolean(res && typeof res.folder_colors === "object" && res.folder_colors !== null);
    const folderColors = hasColors ? sanitizeFolderColorsMap(res.folder_colors) : null;
    if (safeScope === "image") {
      try {
        const cacheUpdate = { [IMAGE_FOLDERS_CACHE_KEY]: folders };
        if (folderColors !== null) {
          cacheUpdate[IMAGE_FOLDER_COLORS_CACHE_KEY] = folderColors;
        }
        await chrome.storage.local.set(cacheUpdate);
      } catch (_e) {}
    }
    return {
      ok: true,
      scope: safeScope,
      folder: String((res && res.folder) || rawFolder),
      count: folders.length,
      folders,
      ...(folderColors !== null ? { folder_colors: folderColors } : {})
    };
  } catch (error) {
    const msg = String((error && error.message) || "");
    const isOffline = Boolean(error && error.isOffline) || msg.includes("Failed to fetch") || msg.includes("NetworkError");
    return {
      ok: false,
      offline: isOffline,
      local_only_blocked: Boolean(error && error.localOnlyBlocked),
      status: Number(error && error.status) || 0,
      error: msg || _t("err_send_fail")
    };
  }
}

async function saveDraggedMedia(payload) {
  const safePayload = payload && typeof payload === "object" ? { ...payload } : {};
  safePayload.action = "download_media";
  safePayload.mode = "direct";
  try {
    const res = await bridgeRequest("/api/send_url", safePayload, true);
    return { ok: true, ...(res && typeof res === "object" ? res : {}) };
  } catch (error) {
    const msg = String((error && error.message) || "");
    const isOffline = Boolean(error && error.isOffline) || msg.includes("Failed to fetch") || msg.includes("NetworkError");
    return {
      ok: false,
      offline: isOffline,
      local_only_blocked: Boolean(error && error.localOnlyBlocked),
      status: Number(error && error.status) || 0,
      error: msg || _t("err_send_fail")
    };
  }
}

async function getDetailedStatus() {
  const res = await bridgeRequest("/api/status", null, true);
  if (res && typeof res.ui_language === "string" && res.ui_language.trim()) {
    try {
      const st = await chrome.storage.local.get({ uiLangManual: false });
      const keepManual = Boolean(st && st.uiLangManual) && !Boolean(res.language_locked);
      if (!keepManual) {
        broadcastUiLanguage(res.ui_language.trim()).catch(() => {});
      }
    } catch (_e) {
      broadcastUiLanguage(res.ui_language.trim()).catch(() => {});
    }
  }
  fetchMediaFolders("image").catch(() => {});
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
    await chrome.storage.local.set({ uiLangManual: false }).catch(() => {});
    await broadcastUiLanguage(body.ui_language);
  }
  return body;
}

async function syncPluginLangToAppOnLaunch() {
  try {
    const st = await chrome.storage.local.get({ uiLang: "" });
    const rawLang = typeof st.uiLang === "string" ? st.uiLang.trim() : "";
    if (!rawLang) return;
    const normLang = _bgI18n ? _bgI18n.normalizeLang(rawLang) : rawLang;
    const res = await setAppLanguage(normLang);
    if (res && res.ok !== false && !res.locked) {
      await chrome.storage.local.set({ uiLang: normLang, uiLangManual: false }).catch(() => {});
    }
  } catch (_e) {
    // 語系同步失敗不阻斷主程式啟動或後續任務
  }
}

async function launchMainAppAndWait(timeoutMs = 20000, alreadyTriggered = false) {
  let helperTabId = null;
  if (!alreadyTriggered) {
    try {
      let launchUrl = "vtpulse://open";
      try {
        const st = await chrome.storage.local.get({ uiLang: "" });
        const rawLang = typeof st.uiLang === "string" ? st.uiLang.trim() : "";
        if (rawLang) {
          const normLang = _bgI18n ? _bgI18n.normalizeLang(rawLang) : rawLang;
          launchUrl = `vtpulse://open?lang=${encodeURIComponent(normLang)}`;
        }
      } catch (_langErr) {}
      const tab = await chrome.tabs.create({ url: launchUrl, active: true });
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
        await syncPluginLangToAppOnLaunch();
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

function normalizedSeekKey(rawUrl) {
  try {
    const url = new URL(rawUrl);
    if (url.hostname.endsWith("youtu.be")) return `youtube:${url.pathname.split("/").filter(Boolean)[0] || ""}`;
    if (url.hostname.includes("youtube.com")) {
      if (url.pathname === "/watch") return `youtube:${url.searchParams.get("v") || ""}`;
      const match = url.pathname.match(/^\/(?:shorts|live|embed)\/([^/?]+)/);
      return match ? `youtube:${match[1]}` : "";
    }
    if (url.hostname.includes("twitch.tv")) {
      const vod = url.pathname.match(/(?:^|\/)videos\/(\d+)/);
      if (vod) return `twitch:${vod[1]}`;
      const clip = url.pathname.match(/(?:^|\/)clip\/([^/]+)/);
      return clip ? `twitch-clip:${clip[1]}` : "";
    }
    if (url.hostname.startsWith("live.bilibili.com")) return `bilibili-live:${url.pathname.split("/").filter(Boolean)[0] || ""}`;
    if (url.hostname.includes("bilibili.com")) {
      const match = url.pathname.match(/(BV[0-9A-Za-z]+|av\d+)/i);
      return match ? `bilibili:${match[1]}` : "";
    }
    if (/^(?:www\.)?(?:x|twitter)\.com$/.test(url.hostname)) {
      const status = url.pathname.match(/\/status\/(\d+)/);
      return status ? `x:${status[1]}` : "";
    }
  } catch (_e) { return ""; }
  return "";
}

async function activateSeekTab(tab) {
  if (!tab || typeof tab.id !== "number") return false;
  try {
    await chrome.tabs.update(tab.id, { active: true });
  } catch (_e) {
    return false;
  }
  if (typeof tab.windowId !== "number") return false;
  try {
    // Focusing a minimized Chrome window restores its previous normal/maximized state.
    // Do not set state="normal": that would unmaximize a maximized browser window.
    await chrome.windows.get(tab.windowId);
    await chrome.windows.update(tab.windowId, { focused: true });
    return true;
  } catch (_e) {
    return false;
  }
}

async function pollSeekForTab(senderTab) {
  const senderKey = normalizedSeekKey(senderTab.url || "");
  if (!senderKey) return { ok: true, pending: false };
  const cmd = await bridgeRequest(`/api/seek_next?video_key=${encodeURIComponent(senderKey)}`, null, true);
  if (!cmd || !cmd.command || !senderTab || typeof senderTab.id !== "number") return { ok: true, pending: false };
  const targetKey = normalizedSeekKey(cmd.command.url);
  let result = { tab_found: false };
  try {
    const tabs = await chrome.tabs.query({});
    const match = tabs.find((tab) => tab && normalizedSeekKey(tab.url || "") === targetKey);
    if (match) {
      const windowFocused = await activateSeekTab(match);
      const response = await chrome.tabs.sendMessage(match.id, { type: "SEEK_VIDEO", seek_sec: cmd.command.seek_sec, autoplay: true });
      if (response && response.ok) {
        result = {
          tab_found: true,
          tab_id: match.id,
          tab_title: String(match.title || ""),
          window_focused: windowFocused,
        };
      }
    }
  } catch (_e) {}
  await bridgeRequest("/api/seek_ack", { seq: cmd.command.seq, ...result }, true).catch(() => {});
  return { ok: true, pending: false };
}

async function openSettings() {
  return await requestWithAutoLaunch(() => bridgeRequest("/api/open_settings", {}, true), true);
}

async function focusApp() {
  return await requestWithAutoLaunch(() => bridgeRequest("/api/focus", {}, true), true);
}

const IMAGE_OR_STATIC_EXT_RE = /\.(?:jpe?g|png|webp|gif|svg|avif|ico|bmp|tiff?|css|js|mjs|woff2?|ttf|otf|eot|map)(?:$|[?#])/i;
const AVATAR_OR_IMAGE_HOST_RE = /(?:^|\.)(?:yt3\.ggpht\.com|yt3\.googleusercontent\.com|pbs\.twimg\.com\/profile_(?:images|banners)|abs\.twimg\.com|static-cdn\.jtvnw\.net\/jtv_user_pictures|i\d*\.hdslb\.com\/bfs\/face|avatars\.githubusercontent\.com)/i;
const TWITCH_GENERIC_LOGO_RE = /(?:ttv-static-metadata|twitch[_-]?logo|static\.twitchcdn\.net\/assets\/|static-cdn\.jtvnw\.net\/jtv_user_pictures\/xarth\/|jtvnw\.net\/[^?#]*(?:default[_-]?share|og[_-]?image|twitch[_-]?share))/i;
const MAJOR_VIDEO_HOST_RE = /(?:^|\.)(?:youtube\.com|youtu\.be|twitch\.tv|bilibili\.com|b23\.tv|x\.com|twitter\.com|instagram\.com|facebook\.com|fb\.watch|tiktok\.com|douyin\.com|threads\.net|threads\.com|nicovideo\.jp|vimeo\.com|dailymotion\.com|weibo\.com)$/i;
const MEDIA_STREAM_EXT_RE = /\.(?:m3u8|mpd|mp4|webm|m4v|mov|mp3|m4a|aac|ogg|opus|flv|ts)(?:$|[?#])/i;
const EMBED_PLAYER_IFRAME_RE = /(?:youtube\.com\/embed\/|youtube-nocookie\.com\/embed\/|player\.vimeo\.com\/video\/|player\.twitch\.tv\/|player\.bilibili\.com\/|dailymotion\.com\/embed\/|players\.brightcove\.net\/|jwplatform\.com\/|v\.qq\.com\/txp\/|embed\.|\/embed\/|\/player\/)/i;
const MAX_MEDIA_CACHE_PER_TAB = 20;
const MAX_MEDIA_CACHE_TABS = 60;
const tabMediaCache = new Map();

function isHttpUrl(rawUrl) {
  try {
    const u = new URL(String(rawUrl || "").trim());
    return u.protocol === "http:" || u.protocol === "https:";
  } catch (_e) {
    return false;
  }
}

function isLikelyImageOrStaticUrl(rawUrl) {
  const s = String(rawUrl || "").trim();
  if (!s) return false;
  if (/^data:image\//i.test(s)) return true;
  if (!isHttpUrl(s)) return false;
  try {
    const u = new URL(s);
    const pathAndQuery = `${u.pathname}${u.search}`;
    if (IMAGE_OR_STATIC_EXT_RE.test(u.pathname)) return true;
    const fmt = (u.searchParams.get("format") || u.searchParams.get("ext") || "").toLowerCase();
    if (["jpg", "jpeg", "png", "webp", "gif", "svg", "avif", "ico", "bmp"].includes(fmt)) return true;
    const hostPath = `${u.hostname}${u.pathname}`;
    if (AVATAR_OR_IMAGE_HOST_RE.test(hostPath)) return true;
    if (/\/(?:avatar|profile_images|user_pictures|emojis|stickers)\//i.test(pathAndQuery) && !MEDIA_STREAM_EXT_RE.test(u.pathname)) {
      return true;
    }
  } catch (_e) {
    return false;
  }
  return false;
}

function isMajorVideoPlatformUrl(rawUrl) {
  if (!isHttpUrl(rawUrl)) return false;
  try {
    const u = new URL(String(rawUrl || "").trim());
    return MAJOR_VIDEO_HOST_RE.test(u.hostname.toLowerCase());
  } catch (_e) {
    return false;
  }
}

function isDirectVideoLinkUrl(rawUrl) {
  if (!isHttpUrl(rawUrl)) return false;
  if (isLikelyImageOrStaticUrl(rawUrl)) return false;
  try {
    const u = new URL(String(rawUrl || "").trim());
    const host = u.hostname.toLowerCase();
    const pathname = u.pathname || "";
    if (host.endsWith("youtu.be")) return pathname.split("/").filter(Boolean).length >= 1;
    if (host.includes("youtube.com")) {
      if (pathname === "/watch" && Boolean(u.searchParams.get("v"))) return true;
      return /^\/(?:shorts|live|embed)\/[^/?]+/.test(pathname);
    }
    if (host.includes("twitch.tv")) {
      return /(?:^|\/)(?:videos\/\d+|clip\/[^/?]+)/.test(pathname);
    }
    if (host.includes("bilibili.com")) {
      return /\/video\/(?:BV[0-9A-Za-z]+|av\d+)/i.test(pathname);
    }
    if (/^(?:www\.)?(?:x|twitter)\.com$/.test(host)) {
      return /\/status\/\d+/.test(pathname);
    }
    if (MEDIA_STREAM_EXT_RE.test(pathname)) return true;
  } catch (_e) {
    return false;
  }
  return false;
}

function classifySniffedMediaUrl(rawUrl, contentType = "") {
  if (!isHttpUrl(rawUrl)) return null;
  if (isLikelyImageOrStaticUrl(rawUrl)) return null;
  let u;
  try {
    u = new URL(String(rawUrl || "").trim());
  } catch (_e) {
    return null;
  }
  const host = u.hostname.toLowerCase();
  const pathname = u.pathname.toLowerCase();
  // 主流平台分段串流交由 yt-dlp 直接解析原始網頁網址，不搶用片段 URL
  if (host.endsWith("googlevideo.com") || host.endsWith("ttvnw.net")) return null;
  if (pathname.endsWith(".ts") && (u.searchParams.has("seg") || u.searchParams.has("sq") || /seg[-_]?\d+/i.test(pathname))) {
    return null;
  }
  const mime = String(contentType || "").split(";")[0].trim().toLowerCase();
  if (mime.startsWith("image/") || mime === "text/css" || mime.includes("javascript") || mime.startsWith("font/")) {
    return null;
  }
  const isPlaylistMime = mime === "application/vnd.apple.mpegurl" || mime === "application/x-mpegurl" || mime === "application/dash+xml";
  const isPlaylistExt = /\.(?:m3u8|mpd)(?:$|[?#])/i.test(pathname);
  if (isPlaylistMime || isPlaylistExt) {
    return { url: u.toString(), mime: mime || (pathname.endsWith(".mpd") ? "application/dash+xml" : "application/vnd.apple.mpegurl"), kind: "manifest", score: 100 };
  }
  const isAvMime = mime.startsWith("video/") || mime.startsWith("audio/");
  const isAvExt = /\.(?:mp4|webm|m4v|mov|mp3|m4a|aac|ogg|opus|flv)(?:$|[?#])/i.test(pathname);
  if (isAvMime || isAvExt) {
    const isAudio = mime.startsWith("audio/") || /\.(?:mp3|m4a|aac|ogg|opus)(?:$|[?#])/i.test(pathname);
    return { url: u.toString(), mime: mime || (isAudio ? "audio/mpeg" : "video/mp4"), kind: isAudio ? "audio" : "video", score: isAudio ? 70 : 85 };
  }
  return null;
}

function recordTabMediaCandidate(tabId, entry) {
  if (typeof tabId !== "number" || tabId < 0 || !entry || !entry.url) return;
  let list = tabMediaCache.get(tabId);
  if (!list) {
    if (tabMediaCache.size >= MAX_MEDIA_CACHE_TABS) {
      const oldestKey = tabMediaCache.keys().next().value;
      if (oldestKey !== undefined) tabMediaCache.delete(oldestKey);
    }
    list = [];
    tabMediaCache.set(tabId, list);
  }
  const idx = list.findIndex((it) => it.url === entry.url);
  if (idx >= 0) list.splice(idx, 1);
  list.push({ ...entry, ts: Date.now() });
  if (list.length > MAX_MEDIA_CACHE_PER_TAB) {
    list.splice(0, list.length - MAX_MEDIA_CACHE_PER_TAB);
  }
}

function getTabMediaCandidates(tabId) {
  if (typeof tabId !== "number" || tabId < 0) return [];
  const list = tabMediaCache.get(tabId);
  if (!Array.isArray(list) || !list.length) return [];
  return [...list].sort((a, b) => (b.score || 0) - (a.score || 0) || (b.ts || 0) - (a.ts || 0));
}

function clearTabMediaCache(tabId) {
  if (typeof tabId === "number") tabMediaCache.delete(tabId);
}

function probeEmbeddedMediaInFrame() {
  const results = [];
  const seen = new Set();
  const pushCandidate = (rawUrl, kind, score, extra = {}) => {
    const s = String(rawUrl || "").trim();
    if (!s || /^blob:|^data:|^javascript:|^about:/i.test(s)) return;
    let abs = "";
    try {
      const u = new URL(s, location.href);
      if (u.protocol !== "http:" && u.protocol !== "https:") return;
      abs = u.toString();
    } catch (_e) {
      return;
    }
    if (seen.has(abs)) return;
    seen.add(abs);
    results.push({ url: abs, kind, score, frameUrl: location.href, ...extra });
  };

  try {
    const mediaEls = Array.from(document.querySelectorAll("video, audio"));
    for (const el of mediaEls) {
      const tag = String(el.tagName || "").toLowerCase();
      const playing = !el.paused && !el.ended && el.readyState > 0;
      const rect = typeof el.getBoundingClientRect === "function" ? el.getBoundingClientRect() : { width: 0, height: 0 };
      const area = Math.max(0, (rect.width || 0) * (rect.height || 0));
      const baseScore = (tag === "video" ? 90 : 75) + (playing ? 30 : 0) + (area > 40000 ? 15 : 0);
      if (el.currentSrc) pushCandidate(el.currentSrc, tag, baseScore + 5, { playing });
      if (el.src) pushCandidate(el.src, tag, baseScore, { playing });
      const sources = Array.from(el.querySelectorAll("source"));
      for (const srcEl of sources) {
        if (srcEl.src) pushCandidate(srcEl.src, tag, baseScore - 2, { playing });
      }
    }
  } catch (_e) {}

  try {
    const iframes = Array.from(document.querySelectorAll("iframe[src]"));
    for (const ifr of iframes) {
      const rawSrc = ifr.getAttribute("src") || ifr.src || "";
      if (!rawSrc) continue;
      if (/(?:youtube\.com\/embed\/|youtube-nocookie\.com\/embed\/|player\.vimeo\.com\/video\/|player\.twitch\.tv\/|player\.bilibili\.com\/|dailymotion\.com\/embed\/|players\.brightcove\.net\/|jwplatform\.com\/|v\.qq\.com\/txp\/|embed\.|\/embed\/|\/player\/)/i.test(rawSrc)) {
        pushCandidate(rawSrc, "iframe", 88);
      }
    }
  } catch (_e) {}

  return results;
}

function resolveContextMenuTarget(info, tab, extras = {}) {
  const safeInfo = info || {};
  const actionMap = {
    "clipper-load-stream": "load_stream",
    "clipper-download-video": "download_video",
    "clipper-download-media": "download_media"
  };
  const action = actionMap[safeInfo.menuItemId] || "";
  if (!action) return { ok: false, blocked: false, reason: "" };

  const tabUrl = (tab && isHttpUrl(tab.url)) ? String(tab.url).trim() : "";
  const pageUrl = isHttpUrl(safeInfo.pageUrl) ? String(safeInfo.pageUrl).trim() : tabUrl;
  const frameUrl = isHttpUrl(safeInfo.frameUrl) ? String(safeInfo.frameUrl).trim() : "";
  const linkUrl = isHttpUrl(safeInfo.linkUrl) ? String(safeInfo.linkUrl).trim() : "";
  const rawSrc = String(safeInfo.srcUrl || "").trim();
  const srcIsBlobOrData = /^(?:blob|data):/i.test(rawSrc);
  const srcHttpUrl = (!srcIsBlobOrData && isHttpUrl(rawSrc)) ? rawSrc : "";
  const userAgent = String(extras.userAgent || (typeof navigator !== "undefined" && navigator.userAgent) || "").trim();
  const referer = pageUrl || tabUrl || frameUrl || "";

  // 圖片／GIF 下載維持直接取 srcUrl -> linkUrl -> pageUrl
  if (action === "download_media") {
    const mediaTarget = srcHttpUrl || linkUrl || pageUrl || tabUrl;
    if (!mediaTarget) return { ok: false, blocked: false, reason: "" };
    return { ok: true, action, url: mediaTarget, referer, page_url: pageUrl, user_agent: userAgent };
  }

  // 第一層防呆：對著頭像／圖片執行「下載影片」或「直播一條龍」時立即攔截
  // 例外：若該圖片外層包著明確的單支影片連結（例如 YouTube 首頁影片縮圖），則取該影片連結
  if (safeInfo.mediaType === "image") {
    if (linkUrl && isDirectVideoLinkUrl(linkUrl)) {
      return { ok: true, action, url: linkUrl, referer, page_url: pageUrl, user_agent: userAgent };
    }
    return { ok: false, blocked: true, reason: _t("err_target_is_image") };
  }
  if (srcHttpUrl && isLikelyImageOrStaticUrl(srcHttpUrl)) {
    if (linkUrl && isDirectVideoLinkUrl(linkUrl)) {
      return { ok: true, action, url: linkUrl, referer, page_url: pageUrl, user_agent: userAgent };
    }
    return { ok: false, blocked: true, reason: _t("err_target_is_image") };
  }
  if (!srcHttpUrl && linkUrl && isLikelyImageOrStaticUrl(linkUrl)) {
    return { ok: false, blocked: true, reason: _t("err_target_is_image") };
  }

  // 主流影音平台優先（含解決 YouTube <video> srcUrl 為 blob: 導致無法下載的問題）
  if (linkUrl && isMajorVideoPlatformUrl(linkUrl) && isDirectVideoLinkUrl(linkUrl)) {
    return { ok: true, action, url: linkUrl, referer, page_url: pageUrl, user_agent: userAgent };
  }
  if (frameUrl && isMajorVideoPlatformUrl(frameUrl)) {
    return { ok: true, action, url: frameUrl, referer, page_url: pageUrl, user_agent: userAgent };
  }
  if (pageUrl && isMajorVideoPlatformUrl(pageUrl)) {
    return { ok: true, action, url: pageUrl, referer, page_url: pageUrl, user_agent: userAgent };
  }
  if (tabUrl && isMajorVideoPlatformUrl(tabUrl)) {
    return { ok: true, action, url: tabUrl, referer, page_url: pageUrl, user_agent: userAgent };
  }

  // 非主流網站（如新聞站 UDN、互動站 Riyar Digital）：
  // 1) 右鍵直接命中的非 blob 有效影音直連
  if (srcHttpUrl && !isLikelyImageOrStaticUrl(srcHttpUrl)) {
    return { ok: true, action, url: srcHttpUrl, referer, page_url: pageUrl, user_agent: userAgent };
  }

  // 2) DOM 與跨框架 (allFrames) 探測候選
  const domCandidates = Array.isArray(extras.domCandidates) ? extras.domCandidates : [];
  const validDom = domCandidates
    .filter((c) => c && isHttpUrl(c.url) && !isLikelyImageOrStaticUrl(c.url))
    .sort((a, b) => (b.score || 0) - (a.score || 0));
  if (validDom.length) {
    return {
      ok: true,
      action,
      url: validDom[0].url,
      referer: validDom[0].frameUrl || referer,
      page_url: pageUrl,
      user_agent: userAgent
    };
  }

  // 3) webRequest 網路媒體請求嗅探快取（處理 DOM 僅有 blob: 的 HLS/DASH/MP4 內嵌串流）
  const sniffedCandidates = Array.isArray(extras.sniffedCandidates) ? extras.sniffedCandidates : [];
  const validSniffed = sniffedCandidates
    .filter((c) => c && isHttpUrl(c.url) && !isLikelyImageOrStaticUrl(c.url))
    .sort((a, b) => (b.score || 0) - (a.score || 0) || (b.ts || 0) - (a.ts || 0));
  if (validSniffed.length) {
    return {
      ok: true,
      action,
      url: validSniffed[0].url,
      referer,
      page_url: pageUrl,
      user_agent: userAgent
    };
  }

  // 4) 最後退回 linkUrl（非圖片）或頁面／分頁網址
  const fallbackUrl = (linkUrl && !isLikelyImageOrStaticUrl(linkUrl)) ? linkUrl : (pageUrl || tabUrl);
  if (!fallbackUrl) return { ok: false, blocked: false, reason: "" };
  return { ok: true, action, url: fallbackUrl, referer, page_url: pageUrl, user_agent: userAgent };
}

async function probeTabEmbeddedMedia(tabId) {
  if (typeof tabId !== "number" || tabId < 0 || !chrome.scripting || typeof chrome.scripting.executeScript !== "function") {
    return [];
  }
  try {
    const frames = await chrome.scripting.executeScript({
      target: { tabId, allFrames: true },
      func: probeEmbeddedMediaInFrame
    });
    const merged = [];
    if (Array.isArray(frames)) {
      for (const fr of frames) {
        if (fr && Array.isArray(fr.result)) {
          merged.push(...fr.result);
        }
      }
    }
    return merged;
  } catch (_e) {
    return [];
  }
}

async function showTabNotice(tabId, message, isError = false) {
  if (!message || typeof tabId !== "number" || tabId < 0 || !chrome.scripting || typeof chrome.scripting.executeScript !== "function") {
    return;
  }
  try {
    await chrome.scripting.executeScript({
      target: { tabId },
      args: [String(message), Boolean(isError)],
      func: (text, errFlag) => {
        try {
          let host = document.getElementById("vtpulse-bg-notice-host");
          if (!host) {
            host = document.createElement("div");
            host.id = "vtpulse-bg-notice-host";
            host.style.cssText = "all:initial;position:fixed;top:16px;right:18px;z-index:2147483647;pointer-events:none;";
            const sr = host.attachShadow({ mode: "open" });
            sr.innerHTML = `<style>.n{font-family:"Microsoft JhengHei UI","Noto Sans TC",sans-serif;max-width:380px;padding:10px 14px;color:#fff;background:rgba(15,23,42,.95);border:1px solid #3b82f6;border-radius:8px;box-shadow:0 8px 24px rgba(0,0,0,.35);font-size:13px;font-weight:600;line-height:1.45;opacity:0;transform:translateY(-6px);transition:opacity .16s,transform .16s}.n.show{opacity:1;transform:translateY(0)}.n.err{background:rgba(153,27,27,.96);border-color:#f87171}</style><div class="n" role="status"></div>`;
            document.documentElement.appendChild(host);
          }
          const el = host.shadowRoot && host.shadowRoot.querySelector(".n");
          if (!el) return;
          el.textContent = text;
          el.classList.toggle("err", Boolean(errFlag));
          el.classList.add("show");
          if (window.__vtpNoticeTimer) clearTimeout(window.__vtpNoticeTimer);
          window.__vtpNoticeTimer = setTimeout(() => { el.classList.remove("show"); }, 3200);
        } catch (_e) {}
      }
    });
  } catch (_e) {}
}

if (typeof chrome !== "undefined" && chrome.webRequest) {
  try {
    if (chrome.webRequest.onBeforeRequest) {
      chrome.webRequest.onBeforeRequest.addListener(
        (details) => {
          if (!details || typeof details.tabId !== "number" || details.tabId < 0) return;
          const hit = classifySniffedMediaUrl(details.url, "");
          if (hit) recordTabMediaCandidate(details.tabId, { ...hit, frameId: details.frameId || 0 });
        },
        { urls: ["http://*/*", "https://*/*"] }
      );
    }
    if (chrome.webRequest.onHeadersReceived) {
      chrome.webRequest.onHeadersReceived.addListener(
        (details) => {
          if (!details || typeof details.tabId !== "number" || details.tabId < 0) return;
          const headers = Array.isArray(details.responseHeaders) ? details.responseHeaders : [];
          const ctHeader = headers.find((h) => h && String(h.name || "").toLowerCase() === "content-type");
          const ct = ctHeader ? String(ctHeader.value || "") : "";
          const hit = classifySniffedMediaUrl(details.url, ct);
          if (hit) recordTabMediaCandidate(details.tabId, { ...hit, frameId: details.frameId || 0 });
        },
        { urls: ["http://*/*", "https://*/*"] },
        ["responseHeaders"]
      );
    }
  } catch (_e) {}
}

if (typeof chrome !== "undefined" && chrome.tabs) {
  try {
    if (chrome.tabs.onRemoved) {
      chrome.tabs.onRemoved.addListener((tabId) => clearTabMediaCache(tabId));
    }
    if (chrome.tabs.onUpdated) {
      chrome.tabs.onUpdated.addListener((tabId, changeInfo) => {
        if (changeInfo && (changeInfo.status === "loading" || typeof changeInfo.url === "string")) {
          clearTabMediaCache(tabId);
        }
      });
    }
  } catch (_e) {}
}

function isProtectedBrowserUrl(rawUrl) {
  const s = String(rawUrl || "").trim().toLowerCase();
  if (!s) return true;
  if (!isHttpUrl(s)) return true;
  return s.startsWith("https://chrome.google.com/webstore") || s.startsWith("https://chromewebstore.google.com") || s.startsWith("https://microsoftedge.microsoft.com/addons");
}

function formatMediaCandidateLabel(rawUrl, kind = "") {
  try {
    const u = new URL(String(rawUrl || "").trim());
    const segs = u.pathname.split("/").filter(Boolean);
    const tail = segs.length ? segs[segs.length - 1] : u.hostname;
    const tag = kind === "manifest" ? "HLS/DASH" : (kind === "iframe" ? "EMBED" : (kind === "audio" ? "AUDIO" : "VIDEO"));
    const shortTail = tail.length > 34 ? `${tail.slice(0, 31)}…` : tail;
    return `[${tag}] ${shortTail} (${u.hostname})`;
  } catch (_e) {
    return String(rawUrl || "").slice(0, 48);
  }
}

function mergeAndRankMediaCandidates(domCandidates, sniffedCandidates, pageUrl = "") {
  const seen = new Set();
  const merged = [];
  const pushAll = (list, source) => {
    if (!Array.isArray(list)) return;
    for (const item of list) {
      if (!item || !isHttpUrl(item.url) || isLikelyImageOrStaticUrl(item.url)) continue;
      const cleanUrl = String(item.url).trim();
      if (seen.has(cleanUrl)) continue;
      seen.add(cleanUrl);
      merged.push({
        url: cleanUrl,
        kind: String(item.kind || "video"),
        score: Number(item.score) || 60,
        ts: Number(item.ts) || 0,
        referer: isHttpUrl(item.frameUrl) ? item.frameUrl : (isHttpUrl(pageUrl) ? pageUrl : ""),
        source,
        label: formatMediaCandidateLabel(cleanUrl, item.kind || "video")
      });
    }
  };
  pushAll(domCandidates, "dom");
  pushAll(sniffedCandidates, "network");
  merged.sort((a, b) => (b.score - a.score) || (b.ts - a.ts));
  return merged.slice(0, 15);
}

async function resolveEmbeddedMediaForTab(tabId, pageUrl, options = {}) {
  const safePageUrl = isHttpUrl(pageUrl) ? String(pageUrl).trim() : "";
  const userAgent = String(options.userAgent || (typeof navigator !== "undefined" && navigator.userAgent) || "").trim();
  if (!safePageUrl || isMajorVideoPlatformUrl(safePageUrl)) {
    return {
      ok: true,
      isMajor: true,
      candidates: [],
      best: null,
      referer: safePageUrl,
      page_url: safePageUrl,
      user_agent: userAgent
    };
  }
  const domCandidates = Array.isArray(options.domCandidates)
    ? options.domCandidates
    : (typeof tabId === "number" && tabId >= 0 ? await probeTabEmbeddedMedia(tabId) : []);
  const sniffedCandidates = Array.isArray(options.sniffedCandidates)
    ? options.sniffedCandidates
    : (typeof tabId === "number" && tabId >= 0 ? getTabMediaCandidates(tabId) : []);
  const candidates = mergeAndRankMediaCandidates(domCandidates, sniffedCandidates, safePageUrl);
  return {
    ok: true,
    isMajor: false,
    candidates,
    best: candidates.length ? candidates[0] : null,
    referer: safePageUrl,
    page_url: safePageUrl,
    user_agent: userAgent
  };
}

function unlockContextMenuInFrame() {
  let clearedOverlays = 0;
  try {
    if (!window.__vtpContextMenuUnlocked) {
      window.__vtpContextMenuUnlocked = true;
      const allowRightClick = (ev) => {
        if (ev && typeof ev.stopImmediatePropagation === "function") {
          ev.stopImmediatePropagation();
        }
      };
      window.addEventListener("contextmenu", allowRightClick, true);
      document.addEventListener("contextmenu", allowRightClick, true);
    }
    try { window.oncontextmenu = null; } catch (_e) {}
    try { document.oncontextmenu = null; } catch (_e) {}
    try { if (document.body) document.body.oncontextmenu = null; } catch (_e) {}
    try { if (document.documentElement) document.documentElement.oncontextmenu = null; } catch (_e) {}
    try {
      const tagged = document.querySelectorAll("[oncontextmenu]");
      for (const el of tagged) {
        el.oncontextmenu = null;
        el.removeAttribute("oncontextmenu");
      }
    } catch (_e) {}
    // 對覆蓋在 <video> 上方、阻擋點擊且無文字／非互動控制項的透明遮罩安全放行
    try {
      const videos = Array.from(document.querySelectorAll("video"));
      for (const v of videos) {
        const vr = typeof v.getBoundingClientRect === "function" ? v.getBoundingClientRect() : null;
        if (!vr || vr.width < 80 || vr.height < 60) continue;
        const cx = vr.left + vr.width / 2;
        const cy = vr.top + vr.height / 2;
        const stack = typeof document.elementsFromPoint === "function" ? document.elementsFromPoint(cx, cy) : [];
        for (const el of stack) {
          if (!el || el === v || el === document.body || el === document.documentElement) break;
          const tag = String(el.tagName || "").toUpperCase();
          if (["VIDEO", "AUDIO", "BUTTON", "A", "INPUT", "SELECT", "TEXTAREA", "IFRAME", "CANVAS"].includes(tag)) continue;
          if (el.contains && el.contains(v)) continue;
          const txt = String(el.textContent || "").trim();
          if (txt.length > 0) continue;
          if (el.querySelector && el.querySelector("button, a, input, [role='button'], [role='slider']")) continue;
          const cs = typeof window.getComputedStyle === "function" ? window.getComputedStyle(el) : null;
          if (cs && cs.pointerEvents === "none") continue;
          const er = typeof el.getBoundingClientRect === "function" ? el.getBoundingClientRect() : null;
          if (!er) continue;
          const ovW = Math.max(0, Math.min(vr.right, er.right) - Math.max(vr.left, er.left));
          const ovH = Math.max(0, Math.min(vr.bottom, er.bottom) - Math.max(vr.top, er.top));
          if ((ovW * ovH) >= (vr.width * vr.height * 0.6)) {
            el.style.pointerEvents = "none";
            clearedOverlays += 1;
          }
        }
      }
    } catch (_e) {}
    return { ok: true, clearedOverlays };
  } catch (_e) {
    return { ok: false, clearedOverlays };
  }
}

async function unlockRightClickOnTab(tabId, pageUrl) {
  await syncBgLangFromStorage();
  if (typeof tabId !== "number" || tabId < 0 || isProtectedBrowserUrl(pageUrl)) {
    return { ok: false, protected: true, error: _t("err_unlock_protected_page") };
  }
  if (!chrome.scripting || typeof chrome.scripting.executeScript !== "function") {
    return { ok: false, protected: true, error: _t("err_unlock_protected_page") };
  }
  try {
    const frames = await chrome.scripting.executeScript({
      target: { tabId, allFrames: true },
      func: unlockContextMenuInFrame
    });
    const anyOk = Array.isArray(frames) && frames.some((f) => f && f.result && f.result.ok);
    if (!anyOk) {
      return { ok: false, error: _t("err_unlock_protected_page") };
    }
    const msg = _t("msg_unlock_right_click_ok");
    showTabNotice(tabId, msg, false).catch(() => {});
    return { ok: true, message: msg };
  } catch (_e) {
    return { ok: false, protected: true, error: _t("err_unlock_protected_page") };
  }
}

function probeThumbnailInFrame(clickedSrcUrl = "", clickedLinkUrl = "") {
  const results = [];
  const seen = new Set();
  const avatarRe = /(?:yt3\.ggpht\.com|yt3\.googleusercontent\.com|pbs\.twimg\.com\/profile_images|static-cdn\.jtvnw\.net\/jtv_user_pictures|hdslb\.com\/bfs\/face|avatars\.githubusercontent\.com|\/(?:avatar|profile_images|user_pictures|icons?|favicon|emoji|sticker)\b)/i;
  const twitchLogoRe = /(?:ttv-static-metadata|twitch[_-]?logo|static\.twitchcdn\.net\/assets\/|static-cdn\.jtvnw\.net\/jtv_user_pictures\/xarth\/|jtvnw\.net\/[^?#]*(?:default[_-]?share|og[_-]?image|twitch[_-]?share))/i;
  const pushThumb = (rawUrl, kind, score) => {
    const s = String(rawUrl || "").trim();
    if (!s || /^(?:blob|data|javascript|about):/i.test(s)) return;
    let abs = "";
    try {
      const u = new URL(s, location.href);
      if (u.protocol !== "http:" && u.protocol !== "https:") return;
      abs = u.toString();
    } catch (_e) {
      return;
    }
    if (avatarRe.test(abs) || twitchLogoRe.test(abs)) return;
    if (seen.has(abs)) return;
    seen.add(abs);
    results.push({ url: abs, kind, score, frameUrl: location.href });
  };

  // 1. 優先：播放中或可見 <video poster="...">
  try {
    const videos = Array.from(document.querySelectorAll("video[poster]"));
    for (const v of videos) {
      const poster = v.getAttribute("poster") || v.poster || "";
      if (!poster) continue;
      const playing = !v.paused && !v.ended && v.readyState > 0;
      const rect = typeof v.getBoundingClientRect === "function" ? v.getBoundingClientRect() : { width: 0, height: 0 };
      const bonus = (playing ? 15 : 0) + ((rect.width * rect.height) > 40000 ? 10 : 0);
      pushThumb(poster, "video_poster", 120 + bonus);
    }
  } catch (_e) {}

  // 2. 若右鍵命中某個影片連結 <a> 或縮圖卡片，檢索該容器內的封面 <img>（排除小圖示／頭像）
  try {
    if (clickedLinkUrl) {
      const anchors = Array.from(document.querySelectorAll("a[href]"));
      for (const a of anchors) {
        let absHref = "";
        try { absHref = new URL(a.getAttribute("href") || a.href || "", location.href).toString(); } catch (_e) {}
        if (absHref !== clickedLinkUrl) continue;
        const imgs = Array.from(a.querySelectorAll("img"));
        for (const img of imgs) {
          const w = Number(img.naturalWidth || img.clientWidth || 0);
          const h = Number(img.naturalHeight || img.clientHeight || 0);
          if ((w > 0 && w < 120) || (h > 0 && h < 80)) continue;
          const src = img.currentSrc || img.src || img.getAttribute("data-src") || "";
          if (src) pushThumb(src, "card_img", 108);
        }
      }
    }
    if (clickedSrcUrl && !avatarRe.test(clickedSrcUrl) && !twitchLogoRe.test(clickedSrcUrl) && /\.(?:jpe?g|png|webp|avif)(?:$|[?#])/i.test(clickedSrcUrl)) {
      pushThumb(clickedSrcUrl, "clicked_img", 102);
    }
  } catch (_e) {}

  // 3. 頁面 Meta（og:image / twitter:image / link[rel=image_src]）
  try {
    const metaSelectors = [
      'meta[property="og:image:secure_url"]',
      'meta[property="og:image"]',
      'meta[name="twitter:image"]',
      'meta[name="twitter:image:src"]',
      'meta[itemprop="thumbnailUrl"]',
      'link[rel="image_src"]'
    ];
    for (let i = 0; i < metaSelectors.length; i += 1) {
      const nodes = Array.from(document.querySelectorAll(metaSelectors[i]));
      for (const node of nodes) {
        const val = node.getAttribute("content") || node.getAttribute("href") || "";
        if (val) pushThumb(val, "meta", 96 - i);
      }
    }
  } catch (_e) {}

  return results;
}

async function probeTabThumbnails(tabId, clickedSrcUrl = "", clickedLinkUrl = "") {
  if (typeof tabId !== "number" || tabId < 0 || !chrome.scripting || typeof chrome.scripting.executeScript !== "function") {
    return [];
  }
  try {
    const frames = await chrome.scripting.executeScript({
      target: { tabId, allFrames: true },
      args: [String(clickedSrcUrl || ""), String(clickedLinkUrl || "")],
      func: probeThumbnailInFrame
    });
    const merged = [];
    if (Array.isArray(frames)) {
      for (const fr of frames) {
        if (fr && Array.isArray(fr.result)) merged.push(...fr.result);
      }
    }
    merged.sort((a, b) => (b.score || 0) - (a.score || 0));
    return merged;
  } catch (_e) {
    return [];
  }
}

function resolveThumbnailContextTarget(info, tab, extras = {}) {
  const safeInfo = info || {};
  const tabUrl = (tab && isHttpUrl(tab.url)) ? String(tab.url).trim() : "";
  const pageUrl = isHttpUrl(safeInfo.pageUrl) ? String(safeInfo.pageUrl).trim() : tabUrl;
  const frameUrl = isHttpUrl(safeInfo.frameUrl) ? String(safeInfo.frameUrl).trim() : "";
  const linkUrl = isHttpUrl(safeInfo.linkUrl) ? String(safeInfo.linkUrl).trim() : "";
  const rawSrc = String(safeInfo.srcUrl || "").trim();
  const srcHttpUrl = (!/^(?:blob|data):/i.test(rawSrc) && isHttpUrl(rawSrc)) ? rawSrc : "";
  const userAgent = String(extras.userAgent || (typeof navigator !== "undefined" && navigator.userAgent) || "").trim();
  const referer = pageUrl || tabUrl || frameUrl || "";

  // 目標影片網址優先序：明確影片連結 -> 主流平台頁面／框架 -> 頁面網址
  let targetUrl = "";
  if (linkUrl && isDirectVideoLinkUrl(linkUrl)) {
    targetUrl = linkUrl;
  } else if (frameUrl && isMajorVideoPlatformUrl(frameUrl)) {
    targetUrl = frameUrl;
  } else if (pageUrl) {
    targetUrl = pageUrl;
  } else if (tabUrl) {
    targetUrl = tabUrl;
  } else if (linkUrl) {
    targetUrl = linkUrl;
  }

  const domThumbs = Array.isArray(extras.domThumbnails) ? extras.domThumbnails : [];
  const validThumbs = domThumbs
    .filter((c) => c && isHttpUrl(c.url) && !AVATAR_OR_IMAGE_HOST_RE.test(String(c.url)) && !TWITCH_GENERIC_LOGO_RE.test(String(c.url)))
    .sort((a, b) => (b.score || 0) - (a.score || 0));

  let thumbnailUrl = validThumbs.length ? validThumbs[0].url : "";
  if (!thumbnailUrl && safeInfo.mediaType === "image" && srcHttpUrl && !AVATAR_OR_IMAGE_HOST_RE.test(srcHttpUrl) && !TWITCH_GENERIC_LOGO_RE.test(srcHttpUrl)) {
    thumbnailUrl = srcHttpUrl;
  }

  if (!targetUrl && !thumbnailUrl) {
    return { ok: false, reason: _t("err_thumbnail_not_found") };
  }
  return {
    ok: true,
    action: "download_thumbnail",
    url: targetUrl || thumbnailUrl,
    thumbnail_url: thumbnailUrl,
    referer: (validThumbs.length && isHttpUrl(validThumbs[0].frameUrl)) ? validThumbs[0].frameUrl : referer,
    page_url: pageUrl,
    user_agent: userAgent
  };
}

function createMenus() {
  chrome.contextMenus.removeAll(() => {
    chrome.contextMenus.create({
      id: "clipper-load-stream",
      title: _t("menu_load_stream"),
      contexts: ["page", "link", "video", "frame"]
    });
    chrome.contextMenus.create({
      id: "clipper-download-video",
      title: _t("menu_download_video"),
      contexts: ["page", "link", "video", "audio", "frame"]
    });
    chrome.contextMenus.create({
      id: "clipper-download-thumbnail",
      title: _t("menu_download_thumbnail"),
      contexts: ["video", "link", "image", "page", "frame"]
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

function isTwitchUrl(rawUrl) {
  if (!isHttpUrl(rawUrl)) return false;
  try {
    const h = new URL(String(rawUrl).trim()).hostname.toLowerCase();
    return h === "twitch.tv" || h.endsWith(".twitch.tv");
  } catch (_e) {
    return false;
  }
}

async function queryTwitchAvatarFromTab(tabId, messageType) {
  if (typeof tabId !== "number" || tabId < 0) return { ok: false, avatarUrl: "", channel: "" };
  try {
    const resp = await chrome.tabs.sendMessage(tabId, { type: messageType });
    if (resp && resp.ok && isHttpUrl(resp.avatarUrl)) {
      return resp;
    }
  } catch (_e) {}
  if (messageType === "GET_TWITCH_CHANNEL_AVATAR" && chrome.scripting && typeof chrome.scripting.executeScript === "function") {
    try {
      const res = await chrome.scripting.executeScript({
        target: { tabId },
        func: () => {
          const twitchLogoRe = /(?:ttv-static-metadata|twitch[_-]?logo|static\.twitchcdn\.net\/assets\/|static-cdn\.jtvnw\.net\/jtv_user_pictures\/xarth\/|jtvnw\.net\/[^?#]*(?:default[_-]?share|og[_-]?image|twitch[_-]?share))/i;
          const isProfileUrl = (s) => /^https?:\/\//i.test(s) && /jtv_user_pictures/i.test(s) && /profile_image/i.test(s) && !twitchLogoRe.test(s);
          const isSideNav = (el) => {
            if (!el) return false;
            if (typeof el.closest === "function") {
              try {
                if (el.closest('.side-nav, .side-nav-card, [class*="side-nav"], [data-a-target="side-nav-bar"], [data-a-target="side-nav-card"], [data-test-selector*="side-nav"], aside, nav[aria-label*="Follow"], nav[aria-label*="追隨"], nav[aria-label*="フォロー"], nav[aria-label*="팔로우"]')) return true;
              } catch (_e) {}
            }
            let cur = el;
            for (let d = 0; cur && d < 14; d += 1) {
              if (String(cur.tagName || "").toUpperCase() === "ASIDE") return true;
              const cls = String(cur.className || "").toLowerCase();
              const id = String(cur.id || "").toLowerCase();
              const dt = typeof cur.getAttribute === "function" ? String(cur.getAttribute("data-a-target") || "").toLowerCase() : "";
              if (cls.includes("side-nav") || id.includes("side-nav") || dt.includes("side-nav")) return true;
              cur = cur.parentElement || null;
            }
            return false;
          };
          const pageChannel = (location.pathname.split("/").filter(Boolean)[0] || "");
          const imgs = Array.from(document.querySelectorAll('img[src*="jtv_user_pictures"]'))
            .filter((img) => isProfileUrl(String(img.currentSrc || img.src || "").trim()) && !isSideNav(img));
          if (imgs.length) {
            imgs.sort((a, b) => ((b.clientWidth || b.naturalWidth || 0) * (b.clientHeight || b.naturalHeight || 0)) - ((a.clientWidth || a.naturalWidth || 0) * (a.clientHeight || a.naturalHeight || 0)));
            const u = imgs[0].currentSrc || imgs[0].src || "";
            if (isProfileUrl(u)) return { ok: true, avatarUrl: u, channel: pageChannel };
          }
          const og = document.querySelector('meta[property="og:image"]');
          const ogVal = og ? String(og.getAttribute("content") || "").trim() : "";
          if (isProfileUrl(ogVal)) {
            return { ok: true, avatarUrl: ogVal, channel: pageChannel };
          }
          return { ok: false, avatarUrl: "", channel: "" };
        }
      });
      if (Array.isArray(res) && res[0] && res[0].result && res[0].result.ok) {
        return res[0].result;
      }
    } catch (_e) {}
  }
  return { ok: false, avatarUrl: "", channel: "" };
}

chrome.contextMenus.onClicked.addListener(async (info, tab) => {
  await syncBgLangFromStorage();
  const tabId = tab && typeof tab.id === "number" ? tab.id : -1;
  const pageUrl = (info && isHttpUrl(info.pageUrl)) ? info.pageUrl : ((tab && isHttpUrl(tab.url)) ? tab.url : "");

  // Twitch 頁面右鍵「下載圖片／GIF」：若因開台紅框／連結遮罩導致 srcUrl 為空或非圖片，穿透抽取底層 profile_image
  if (info && info.menuItemId === "clipper-download-media" && isTwitchUrl(pageUrl)) {
    const rawSrc = String(info.srcUrl || "").trim();
    const hasDirectImg = isHttpUrl(rawSrc) && (info.mediaType === "image" || isLikelyImageOrStaticUrl(rawSrc));
    if (!hasDirectImg && tabId >= 0) {
      const penetrated = await queryTwitchAvatarFromTab(tabId, "GET_TWITCH_CONTEXT_AVATAR");
      if (penetrated && penetrated.ok && isHttpUrl(penetrated.avatarUrl)) {
        const payload = {
          url: penetrated.avatarUrl,
          action: "download_media",
          mode: "direct",
          title: (tab && tab.title) || "",
          referer: pageUrl,
          page_url: pageUrl,
          user_agent: (typeof navigator !== "undefined" && navigator.userAgent) || ""
        };
        if (penetrated.channel) payload.custom_filename = `twitch_${penetrated.channel}_avatar`;
        sendAction(payload).then((res) => {
          showTabNotice(tabId, (res && res.message) ? res.message : _t("msg_dl_queued"), false).catch(() => {});
        }).catch((error) => {
          showTabNotice(tabId, String((error && error.message) || _t("err_send_fail")), true).catch(() => {});
        });
        return;
      }
    }
  }
  if (info && info.menuItemId === "clipper-download-thumbnail") {
    let avatar = false;
    if (info.mediaType === "image") {
      avatar = /(?:yt3\.(?:ggpht|googleusercontent)\.com\/|pbs\.twimg\.com\/profile_(?:images|banners)\/|hdslb\.com\/bfs\/face\/|profile_image|jtv_user_pictures)/i.test(String(info.srcUrl || ""));
      try {
        const context = await chrome.tabs.sendMessage(tabId, {
          type: "CHECK_THUMBNAIL_AVATAR_CONTEXT", srcUrl: info.srcUrl || ""
        }, { frameId: info.frameId || 0 });
        avatar = Boolean(context && context.avatar);
      } catch (_e) {}
    }
    if (avatar) {
      showTabNotice(tabId, _t("err_target_is_image"), true).catch(() => {});
      return;
    }
    const domThumbnails = tabId >= 0 ? await probeTabThumbnails(tabId, info.srcUrl || "", info.linkUrl || "") : [];
    const thumbTarget = resolveThumbnailContextTarget(info, tab, { domThumbnails });
    if (!thumbTarget.ok) {
      showTabNotice(tabId, thumbTarget.reason || _t("err_thumbnail_not_found"), true).catch(() => {});
      return;
    }
    const payload = {
      url: thumbTarget.url,
      action: "download_thumbnail",
      mode: "direct",
      title: (tab && tab.title) || ""
    };
    if (thumbTarget.thumbnail_url) payload.thumbnail_url = thumbTarget.thumbnail_url;
    if (thumbTarget.referer) payload.referer = thumbTarget.referer;
    if (thumbTarget.page_url) payload.page_url = thumbTarget.page_url;
    if (thumbTarget.user_agent) payload.user_agent = thumbTarget.user_agent;
    sendAction(payload).then((res) => {
      const okMsg = (res && res.message) ? res.message : _t("msg_thumb_queued");
      showTabNotice(tabId, okMsg, false).catch(() => {});
    }).catch((error) => {
      console.warn("VTPulse bridge:", error.message);
      showTabNotice(tabId, String((error && error.message) || _t("err_thumbnail_not_found")), true).catch(() => {});
    });
    return;
  }

  const isVideoAction = info && (info.menuItemId === "clipper-download-video" || info.menuItemId === "clipper-load-stream");
  let domCandidates = [];
  let sniffedCandidates = [];
  if (isVideoAction && tabId >= 0 && !isMajorVideoPlatformUrl(pageUrl)) {
    const emb = await resolveEmbeddedMediaForTab(tabId, pageUrl);
    domCandidates = emb.candidates.filter((c) => c.source === "dom");
    sniffedCandidates = emb.candidates.filter((c) => c.source === "network");
  }
  const resolved = resolveContextMenuTarget(info, tab, { domCandidates, sniffedCandidates });
  if (resolved.blocked) {
    showTabNotice(tabId, resolved.reason || _t("err_target_is_image"), true).catch(() => {});
    return;
  }
  if (!resolved.ok || !resolved.url || !resolved.action) return;
  const payload = {
    url: resolved.url,
    action: resolved.action,
    mode: "direct",
    title: (tab && tab.title) || ""
  };
  if (resolved.referer) payload.referer = resolved.referer;
  if (resolved.page_url) payload.page_url = resolved.page_url;
  if (resolved.user_agent) payload.user_agent = resolved.user_agent;
  sendAction(payload).then((res) => {
    const okMsg = (res && res.message) ? res.message : _t("msg_dl_queued");
    showTabNotice(tabId, okMsg, false).catch(() => {});
  }).catch((error) => {
    console.warn("VTPulse bridge:", error.message);
    showTabNotice(tabId, String((error && error.message) || _t("err_send_fail")), true).catch(() => {});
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
  if (message.type === "bridge.cloud_trim_point") {
    const payload = message.payload || {};
    const configPromise = getConfig(false);
    const timeoutPromise = new Promise((_, reject) => setTimeout(() => reject(new Error("timeout")), 1000));
    Promise.race([configPromise.then((config) => {
      if (!config.token) throw new Error("offline");
      const headers = { "Content-Type": "application/json", "X-Clipper-Token": config.token };
      return fetch(`${bridgeBase(config.port)}/api/cloud_trim_point`, {
        method: "POST", headers, body: JSON.stringify(payload), cache: "no-store",
        signal: AbortSignal.timeout ? AbortSignal.timeout(900) : undefined
      }).then(async (response) => {
        const body = await response.json().catch(() => ({}));
        return response.ok ? body : { ok: false, synced: true, error: body.error || "" };
      });
    }), timeoutPromise]).then(sendResponse).catch(() => sendResponse({ ok: true, synced: false }));
    return true;
  }
  if (message.type === "bridge.poll_seek") {
    pollSeekForTab(sender && sender.tab).then(sendResponse).catch(() => sendResponse({ ok: true, pending: false }));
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
  if (message.type === "tab.get_detected_media") {
    const p = message.payload || {};
    resolveEmbeddedMediaForTab(p.tabId, p.pageUrl || "").then(sendResponse).catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }
  if (message.type === "tab.unlock_context_menu") {
    const p = message.payload || {};
    unlockRightClickOnTab(p.tabId, p.pageUrl || "").then(sendResponse).catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }
  if (message.type === "tab.probe_thumbnails") {
    const p = message.payload || {};
    probeTabThumbnails(p.tabId, "", "").then((items) => sendResponse({ ok: true, thumbnails: items })).catch((error) => sendResponse({ ok: false, thumbnails: [], error: error.message }));
    return true;
  }
  if (message.type === "tab.get_twitch_channel_avatar") {
    const p = message.payload || {};
    queryTwitchAvatarFromTab(p.tabId, "GET_TWITCH_CHANNEL_AVATAR").then(sendResponse).catch((error) => sendResponse({ ok: false, avatarUrl: "", channel: "", error: error.message }));
    return true;
  }
  if (message.type === "bridge.add_marker") {
    sendMarker(message.payload || {}).then(sendResponse).catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }
  if (message.type === "bridge.get_media_folders") {
    const p = message.payload || {};
    fetchMediaFolders(p.scope || "image").then(sendResponse).catch((error) => sendResponse({ ok: false, folders: [], error: error.message }));
    return true;
  }
  if (message.type === "bridge.create_media_folder") {
    const p = message.payload || {};
    createMediaFolder(p.scope || "image", p.folder || "").then(sendResponse).catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }
  if (message.type === "bridge.save_dragged_media") {
    saveDraggedMedia(message.payload || {}).then(sendResponse).catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }
  return false;
});

chrome.tabs.onActivated.addListener(() => {
  getDetailedStatus().catch(() => {});
});
