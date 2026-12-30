const DEFAULT_PORT = 17865;
const $ = (id) => document.getElementById(id);
const _i18n = typeof window !== "undefined" && window.VTPulseI18n ? window.VTPulseI18n : null;
const _t = (key, vars) => (_i18n ? _i18n.t(key, vars) : key);
let uiLangManual = false;

async function initPopupLanguage() {
  const stored = await chrome.storage.local.get({ uiLang: "zh-TW", uiLangManual: false });
  uiLangManual = Boolean(stored.uiLangManual);
  const code = _i18n ? _i18n.setLang(stored.uiLang || "zh-TW") : "zh-TW";
  const sel = $("langSelect");
  if (sel) sel.value = code;
  if (_i18n) _i18n.applyPopupDom(document);
  applyLiveRangeLockUI();
  updateRangeSummary();
  renderCollectionSettingsState();
  setStatus(false);
  renderActiveTasks(null, false);
}

function applyPopupLanguage(code, manual = false) {
  if (!_i18n) return;
  const norm = _i18n.setLang(code);
  const sel = $("langSelect");
  if (sel) sel.value = norm;
  _i18n.applyPopupDom(document);
  applyLiveRangeLockUI();
  updateRangeSummary();
  renderCollectionSettingsState();
  if (lastDetailedStatus) {
    setStatus(true, Boolean(lastDetailedStatus.busy));
    renderActiveTasks(lastDetailedStatus, true);
  } else {
    setStatus(false);
    renderActiveTasks(null, false);
  }
  if (manual) {
    uiLangManual = true;
    chrome.storage.local.set({ uiLang: norm, uiLangManual: true });
  } else {
    uiLangManual = false;
    chrome.storage.local.set({ uiLang: norm, uiLangManual: false });
  }
}

const IGNORED_QUERY_KEYS = new Set([
  "t", "time_continue", "si", "pp", "feature", "index", "start_radio",
  "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "spm_id_from"
]);

let currentTabUrl = "";
let currentTabTitle = "";
let currentTabId = null;
let currentTabIsLive = false;

function normalizeUrlKey(rawUrl) {
  try {
    const u = new URL(String(rawUrl || "").trim());
    if (u.protocol !== "http:" && u.protocol !== "https:") return "";
    u.hash = "";
    const kept = [];
    u.searchParams.forEach((val, key) => {
      if (!IGNORED_QUERY_KEYS.has(key.toLowerCase())) kept.push([key, val]);
    });
    kept.sort((a, b) => a[0].localeCompare(b[0]) || a[1].localeCompare(b[1]));
    u.search = "";
    for (const [k, v] of kept) u.searchParams.append(k, v);
    return u.toString();
  } catch (_err) {
    return "";
  }
}

function isValidHttpUrl(rawUrl) {
  try {
    const u = new URL(String(rawUrl || "").trim());
    return (u.protocol === "http:" || u.protocol === "https:") && Boolean(u.hostname);
  } catch (_err) {
    return false;
  }
}

function formatClock(seconds) {
  const value = Math.max(0, Math.floor(Number(seconds) || 0));
  const h = Math.floor(value / 3600);
  const m = Math.floor((value % 3600) / 60);
  const s = value % 60;
  return [h, m, s].map((part) => String(part).padStart(2, "0")).join(":");
}

function parseTimeInput(raw) {
  const txt = String(raw || "").trim().replace(/：/g, ":");
  if (!txt) return { empty: true, sec: null, error: "" };
  if (txt.includes(":")) {
    const parts = txt.split(":");
    if (parts.length !== 2 && parts.length !== 3) {
      return { empty: false, sec: null, error: _t("err_time_fmt") };
    }
    const nums = parts.map((p) => Number(p.trim()));
    if (nums.some((n) => !Number.isFinite(n) || n < 0)) {
      return { empty: false, sec: null, error: _t("err_time_neg") };
    }
    if (nums.length === 2) {
      if (nums[1] >= 60) return { empty: false, sec: null, error: _t("err_sec_60") };
      return { empty: false, sec: nums[0] * 60 + nums[1], error: "" };
    }
    if (nums[1] >= 60 || nums[2] >= 60) return { empty: false, sec: null, error: _t("err_min_sec_60") };
    return { empty: false, sec: nums[0] * 3600 + nums[1] * 60 + nums[2], error: "" };
  }
  const n = Number(txt);
  if (!Number.isFinite(n) || n < 0) {
    return { empty: false, sec: null, error: _t("err_time_fmt") };
  }
  return { empty: false, sec: n, error: "" };
}

async function effectiveConfig() {
  const stored = await chrome.storage.local.get({
    port: DEFAULT_PORT,
    token: "",
    manualOverride: false
  });
  if (stored.manualOverride) return { ...stored, source: "manual" };
  try {
    const response = await fetch(chrome.runtime.getURL("bridge_config.json"), { cache: "no-store" });
    if (!response.ok) throw new Error(_t("pairing_not_ready"));
    const pairing = await response.json();
    const port = Number.parseInt(pairing.port, 10);
    if (!Number.isInteger(port) || port < 1024 || port > 65535 || typeof pairing.token !== "string" || !pairing.token) {
      throw new Error(_t("pairing_invalid"));
    }
    return { port, token: pairing.token, manualOverride: false, source: "file" };
  } catch (_error) {
    return { ...stored, source: "fallback" };
  }
}

function showMessage(message, isError = false) {
  $("message").textContent = message;
  $("message").style.color = isError ? "#b91c1c" : "#475569";
}

function setStatus(connected, busy = false) {
  $("dot").className = `dot ${connected ? "connected" : "disconnected"}`;
  $("connection").textContent = connected ? (busy ? _t("connected_busy") : _t("connected")) : _t("disconnected");
  $("launchApp").style.display = connected ? "none" : "block";
  $("streamInfo").textContent = connected ? _t("stream_hint_on") : _t("stream_hint_off");
}

async function loadConfig() {
  const config = await effectiveConfig();
  $("port").value = String(config.port || DEFAULT_PORT);
  $("token").value = config.token || "";
  return config;
}

let lastDetailedStatus = null;
let matchedCurrentLiveTarget = "";
let stopInFlightTargets = new Set();

function extractYoutubeVideoId(rawUrl) {
  try {
    const u = new URL(String(rawUrl || "").trim());
    const host = (u.hostname || "").toLowerCase();
    if (host.includes("youtu.be")) {
      const seg = u.pathname.replace(/^\/+/, "").split("/")[0] || "";
      return /^[A-Za-z0-9_-]{11}$/.test(seg) ? seg : "";
    }
    if (host.includes("youtube.com")) {
      const v = u.searchParams.get("v") || "";
      if (/^[A-Za-z0-9_-]{11}$/.test(v)) return v;
      const m = u.pathname.match(/\/(?:live|shorts|embed|v)\/([A-Za-z0-9_-]{11})/);
      if (m) return m[1];
    }
  } catch (_err) {
    // ignore
  }
  return "";
}

const TWITCH_NON_CHANNEL_SEGMENTS = new Set([
  "directory", "downloads", "jobs", "p", "search", "settings", "subscriptions", "videos"
]);

function isLiveMatchingUrl(liveItem, rawUrl) {
  if (!liveItem || !rawUrl) return false;
  const itemKey = String(liveItem.stream_key || "").trim();
  const lowerKey = itemKey.toLowerCase();
  const itemUrl = String(liveItem.url || "").trim();
  const normRaw = normalizeUrlKey(rawUrl);
  const normItem = normalizeUrlKey(itemUrl);
  if (normRaw && normItem && normRaw === normItem) return true;
  const ytRaw = extractYoutubeVideoId(rawUrl);
  if (ytRaw) {
    if (itemKey === `yt:${ytRaw}` || itemKey === ytRaw) return true;
    const ytItem = extractYoutubeVideoId(itemUrl);
    if (ytItem && ytItem === ytRaw) return true;
  }
  try {
    const uRaw = new URL(String(rawUrl).trim());
    const hRaw = (uRaw.hostname || "").toLowerCase();
    const pathParts = uRaw.pathname.split("/").filter(Boolean);
    if (hRaw === "twitch.tv" || hRaw.endsWith(".twitch.tv")) {
      if (pathParts.length > 0 && !uRaw.pathname.toLowerCase().includes("/clip/")) {
        const ch = pathParts[0].toLowerCase();
        if (ch && !TWITCH_NON_CHANNEL_SEGMENTS.has(ch)) {
          if (lowerKey.startsWith(`tw_live:${ch}:`) || lowerKey.startsWith(`twitch:${ch}:`)) {
            return true;
          }
        }
      }
    }
    if (hRaw === "live.bilibili.com" || hRaw.endsWith(".live.bilibili.com")) {
      const room = pathParts.find((seg) => /^\d+$/.test(seg)) || "";
      if (room && (lowerKey.startsWith(`bili_live:${room}:`) || lowerKey.startsWith(`bili:${room}:`))) {
        return true;
      }
    }
  } catch (_err) {
    // ignore
  }
  return false;
}

function renderActiveTasks(statusData, connected) {
  const stopCurrentBtn = $("stopCurrentLiveBtn");
  const listEl = $("activeTasksList");
  const stopAllBtn = $("stopAllTasksBtn");
  const badgeEl = $("queuedCountBadge");
  if (!listEl || !stopAllBtn || !stopCurrentBtn) return;

  listEl.innerHTML = "";
  matchedCurrentLiveTarget = "";

  if (!connected || !statusData) {
    stopCurrentBtn.style.display = "none";
    if (badgeEl) badgeEl.textContent = "";
    const emptyDiv = document.createElement("div");
    emptyDiv.className = "task-empty";
    emptyDiv.textContent = _t("tasks_empty");
    listEl.appendChild(emptyDiv);
    stopAllBtn.style.display = "block";
    stopAllBtn.disabled = true;
    stopAllBtn.textContent = _t("stop_all");
    return;
  }

  const lives = Array.isArray(statusData.active_lives) ? statusData.active_lives : [];
  const activeVod = statusData.active_vod && typeof statusData.active_vod === "object" ? statusData.active_vod : null;
  const queuedCount = Math.max(0, Number(statusData.queued_count) || 0);

  if (badgeEl) {
    badgeEl.textContent = queuedCount > 0 ? _t("queued_badge", { count: queuedCount }) : "";
  }

  // 優先比對目前分頁網址是否正在側錄中
  const matchLive = lives.find((it) => isLiveMatchingUrl(it, currentTabUrl) || isLiveMatchingUrl(it, getTargetUrl()));
  if (matchLive) {
    matchedCurrentLiveTarget = String(matchLive.stream_key || matchLive.url || "");
    stopCurrentBtn.style.display = "block";
    const stoppingThis = stopInFlightTargets.has(matchedCurrentLiveTarget) || stopInFlightTargets.has("all");
    stopCurrentBtn.disabled = stoppingThis;
    stopCurrentBtn.textContent = stoppingThis ? _t("stopping") : _t("stop_current_live");
  } else {
    stopCurrentBtn.style.display = "none";
  }

  const totalActiveRows = lives.length + (activeVod ? 1 : 0);
  if (totalActiveRows === 0 && queuedCount === 0) {
    const emptyDiv = document.createElement("div");
    emptyDiv.className = "task-empty";
    emptyDiv.textContent = statusData.degraded
      ? _t("status_degraded_hint")
      : _t("tasks_empty");
    listEl.appendChild(emptyDiv);
    stopAllBtn.style.display = "block";
    stopAllBtn.disabled = true;
    stopAllBtn.textContent = _t("stop_all");
    return;
  }

  lives.forEach((live) => {
    const targetKey = String(live.stream_key || live.url || "");
    const row = document.createElement("div");
    row.className = "task-item live";

    const lbl = document.createElement("span");
    lbl.className = "task-label";
    const durText = formatShortDur(Number(live.elapsed_sec) || 0);
    const titleText = String(live.title || live.url || "Live");
    lbl.textContent = _t("live_recording_item", { title: titleText, dur: durText });
    lbl.title = `${titleText} (${durText})`;

    const btn = document.createElement("button");
    btn.className = "stop-mini-btn";
    const busyStop = stopInFlightTargets.has(targetKey) || stopInFlightTargets.has("all");
    btn.disabled = busyStop;
    btn.textContent = busyStop ? _t("stopping") : _t("stop_mini");
    btn.title = _t("stop_current_live");
    btn.addEventListener("click", () => {
      executeStop(targetKey, btn, _t("stop_sent_live"));
    });

    row.appendChild(lbl);
    row.appendChild(btn);
    listEl.appendChild(row);
  });

  if (activeVod) {
    const row = document.createElement("div");
    row.className = "task-item";

    const lbl = document.createElement("span");
    lbl.className = "task-label";
    const vodStatus = String(activeVod.status || _t("vod_status_downloading"));
    const vodTitle = String(activeVod.title || activeVod.url || _t("vod_task_default"));
    const icon = /暫停|paused|一時停止|일시/i.test(vodStatus) ? "⏸️" : "⬇️";
    lbl.textContent = `${icon} ${vodStatus}｜${vodTitle}`;
    lbl.title = `${vodStatus}: ${vodTitle}`;

    const btn = document.createElement("button");
    btn.className = "stop-mini-btn";
    const busyStop = stopInFlightTargets.has("vod") || stopInFlightTargets.has("all");
    btn.disabled = busyStop;
    btn.textContent = busyStop ? _t("stopping") : _t("stop_mini");
    btn.title = _t("stop_sent_vod");
    btn.addEventListener("click", () => {
      executeStop("vod", btn, _t("stop_sent_vod"));
    });

    row.appendChild(lbl);
    row.appendChild(btn);
    listEl.appendChild(row);
  }

  if (totalActiveRows >= 2 || (totalActiveRows === 0 && queuedCount > 0)) {
    stopAllBtn.style.display = "block";
    const busyAll = stopInFlightTargets.has("all");
    stopAllBtn.disabled = busyAll;
    stopAllBtn.textContent = busyAll ? _t("stopping") : _t("stop_all");
  } else {
    stopAllBtn.style.display = "none";
  }
}

async function executeStop(target, triggerBtn, customSuccessMsg = "") {
  const safeTarget = String(target || "all").trim() || "all";
  if (stopInFlightTargets.has(safeTarget)) return;
  stopInFlightTargets.add(safeTarget);
  if (triggerBtn) {
    triggerBtn.disabled = true;
    triggerBtn.textContent = _t("stopping");
  }
  showMessage(_t("stop_sending"), false);
  try {
    const response = await chrome.runtime.sendMessage({
      type: "bridge.stop",
      payload: { target: safeTarget }
    });
    if (!response || response.ok === false) {
      throw new Error((response && response.error) || _t("stop_failed"));
    }
    showMessage(customSuccessMsg || response.message || _t("stop_sent_default"), false);
  } catch (error) {
    showMessage((error && error.message) || _t("stop_failed"), true);
  } finally {
    setTimeout(async () => {
      stopInFlightTargets.delete(safeTarget);
      await refreshStatus();
    }, 1500);
  }
}

async function refreshStatus() {
  try {
    const detail = await chrome.runtime.sendMessage({ type: "bridge.status" });
    if (detail && detail.ok !== false) {
      lastDetailedStatus = detail;
      if (detail.ui_language && _i18n) {
        const syncedLang = _i18n.normalizeLang(detail.ui_language);
        const curLang = _i18n.getLang();
        if (uiLangManual && curLang !== syncedLang && !detail.language_locked) {
          try {
            const pushRes = await chrome.runtime.sendMessage({ type: "bridge.set_language", uiLang: curLang });
            if (pushRes && pushRes.ok !== false && !pushRes.locked) {
              uiLangManual = false;
              detail.ui_language = curLang;
              chrome.storage.local.set({ uiLang: curLang, uiLangManual: false }).catch(() => {});
              chrome.runtime.sendMessage({ type: "bridge.broadcast_lang", uiLang: curLang }).catch(() => {});
            } else {
              applyPopupLanguage(syncedLang, false);
              chrome.runtime.sendMessage({ type: "bridge.broadcast_lang", uiLang: syncedLang }).catch(() => {});
            }
          } catch (_pushErr) {
            // 推送失敗時保留使用者手動語系，待下次輪詢重試
          }
        } else {
          if (curLang !== syncedLang) {
            applyPopupLanguage(syncedLang, false);
          } else if (uiLangManual) {
            uiLangManual = false;
            chrome.storage.local.set({ uiLangManual: false }).catch(() => {});
          }
          chrome.storage.local.set({ uiLang: syncedLang }).catch(() => {});
          chrome.runtime.sendMessage({ type: "bridge.broadcast_lang", uiLang: syncedLang }).catch(() => {});
        }
      }
      if ($("langSelect")) {
        const locked = Boolean(detail.language_locked);
        $("langSelect").disabled = locked;
        $("langSelect").title = locked ? _t("lang_locked_tip") : "";
      }
      setStatus(true, Boolean(detail.busy));
      renderActiveTasks(detail, true);
      return true;
    }
  } catch (_err) {
    // 退回 ping 確認是否僅因尚未配對或舊版端點
  }
  try {
    const state = await chrome.runtime.sendMessage({ type: "bridge.ping" });
    if (!state || state.ok === false) {
      lastDetailedStatus = null;
      setStatus(false);
      renderActiveTasks(null, false);
      return false;
    }
    lastDetailedStatus = { busy: Boolean(state.busy), active_lives: [], active_vod: null, queued_count: 0, degraded: true };
    setStatus(true, Boolean(state.busy));
    renderActiveTasks(lastDetailedStatus, true);
    return true;
  } catch (_error) {
    lastDetailedStatus = null;
    setStatus(false);
    renderActiveTasks(null, false);
    return false;
  }
}

async function activeTab() {
  const tabs = await chrome.tabs.query({ active: true, currentWindow: true });
  return tabs.length ? tabs[0] : null;
}

function getTypedTargetUrl() {
  const el = $("targetUrlInput");
  return el ? el.value.trim() : "";
}

function getTargetUrl() {
  const typed = getTypedTargetUrl();
  if (typed) return typed;
  return isValidHttpUrl(currentTabUrl) ? currentTabUrl.trim() : "";
}

async function resolveTargetUrl() {
  const typed = getTypedTargetUrl();
  if (typed) {
    return { url: typed, isManual: true };
  }
  const tab = await activeTab();
  if (tab && tab.id !== undefined) {
    currentTabId = tab.id;
    currentTabUrl = tab.url || currentTabUrl;
    currentTabTitle = tab.title || currentTabTitle;
  }
  return { url: String(currentTabUrl || "").trim(), isManual: false };
}

function updateUrlMismatchWarning() {
  const typed = getTypedTargetUrl();
  const targetKey = normalizeUrlKey(typed);
  const tabKey = normalizeUrlKey(currentTabUrl);
  const mismatch = Boolean(typed) && (Boolean(targetKey && tabKey && targetKey !== tabKey) || !tabKey);
  $("urlMismatchWarn").style.display = mismatch ? "block" : "none";
  applyLiveRangeLockUI();
}

let currentRangesList = [];

function mergeRangesList(items) {
  const valid = (Array.isArray(items) ? items : [])
    .map((r) => ({
      start_sec: Math.max(0, Math.floor(Number(r.start_sec))),
      end_sec: Math.max(0, Math.floor(Number(r.end_sec))),
      ...(String(r.note || "").trim() ? { note: String(r.note).trim() } : {})
    }))
    .filter((r) => Number.isFinite(r.start_sec) && Number.isFinite(r.end_sec) && r.end_sec > r.start_sec)
    .sort((a, b) => a.start_sec - b.start_sec || a.end_sec - b.end_sec);
  const merged = [];
  for (const seg of valid) {
    if (!merged.length) {
      merged.push({ ...seg });
      continue;
    }
    const prev = merged[merged.length - 1];
    if (seg.start_sec <= prev.end_sec) {
      prev.end_sec = Math.max(prev.end_sec, seg.end_sec);
      const notes = [...new Set([prev.note, seg.note].filter(Boolean))];
      if (notes.length) prev.note = notes.join("／");
    } else {
      merged.push({ ...seg });
    }
  }
  return merged.slice(0, 50);
}

function formatShortDur(sec) {
  const s = Math.max(0, Math.floor(sec));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const ss = s % 60;
  if (h > 0) return `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}:${String(ss).padStart(2, "0")}`;
  return `${String(m).padStart(2, "0")}:${String(ss).padStart(2, "0")}`;
}

let editingRangeIdx = -1;

async function setEditingRangeIdx(idx) {
  editingRangeIdx = idx;
  renderRangesList();
  await persistRangeForTarget();
}

function renderRangesList() {
  const box = $("rangeListBox");
  if (!box) return;
  box.innerHTML = "";
  if (!currentRangesList.length) {
    editingRangeIdx = -1;
    box.style.display = "none";
    return;
  }
  box.style.display = "block";
  currentRangesList.forEach((seg, idx) => {
    const row = document.createElement("div");
    row.className = "range-item";

    if (editingRangeIdx === idx) {
      const editCol = document.createElement("div");
      editCol.style.width = "100%";

      const editWrap = document.createElement("div");
      editWrap.className = "range-edit-row";
      const inInp = document.createElement("input");
      inInp.type = "text";
      inInp.value = formatClock(seg.start_sec);
      inInp.placeholder = "IN";
      inInp.title = _t("edit_in_title");
      const grabInMini = document.createElement("button");
      grabInMini.className = "range-edit-btn";
      grabInMini.textContent = "📍";
      grabInMini.title = _t("edit_grab_in_title");

      const dash = document.createElement("span");
      dash.textContent = "-";

      const outInp = document.createElement("input");
      outInp.type = "text";
      outInp.value = formatClock(seg.end_sec);
      outInp.placeholder = "OUT";
      outInp.title = _t("edit_out_title");
      const grabOutMini = document.createElement("button");
      grabOutMini.className = "range-edit-btn";
      grabOutMini.textContent = "📍";
      grabOutMini.title = _t("edit_grab_out_title");

      const grabForField = async (targetInp, labelName) => {
        const tab = await activeTab();
        if (!tab || tab.id === undefined) {
          showMessage(_t("err_no_active_tab"), true);
          return;
        }
        const resp = await queryActiveTabVideoTime(tab.id);
        if (!resp || !resp.ok) {
          showMessage((resp && resp.error) || _t("toast_no_video"), true);
          return;
        }
        targetInp.value = resp.formatted;
        showMessage(_t("msg_seg_time_grabbed", { idx: idx + 1, which: labelName, time: resp.formatted }), false);
      };

      grabInMini.addEventListener("click", () => grabForField(inInp, "IN"));
      grabOutMini.addEventListener("click", () => grabForField(outInp, "OUT"));

      const commitEdit = async () => {
        const pIn = parseTimeInput(inInp.value);
        const pOut = parseTimeInput(outInp.value);
        if (pIn.error || pIn.empty || pOut.error || pOut.empty) {
          showMessage(_t("err_valid_in_out_req"), true);
          return;
        }
        if (pOut.sec <= pIn.sec) {
          showMessage(_t("err_out_gt_in"), true);
          return;
        }
        const nextList = currentRangesList.map((item, i) =>
          i === idx ? { ...item, start_sec: Math.floor(pIn.sec), end_sec: Math.floor(pOut.sec) } : item
        );
        currentRangesList = mergeRangesList(nextList);
        editingRangeIdx = -1;
        renderRangesList();
        updateRangeSummary();
        await persistRangeForTarget();
        showMessage(_t("msg_seg_saved", { idx: idx + 1 }), false);
      };

      const saveBtn = document.createElement("button");
      saveBtn.className = "range-edit-btn";
      saveBtn.textContent = "✓";
      saveBtn.title = _t("btn_save_edit");
      saveBtn.addEventListener("click", commitEdit);

      const cancelBtn = document.createElement("button");
      cancelBtn.className = "range-del";
      cancelBtn.textContent = "✕";
      cancelBtn.title = _t("btn_cancel_edit");
      cancelBtn.addEventListener("click", () => setEditingRangeIdx(-1));

      const onKey = (ev) => {
        if (ev.altKey && !ev.ctrlKey && !ev.metaKey && ev.key.toLowerCase() === "i") {
          ev.preventDefault();
          ev.stopPropagation();
          grabForField(inInp, "IN");
          return;
        }
        if (ev.altKey && !ev.ctrlKey && !ev.metaKey && ev.key.toLowerCase() === "o") {
          ev.preventDefault();
          ev.stopPropagation();
          grabForField(outInp, "OUT");
          return;
        }
        if (ev.key === "Enter") {
          ev.preventDefault();
          commitEdit();
        } else if (ev.key === "Escape") {
          ev.preventDefault();
          setEditingRangeIdx(-1);
        }
      };
      inInp.addEventListener("keydown", onKey);
      outInp.addEventListener("keydown", onKey);

      editWrap.appendChild(inInp);
      editWrap.appendChild(grabInMini);
      editWrap.appendChild(dash);
      editWrap.appendChild(outInp);
      editWrap.appendChild(grabOutMini);
      editWrap.appendChild(saveBtn);
      editWrap.appendChild(cancelBtn);

      const tip = document.createElement("div");
      tip.className = "hint";
      tip.style.marginTop = "3px";
      tip.textContent = _t("edit_seg_tip", { idx: idx + 1 });

      editCol.appendChild(editWrap);
      editCol.appendChild(tip);
      row.appendChild(editCol);
      box.appendChild(row);
      setTimeout(() => inInp.focus(), 0);
      return;
    }

    const dur = Math.max(0, seg.end_sec - seg.start_sec);
    const lbl = document.createElement("span");
    lbl.textContent = `#${idx + 1}  ${formatClock(seg.start_sec)} - ${formatClock(seg.end_sec)} (${formatShortDur(dur)})${seg.note ? `　${seg.note}` : ""}`;
    lbl.title = _t("seg_lbl_title");

    const startEdit = (ev) => {
      if (ev) ev.preventDefault();
      setEditingRangeIdx(idx);
    };
    row.addEventListener("contextmenu", startEdit);
    lbl.addEventListener("dblclick", startEdit);

    const acts = document.createElement("div");
    acts.className = "range-item-actions";

    const editBtn = document.createElement("button");
    editBtn.className = "range-edit-btn";
    editBtn.textContent = "✏️";
    editBtn.title = _t("seg_edit_btn_title");
    editBtn.addEventListener("click", startEdit);

    const delBtn = document.createElement("button");
    delBtn.className = "range-del";
    delBtn.textContent = "✕";
    delBtn.title = _t("seg_del_btn_title");
    delBtn.addEventListener("click", async () => {
      currentRangesList.splice(idx, 1);
      editingRangeIdx = -1;
      renderRangesList();
      updateRangeSummary();
      await persistRangeForTarget();
    });

    acts.appendChild(editBtn);
    acts.appendChild(delBtn);
    row.appendChild(lbl);
    row.appendChild(acts);
    box.appendChild(row);
  });
}

const LIVE_LOCK_BTN_TEXT = "🔒 直播中鎖定區間下載（關台轉檔後自動解鎖）";

function isTargetCurrentlyLive() {
  if (!currentTabIsLive) return false;
  const typed = getTypedTargetUrl();
  if (!typed) return true;
  const targetKey = normalizeUrlKey(typed);
  const tabKey = normalizeUrlKey(currentTabUrl);
  return Boolean(targetKey && tabKey && targetKey === tabKey);
}

function applyLiveRangeLockUI() {
  const locked = isTargetCurrentlyLive();
  const dlBtn = $("downloadRangeBtn");
  const ldBtn = $("loadRangeBtn");
  const rowEl = $("rangeActionRow");
  const directBtn = $("downloadDirect");
  if (directBtn) {
    directBtn.textContent = locked ? _t("btn_download_live_mkv") : _t("btn_download_direct");
    directBtn.title = directBtn.textContent;
    directBtn.setAttribute("aria-label", directBtn.textContent);
  }
  if (rowEl) rowEl.classList.toggle("stacked", locked);
  if (dlBtn) {
    dlBtn.classList.toggle("live-locked", locked);
    if (locked) {
      dlBtn.textContent = _t("live_lock_btn");
      dlBtn.disabled = true;
    } else {
      dlBtn.textContent = _t("btn_dl_ranges");
    }
  }
  if (ldBtn) {
    ldBtn.classList.toggle("live-locked", locked);
    if (locked) {
      ldBtn.textContent = _t("live_lock_btn");
      ldBtn.disabled = true;
    } else {
      ldBtn.textContent = _t("btn_load_ranges");
    }
  }
}

function setRangeButtonsEnabled(enabled) {
  const locked = isTargetCurrentlyLive();
  const dlBtn = $("downloadRangeBtn");
  const ldBtn = $("loadRangeBtn");
  applyLiveRangeLockUI();
  if (!locked) {
    if (dlBtn) dlBtn.disabled = !enabled;
    if (ldBtn) ldBtn.disabled = !enabled;
  }
}

function updateRangeSummary() {
  const inEl = $("inTimeInput");
  const outEl = $("outTimeInput");
  const addBtn = $("addRangeBtn");
  const inParsed = parseTimeInput(inEl.value);
  const outParsed = parseTimeInput(outEl.value);
  const infoEl = $("rangeDurationInfo");
  infoEl.classList.remove("range-err");
  inEl.classList.remove("input-err");
  outEl.classList.remove("input-err");
  const hasList = currentRangesList.length > 0;

  if (inParsed.error) {
    infoEl.textContent = _t("err_in_fmt_prefix", { err: inParsed.error });
    infoEl.classList.add("range-err");
    inEl.classList.add("input-err");
    if (addBtn) addBtn.disabled = true;
    setRangeButtonsEnabled(false);
    return { valid: false, inSec: null, outSec: null, error: inParsed.error };
  }
  if (outParsed.error) {
    infoEl.textContent = _t("err_out_fmt_prefix", { err: outParsed.error });
    infoEl.classList.add("range-err");
    outEl.classList.add("input-err");
    if (addBtn) addBtn.disabled = true;
    setRangeButtonsEnabled(false);
    return { valid: false, inSec: null, outSec: null, error: outParsed.error };
  }
  if (inParsed.empty && outParsed.empty) {
    infoEl.textContent = hasList ? _t("range_count_info", { count: currentRangesList.length }) : _t("range_empty");
    if (addBtn) addBtn.disabled = true;
    setRangeButtonsEnabled(hasList);
    return { valid: hasList, inSec: null, outSec: null, error: hasList ? "" : _t("err_need_in_out") };
  }
  if (!inParsed.empty && !outParsed.empty) {
    if (outParsed.sec <= inParsed.sec) {
      infoEl.textContent = _t("err_out_gt_in");
      infoEl.classList.add("range-err");
      inEl.classList.add("input-err");
      outEl.classList.add("input-err");
      if (addBtn) addBtn.disabled = true;
      setRangeButtonsEnabled(false);
      return { valid: false, inSec: inParsed.sec, outSec: outParsed.sec, error: _t("err_out_gt_in") };
    }
    const dur = Math.floor(outParsed.sec - inParsed.sec);
    infoEl.textContent = hasList
      ? _t("range_cur_and_list", { dur: formatShortDur(dur), count: currentRangesList.length })
      : _t("range_len_info", { clock: formatClock(dur), sec: dur });
    if (addBtn) addBtn.disabled = false;
    setRangeButtonsEnabled(true);
    return { valid: true, inSec: inParsed.sec, outSec: outParsed.sec, error: "" };
  }
  if (!inParsed.empty) {
    infoEl.textContent = _t("range_in_to_end", { time: formatClock(inParsed.sec) });
    if (addBtn) addBtn.disabled = true;
    setRangeButtonsEnabled(true);
    return { valid: true, inSec: inParsed.sec, outSec: null, error: "" };
  }
  infoEl.textContent = _t("range_start_to_out", { time: formatClock(outParsed.sec) });
  if (addBtn) addBtn.disabled = false;
  setRangeButtonsEnabled(true);
  return { valid: true, inSec: 0, outSec: outParsed.sec, error: "" };
}

async function addCurrentRangeToList() {
  const check = updateRangeSummary();
  const inParsed = parseTimeInput($("inTimeInput").value);
  const outParsed = parseTimeInput($("outTimeInput").value);
  if (inParsed.error || outParsed.error) {
    showMessage(check.error || _t("err_time_general"), true);
    return;
  }
  if (outParsed.empty) {
    showMessage(_t("err_need_out_before_add"), true);
    return;
  }
  const sSec = inParsed.empty ? 0 : Math.floor(inParsed.sec);
  const eSec = Math.floor(outParsed.sec);
  if (eSec <= sSec) {
    showMessage(_t("err_out_gt_in"), true);
    return;
  }
  const beforeLen = currentRangesList.length;
  currentRangesList = mergeRangesList([...currentRangesList, { start_sec: sSec, end_sec: eSec }]);
  $("inTimeInput").value = "";
  $("outTimeInput").value = "";
  renderRangesList();
  updateRangeSummary();
  await persistRangeForTarget();
  const merged = currentRangesList.length <= beforeLen;
  showMessage(_t(merged ? "msg_added_to_list_merged" : "msg_added_to_list", { count: currentRangesList.length }), false);
}

let popupStorageQueue = Promise.resolve();
let selfStorageWriteCount = 0;

function enqueuePopupStorageOp(task) {
  const run = popupStorageQueue.then(task, task);
  popupStorageQueue = run.catch(() => {});
  return run;
}

async function persistRangeForTarget() {
  const key = normalizeUrlKey(getTargetUrl());
  if (!key) return;
  const inParsed = parseTimeInput($("inTimeInput").value);
  const outParsed = parseTimeInput($("outTimeInput").value);
  const rangesSnap = mergeRangesList(currentRangesList);
  const editIdxSnap = editingRangeIdx >= 0 && editingRangeIdx < rangesSnap.length ? editingRangeIdx : null;
  await enqueuePopupStorageOp(async () => {
    const stored = await chrome.storage.local.get({ clipperRangesByUrl: {} });
    const map = stored.clipperRangesByUrl && typeof stored.clipperRangesByUrl === "object"
      ? { ...stored.clipperRangesByUrl }
      : {};
    if (inParsed.empty && outParsed.empty && !rangesSnap.length) {
      delete map[key];
    } else {
      map[key] = {
        in_sec: inParsed.empty || inParsed.error ? null : Math.floor(inParsed.sec),
        out_sec: outParsed.empty || outParsed.error ? null : Math.floor(outParsed.sec),
        ranges: rangesSnap,
        editing_idx: editIdxSnap,
        updated_at: Date.now()
      };
    }
    const entries = Object.entries(map).sort((a, b) => (b[1].updated_at || 0) - (a[1].updated_at || 0));
    selfStorageWriteCount += 1;
    try {
      await chrome.storage.local.set({ clipperRangesByUrl: Object.fromEntries(entries.slice(0, 50)) });
    } catch (err) {
      selfStorageWriteCount = Math.max(0, selfStorageWriteCount - 1);
      throw err;
    } finally {
      setTimeout(() => {
        selfStorageWriteCount = Math.max(0, selfStorageWriteCount - 1);
      }, 0);
    }
  });
}

async function restoreRangeForTarget(options = {}) {
  const preserveFocused = Boolean(options && options.preserveFocusedInputs);
  const inEl = $("inTimeInput");
  const outEl = $("outTimeInput");
  const activeEl = typeof document !== "undefined" ? document.activeElement : null;
  const keepIn = preserveFocused && activeEl === inEl;
  const keepOut = preserveFocused && activeEl === outEl;
  const key = normalizeUrlKey(getTargetUrl());
  if (!key) {
    if (!keepIn && inEl) inEl.value = "";
    if (!keepOut && outEl) outEl.value = "";
    currentRangesList = [];
    renderRangesList();
    updateRangeSummary();
    return;
  }
  const stored = await chrome.storage.local.get({ clipperRangesByUrl: {} });
  const map = stored.clipperRangesByUrl || {};
  const rec = map[key];
  if (rec && typeof rec === "object") {
    if (!keepIn && inEl) {
      inEl.value = rec.in_sec !== null && rec.in_sec !== undefined ? formatClock(rec.in_sec) : "";
    }
    if (!keepOut && outEl) {
      outEl.value = rec.out_sec !== null && rec.out_sec !== undefined ? formatClock(rec.out_sec) : "";
    }
    currentRangesList = mergeRangesList(rec.ranges || []);
    editingRangeIdx = (
      rec.editing_idx !== null &&
      rec.editing_idx !== undefined &&
      Number.isInteger(rec.editing_idx) &&
      rec.editing_idx >= 0 &&
      rec.editing_idx < currentRangesList.length
    ) ? rec.editing_idx : -1;
  } else {
    if (!keepIn && inEl) inEl.value = "";
    if (!keepOut && outEl) outEl.value = "";
    currentRangesList = [];
    editingRangeIdx = -1;
  }
  renderRangesList();
  updateRangeSummary();
}

async function queryActiveTabLiveStatus(tabId) {
  if (tabId === null || tabId === undefined) return false;
  try {
    const resp = await chrome.tabs.sendMessage(tabId, { type: "GET_PAGE_LIVE_STATUS" });
    if (resp && resp.ok && typeof resp.isLive === "boolean") {
      return resp.isLive;
    }
  } catch (_err) {
    // 分頁尚未重新整理，改走 scripting 直接偵測
  }
  if (chrome.scripting && typeof chrome.scripting.executeScript === "function") {
    try {
      const results = await chrome.scripting.executeScript({
        target: { tabId, allFrames: false },
        func: () => {
          const hostName = (location.hostname || "").toLowerCase();
          const pathName = (location.pathname || "").toLowerCase();
          if (hostName.includes("youtube.com")) {
            const player = document.querySelector(".html5-video-player");
            if (player && player.classList.contains("ytp-live")) return true;
            const liveBadge = document.querySelector(".ytp-live-badge");
            if (liveBadge && liveBadge.offsetParent !== null && window.getComputedStyle(liveBadge).display !== "none") return true;
            const metaLive = document.querySelector('meta[itemprop="isLiveBroadcast"][content="True"]');
            const metaEnd = document.querySelector('meta[itemprop="endDate"]');
            return Boolean(metaLive && !metaEnd);
          }
          if (hostName.includes("twitch.tv")) {
            if (pathName.includes("/videos/") || pathName.includes("/clip/")) return false;
            if (document.querySelector(".live-indicator-container, [data-a-target='animated-channel-viewers-count']")) return true;
            const statusEl = document.querySelector(".tw-channel-status-text-indicator");
            return Boolean(statusEl && /live|直播/i.test(statusEl.textContent || ""));
          }
          if (hostName.includes("live.bilibili.com")) {
            const v = document.querySelector("video");
            return Boolean(v && v.readyState > 0 && !v.ended);
          }
          return false;
        }
      });
      return Boolean(results && results[0] && results[0].result);
    } catch (_err2) {
      return false;
    }
  }
  return false;
}

let detectedMediaItems = [];
let detectedMediaMeta = { referer: "", page_url: "", user_agent: "" };

function renderDetectedMediaCard() {
  const card = $("detectedMediaCard");
  const sel = $("detectedMediaSelect");
  if (!card || !sel) return;
  const manualVal = $("targetUrlInput") ? $("targetUrlInput").value.trim() : "";
  if (manualVal || !detectedMediaItems.length) {
    card.style.display = "none";
    return;
  }
  const prevVal = sel.value;
  sel.innerHTML = "";
  for (const item of detectedMediaItems) {
    const opt = document.createElement("option");
    opt.value = item.url;
    opt.textContent = item.label || item.url;
    sel.appendChild(opt);
  }
  if (prevVal && detectedMediaItems.some((it) => it.url === prevVal)) {
    sel.value = prevVal;
  } else if (detectedMediaItems[0]) {
    sel.value = detectedMediaItems[0].url;
  }
  card.style.display = "block";
}

async function refreshDetectedMediaForTab() {
  detectedMediaItems = [];
  detectedMediaMeta = { referer: currentTabUrl || "", page_url: currentTabUrl || "", user_agent: (typeof navigator !== "undefined" && navigator.userAgent) || "" };
  if (currentTabId === null || !isValidHttpUrl(currentTabUrl)) {
    renderDetectedMediaCard();
    return null;
  }
  try {
    const res = await chrome.runtime.sendMessage({
      type: "tab.get_detected_media",
      payload: { tabId: currentTabId, pageUrl: currentTabUrl }
    });
    if (res && res.ok && !res.isMajor && Array.isArray(res.candidates)) {
      detectedMediaItems = res.candidates;
      detectedMediaMeta = {
        referer: res.referer || currentTabUrl,
        page_url: res.page_url || currentTabUrl,
        user_agent: res.user_agent || ((typeof navigator !== "undefined" && navigator.userAgent) || "")
      };
    }
    renderDetectedMediaCard();
    return res || null;
  } catch (_err) {
    renderDetectedMediaCard();
    return null;
  }
}

async function unlockCurrentPageRightClick() {
  const tab = await activeTab();
  const tabId = tab && tab.id !== undefined ? tab.id : currentTabId;
  const pageUrl = (tab && tab.url) || currentTabUrl || "";
  if (tabId === null || tabId === undefined) {
    showMessage(_t("err_no_active_tab"), true);
    return;
  }
  try {
    const res = await chrome.runtime.sendMessage({
      type: "tab.unlock_context_menu",
      payload: { tabId, pageUrl }
    });
    if (!res || res.ok === false) {
      showMessage((res && res.error) || _t("err_unlock_protected_page"), true);
      return;
    }
    showMessage(res.message || _t("msg_unlock_right_click_ok"), false);
  } catch (_err) {
    showMessage(_t("err_unlock_protected_page"), true);
  }
}

async function initTargetUrlFromTab() {
  const tab = await activeTab();
  currentTabId = tab && tab.id !== undefined ? tab.id : null;
  currentTabUrl = (tab && tab.url) || "";
  currentTabTitle = (tab && tab.title) || "";
  // 開啟彈窗時網址輸入框預設留空（留空即自動使用目前分頁）
  $("targetUrlInput").value = "";
  currentTabIsLive = isValidHttpUrl(currentTabUrl) ? await queryActiveTabLiveStatus(currentTabId) : false;
  updateUrlMismatchWarning();
  await restoreRangeForTarget();
  applyLiveRangeLockUI();
  await refreshDetectedMediaForTab();
  if (lastDetailedStatus) {
    renderActiveTasks(lastDetailedStatus, true);
  }
}

async function queryActiveTabVideoTime(tabId) {
  // 1. 優先向已載入的 content.js 詢問
  try {
    const resp = await chrome.tabs.sendMessage(tabId, { type: "GET_VIDEO_CURRENT_TIME" });
    if (resp && resp.ok && Number.isFinite(Number(resp.currentTime))) {
      return resp;
    }
  } catch (_err) {
    // 分頁尚未重新整理或非預設三平台，改走 scripting 直接讀取
  }

  // 2. 備援：透過 chrome.scripting.executeScript 即時讀取頁面（含 iframe）中的 <video> 時間，免重整頁面
  if (chrome.scripting && typeof chrome.scripting.executeScript === "function") {
    try {
      const results = await chrome.scripting.executeScript({
        target: { tabId, allFrames: true },
        func: () => {
          const videos = Array.from(document.querySelectorAll("video")).filter(
            (v) => Number.isFinite(v.currentTime) && (v.readyState > 0 || v.currentTime > 0 || v.clientWidth > 0)
          );
          if (!videos.length) return null;
          const playing = videos.find((v) => !v.paused && !v.ended);
          const pick = playing || videos.sort((a, b) => (b.clientWidth * b.clientHeight) - (a.clientWidth * a.clientHeight))[0];
          if (!pick) return null;
          return {
            currentTime: Math.max(0, Number(pick.currentTime) || 0),
            playing: !pick.paused && !pick.ended,
            area: (pick.clientWidth || 0) * (pick.clientHeight || 0)
          };
        }
      });
      const hits = (results || []).map((r) => r && r.result).filter(Boolean);
      if (hits.length) {
        const best = hits.find((h) => h.playing) || hits.sort((a, b) => (b.area || 0) - (a.area || 0))[0];
        return {
          ok: true,
          currentTime: best.currentTime,
          formatted: formatClock(best.currentTime)
        };
      }
    } catch (_err2) {
      // 例如 chrome:// 頁面不可注入
    }
  }
  return { ok: false, error: _t("err_no_video_detail") };
}

async function grabCurrentVideoTime(targetInputId) {
  const tab = await activeTab();
  if (tab && tab.id !== undefined) {
    currentTabId = tab.id;
    currentTabUrl = tab.url || currentTabUrl;
    currentTabTitle = tab.title || currentTabTitle;
  }
  const targetUrl = getTargetUrl();
  const targetKey = normalizeUrlKey(targetUrl);
  const tabKey = normalizeUrlKey(currentTabUrl);
  if (targetKey && tabKey && targetKey !== tabKey) {
    const warnMsg = _t("url_mismatch_warn");
    $("rangeDurationInfo").textContent = warnMsg;
    $("rangeDurationInfo").classList.add("range-err");
    showMessage(warnMsg, true);
    return;
  }
  if (currentTabId === null) {
    showMessage(_t("err_no_active_tab"), true);
    return;
  }
  const resp = await queryActiveTabVideoTime(currentTabId);
  if (!resp || !resp.ok) {
    const errMsg = (resp && resp.error) || _t("toast_no_video");
    $("rangeDurationInfo").textContent = errMsg;
    $("rangeDurationInfo").classList.add("range-err");
    showMessage(errMsg, true);
    return;
  }
  $(targetInputId).value = resp.formatted;
  const check = updateRangeSummary();
  await persistRangeForTarget();
  const label = targetInputId === "inTimeInput" ? "IN" : "OUT";
  if (!check.valid && check.error) {
    showMessage(_t("msg_grabbed_warn", { label, time: resp.formatted, err: check.error }), true);
  } else {
    showMessage(_t("msg_grabbed_ok", { label, time: resp.formatted }), false);
  }
}

async function launchMainApp() {
  $("launchApp").disabled = true;
  showMessage(_t("msg_launching_app"), false);
  try {
    const curLang = _i18n ? _i18n.getLang() : "";
    if (curLang) {
      uiLangManual = true;
      await chrome.storage.local.set({ uiLang: curLang, uiLangManual: true }).catch(() => {});
    }
    const protocolUrl = curLang
      ? `vtpulse://open?lang=${encodeURIComponent(curLang)}`
      : "vtpulse://open";
    const a = document.createElement("a");
    a.href = protocolUrl;
    a.style.display = "none";
    document.body.appendChild(a);
    a.click();
    a.remove();
    const res = await chrome.runtime.sendMessage({ type: "bridge.launch_app", alreadyTriggered: true });
    if (!res || res.ok === false) throw new Error(res ? res.error : _t("err_launch_fail"));
    await refreshStatus();
    showMessage(_t("msg_app_launched"), false);
  } catch (error) {
    showMessage(error.message || _t("err_launch_manual"), true);
  } finally {
    $("launchApp").disabled = false;
  }
}

async function resetManualUrlInputAfterSend() {
  const inputEl = $("targetUrlInput");
  if (inputEl) {
    inputEl.value = "";
    inputEl.focus();
  }
  updateUrlMismatchWarning();
  await restoreRangeForTarget();
  if (lastDetailedStatus) {
    renderActiveTasks(lastDetailedStatus, true);
  }
}

async function sendCurrent(action) {
  const { url, isManual } = await resolveTargetUrl();
  if (!isValidHttpUrl(url)) {
    showMessage(
      isManual ? _t("err_invalid_manual_url") : _t("err_invalid_tab_url"),
      true
    );
    return;
  }
  const isSameTab = normalizeUrlKey(url) === normalizeUrlKey(currentTabUrl);
  let finalUrl = url;
  const payload = {
    url: finalUrl,
    action,
    mode: "direct",
    title: isSameTab ? currentTabTitle : ""
  };
  const ua = (typeof navigator !== "undefined" && navigator.userAgent) ? String(navigator.userAgent) : "";

  // 非主流網站且網址欄留空時：共用內嵌媒體解析器（含使用者在偵測清單所選串流）與防盜鏈標頭透傳
  if (!isManual && action === "download_video" && currentTabId !== null) {
    let picked = null;
    const selEl = $("detectedMediaSelect");
    if (selEl && selEl.value && detectedMediaItems.length) {
      picked = detectedMediaItems.find((it) => it.url === selEl.value) || detectedMediaItems[0];
    }
    if (!picked) {
      const emb = await refreshDetectedMediaForTab();
      if (emb && emb.ok && !emb.isMajor && emb.best) {
        picked = emb.best;
      }
    }
    if (picked && isValidHttpUrl(picked.url)) {
      payload.url = picked.url;
      payload.referer = picked.referer || detectedMediaMeta.referer || currentTabUrl;
      payload.page_url = detectedMediaMeta.page_url || currentTabUrl;
      payload.user_agent = detectedMediaMeta.user_agent || ua;
    } else if (isSameTab && currentTabUrl) {
      payload.referer = currentTabUrl;
      payload.page_url = currentTabUrl;
      if (ua) payload.user_agent = ua;
    }
  } else if (action === "download_media" && !isManual && currentTabId !== null) {
    // 位於 Twitch 頻道頁且網址欄留空按「直接下載圖片／GIF」：優先抓取分頁 DOM 主頭像
    try {
      const uObj = new URL(url);
      const hLow = (uObj.hostname || "").toLowerCase();
      const segs = (uObj.pathname || "").split("/").filter(Boolean);
      const isTwChannel = (hLow === "twitch.tv" || hLow === "www.twitch.tv" || hLow === "m.twitch.tv")
        && segs.length === 1
        && !TWITCH_NON_CHANNEL_SEGMENTS.has(segs[0].toLowerCase());
      if (isTwChannel) {
        const twRes = await chrome.runtime.sendMessage({
          type: "tab.get_twitch_channel_avatar",
          payload: { tabId: currentTabId, pageUrl: currentTabUrl }
        });
        if (twRes && twRes.ok && isValidHttpUrl(twRes.avatarUrl)) {
          payload.url = twRes.avatarUrl;
          if (twRes.channel) payload.custom_filename = `twitch_${twRes.channel}_avatar`;
        }
        payload.referer = currentTabUrl;
        payload.page_url = currentTabUrl;
        if (ua) payload.user_agent = ua;
      }
    } catch (_e) {}
  } else if (action === "download_thumbnail") {
    if (!isManual && currentTabId !== null) {
      try {
        const thumbProbe = await chrome.runtime.sendMessage({
          type: "tab.probe_thumbnails",
          payload: { tabId: currentTabId, pageUrl: currentTabUrl }
        });
        const items = (thumbProbe && Array.isArray(thumbProbe.thumbnails)) ? thumbProbe.thumbnails : [];
        if (items.length && isValidHttpUrl(items[0].url)) {
          payload.thumbnail_url = items[0].url;
        }
      } catch (_e) {}
      if (currentTabUrl) {
        payload.referer = currentTabUrl;
        payload.page_url = currentTabUrl;
      }
    }
    if (ua) payload.user_agent = ua;
  }

  showMessage(_t("msg_queueing"), false);
  try {
    const response = await chrome.runtime.sendMessage({
      type: "bridge.send_url",
      payload
    });
    if (!response || response.ok === false) throw new Error(response ? response.error : _t("err_send_fail"));
    await refreshStatus();
    if (isManual) {
      await resetManualUrlInputAfterSend();
      showMessage(_t("queued_next"), false);
    } else {
      const defaultOk = action === "load_stream"
        ? _t("msg_stream_queued")
        : (action === "download_thumbnail" ? _t("msg_thumb_queued") : _t("msg_dl_queued"));
      showMessage(response.message || defaultOk, false);
    }
  } catch (error) {
    showMessage(error.message || _t("err_send_fail"), true);
    if (String(error.message || "").includes("開啟 VTPulse") || String(error.message || "").includes("open VTPulse")) setStatus(false);
  }
}

async function sendRangeAction(mode) {
  if (isTargetCurrentlyLive()) {
    showMessage(_t("err_live_range_locked"), true);
    return;
  }
  const { url, isManual } = await resolveTargetUrl();
  if (!isValidHttpUrl(url)) {
    showMessage(
      isManual ? _t("err_invalid_manual_url") : _t("err_invalid_tab_url"),
      true
    );
    return;
  }
  const rangeCheck = updateRangeSummary();
  if (!rangeCheck.valid) {
    showMessage(rangeCheck.error || _t("err_need_valid_range"), true);
    return;
  }
  await persistRangeForTarget();
  const isSameTab = normalizeUrlKey(url) === normalizeUrlKey(currentTabUrl);
  const isDirect = mode === "direct";

  // 組合所有待送出的區間（若清單有項目且當前 IN/OUT 也有合法起訖則一併合併）
  let toSend = [...currentRangesList];
  if (rangeCheck.inSec !== null && rangeCheck.outSec !== null && rangeCheck.outSec > rangeCheck.inSec) {
    toSend = mergeRangesList([...toSend, { start_sec: rangeCheck.inSec, end_sec: rangeCheck.outSec }]);
  }

  const payload = {
    url,
    action: isDirect ? "download_video" : "load_stream",
    mode: isDirect ? "direct" : "configure",
    title: isSameTab ? currentTabTitle : ""
  };

  if (toSend.length >= 1) {
    payload.ranges = toSend.map((seg) => ({
      start_sec: seg.start_sec,
      end_sec: seg.end_sec,
      start_time: formatClock(seg.start_sec),
      end_time: formatClock(seg.end_sec)
    }));
    if (toSend.length === 1) {
      payload.start_sec = toSend[0].start_sec;
      payload.end_sec = toSend[0].end_sec;
      payload.start_time = formatClock(toSend[0].start_sec);
      payload.end_time = formatClock(toSend[0].end_sec);
    }
  } else {
    // 僅填 IN 至片尾之單段情境
    payload.start_time = $("inTimeInput").value.trim() || "00:00:00";
    payload.start_sec = rangeCheck.inSec;
  }

  const isMulti = toSend.length > 1;
  showMessage(
    isDirect
      ? (isMulti ? _t("msg_queueing_range_multi", { count: toSend.length }) : _t("msg_queueing_range_single"))
      : (isMulti ? _t("msg_loading_range_multi", { count: toSend.length }) : _t("msg_loading_range_single")),
    false
  );
  try {
    const response = await chrome.runtime.sendMessage({
      type: "bridge.send_range",
      payload
    });
    if (!response || response.ok === false) throw new Error(response ? response.error : _t("err_send_range_fail"));
    await refreshStatus();
    if (isManual) {
      await resetManualUrlInputAfterSend();
      showMessage(
        isDirect ? _t("queued_next") : _t("loaded_next"),
        false
      );
    } else {
      const defaultMsg = isDirect
        ? (isMulti ? _t("msg_range_queued_multi", { count: toSend.length }) : _t("msg_range_queued_single"))
        : (isMulti ? _t("msg_range_loaded_multi", { count: toSend.length }) : _t("msg_range_loaded_single"));
      showMessage(response.message || defaultMsg, false);
    }
  } catch (error) {
    showMessage(error.message || _t("err_send_range_fail"), true);
    if (String(error.message || "").includes("開啟 VTPulse") || String(error.message || "").includes("open VTPulse")) setStatus(false);
  }
}

async function focusMainApp() {
  showMessage(_t("msg_focusing_app"), false);
  try {
    const response = await chrome.runtime.sendMessage({ type: "bridge.focus" });
    if (!response || response.ok === false) throw new Error(response ? response.error : _t("err_focus_fail"));
    await refreshStatus();
    showMessage(_t("msg_app_focused"), false);
  } catch (error) {
    showMessage(error.message || _t("err_focus_restart"), true);
  }
}

async function openMainSettings() {
  showMessage(_t("msg_opening_settings"), false);
  try {
    const response = await chrome.runtime.sendMessage({ type: "bridge.open_settings" });
    if (!response || response.ok === false) throw new Error(response ? response.error : _t("err_open_settings_fail"));
    await refreshStatus();
    showMessage(_t("msg_settings_opened"), false);
  } catch (error) {
    showMessage(error.message || _t("err_open_settings_restart"), true);
  }
}

$("pasteUrlBtn").addEventListener("click", async () => {
  try {
    const text = (await navigator.clipboard.readText()).trim();
    if (!text) {
      showMessage(_t("err_clipboard_empty"), true);
      return;
    }
    $("targetUrlInput").value = text;
    $("targetUrlInput").focus();
    updateUrlMismatchWarning();
    await restoreRangeForTarget();
    if (lastDetailedStatus) {
      renderActiveTasks(lastDetailedStatus, true);
    }
    showMessage(_t("msg_pasted_url"), false);
  } catch (_err) {
    showMessage(_t("err_clipboard_denied"), true);
  }
});

$("targetUrlInput").addEventListener("input", () => {
  updateUrlMismatchWarning();
  updateRangeSummary();
  renderDetectedMediaCard();
});

$("targetUrlInput").addEventListener("change", async () => {
  updateUrlMismatchWarning();
  await restoreRangeForTarget();
  if (lastDetailedStatus) {
    renderActiveTasks(lastDetailedStatus, true);
  }
});

$("targetUrlInput").addEventListener("keydown", (ev) => {
  if (ev.key === "Enter" && !ev.isComposing) {
    ev.preventDefault();
    sendCurrent("download_video");
  }
});

$("grabInBtn").addEventListener("click", () => grabCurrentVideoTime("inTimeInput"));
$("grabOutBtn").addEventListener("click", () => grabCurrentVideoTime("outTimeInput"));

$("inTimeInput").addEventListener("input", () => {
  updateRangeSummary();
  persistRangeForTarget();
});

$("outTimeInput").addEventListener("input", () => {
  updateRangeSummary();
  persistRangeForTarget();
});

$("addRangeBtn").addEventListener("click", addCurrentRangeToList);

$("clearRangeBtn").addEventListener("click", async () => {
  $("inTimeInput").value = "";
  $("outTimeInput").value = "";
  currentRangesList = [];
  renderRangesList();
  updateRangeSummary();
  await persistRangeForTarget();
  showMessage(_t("msg_ranges_cleared"), false);
});

$("downloadRangeBtn").addEventListener("click", () => sendRangeAction("direct"));
$("loadRangeBtn").addEventListener("click", () => sendRangeAction("configure"));

$("save").addEventListener("click", async () => {
  const port = Number.parseInt($("port").value, 10);
  const token = $("token").value.trim();
  if (!Number.isInteger(port) || port < 1024 || port > 65535 || !token) {
    showMessage(_t("err_invalid_port_token"), true);
    return;
  }
  await chrome.storage.local.set({ port, token, manualOverride: true });
  showMessage(_t("msg_manual_saved"), false);
  await refreshStatus();
});

$("automatic").addEventListener("click", async () => {
  await chrome.storage.local.set({ port: DEFAULT_PORT, token: "", manualOverride: false });
  await loadConfig();
  showMessage(_t("msg_auto_restored"), false);
  await refreshStatus();
});

$("launchApp").addEventListener("click", launchMainApp);
$("stopCurrentLiveBtn").addEventListener("click", () => {
  if (!matchedCurrentLiveTarget) return;
  executeStop(matchedCurrentLiveTarget, $("stopCurrentLiveBtn"), _t("stop_sent_live"));
});
$("stopAllTasksBtn").addEventListener("click", () => {
  executeStop("all", $("stopAllTasksBtn"));
});
$("load").addEventListener("click", () => sendCurrent("load_stream"));
$("downloadDirect").addEventListener("click", () => sendCurrent("download_video"));
if ($("downloadThumbnail")) {
  $("downloadThumbnail").addEventListener("click", () => sendCurrent("download_thumbnail"));
}
$("media").addEventListener("click", () => sendCurrent("download_media"));
$("focusApp").addEventListener("click", focusMainApp);
$("openSettings").addEventListener("click", openMainSettings);
if ($("unlockRightClick")) {
  $("unlockRightClick").addEventListener("click", unlockCurrentPageRightClick);
}

if (chrome.storage && chrome.storage.onChanged) {
  chrome.storage.onChanged.addListener((changes, areaName) => {
    if (areaName === "local" && changes.clipperRangesByUrl) {
      if (selfStorageWriteCount > 0) {
        selfStorageWriteCount -= 1;
        return;
      }
      restoreRangeForTarget({ preserveFocusedInputs: true });
    }
  });
}

if ($("langSelect")) {
  $("langSelect").addEventListener("change", async (ev) => {
    const nextLang = ev.target.value;
    let res = null;
    try {
      res = await chrome.runtime.sendMessage({ type: "bridge.set_language", uiLang: nextLang });
    } catch (_e) {
      // 主程式離線時仍允許本機暫切插件語言
      res = null;
    }
    if (res && res.locked) {
      const curLang = (_i18n ? _i18n.normalizeLang(res.ui_language) : res.ui_language) || "zh-TW";
      applyPopupLanguage(curLang, false);
      $("langSelect").disabled = true;
      $("langSelect").title = _t("lang_locked_tip");
      showMessage(res.error || _t("lang_locked_tip"), true);
      return;
    }
    if (res && res.ok === false && !res.offline && res.ui_language) {
      const curLang = _i18n ? _i18n.normalizeLang(res.ui_language) : res.ui_language;
      applyPopupLanguage(curLang, false);
      showMessage(res.error || _t("err_send_fail"), true);
      return;
    }
    const isOffline = !res || Boolean(res.offline);
    applyPopupLanguage(nextLang, isOffline);
    chrome.runtime.sendMessage({ type: "bridge.broadcast_lang", uiLang: nextLang }).catch(() => {});
  });
}

const VALID_DRAG_SAVE_MODES = new Set(["popup", "bottom", "off"]);
const VALID_DRAG_DRAWER_THEMES = new Set(["system", "light", "dark"]);
let currentDragSaveMode = "popup";
let currentDragDrawerTheme = "system";

function normalizeDragSaveMode(rawMode, legacyVtpEnabled, legacyDragEnabled) {
  const s = typeof rawMode === "string" ? rawMode.trim().toLowerCase() : "";
  if (VALID_DRAG_SAVE_MODES.has(s)) return s;
  if (legacyVtpEnabled === false || legacyDragEnabled === false) return "off";
  return "popup";
}

function normalizeDragDrawerTheme(rawTheme) {
  const s = typeof rawTheme === "string" ? rawTheme.trim().toLowerCase() : "";
  return VALID_DRAG_DRAWER_THEMES.has(s) ? s : "system";
}

function showCollectionMessage(message, isError = false) {
  const el = $("collectionSettingsMessage");
  if (!el) return;
  el.textContent = message;
  el.style.color = isError ? "#b91c1c" : "#475569";
}

function renderCollectionSettingsState() {
  const modeCards = [
    ["dragModePopupCard", "popup"],
    ["dragModeBottomCard", "bottom"],
    ["dragModeOffCard", "off"]
  ];
  for (const [id, modeVal] of modeCards) {
    const btn = $(id);
    if (!btn) continue;
    const active = currentDragSaveMode === modeVal;
    if (btn.classList && typeof btn.classList.toggle === "function") {
      btn.classList.toggle("is-active", active);
    }
    if (typeof btn.setAttribute === "function") {
      btn.setAttribute("aria-pressed", active ? "true" : "false");
    }
  }
  const descEl = $("dragModeDescHint");
  if (descEl) {
    const descKey = currentDragSaveMode === "bottom"
      ? "collection_mode_desc_bottom"
      : (currentDragSaveMode === "off" ? "collection_mode_desc_off" : "collection_mode_desc_popup");
    descEl.textContent = _t(descKey);
  }
  const themeCards = [
    ["dragThemeSystemCard", "system"],
    ["dragThemeLightCard", "light"],
    ["dragThemeDarkCard", "dark"]
  ];
  for (const [id, themeVal] of themeCards) {
    const btn = $(id);
    if (!btn) continue;
    const active = currentDragDrawerTheme === themeVal;
    if (btn.classList && typeof btn.classList.toggle === "function") {
      btn.classList.toggle("is-active", active);
    }
    if (typeof btn.setAttribute === "function") {
      btn.setAttribute("aria-pressed", active ? "true" : "false");
    }
  }
}

function setPopupSubview(viewName) {
  const mainView = $("popupMainView");
  const subView = $("collectionSettingsView");
  const showCollection = viewName === "collection";
  if (mainView && mainView.style) mainView.style.display = showCollection ? "none" : "block";
  if (subView && subView.style) subView.style.display = showCollection ? "block" : "none";
  if (showCollection) {
    showCollectionMessage("", false);
    renderCollectionSettingsState();
  }
}

let collectionSettingsEventsBound = false;

async function notifyActiveTabDragSettings(patch) {
  try {
    let tabId = currentTabId;
    if (tabId === null || tabId === undefined) {
      const tab = await activeTab();
      tabId = tab && tab.id !== undefined ? tab.id : null;
    }
    if (tabId !== null && tabId !== undefined && chrome.tabs && typeof chrome.tabs.sendMessage === "function") {
      const p = chrome.tabs.sendMessage(tabId, {
        type: "vtpulse.dragSettingsChanged",
        ...(patch || {})
      });
      if (p && typeof p.catch === "function") p.catch(() => {});
    }
  } catch (_e) {}
}

async function selectDragSaveMode(mode) {
  const norm = normalizeDragSaveMode(mode);
  currentDragSaveMode = norm;
  renderCollectionSettingsState();
  try {
    await chrome.storage.local.set({ vtpulseDragSaveMode: norm });
  } catch (_e) {}
  notifyActiveTabDragSettings({ mode: norm, theme: currentDragDrawerTheme });
  const lblKey = norm === "bottom"
    ? "collection_mode_bottom"
    : (norm === "off" ? "collection_mode_off" : "collection_mode_popup");
  showCollectionMessage(_t("msg_collection_mode_saved", { mode: _t(lblKey) }), false);
}

async function selectDragDrawerTheme(theme) {
  const norm = normalizeDragDrawerTheme(theme);
  currentDragDrawerTheme = norm;
  renderCollectionSettingsState();
  try {
    await chrome.storage.local.set({ vtpulseDragDrawerTheme: norm });
  } catch (_e) {}
  notifyActiveTabDragSettings({ mode: currentDragSaveMode, theme: norm });
  const lblKey = norm === "light"
    ? "collection_theme_light"
    : (norm === "dark" ? "collection_theme_dark" : "collection_theme_system");
  showCollectionMessage(_t("msg_collection_theme_saved", { theme: _t(lblKey) }), false);
}

function bindCollectionSettingsEvents() {
  if (collectionSettingsEventsBound) return;
  collectionSettingsEventsBound = true;
  const openBtn = $("openCollectionSettings");
  if (openBtn) {
    openBtn.addEventListener("click", () => setPopupSubview("collection"));
  }
  const backBtn = $("collectionBackBtn");
  if (backBtn) {
    backBtn.addEventListener("click", () => setPopupSubview("main"));
  }
  const modeBindings = [
    ["dragModePopupCard", "popup"],
    ["dragModeBottomCard", "bottom"],
    ["dragModeOffCard", "off"]
  ];
  for (const [id, modeVal] of modeBindings) {
    const btn = $(id);
    if (btn) btn.addEventListener("click", () => selectDragSaveMode(modeVal));
  }
  const themeBindings = [
    ["dragThemeSystemCard", "system"],
    ["dragThemeLightCard", "light"],
    ["dragThemeDarkCard", "dark"]
  ];
  for (const [id, themeVal] of themeBindings) {
    const btn = $(id);
    if (btn) btn.addEventListener("click", () => selectDragDrawerTheme(themeVal));
  }
  if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
    document.addEventListener("keydown", (ev) => {
      const subView = $("collectionSettingsView");
      if (ev && ev.key === "Escape" && subView && subView.style && subView.style.display !== "none") {
        setPopupSubview("main");
      }
    });
  }
}

async function initCollectionSettings() {
  bindCollectionSettingsEvents();
  try {
    const st = await chrome.storage.local.get([
      "vtpulseDragSaveMode",
      "vtpulseDragDrawerTheme",
      "vtpulseDragSaveEnabled",
      "dragImageSaveEnabled"
    ]);
    const rawMode = st && typeof st.vtpulseDragSaveMode === "string"
      ? st.vtpulseDragSaveMode.trim().toLowerCase()
      : "";
    const hadNewMode = VALID_DRAG_SAVE_MODES.has(rawMode);
    currentDragSaveMode = normalizeDragSaveMode(
      rawMode,
      st ? st.vtpulseDragSaveEnabled : null,
      st ? st.dragImageSaveEnabled : null
    );
    currentDragDrawerTheme = normalizeDragDrawerTheme(st ? st.vtpulseDragDrawerTheme : "system");
    if (!hadNewMode) {
      await chrome.storage.local.set({
        vtpulseDragSaveMode: currentDragSaveMode,
        vtpulseDragDrawerTheme: currentDragDrawerTheme
      });
    }
  } catch (_e) {
    currentDragSaveMode = "popup";
    currentDragDrawerTheme = "system";
  }
  renderCollectionSettingsState();
}

bindCollectionSettingsEvents();
initPopupLanguage().then(() => {
  initCollectionSettings();
  Promise.all([loadConfig().then(refreshStatus), initTargetUrlFromTab()]);
  try {
    chrome.runtime.sendMessage({ type: "bridge.get_media_folders", payload: { scope: "image" } }).catch(() => {});
  } catch (_e) {}
});
setInterval(refreshStatus, 3000);
