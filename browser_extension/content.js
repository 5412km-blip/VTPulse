(() => {
  "use strict";

  let host = null;
  let quickToastHost = null;
  let quickToastTimer = null;
  let rangeStart = null;
  let rangeStartCreatedAt = null;
  let toastTimer = null;
  let timeTimer = null;
  let rangeUrl = location.href;
  let storageQueue = Promise.resolve();

  function enqueueStorageOp(task) {
    const run = storageQueue.then(task, task);
    storageQueue = run.catch(() => {});
    return run;
  }

  const IGNORED_QUERY_KEYS = new Set([
    "t", "time_continue", "si", "pp", "feature", "index", "start_radio",
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "spm_id_from"
  ]);

  function normalizeUrlKey(rawUrl) {
    try {
      const u = new URL(String(rawUrl || "").trim());
      if (u.protocol !== "http:" && u.protocol !== "https:") return "";
      u.hash = "";
      const kept = [];
      u.searchParams.forEach((val, key) => {
        if (!IGNORED_QUERY_KEYS.has(key.toLowerCase())) {
          kept.push([key, val]);
        }
      });
      kept.sort((a, b) => a[0].localeCompare(b[0]) || a[1].localeCompare(b[1]));
      u.search = "";
      for (const [k, v] of kept) u.searchParams.append(k, v);
      return u.toString();
    } catch (_err) {
      return "";
    }
  }

  function activeVideo() {
    const videos = Array.from(document.querySelectorAll("video"));
    if (!videos.length) return null;
    const playing = videos.find((video) => !video.paused && !video.ended && Number.isFinite(video.currentTime));
    if (playing) return playing;
    return videos
      .filter((video) => Number.isFinite(video.currentTime))
      .sort((a, b) => (b.clientWidth * b.clientHeight) - (a.clientWidth * a.clientHeight))[0] || null;
  }

  function currentTime() {
    const video = activeVideo();
    return video ? Math.max(0, Number(video.currentTime) || 0) : null;
  }

  function clock(seconds) {
    const value = Math.max(0, Math.floor(seconds));
    const hours = Math.floor(value / 3600);
    const minutes = Math.floor((value % 3600) / 60);
    const rest = value % 60;
    return [hours, minutes, rest].map((part) => String(part).padStart(2, "0")).join(":");
  }

  const _tC = (key, vars) => (window.VTPulseI18n ? window.VTPulseI18n.t(key, vars) : key);

  function isExtensionContextAlive() {
    try {
      return typeof chrome !== "undefined" && Boolean(chrome.runtime && chrome.runtime.id);
    } catch (_err) {
      return false;
    }
  }

  async function safeStorageGet(defaults) {
    const fallback = Array.isArray(defaults) ? {} : { ...(defaults || {}) };
    if (!isExtensionContextAlive() || !chrome.storage || !chrome.storage.local) {
      return fallback;
    }
    try {
      return await chrome.storage.local.get(defaults);
    } catch (_err) {
      return fallback;
    }
  }

  async function safeStorageSet(items) {
    if (!isExtensionContextAlive() || !chrome.storage || !chrome.storage.local) {
      return false;
    }
    try {
      await chrome.storage.local.set(items);
      return true;
    } catch (_err) {
      return false;
    }
  }

  function send(type, payload) {
    if (!isExtensionContextAlive()) {
      return Promise.resolve({ ok: false, error: _tC("no_app_reply") });
    }
    return new Promise((resolve) => {
      try {
        chrome.runtime.sendMessage({ type, payload }, (response) => {
          try {
            const error = chrome.runtime && chrome.runtime.lastError;
            resolve(error ? { ok: false, error: error.message } : (response || { ok: false, error: _tC("no_app_reply") }));
          } catch (_cbErr) {
            resolve({ ok: false, error: _tC("no_app_reply") });
          }
        });
      } catch (_err) {
        resolve({ ok: false, error: _tC("no_app_reply") });
      }
    });
  }

  function showQuickToast(text, isError = false) {
    if (!quickToastHost || !quickToastHost.isConnected) {
      quickToastHost = document.createElement("div");
      quickToastHost.id = "vtpulse-quick-toast-host";
      quickToastHost.style.cssText = "all:initial;position:fixed;top:16px;right:18px;z-index:2147483647;pointer-events:none;";
      const shadow = quickToastHost.attachShadow({ mode: "open" });
      shadow.innerHTML = `
        <style>
          .qtoast { font-family: "Microsoft JhengHei UI", "Noto Sans TC", sans-serif; padding: 9px 14px; color: #fff; background: rgba(15, 23, 42, 0.94); border: 1px solid #3b82f6; border-radius: 8px; box-shadow: 0 8px 24px rgba(0,0,0,0.32); font-size: 13px; font-weight: 600; opacity: 0; transform: translateY(-6px); transition: opacity .15s, transform .15s; }
          .qtoast.visible { opacity: 1; transform: translateY(0); }
          .qtoast.error { background: rgba(153, 27, 27, 0.95); border-color: #f87171; }
        </style>
        <div class="qtoast" role="status"></div>`;
      document.documentElement.appendChild(quickToastHost);
    }
    const el = quickToastHost.shadowRoot.querySelector(".qtoast");
    el.textContent = text;
    el.classList.toggle("error", Boolean(isError));
    el.classList.add("visible");
    if (quickToastTimer) clearTimeout(quickToastTimer);
    quickToastTimer = setTimeout(() => {
      if (el) el.classList.remove("visible");
    }, 1500);
  }

  function mergeRanges(list) {
    const valid = (Array.isArray(list) ? list : [])
      .map((r) => ({
        start_sec: Math.max(0, Math.floor(Number(r.start_sec))),
        end_sec: Math.max(0, Math.floor(Number(r.end_sec))),
        ...(String(r.note || "").trim() ? { note: String(r.note).trim() } : {})
      }))
      .filter((r) => Number.isFinite(r.start_sec) && Number.isFinite(r.end_sec) && r.end_sec > r.start_sec)
      .sort((a, b) => a.start_sec - b.start_sec || a.end_sec - b.end_sec);
    const out = [];
    for (const seg of valid) {
      if (!out.length) {
        out.push({ ...seg });
      } else {
        const prev = out[out.length - 1];
        if (seg.start_sec <= prev.end_sec) {
          prev.end_sec = Math.max(prev.end_sec, seg.end_sec);
          const notes = [...new Set([prev.note, seg.note].filter(Boolean))];
          if (notes.length) prev.note = notes.join("／");
        } else {
          out.push({ ...seg });
        }
      }
    }
    return out.slice(0, 50);
  }

  async function commitCurrentRangeToList(urlStr) {
    const key = normalizeUrlKey(urlStr);
    if (!key) return { ok: false, error: _tC("toast_invalid_url") };
    if (!isExtensionContextAlive()) return { ok: false, error: _tC("no_app_reply") };
    const stored = await safeStorageGet({ clipperRangesByUrl: {} });
    const map = stored.clipperRangesByUrl && typeof stored.clipperRangesByUrl === "object"
      ? { ...stored.clipperRangesByUrl }
      : {};
    const prev = map[key] && typeof map[key] === "object"
      ? { ...map[key] }
      : { in_sec: null, out_sec: null, ranges: [] };
    if (prev.in_sec === null || prev.in_sec === undefined || prev.out_sec === null || prev.out_sec === undefined) {
      return { ok: false, error: _tC("err_need_in_out_keys") };
    }
    const s = Math.floor(Number(prev.in_sec));
    const e = Math.floor(Number(prev.out_sec));
    if (!(e > s)) {
      return { ok: false, error: _tC("err_out_gt_in_add") };
    }
    const beforeCnt = Array.isArray(prev.ranges) ? prev.ranges.length : 0;
    const note = String(host && host.shadowRoot ? host.shadowRoot.querySelector("input").value : "").trim();
    const merged = mergeRanges([...(Array.isArray(prev.ranges) ? prev.ranges : []), { start_sec: s, end_sec: e, note }]);
    map[key] = {
      in_sec: null,
      out_sec: null,
      ranges: merged,
      updated_at: Date.now()
    };
    const entries = Object.entries(map).sort((a, b) => (b[1].updated_at || 0) - (a[1].updated_at || 0));
    await safeStorageSet({ clipperRangesByUrl: Object.fromEntries(entries.slice(0, 50)) });
    return { ok: true, count: merged.length, mergedOverlap: merged.length <= beforeCnt, start_sec: s, end_sec: e };
  }

  async function saveRangePointForUrl(urlStr, field, secValue, createdAt) {
    const key = normalizeUrlKey(urlStr);
    if (!key || !isExtensionContextAlive()) return;
    const stored = await safeStorageGet({ clipperRangesByUrl: {} });
    const map = stored.clipperRangesByUrl && typeof stored.clipperRangesByUrl === "object"
      ? { ...stored.clipperRangesByUrl }
      : {};
    const prev = map[key] && typeof map[key] === "object" ? { ...map[key] } : { in_sec: null, out_sec: null };
    prev[field] = Math.floor(Math.max(0, Number(secValue)));
    if (field === "in_sec") prev.in_created_at = Number(createdAt || Date.now() / 1000);
    prev.updated_at = Date.now();
    map[key] = prev;
    // 僅保留最近 50 筆網址紀錄，避免 storage 膨脹
    const entries = Object.entries(map).sort((a, b) => (b[1].updated_at || 0) - (a[1].updated_at || 0));
    const trimmed = Object.fromEntries(entries.slice(0, 50));
    await safeStorageSet({ clipperRangesByUrl: trimmed });
  }

  function showToast(text, isError = false) {
    if (!host || !host.shadowRoot) return;
    const toast = host.shadowRoot.querySelector(".toast");
    toast.textContent = text;
    toast.classList.toggle("error", isError);
    toast.classList.add("visible");
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(() => toast.classList.remove("visible"), 2400);
  }

  function closeBar() {
    if (host) host.remove();
    host = null;
    if (timeTimer) clearInterval(timeTimer);
    timeTimer = null;
  }

  function createBar() {
    syncMarkerUrlState();
    if (host && host.isConnected) {
      const input = host.shadowRoot.querySelector("input");
      input.focus();
      return;
    }
    host = document.createElement("div");
    host.id = "vtuber-clipper-marker-host";
    host.style.cssText = "all:initial;position:fixed;top:14px;right:16px;z-index:2147483647";
    const shadow = host.attachShadow({ mode: "open" });
    shadow.innerHTML = `
      <style>
        * { box-sizing: border-box; font-family: "Microsoft JhengHei UI", "Noto Sans TC", sans-serif; }
        .panel { width: 360px; padding: 12px; color: #e2e8f0; background: rgba(15,23,42,.96); border: 1px solid #475569; border-radius: 10px; box-shadow: 0 10px 34px rgba(0,0,0,.38); }
        .heading { display:flex; align-items:center; justify-content:space-between; margin-bottom:8px; font-size:13px; font-weight:700; }
        .time { color:#93c5fd; font-variant-numeric:tabular-nums; }
        .close { border:0; color:#cbd5e1; background:transparent; font-size:18px; cursor:pointer; }
        .note { display:flex; gap:6px; }
        input { min-width:0; flex:1; padding:8px; color:#0f172a; background:#fff; border:1px solid #94a3b8; border-radius:6px; font-size:13px; }
        button { padding:7px 9px; color:#f8fafc; background:#334155; border:1px solid #64748b; border-radius:6px; font-size:12px; cursor:pointer; white-space:nowrap; }
        button:hover { background:#475569; }
        button.mark { color:#fff; background:#2563eb; border-color:#3b82f6; }
        .ranges { display:flex; align-items:center; gap:6px; margin-top:8px; font-size:11px; color:#cbd5e1; }
        .range-label { flex:1; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
        .toast { position:absolute; top:calc(100% + 8px); right:0; max-width:360px; padding:8px 11px; color:#fff; background:#166534; border-radius:7px; opacity:0; transform:translateY(-4px); transition:.15s; pointer-events:none; font-size:12px; }
        .toast.visible { opacity:1; transform:translateY(0); }
        .toast.error { background:#991b1b; }
      </style>
      <div class="panel" role="dialog" aria-label="VTPulse">
        <div class="heading"><span><span class="title-txt"></span>　<span class="time"></span></span><button class="close" aria-label="Close">×</button></div>
        <div class="note"><input type="text" maxlength="500" placeholder=""><button class="mark"></button></div>
        <div class="ranges"><button class="in"></button><button class="out"></button><span class="range-label"></span></div>
      </div>
      <div class="toast" role="status"></div>`;
    document.documentElement.appendChild(host);
    const input = shadow.querySelector("input");
    const closeButton = shadow.querySelector(".close");
    const markButton = shadow.querySelector(".mark");
    const inButton = shadow.querySelector(".in");
    const outButton = shadow.querySelector(".out");
    const timeLabel = shadow.querySelector(".time");
    const rangeLabel = shadow.querySelector(".range-label");
    applyInjectedBarI18n();
    if (rangeStart !== null) {
      rangeLabel.textContent = _tC("bar_in_label", { time: clock(rangeStart) });
    }
    closeButton.addEventListener("click", closeBar);

    async function addMarker() {
      const _tC = (k, v) => (window.VTPulseI18n ? window.VTPulseI18n.t(k, v) : k);
      const timestamp = currentTime();
      if (timestamp === null) {
        showToast(_tC("toast_no_video"), true);
        return;
      }
      const response = await send("bridge.add_marker", {
        url: location.href,
        title: document.title || "",
        timestamp_sec: timestamp,
        note: input.value.trim(),
        pre_sec: 30,
        post_sec: 45
      });
      if (!response.ok) {
        const rawErr = String(response.error || "");
        const friendly = (!rawErr || rawErr.includes("Failed to fetch") || rawErr.includes("開啟 VTPulse") || rawErr.includes("連線"))
          ? _tC("toast_need_main_app")
          : rawErr;
        showToast(friendly, true);
        return;
      }
      showToast(`✓ ${clock(timestamp)}`);
      input.value = "";
      input.focus();
    }

    markButton.addEventListener("click", addMarker);
    input.addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        event.stopPropagation();
        addMarker();
      } else if (event.key === "Escape") {
        event.preventDefault();
        closeBar();
      }
    });
    inButton.addEventListener("click", async () => {
      rangeStart = currentTime();
      if (rangeStart === null) {
        showToast(_tC("toast_no_video"), true);
        return;
      }
      rangeStartCreatedAt = Date.now() / 1000;
      rangeLabel.textContent = _tC("bar_in_label", { time: clock(rangeStart) });
      await enqueueStorageOp(() => saveRangePointForUrl(location.href, "in_sec", rangeStart, rangeStartCreatedAt));
      showToast(_tC("bar_in_set", { time: clock(rangeStart) }));
    });
    outButton.addEventListener("click", async () => {
      const end = currentTime();
      if (end === null) {
        showToast(_tC("toast_no_video"), true);
        return;
      }
      if (rangeStart === null) {
        showToast(_tC("bar_need_in_first"), true);
        return;
      }
      if (end <= rangeStart) {
        showToast(_tC("bar_out_after_in"), true);
        return;
      }
      const note = input.value.trim();
      if (detectPageIsLive()) {
        const outCreatedAt = Date.now() / 1000;
        const key = normalizeUrlKey(location.href);
        const startSnapshot = rangeStart;
        const merged = await enqueueStorageOp(async () => {
          const stored = await safeStorageGet({ clipperRangesByUrl: {} });
          const map = stored.clipperRangesByUrl && typeof stored.clipperRangesByUrl === "object" ? { ...stored.clipperRangesByUrl } : {};
          const prev = map[key] && typeof map[key] === "object" ? { ...map[key] } : { ranges: [] };
          const nextMerged = mergeRanges([...(Array.isArray(prev.ranges) ? prev.ranges : []), { start_sec: startSnapshot, end_sec: end, note }]);
          const next = { ...prev, in_sec: null, out_sec: null, ranges: nextMerged, updated_at: Date.now() };
          delete next.in_created_at;
          map[key] = next;
          const entries = Object.entries(map).sort((a, b) => (b[1].updated_at || 0) - (a[1].updated_at || 0));
          await safeStorageSet({ clipperRangesByUrl: Object.fromEntries(entries.slice(0, 50)) });
          return nextMerged;
        });
        const response = await send("bridge.add_marker", {
          url: location.href,
          title: document.title || "",
          start_sec: startSnapshot,
          end_sec: end,
          time_sec: startSnapshot,
          note,
          in_created_at: rangeStartCreatedAt || outCreatedAt,
          out_created_at: outCreatedAt
        });
        rangeLabel.textContent = _tC("bar_range_label", { start: clock(startSnapshot), end: clock(end) });
        input.value = "";
        rangeStart = null;
        rangeStartCreatedAt = null;
        showToast(_tC(response && response.ok ? "bar_live_marker_sent" : "bar_live_marker_offline", { count: merged.length }));
        return;
      }
      await enqueueStorageOp(() => saveRangePointForUrl(location.href, "out_sec", end));
      const response = await send("bridge.send_range", {
        url: location.href,
        title: document.title || "",
        action: "download_video",
        mode: "direct",
        start_sec: rangeStart,
        end_sec: end,
        note
      });
      if (!response.ok) {
        showToast(response.error || _tC("bar_send_range_fail"), true);
        return;
      }
      rangeLabel.textContent = _tC("bar_range_label", { start: clock(rangeStart), end: clock(end) });
      input.value = "";
      showToast(_tC("bar_range_sent", { start: clock(rangeStart), end: clock(end) }));
      rangeStart = null;
      rangeStartCreatedAt = null;
    });
    const updateTime = () => {
      if (!host || !host.isConnected) {
        if (timeTimer) clearInterval(timeTimer);
        timeTimer = null;
        return;
      }
      if (location.href !== rangeUrl) syncMarkerUrlState();
      const value = currentTime();
      timeLabel.textContent = value === null ? _tC("bar_video_not_ready") : clock(value);
    };
    updateTime();
    timeTimer = setInterval(updateTime, 500);
    input.focus();
  }

  function syncMarkerUrlState() {
    if (location.href === rangeUrl) return;
    rangeUrl = location.href;
    rangeStart = null;
    rangeStartCreatedAt = null;
    if (host && host.isConnected && host.shadowRoot) {
      const label = host.shadowRoot.querySelector(".range-label");
      if (label) label.textContent = _tC("bar_no_in_yet");
    }
  }

  function detectPageIsLive() {
    const hostName = (location.hostname || "").toLowerCase();
    const pathName = (location.pathname || "").toLowerCase();
    try {
      // YouTube：檢查播放器 .ytp-live 與可見的直播徽章，並排除已結束的直播重播（含 endDate）
      if (hostName.includes("youtube.com")) {
        const player = document.querySelector(".html5-video-player");
        const hasYtpLive = Boolean(player && player.classList.contains("ytp-live"));
        const liveBadge = document.querySelector(".ytp-live-badge");
        const badgeVisible = Boolean(
          liveBadge &&
          liveBadge.offsetParent !== null &&
          window.getComputedStyle(liveBadge).display !== "none"
        );
        if (hasYtpLive || badgeVisible) return true;
        const metaLive = document.querySelector('meta[itemprop="isLiveBroadcast"][content="True"]');
        const metaEnd = document.querySelector('meta[itemprop="endDate"]');
        if (metaLive && !metaEnd) return true;
        return false;
      }
      // Twitch：排除 VOD（/videos/）與剪輯（/clip/），檢查直播狀態標記
      if (hostName.includes("twitch.tv")) {
        if (pathName.includes("/videos/") || pathName.includes("/clip/")) return false;
        if (document.querySelector(".live-indicator-container, [data-a-target='animated-channel-viewers-count']")) {
          return true;
        }
        const statusEl = document.querySelector(".tw-channel-status-text-indicator");
        if (statusEl && /live|直播/i.test(statusEl.textContent || "")) return true;
        return false;
      }
      // Bilibili 直播間
      if (hostName.includes("live.bilibili.com")) {
        const v = activeVideo();
        return Boolean(v && v.readyState > 0 && !v.ended);
      }
    } catch (_err) {
      // ignore
    }
    return false;
  }

  let lastContextState = { target: null, x: 0, y: 0, ts: 0 };

  document.addEventListener("contextmenu", (event) => {
    lastContextState = {
      target: event && event.target ? event.target : null,
      x: Number(event && event.clientX) || 0,
      y: Number(event && event.clientY) || 0,
      ts: Date.now()
    };
  }, true);

  function isAvatarThumbnailContext(srcUrl) {
    const src = String(srcUrl || "");
    const target = lastContextState.target;
    if (!target || Date.now() - lastContextState.ts > 15000) return false;
    const closest = (selector) => typeof target.closest === "function" && target.closest(selector);
    if (closest('video, a#thumbnail, ytd-thumbnail, .video-thumbnail, [data-a-target="preview-card-image-link"]')) return false;
    if (/i\.ytimg\.com\/vi\/|previews-ttv\/live_user_/i.test(src)) return false;
    if (closest('ytd-channel-avatar-renderer, #avatar, yt-spec-avatar-shape, .tw-avatar, [class*="profile-image"], [class*="avatar"]')) return true;
    if (/(?:yt3\.(?:ggpht|googleusercontent)\.com\/|pbs\.twimg\.com\/profile_(?:images|banners)\/|hdslb\.com\/bfs\/face\/|profile_image|jtv_user_pictures)/i.test(src)) return true;
    const alt = String(target.getAttribute && target.getAttribute("alt") || "");
    return /(?:avatar|profile (?:image|icon)|頭像|アイコン|프로필)/i.test(alt);
  }

  function _extractTwitchChannelFromHref(rawHref) {
    try {
      const u = new URL(String(rawHref || ""), location.href);
      const h = (u.hostname || "").toLowerCase();
      if (h !== "twitch.tv" && !h.endsWith(".twitch.tv")) return "";
      const segs = (u.pathname || "").split("/").filter(Boolean);
      if (!segs.length) return "";
      const ch = segs[0].trim();
      if (/^(?:directory|downloads|jobs|p|search|settings|subscriptions|videos|clip|clips|moderator|popout|u|wallet|inventory|drops|turbo|prime|login|signup|about)$/i.test(ch)) {
        return "";
      }
      return /^[A-Za-z0-9_]{2,32}$/.test(ch) ? ch : "";
    } catch (_e) {
      return "";
    }
  }

  const TWITCH_GENERIC_LOGO_RE = /(?:ttv-static-metadata|twitch[_-]?logo|static\.twitchcdn\.net\/assets\/|static-cdn\.jtvnw\.net\/jtv_user_pictures\/xarth\/|jtvnw\.net\/[^?#]*(?:default[_-]?share|og[_-]?image|twitch[_-]?share))/i;

  function _isValidTwitchProfileAvatarUrl(src) {
    const s = String(src || "").trim();
    return /^https?:\/\//i.test(s)
      && /jtv_user_pictures/i.test(s)
      && /profile_image/i.test(s)
      && !TWITCH_GENERIC_LOGO_RE.test(s);
  }

  function _isInTwitchSideNav(el) {
    if (!el) return false;
    if (typeof el.closest === "function") {
      try {
        if (el.closest(
          '.side-nav, .side-nav-card, [class*="side-nav"], [data-a-target="side-nav-bar"], [data-a-target="side-nav-card"], [data-test-selector*="side-nav"], aside, nav[aria-label*="Follow"], nav[aria-label*="追隨"], nav[aria-label*="フォロー"], nav[aria-label*="팔로우"]'
        )) {
          return true;
        }
      } catch (_e) {}
    }
    let cur = el;
    for (let depth = 0; cur && depth < 14; depth += 1) {
      const tag = String(cur.tagName || "").toUpperCase();
      if (tag === "ASIDE") return true;
      const cls = String(cur.className || "").toLowerCase();
      const id = String(cur.id || "").toLowerCase();
      const attrTarget = typeof cur.getAttribute === "function" ? String(cur.getAttribute("data-a-target") || "").toLowerCase() : "";
      const attrTest = typeof cur.getAttribute === "function" ? String(cur.getAttribute("data-test-selector") || "").toLowerCase() : "";
      if (cls.includes("side-nav") || id.includes("side-nav") || attrTarget.includes("side-nav") || attrTest.includes("side-nav")) {
        return true;
      }
      cur = cur.parentElement || null;
    }
    return false;
  }

  function _findAncestorTwitchChannel(el) {
    let cur = el;
    for (let depth = 0; cur && depth < 8; depth += 1) {
      if (String(cur.tagName || "").toUpperCase() === "A") {
        const ch = _extractTwitchChannelFromHref(cur.href || (typeof cur.getAttribute === "function" ? cur.getAttribute("href") : ""));
        if (ch) return ch;
      }
      cur = cur.parentElement || null;
    }
    return "";
  }

  function _isInTwitchMainChannelArea(el) {
    if (!el) return false;
    if (typeof el.closest === "function") {
      try {
        if (el.closest('main, .channel-info-content, .channel-root, [data-a-target="channel-header"], .home-header-sticky, .about-section')) {
          return true;
        }
      } catch (_e) {}
    }
    let cur = el;
    for (let depth = 0; cur && depth < 12; depth += 1) {
      const tag = String(cur.tagName || "").toUpperCase();
      if (tag === "MAIN") return true;
      const cls = String(cur.className || "").toLowerCase();
      const attrTarget = typeof cur.getAttribute === "function" ? String(cur.getAttribute("data-a-target") || "").toLowerCase() : "";
      if (cls.includes("channel-info") || cls.includes("channel-root") || cls.includes("channel-header") || attrTarget.includes("channel-header")) {
        return true;
      }
      cur = cur.parentElement || null;
    }
    return false;
  }

  function _pickTwitchAvatarFromNode(node) {
    if (!node) return "";
    const tag = String(node.tagName || "").toUpperCase();
    if (tag === "IMG") {
      const s = node.currentSrc || node.src || "";
      if (_isValidTwitchProfileAvatarUrl(s)) return s;
    }
    if (typeof node.querySelectorAll === "function") {
      const imgs = Array.from(node.querySelectorAll('img[src*="jtv_user_pictures"]'));
      for (const img of imgs) {
        const s = img.currentSrc || img.src || "";
        if (_isValidTwitchProfileAvatarUrl(s)) return s;
      }
    }
    return "";
  }

  function findTwitchAvatarNearContext(mode = "context") {
    const hostName = (location.hostname || "").toLowerCase();
    if (hostName !== "twitch.tv" && !hostName.endsWith(".twitch.tv")) {
      return { ok: false, avatarUrl: "", channel: "" };
    }
    const pageChannel = _extractTwitchChannelFromHref(location.href);

    if (mode === "context" && lastContextState.target && (Date.now() - lastContextState.ts) <= 15000) {
      let cur = lastContextState.target;
      let nearChannel = "";
      for (let depth = 0; cur && depth < 6; depth += 1) {
        if (!nearChannel && String(cur.tagName || "").toUpperCase() === "A") {
          nearChannel = _extractTwitchChannelFromHref(cur.href || (typeof cur.getAttribute === "function" ? cur.getAttribute("href") : ""));
        }
        const hit = _pickTwitchAvatarFromNode(cur);
        if (hit) {
          return { ok: true, avatarUrl: hit, channel: nearChannel || pageChannel };
        }
        cur = cur.parentElement || null;
      }
      if (typeof document.elementsFromPoint === "function") {
        try {
          const stack = document.elementsFromPoint(lastContextState.x, lastContextState.y) || [];
          for (const el of stack) {
            if (!nearChannel && el && String(el.tagName || "").toUpperCase() === "A") {
              nearChannel = _extractTwitchChannelFromHref(el.href || (typeof el.getAttribute === "function" ? el.getAttribute("href") : ""));
            }
            const hit = _pickTwitchAvatarFromNode(el);
            if (hit) {
              return { ok: true, avatarUrl: hit, channel: nearChannel || pageChannel };
            }
          }
        } catch (_e) {}
      }
      return { ok: false, avatarUrl: "", channel: nearChannel || pageChannel };
    }

    // 頻道頁主頭像探測（供 Popup 一鍵下載；排除左側追隨欄 side-nav 與其他實況主連結，並嚴格過濾通用紫色 Logo）
    try {
      const pageChLow = pageChannel.toLowerCase();
      const rawImgs = Array.from(document.querySelectorAll('img[src*="jtv_user_pictures"]'));
      const scored = [];
      for (const img of rawImgs) {
        const s = String(img.currentSrc || img.src || "").trim();
        if (!_isValidTwitchProfileAvatarUrl(s)) continue;
        if (_isInTwitchSideNav(img)) continue;
        const linkCh = _findAncestorTwitchChannel(img);
        if (linkCh && pageChLow && linkCh.toLowerCase() !== pageChLow) continue;
        const area = (img.clientWidth || img.naturalWidth || 0) * (img.clientHeight || img.naturalHeight || 0);
        const matchBonus = (linkCh && pageChLow && linkCh.toLowerCase() === pageChLow) ? 200000 : 0;
        const mainBonus = _isInTwitchMainChannelArea(img) ? 100000 : 0;
        scored.push({ src: s, score: matchBonus + mainBonus + area });
      }
      if (scored.length) {
        scored.sort((a, b) => b.score - a.score);
        return { ok: true, avatarUrl: scored[0].src, channel: pageChannel };
      }
      const og = document.querySelector('meta[property="og:image"]');
      const ogVal = og ? String(og.getAttribute("content") || "").trim() : "";
      if (_isValidTwitchProfileAvatarUrl(ogVal)) {
        return { ok: true, avatarUrl: ogVal, channel: pageChannel };
      }
    } catch (_e) {}
    return { ok: false, avatarUrl: "", channel: pageChannel };
  }

  // 供 Popup 抓取目前頁面 <video> 播放時間與進行中直播狀態
  chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
    if (!message || typeof message.type !== "string") return false;
    if (message.type === "CHECK_THUMBNAIL_AVATAR_CONTEXT") {
      sendResponse({ avatar: Boolean(isAvatarThumbnailContext(message.srcUrl)) });
      return false;
    }
    if (message.type === "GET_TWITCH_CONTEXT_AVATAR") {
      sendResponse(findTwitchAvatarNearContext("context"));
      return false;
    }
    if (message.type === "GET_TWITCH_CHANNEL_AVATAR") {
      sendResponse(findTwitchAvatarNearContext("channel"));
      return false;
    }
    if (message.type === "SEEK_VIDEO") {
      const video = activeVideo();
      if (!video) { sendResponse({ ok: false, error: "video_not_found" }); return false; }
      const sec = Math.max(0, Number(message.seek_sec) || 0);
      try {
        video.currentTime = sec;
        if (message.autoplay) {
          const playResult = video.play();
          if (playResult && typeof playResult.catch === "function") playResult.catch(() => {});
        }
        sendResponse({ ok: true, seek_sec: sec });
      } catch (_e) { sendResponse({ ok: false, error: "seek_failed" }); }
      return false;
    }
    if (message.type === "GET_PAGE_LIVE_STATUS") {
      sendResponse({ ok: true, isLive: detectPageIsLive(), url: location.href });
      return false;
    }
    if (message.type !== "GET_VIDEO_CURRENT_TIME") return false;
    const video = activeVideo();
    if (!video) {
      sendResponse({ ok: false, error: _tC("toast_no_video") });
      return false;
    }
    const cur = Math.max(0, Number(video.currentTime) || 0);
    const dur = Number.isFinite(video.duration) ? Math.max(0, Number(video.duration)) : null;
    sendResponse({
      ok: true,
      currentTime: cur,
      duration: dur,
      formatted: clock(cur),
      url: location.href
    });
    return false;
  });

  async function cycleAltMMark(urlStr) {
    if (!isExtensionContextAlive()) return;
    const t = currentTime();
    if (t === null) {
      showQuickToast(_tC("toast_no_video"), true);
      return;
    }
    const key = normalizeUrlKey(urlStr);
    if (!key) {
      showQuickToast(_tC("toast_invalid_url"), true);
      return;
    }
    const nowSec = Math.floor(Math.max(0, Number(t)));
    const stored = await safeStorageGet({ clipperRangesByUrl: {} });
    const map = stored.clipperRangesByUrl && typeof stored.clipperRangesByUrl === "object"
      ? { ...stored.clipperRangesByUrl }
      : {};
    const prev = map[key] && typeof map[key] === "object"
      ? { ...map[key] }
      : { in_sec: null, out_sec: null, ranges: [] };

    // 情況 1：尚未設定 IN 點 -> 設為 IN
    if (prev.in_sec === null || prev.in_sec === undefined) {
      rangeStart = nowSec;
      map[key] = {
        in_sec: nowSec,
        out_sec: null,
        ranges: mergeRanges(prev.ranges || []),
        updated_at: Date.now()
      };
      const entries = Object.entries(map).sort((a, b) => (b[1].updated_at || 0) - (a[1].updated_at || 0));
      await safeStorageSet({ clipperRangesByUrl: Object.fromEntries(entries.slice(0, 50)) });
      const _tC = (k, v) => (window.VTPulseI18n ? window.VTPulseI18n.t(k, v) : k);
      const langState = await safeStorageGet({ uiLang: "zh-TW" });
      if (window.VTPulseI18n) window.VTPulseI18n.setLang(langState.uiLang || "zh-TW");
      showQuickToast(_tC("toast_in_set", { time: clock(nowSec) }));
      return;
    }

    const inSec = Math.floor(Number(prev.in_sec));
    // 情況 3：已有 IN 點，但當前時間 <= inTime -> 攔截並提示
    if (nowSec <= inSec) {
      const _tC = (k, v) => (window.VTPulseI18n ? window.VTPulseI18n.t(k, v) : k);
      const langState = await safeStorageGet({ uiLang: "zh-TW" });
      if (window.VTPulseI18n) window.VTPulseI18n.setLang(langState.uiLang || "zh-TW");
      showQuickToast(_tC("toast_out_invalid", { inTime: clock(inSec) }), true);
      return;
    }

    // 情況 2：已有 IN 點且當前時間 > inTime -> 自動合併加入清單並清空 in_sec
    const merged = mergeRanges([...(Array.isArray(prev.ranges) ? prev.ranges : []), { start_sec: inSec, end_sec: nowSec }]);
    rangeStart = null;
    map[key] = {
      in_sec: null,
      out_sec: null,
      ranges: merged,
      updated_at: Date.now()
    };
    const entries = Object.entries(map).sort((a, b) => (b[1].updated_at || 0) - (a[1].updated_at || 0));
    await safeStorageSet({ clipperRangesByUrl: Object.fromEntries(entries.slice(0, 50)) });
    const _tC = (k, v) => (window.VTPulseI18n ? window.VTPulseI18n.t(k, v) : k);
    const langState = await safeStorageGet({ uiLang: "zh-TW" });
    if (window.VTPulseI18n) window.VTPulseI18n.setLang(langState.uiLang || "zh-TW");
    showQuickToast(_tC("toast_out_added", { time: clock(nowSec), count: merged.length }));
  }

  async function applyAltIOToEditingOrDraft(urlStr, whichField, secValue) {
    if (!isExtensionContextAlive()) return;
    const key = normalizeUrlKey(urlStr);
    if (!key) return;
    const nowSec = Math.floor(Math.max(0, Number(secValue)));
    const stored = await safeStorageGet({ clipperRangesByUrl: {} });
    const map = stored.clipperRangesByUrl && typeof stored.clipperRangesByUrl === "object"
      ? { ...stored.clipperRangesByUrl }
      : {};
    const prev = map[key] && typeof map[key] === "object"
      ? { ...map[key] }
      : { in_sec: null, out_sec: null, ranges: [], editing_idx: null };

    const ranges = Array.isArray(prev.ranges) ? prev.ranges.map((r) => ({ ...r })) : [];
    const editIdx = prev.editing_idx;
    if (Number.isInteger(editIdx) && editIdx >= 0 && editIdx < ranges.length) {
      const targetSeg = ranges[editIdx];
      if (whichField === "in_sec") {
        if (nowSec >= targetSeg.end_sec) {
          showQuickToast(_tC("toast_seg_in_lt_out", { idx: editIdx + 1, end: clock(targetSeg.end_sec) }), true);
          return;
        }
        targetSeg.start_sec = nowSec;
      } else {
        if (nowSec <= targetSeg.start_sec) {
          showQuickToast(_tC("toast_seg_out_gt_in", { idx: editIdx + 1, start: clock(targetSeg.start_sec) }), true);
          return;
        }
        targetSeg.end_sec = nowSec;
      }
      prev.ranges = mergeRanges(ranges);
      const mergedIndex = prev.ranges.findIndex((seg) =>
        seg.start_sec <= targetSeg.start_sec && seg.end_sec >= targetSeg.end_sec
      );
      prev.editing_idx = mergedIndex >= 0 ? mergedIndex : null;
      prev.updated_at = Date.now();
      map[key] = prev;
      const entries = Object.entries(map).sort((a, b) => (b[1].updated_at || 0) - (a[1].updated_at || 0));
      await safeStorageSet({ clipperRangesByUrl: Object.fromEntries(entries.slice(0, 50)) });
      const lbl = whichField === "in_sec" ? "IN" : "OUT";
      showQuickToast(_tC("toast_seg_updated", { idx: (prev.editing_idx === null ? editIdx : prev.editing_idx) + 1, which: lbl, time: clock(nowSec) }));
      return;
    }

    // 一般模式（非編輯特定區間）：寫入目前草稿 IN / OUT
    if (whichField === "in_sec") {
      rangeStart = nowSec;
    }
    prev[whichField] = nowSec;
    prev.updated_at = Date.now();
    map[key] = prev;
    const entries = Object.entries(map).sort((a, b) => (b[1].updated_at || 0) - (a[1].updated_at || 0));
    await safeStorageSet({ clipperRangesByUrl: Object.fromEntries(entries.slice(0, 50)) });
    const _tC = (k, v) => (window.VTPulseI18n ? window.VTPulseI18n.t(k, v) : k);
    const langState = await safeStorageGet({ uiLang: "zh-TW" });
    if (window.VTPulseI18n) window.VTPulseI18n.setLang(langState.uiLang || "zh-TW");
    if (whichField === "in_sec" && host && host.isConnected && host.shadowRoot) {
      const label = host.shadowRoot.querySelector(".range-label");
      if (label) label.textContent = _tC("bar_in_label", { time: clock(nowSec) });
    }
    showQuickToast(_tC("toast_single_set", { which: whichField === "in_sec" ? "IN" : "OUT", time: clock(nowSec) }));
  }

  // Alt+I/O 設定時間點、Alt+A 加入清單、Alt+M 循環設定 IN -> OUT，Alt+Shift+M 開啟備註標記列；Escape 關閉拖曳存圖抽屜
  document.addEventListener("keydown", (event) => {
    if (event.repeat) return;
    if (event.key === "Escape" && dragDrawerHost && dragDrawerHost.isConnected) {
      event.preventDefault();
      event.stopPropagation();
      closeDragSaveDrawer();
      return;
    }
    if (!event.altKey || event.ctrlKey || event.metaKey) return;
    if (event.isComposing) return;
    const path = typeof event.composedPath === "function" ? event.composedPath() : [];
    const targets = path.length ? path : [event.target];
    if (targets.some((target) => target && (
      target.isContentEditable ||
      ["INPUT", "TEXTAREA", "SELECT"].includes(String(target.tagName || "").toUpperCase())
    ))) return;
    syncMarkerUrlState();
    const key = event.key.toLowerCase();
    if (key === "m") {
      event.preventDefault();
      event.stopPropagation();
      if (event.shiftKey) {
        createBar();
      } else {
        enqueueStorageOp(() => cycleAltMMark(location.href));
      }
    } else if (key === "i") {
      event.preventDefault();
      event.stopPropagation();
      const t = currentTime();
      if (t === null) {
        const _tC = (k, v) => (window.VTPulseI18n ? window.VTPulseI18n.t(k, v) : k);
        showQuickToast(_tC("toast_no_video"), true);
        return;
      }
      enqueueStorageOp(async () => {
        try {
          const synced = await chrome.runtime.sendMessage({ type: "bridge.cloud_trim_point", payload: { url: location.href, action: "in", time_sec: t } });
          if (synced && synced.synced && synced.ok === false) {
            showQuickToast(_tC("toast_trim_invalid", { error: synced.error || "" }), true);
            return;
          }
          if (synced && synced.synced) {
            showQuickToast(_tC("toast_trim_synced", { which: "IN", time: clock(t) }));
            return;
          }
        } catch (_e) {}
        await applyAltIOToEditingOrDraft(location.href, "in_sec", t);
      });
    } else if (key === "o") {
      event.preventDefault();
      event.stopPropagation();
      const t = currentTime();
      if (t === null) {
        const _tC = (k, v) => (window.VTPulseI18n ? window.VTPulseI18n.t(k, v) : k);
        showQuickToast(_tC("toast_no_video"), true);
        return;
      }
      enqueueStorageOp(async () => {
        try {
          const synced = await chrome.runtime.sendMessage({ type: "bridge.cloud_trim_point", payload: { url: location.href, action: "out", time_sec: t } });
          if (synced && synced.synced && synced.ok === false) {
            showQuickToast(_tC("toast_trim_invalid", { error: synced.error || "" }), true);
            return;
          }
          if (synced && synced.synced) {
            showQuickToast(_tC("toast_trim_synced", { which: "OUT", time: clock(t) }));
            return;
          }
        } catch (_e) {}
        await applyAltIOToEditingOrDraft(location.href, "out_sec", t);
      });
    } else if (key === "a") {
      event.preventDefault();
      event.stopPropagation();
      enqueueStorageOp(() => commitCurrentRangeToList(location.href)).then((res) => {
        const _tC = (k, v) => (window.VTPulseI18n ? window.VTPulseI18n.t(k, v) : k);
        if (!res.ok) {
          showQuickToast(`VTPulse: ${res.error}`, true);
          return;
        }
        showQuickToast(_tC("toast_range_added", { count: res.count }));
      });
    }
  }, true);

  function applyInjectedBarI18n() {
    if (!host || !host.isConnected || !host.shadowRoot) return;
    const _tC = (k, v) => (window.VTPulseI18n ? window.VTPulseI18n.t(k, v) : k);
    const sr = host.shadowRoot;
    const titleEl = sr.querySelector(".title-txt");
    const inputEl = sr.querySelector("input");
    const markEl = sr.querySelector(".mark");
    const inEl = sr.querySelector(".in");
    const outEl = sr.querySelector(".out");
    const rngEl = sr.querySelector(".range-label");
    if (titleEl) titleEl.textContent = _tC("bar_title");
    if (inputEl) inputEl.placeholder = _tC("bar_note_placeholder");
    if (markEl) markEl.textContent = _tC("bar_mark_btn");
    if (inEl) inEl.textContent = _tC("bar_in_btn");
    if (outEl) outEl.textContent = _tC(detectPageIsLive() ? "bar_out_live_btn" : "bar_out_btn");
    if (rngEl && rangeStart === null) rngEl.textContent = _tC("range_empty");
  }

  function syncContentLanguage(lang) {
    if (!lang || !window.VTPulseI18n) return;
    window.VTPulseI18n.setLang(lang);
    applyInjectedBarI18n();
    applyDragDrawerI18n();
  }

  // ==================== 網頁拖曳圖片／頭像快存至分頁 5 實體資料夾 ====================
  const DRAG_SAVE_HOST_ID = "vtpulse-drag-save-host";
  const IMAGE_FOLDERS_CACHE_KEY = "vtpulseImageFoldersCache";
  const IMAGE_FOLDER_COLORS_CACHE_KEY = "vtpulseImageFolderColorsCache";
  const VALID_DRAG_SAVE_MODES = new Set(["popup", "bottom", "off"]);
  const VALID_DRAG_DRAWER_THEMES = new Set(["system", "light", "dark"]);
  const SAFE_HEX_COLOR_RE = /^#[0-9a-fA-F]{6}$/;
  const POPUP_PANEL_WIDTH = 268;
  const POPUP_EDGE_MARGIN = 12;
  const POPUP_ANCHOR_GAP = 14;
  const POPUP_CURSOR_GAP = 24;

  let dragSaveMode = "popup";
  let dragDrawerTheme = "system";
  let cachedImageFolders = [];
  let cachedImageFolderColors = {};
  let dragDrawerHost = null;
  let dragDrawerPinnedForCreate = false;
  let activeDraggedTarget = null;
  let pendingCreateTarget = null;
  let dragAutoCloseTimer = null;
  let dragFilterText = "";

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

  function resolveEffectiveDrawerTheme(themePref) {
    const norm = normalizeDragDrawerTheme(themePref !== undefined ? themePref : dragDrawerTheme);
    if (norm === "light" || norm === "dark") return norm;
    try {
      if (typeof window !== "undefined" && typeof window.matchMedia === "function") {
        return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
      }
    } catch (_e) {}
    return "dark";
  }

  function sanitizeFolderColorHex(raw) {
    const s = typeof raw === "string" ? raw.trim() : "";
    return SAFE_HEX_COLOR_RE.test(s) ? s.toUpperCase() : "";
  }

  function _normalizeFolderColorsCache(raw) {
    const out = {};
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) return out;
    let count = 0;
    for (const [k, v] of Object.entries(raw)) {
      const key = typeof k === "string" ? k.trim() : "";
      const hex = sanitizeFolderColorHex(v);
      if (!key || !hex) continue;
      out[key] = hex;
      count += 1;
      if (count >= 500) break;
    }
    return out;
  }

  function _readElementRect(el) {
    if (!el || typeof el.getBoundingClientRect !== "function") return null;
    try {
      const r = el.getBoundingClientRect();
      if (!r) return null;
      const left = Number(r.left);
      const top = Number(r.top);
      const width = Number(r.width);
      const height = Number(r.height);
      const right = Number.isFinite(Number(r.right)) ? Number(r.right) : (left + width);
      const bottom = Number.isFinite(Number(r.bottom)) ? Number(r.bottom) : (top + height);
      if (
        !Number.isFinite(left) || !Number.isFinite(top) ||
        !Number.isFinite(right) || !Number.isFinite(bottom) ||
        !(width > 0) || !(height > 0)
      ) {
        return null;
      }
      return { left, top, right, bottom, width, height };
    } catch (_e) {
      return null;
    }
  }

  function computePopupDrawerPosition(anchorRect, cursorPoint, panelSize, viewport) {
    const vw = Math.max(320, Number(viewport && viewport.width) || (typeof window !== "undefined" && Number(window.innerWidth)) || 1280);
    const vh = Math.max(240, Number(viewport && viewport.height) || (typeof window !== "undefined" && Number(window.innerHeight)) || 720);
    const pw = Math.max(180, Number(panelSize && panelSize.width) || POPUP_PANEL_WIDTH);
    const ph = Math.min(Math.max(160, Number(panelSize && panelSize.height) || 340), Math.max(160, vh - POPUP_EDGE_MARGIN * 2));

    const hasRect = Boolean(
      anchorRect &&
      Number.isFinite(anchorRect.left) &&
      Number.isFinite(anchorRect.right) &&
      Number.isFinite(anchorRect.top) &&
      Number.isFinite(anchorRect.bottom) &&
      anchorRect.width > 0 &&
      anchorRect.height > 0
    );
    const hasCx = Boolean(cursorPoint && Number.isFinite(cursorPoint.x));
    const hasCy = Boolean(cursorPoint && Number.isFinite(cursorPoint.y));

    let left = POPUP_EDGE_MARGIN;
    let placement = "image-right";

    if (hasRect) {
      const rightCandidate = anchorRect.right + POPUP_ANCHOR_GAP;
      const leftCandidate = anchorRect.left - pw - POPUP_ANCHOR_GAP;
      if (rightCandidate + pw <= vw - POPUP_EDGE_MARGIN) {
        left = rightCandidate;
        placement = "image-right";
      } else if (leftCandidate >= POPUP_EDGE_MARGIN) {
        left = leftCandidate;
        placement = "image-left";
      } else {
        const cx = hasCx ? cursorPoint.x : (anchorRect.left + anchorRect.width / 2);
        if (cx + POPUP_CURSOR_GAP + pw <= vw - POPUP_EDGE_MARGIN) {
          left = cx + POPUP_CURSOR_GAP;
          placement = "cursor-right";
        } else {
          left = cx - pw - POPUP_CURSOR_GAP;
          placement = "cursor-left";
        }
      }
    } else {
      const cx = hasCx ? cursorPoint.x : Math.round(vw / 2);
      if (cx + POPUP_CURSOR_GAP + pw <= vw - POPUP_EDGE_MARGIN) {
        left = cx + POPUP_CURSOR_GAP;
        placement = "cursor-right";
      } else {
        left = cx - pw - POPUP_CURSOR_GAP;
        placement = "cursor-left";
      }
    }

    const maxLeft = Math.max(POPUP_EDGE_MARGIN, vw - pw - POPUP_EDGE_MARGIN);
    left = Math.max(POPUP_EDGE_MARGIN, Math.min(left, maxLeft));

    let top = POPUP_EDGE_MARGIN;
    if (hasRect && hasCy) {
      const preferred = cursorPoint.y - 36;
      if ((anchorRect.bottom - anchorRect.top) > 64) {
        top = Math.max(anchorRect.top, Math.min(preferred, anchorRect.bottom - 48));
      } else {
        top = anchorRect.top;
      }
    } else if (hasRect) {
      top = anchorRect.top;
    } else if (hasCy) {
      top = cursorPoint.y - 36;
    } else {
      top = Math.round((vh - ph) / 2);
    }

    const maxTop = Math.max(POPUP_EDGE_MARGIN, vh - ph - POPUP_EDGE_MARGIN);
    top = Math.max(POPUP_EDGE_MARGIN, Math.min(top, maxTop));

    return {
      left: Math.round(left),
      top: Math.round(top),
      placement
    };
  }

  function _normalizeFolderCacheList(raw) {
    if (!Array.isArray(raw)) return [];
    const seen = new Set();
    const out = [];
    for (const item of raw) {
      const key = String(item || "").trim();
      if (!key || seen.has(key)) continue;
      seen.add(key);
      out.push(key);
      if (out.length >= 500) break;
    }
    return out;
  }

  function _isNodeInsideVtpulseUi(node) {
    let cur = node;
    for (let depth = 0; cur && depth < 16; depth += 1) {
      const id = String(cur.id || "");
      if (
        id === DRAG_SAVE_HOST_ID ||
        id === "vtuber-clipper-marker-host" ||
        id === "vtpulse-quick-toast-host"
      ) {
        return true;
      }
      cur = cur.parentElement || (cur.host || null);
    }
    return false;
  }

  function _isTinyDecorativeImage(imgEl) {
    if (!imgEl) return false;
    let rectW = 0;
    let rectH = 0;
    if (typeof imgEl.getBoundingClientRect === "function") {
      try {
        const rect = imgEl.getBoundingClientRect();
        if (rect) {
          rectW = Number(rect.width) || 0;
          rectH = Number(rect.height) || 0;
        }
      } catch (_e) {}
    }
    const natW = Number(imgEl.naturalWidth) || 0;
    const natH = Number(imgEl.naturalHeight) || 0;
    const cliW = Number(imgEl.clientWidth) || 0;
    const cliH = Number(imgEl.clientHeight) || 0;
    const w = natW || cliW || rectW;
    const h = natH || cliH || rectH;
    return w > 0 && h > 0 && w < 24 && h < 24;
  }

  function _isLikelyAvatarElement(imgEl, urlStr) {
    const lowUrl = String(urlStr || "").toLowerCase();
    if (
      /jtv_user_pictures.*profile_image/.test(lowUrl) ||
      /yt3\.(?:ggpht|googleusercontent)\.com/.test(lowUrl) ||
      /pbs\.twimg\.com\/profile_images\//.test(lowUrl)
    ) {
      return true;
    }
    if (!imgEl) return false;
    const alt = typeof imgEl.getAttribute === "function" ? String(imgEl.getAttribute("alt") || "") : String(imgEl.alt || "");
    const cls = String(imgEl.className || "");
    const id = String(imgEl.id || "");
    if (/(?:avatar|profile[-_\s]?(?:image|pic|icon|photo)|頭像|アイコン|프로필)/i.test(`${alt} ${cls} ${id}`)) {
      return true;
    }
    return false;
  }

  function upgradeDraggedImageUrl(rawUrl, opts = {}) {
    const raw = String(rawUrl || "").trim();
    if (!raw) return null;
    if (/^(?:data|blob|javascript|file):/i.test(raw)) return null;
    let u;
    try {
      u = new URL(raw, location.href);
    } catch (_err) {
      return null;
    }
    if (u.protocol !== "http:" && u.protocol !== "https:") return null;
    const fullStr = u.toString();
    if (TWITCH_GENERIC_LOGO_RE.test(fullStr)) return null;

    const hostLow = (u.hostname || "").toLowerCase();
    const pathStr = u.pathname || "";

    // 1. Twitch 實況主頭像：統一升格 600x600
    if (/jtv_user_pictures/i.test(fullStr) && /profile_image/i.test(fullStr)) {
      const upgraded = fullStr.replace(/-\d+x\d+\.(png|jpe?g|webp)(?=[?#]|$)/i, "-600x600.$1");
      const ch = String(opts.channel || "").trim();
      return {
        url: upgraded,
        kind: "avatar",
        customFilename: ch ? `twitch_${ch}_avatar` : ""
      };
    }

    // 2. X / Twitter 圖片原圖升格（保留 format，name=orig）與頭像原圖
    if (hostLow === "pbs.twimg.com") {
      if (pathStr.startsWith("/media/")) {
        const cleanedPath = pathStr.replace(/:(?:large|medium|small|thumb|orig|4096x4096)$/i, "");
        u.pathname = cleanedPath;
        if (!u.searchParams.get("format")) {
          const extMatch = cleanedPath.match(/\.([a-z0-9]{2,5})$/i);
          if (!extMatch) {
            u.searchParams.set("format", "jpg");
          }
        }
        u.searchParams.set("name", "orig");
        return { url: u.toString(), kind: "image", customFilename: "" };
      }
      if (pathStr.startsWith("/profile_images/")) {
        u.pathname = pathStr.replace(/_(?:normal|bigger|mini|200x200|400x400)(\.[a-z0-9]{2,5})$/i, "$1");
        return { url: u.toString(), kind: "avatar", customFilename: "" };
      }
    }

    // 3. YouTube 頻道頭像升格至 =s0 原圖
    if (hostLow === "yt3.ggpht.com" || hostLow === "yt3.googleusercontent.com") {
      if (/=[sw]\d+[^/?#]*/i.test(u.pathname)) {
        u.pathname = u.pathname.replace(/=[sw]\d+[^/?#]*/i, "=s0");
      } else if (!/=s0(?:[/?#]|$)/i.test(u.pathname)) {
        u.pathname = `${u.pathname}=s0`;
      }
      return { url: u.toString(), kind: "avatar", customFilename: "" };
    }

    return {
      url: fullStr,
      kind: opts.isAvatar ? "avatar" : "image",
      customFilename: ""
    };
  }

  function _readImgRawSrc(imgEl) {
    if (!imgEl) return "";
    const cur = String(imgEl.currentSrc || "").trim();
    if (cur && !/^(?:data|blob):/i.test(cur)) return cur;
    const direct = String(imgEl.src || "").trim();
    if (direct && !/^(?:data|blob):/i.test(direct)) return direct;
    const attr = typeof imgEl.getAttribute === "function" ? String(imgEl.getAttribute("src") || "").trim() : "";
    return attr;
  }

  function _isOnTwitchHost() {
    const h = (location.hostname || "").toLowerCase();
    return h === "twitch.tv" || h.endsWith(".twitch.tv");
  }

  function _extractTwitchAvatarFromDragTarget(target, event) {
    if (!_isOnTwitchHost() || !target) return null;
    if (_isInTwitchSideNav(target)) return null;
    const pageChannel = _extractTwitchChannelFromHref(location.href);
    let nearChannel = "";
    let cur = target;
    for (let depth = 0; cur && depth < 6; depth += 1) {
      if (_isInTwitchSideNav(cur)) return null;
      if (!nearChannel && String(cur.tagName || "").toUpperCase() === "A") {
        nearChannel = _extractTwitchChannelFromHref(cur.href || (typeof cur.getAttribute === "function" ? cur.getAttribute("href") : ""));
      }
      const hit = _pickTwitchAvatarFromNode(cur);
      if (hit) {
        const up = upgradeDraggedImageUrl(hit, { channel: nearChannel || pageChannel, isAvatar: true });
        if (up) return { ...up, previewUrl: hit };
      }
      cur = cur.parentElement || null;
    }
    if (event && typeof event.clientX === "number" && typeof event.clientY === "number" && typeof document.elementsFromPoint === "function") {
      try {
        const stack = document.elementsFromPoint(event.clientX, event.clientY) || [];
        for (const el of stack) {
          if (!el || _isInTwitchSideNav(el)) continue;
          if (!nearChannel && String(el.tagName || "").toUpperCase() === "A") {
            nearChannel = _extractTwitchChannelFromHref(el.href || (typeof el.getAttribute === "function" ? el.getAttribute("href") : ""));
          }
          const hit = _pickTwitchAvatarFromNode(el);
          if (hit) {
            const up = upgradeDraggedImageUrl(hit, { channel: nearChannel || pageChannel, isAvatar: true });
            if (up) return { ...up, previewUrl: hit };
          }
        }
      } catch (_e) {}
    }
    return null;
  }

  function extractDraggedImageTarget(event) {
    if (dragSaveMode === "off") return null;
    const path = event && typeof event.composedPath === "function" ? (event.composedPath() || []) : [];
    const target = (event && event.target) || (path.length ? path[0] : null);
    if (!target) return null;
    if (_isNodeInsideVtpulseUi(target)) return null;

    // 嚴格排除純文字節點、影片、音訊、表單與可編輯區
    if (target.nodeType === 3) return null;
    const tag = String(target.tagName || "").toUpperCase();
    if (
      target.isContentEditable ||
      tag === "VIDEO" ||
      tag === "AUDIO" ||
      tag === "INPUT" ||
      tag === "TEXTAREA" ||
      tag === "SELECT" ||
      tag === "OPTION"
    ) {
      return null;
    }

    // 若使用者反白拖曳純文字，且目標並非直接 <img> / <picture>，絕不彈出
    if (tag !== "IMG" && tag !== "PICTURE" && typeof window !== "undefined" && typeof window.getSelection === "function") {
      try {
        const sel = window.getSelection();
        if (sel && String(sel.toString() || "").trim().length > 0) {
          return null;
        }
      } catch (_e) {}
    }

    const ua = typeof navigator !== "undefined" && navigator && navigator.userAgent ? String(navigator.userAgent) : "";
    const cursorX = event && typeof event.clientX === "number" && Number.isFinite(event.clientX) ? event.clientX : null;
    const cursorY = event && typeof event.clientY === "number" && Number.isFinite(event.clientY) ? event.clientY : null;
    const makePayload = (upgraded, previewUrl, anchorEl) => ({
      url: upgraded.url,
      previewUrl: previewUrl || upgraded.url,
      kind: upgraded.kind || "image",
      customFilename: upgraded.customFilename || "",
      referer: location.href,
      pageUrl: location.href,
      userAgent: ua,
      anchorRect: _readElementRect(anchorEl) || _readElementRect(target),
      clientX: cursorX,
      clientY: cursorY
    });

    // 1. Twitch 開台紅框外層／頭像容器穿透（排除 side-nav 與紫色通用 Logo）
    if (_isOnTwitchHost()) {
      if (_isInTwitchSideNav(target)) return null;
      const twHit = _extractTwitchAvatarFromDragTarget(target, event);
      if (twHit) {
        return makePayload(twHit, twHit.previewUrl, target);
      }
    }

    // 2. 直接拖曳 <img> 或 <picture>
    let imgEl = null;
    if (tag === "IMG") {
      imgEl = target;
    } else if (tag === "PICTURE") {
      imgEl = typeof target.querySelector === "function" ? target.querySelector("img") : null;
    } else if (["A", "DIV", "SPAN", "FIGURE", "BUTTON", "LI"].includes(tag)) {
      // 僅允許「包裹單張圖片／頭像的容器或連結」，排除內含影片／音訊的容器與一般純文字連結
      if (typeof target.querySelector === "function") {
        try {
          if (target.querySelector("video, audio")) return null;
        } catch (_e) {}
      }
      if (typeof target.querySelectorAll === "function") {
        let imgs = [];
        try {
          imgs = Array.from(target.querySelectorAll("img"));
        } catch (_e) {
          imgs = [];
        }
        const candidates = imgs.filter((el) => {
          if (!el || _isTinyDecorativeImage(el)) return false;
          if (_isOnTwitchHost() && _isInTwitchSideNav(el)) return false;
          const s = _readImgRawSrc(el);
          return Boolean(s) && !/^(?:data|blob|javascript|file):/i.test(s) && !TWITCH_GENERIC_LOGO_RE.test(s);
        });
        if (candidates.length === 1) {
          imgEl = candidates[0];
        }
      }
    }

    if (!imgEl) return null;
    if (_isTinyDecorativeImage(imgEl)) return null;
    if (_isOnTwitchHost() && _isInTwitchSideNav(imgEl)) return null;

    const rawSrc = _readImgRawSrc(imgEl);
    if (!rawSrc) return null;
    const channel = _isOnTwitchHost()
      ? (_findAncestorTwitchChannel(imgEl) || _extractTwitchChannelFromHref(location.href))
      : "";
    const upgraded = upgradeDraggedImageUrl(rawSrc, {
      channel,
      isAvatar: _isLikelyAvatarElement(imgEl, rawSrc)
    });
    if (!upgraded) return null;
    return makePayload(upgraded, rawSrc, imgEl);
  }

  function _clearDragAutoCloseTimer() {
    if (dragAutoCloseTimer !== null) {
      clearTimeout(dragAutoCloseTimer);
      dragAutoCloseTimer = null;
    }
  }

  function _armDragAutoCloseTimer(ms = 20000) {
    _clearDragAutoCloseTimer();
    if (dragDrawerPinnedForCreate) return;
    dragAutoCloseTimer = setTimeout(() => {
      dragAutoCloseTimer = null;
      if (!dragDrawerPinnedForCreate) {
        closeDragSaveDrawer();
      }
    }, ms);
  }

  function closeDragSaveDrawer() {
    _clearDragAutoCloseTimer();
    dragDrawerPinnedForCreate = false;
    activeDraggedTarget = null;
    pendingCreateTarget = null;
    dragFilterText = "";
    if (dragDrawerHost) {
      try {
        dragDrawerHost.remove();
      } catch (_e) {}
      dragDrawerHost = null;
    }
  }

  function _showDragSaveToast(res, folderKey) {
    if (res && res.ok) {
      const msg = folderKey
        ? _tC("drag_toast_saved", { folder: folderKey })
        : _tC("drag_toast_saved_root");
      showQuickToast(msg, false);
      return;
    }
    if (res && res.local_only_blocked) {
      showQuickToast(_tC("drag_toast_local_only"), true);
      return;
    }
    if (res && res.offline) {
      showQuickToast(_tC("drag_toast_app_offline"), true);
      return;
    }
    const errMsg = String((res && res.error) || _tC("no_app_reply"));
    showQuickToast(_tC("drag_toast_failed", { error: errMsg }), true);
  }

  async function saveTargetToFolder(target, folderKey) {
    if (!target || !target.url) return { ok: false, error: _tC("toast_invalid_url") };
    const cleanFolder = String(folderKey || "").trim();
    const res = await send("bridge.save_dragged_media", {
      url: target.url,
      folder: cleanFolder,
      referer: target.referer || location.href,
      page_url: target.pageUrl || location.href,
      user_agent: target.userAgent || "",
      custom_filename: target.customFilename || ""
    });
    _showDragSaveToast(res, cleanFolder);
    return res;
  }

  async function submitNewFolderAndSave(rawFolderName, targetOverride) {
    const folderInputVal = String(rawFolderName || "").trim();
    const target = targetOverride || pendingCreateTarget || activeDraggedTarget;
    if (!folderInputVal) {
      showQuickToast(_tC("drag_err_folder_required"), true);
      return { ok: false, error: _tC("drag_err_folder_required") };
    }
    const created = await send("bridge.create_media_folder", {
      scope: "image",
      folder: folderInputVal
    });
    if (!created || !created.ok) {
      _showDragSaveToast(created, folderInputVal);
      return created || { ok: false, error: _tC("no_app_reply") };
    }
    if (Array.isArray(created.folders)) {
      cachedImageFolders = _normalizeFolderCacheList(created.folders);
    }
    if (created.folder_colors && typeof created.folder_colors === "object") {
      cachedImageFolderColors = _normalizeFolderColorsCache(created.folder_colors);
    }
    const resolvedFolder = String(created.folder || folderInputVal).trim();
    closeDragSaveDrawer();
    return await saveTargetToFolder(target, resolvedFolder);
  }

  function _bindDropZone(el, onDropHandler) {
    if (!el || typeof el.addEventListener !== "function") return;
    el.addEventListener("dragenter", (e) => {
      if (e && typeof e.preventDefault === "function") e.preventDefault();
      if (el.classList && typeof el.classList.add === "function") el.classList.add("is-over");
      _armDragAutoCloseTimer(20000);
    });
    el.addEventListener("dragover", (e) => {
      if (e && typeof e.preventDefault === "function") e.preventDefault();
      if (e && e.dataTransfer) {
        try { e.dataTransfer.dropEffect = "copy"; } catch (_err) {}
      }
      if (el.classList && typeof el.classList.add === "function") el.classList.add("is-over");
      _armDragAutoCloseTimer(20000);
    });
    el.addEventListener("dragleave", () => {
      if (el.classList && typeof el.classList.remove === "function") el.classList.remove("is-over");
    });
    el.addEventListener("drop", (e) => {
      if (e && typeof e.preventDefault === "function") e.preventDefault();
      if (e && typeof e.stopPropagation === "function") e.stopPropagation();
      if (el.classList && typeof el.classList.remove === "function") el.classList.remove("is-over");
      onDropHandler(e);
    });
  }

  function _enterDrawerCreateMode(sr, target) {
    if (!sr) return;
    dragDrawerPinnedForCreate = true;
    pendingCreateTarget = target || activeDraggedTarget;
    _clearDragAutoCloseTimer();
    const createBox = sr.querySelector(".vp-create-box");
    const newSlot = sr.querySelector(".vp-new-slot");
    const newInput = sr.querySelector(".vp-new-input");
    if (createBox && createBox.style) createBox.style.display = "flex";
    if (newSlot && newSlot.style) newSlot.style.display = "none";
    if (newInput) {
      newInput.value = "";
      if (typeof newInput.focus === "function") {
        try { newInput.focus(); } catch (_e) {}
      }
    }
  }

  function _renderDragDrawerFolders() {
    if (!dragDrawerHost || !dragDrawerHost.isConnected || !dragDrawerHost.shadowRoot) return;
    const sr = dragDrawerHost.shadowRoot;
    const listBox = sr.querySelector(".vp-folder-list");
    if (!listBox) return;
    listBox.innerHTML = "";

    const isBottom = dragSaveMode === "bottom";
    const kw = isBottom ? "" : String(dragFilterText || "").trim().toLowerCase();
    const filtered = cachedImageFolders.filter((key) => !kw || key.toLowerCase().includes(kw));
    if (!filtered.length) {
      if (!isBottom) {
        const empty = document.createElement("div");
        empty.className = "vp-empty";
        empty.textContent = _tC("drag_folders_empty");
        listBox.appendChild(empty);
      }
      return;
    }

    for (const folderKey of filtered) {
      const parts = folderKey.split(" / ").filter(Boolean);
      const depth = Math.max(0, parts.length - 1);
      const leaf = parts.length ? parts[parts.length - 1] : folderKey;
      const safeColor = sanitizeFolderColorHex(cachedImageFolderColors[folderKey]);

      const item = document.createElement("div");
      item.className = isBottom ? "vp-folder-item vp-pill" : "vp-folder-item";
      item.setAttribute("data-folder", folderKey);
      item.setAttribute("title", folderKey);
      if (safeColor) {
        item.setAttribute("data-folder-color", safeColor);
      }
      if (!isBottom && item.style) {
        item.style.paddingLeft = `${10 + Math.min(depth, 4) * 14}px`;
      }

      const dot = document.createElement("span");
      dot.className = safeColor ? "vp-folder-dot has-color" : "vp-folder-dot";
      if (safeColor && dot.style) {
        dot.style.backgroundColor = safeColor;
      }

      const labelEl = document.createElement("span");
      labelEl.className = "vp-folder-label";
      if (isBottom) {
        labelEl.textContent = folderKey;
      } else {
        const prefix = depth > 0 ? "└ " : "";
        labelEl.textContent = `${prefix}${leaf}`;
      }

      item.appendChild(dot);
      item.appendChild(labelEl);

      _bindDropZone(item, () => {
        const snap = activeDraggedTarget || pendingCreateTarget;
        closeDragSaveDrawer();
        saveTargetToFolder(snap, folderKey);
      });
      item.addEventListener("click", () => {
        const snap = activeDraggedTarget || pendingCreateTarget;
        if (!snap) return;
        closeDragSaveDrawer();
        saveTargetToFolder(snap, folderKey);
      });
      listBox.appendChild(item);
    }
  }

  function applyDragDrawerI18n() {
    if (!dragDrawerHost || !dragDrawerHost.isConnected || !dragDrawerHost.shadowRoot) return;
    const sr = dragDrawerHost.shadowRoot;
    const badge = sr.querySelector(".vp-badge");
    const kindPill = sr.querySelector(".vp-kind");
    const rootSlot = sr.querySelector(".vp-root-slot");
    const searchInput = sr.querySelector(".vp-search");
    const newSlot = sr.querySelector(".vp-new-slot");
    const newInput = sr.querySelector(".vp-new-input");
    const confirmBtn = sr.querySelector(".vp-create-confirm");
    const cancelBtn = sr.querySelector(".vp-create-cancel");
    if (badge) badge.textContent = _tC("drag_drawer_badge");
    if (kindPill) {
      const isAvatar = activeDraggedTarget && activeDraggedTarget.kind === "avatar";
      kindPill.textContent = _tC(isAvatar ? "drag_kind_avatar" : "drag_kind_image");
    }
    if (rootSlot) rootSlot.textContent = _tC("drag_slot_root");
    if (searchInput) searchInput.placeholder = _tC("drag_search_placeholder");
    if (newSlot) newSlot.textContent = _tC("drag_slot_new_folder");
    if (newInput) newInput.placeholder = _tC("drag_new_folder_placeholder");
    if (confirmBtn) confirmBtn.textContent = _tC("drag_new_folder_confirm");
    if (cancelBtn) cancelBtn.textContent = _tC("drag_new_folder_cancel");
    _renderDragDrawerFolders();
  }

  function _clearPanelInlinePosition(panel) {
    if (!panel || !panel.style) return;
    panel.style.left = "";
    panel.style.top = "";
    panel.style.right = "";
    panel.style.bottom = "";
    panel.style.width = "";
    panel.style.maxWidth = "";
    panel.style.transform = "";
  }

  function _setElementDataAttr(el, key, value) {
    if (!el) return;
    if (el.dataset) {
      el.dataset[key] = value;
    }
    if (typeof el.setAttribute === "function") {
      el.setAttribute(`data-${key}`, value);
    }
  }

  function _getDrawerPanel() {
    if (!dragDrawerHost || !dragDrawerHost.isConnected || !dragDrawerHost.shadowRoot) return null;
    return dragDrawerHost.shadowRoot.querySelector("#vtpulse-drag-drawer");
  }

  function _applyDragDrawerThemeAndMode(target) {
    if (!dragDrawerHost || !dragDrawerHost.isConnected || !dragDrawerHost.shadowRoot) return;
    const panel = _getDrawerPanel();
    const effectiveTheme = resolveEffectiveDrawerTheme();
    const isBottom = dragSaveMode === "bottom";

    _clearPanelInlinePosition(panel);
    _setElementDataAttr(dragDrawerHost, "mode", dragSaveMode);
    _setElementDataAttr(dragDrawerHost, "theme", effectiveTheme);

    if (panel) {
      panel.className = `vp-drawer ${isBottom ? "vp-mode-bottom" : "vp-mode-popup"} ${effectiveTheme === "light" ? "vp-theme-light" : "vp-theme-dark"}`;
      _setElementDataAttr(panel, "mode", dragSaveMode);
      _setElementDataAttr(panel, "theme", effectiveTheme);
    }

    if (isBottom) {
      _setElementDataAttr(dragDrawerHost, "placement", "bottom");
      if (panel) {
        _setElementDataAttr(panel, "placement", "bottom");
      }
      return;
    }

    const estHeight = Math.min(440, 220 + Math.min(cachedImageFolders.length, 6) * 34);
    const pos = computePopupDrawerPosition(
      target ? target.anchorRect : null,
      target ? { x: target.clientX, y: target.clientY } : null,
      { width: POPUP_PANEL_WIDTH, height: estHeight },
      null
    );
    _setElementDataAttr(dragDrawerHost, "placement", pos.placement);
    if (panel) {
      _setElementDataAttr(panel, "placement", pos.placement);
      if (panel.style) {
        panel.style.left = `${pos.left}px`;
        panel.style.top = `${pos.top}px`;
      }
    }
  }

  function openDragSaveDrawer(target) {
    if (dragSaveMode === "off" || !target || !target.url) return;
    activeDraggedTarget = target;
    pendingCreateTarget = null;
    dragDrawerPinnedForCreate = false;
    dragFilterText = "";

    if (!dragDrawerHost || !dragDrawerHost.isConnected) {
      dragDrawerHost = document.createElement("div");
      dragDrawerHost.id = DRAG_SAVE_HOST_ID;
      dragDrawerHost.style.cssText =
        "all:initial;position:fixed;top:0;left:0;width:0;height:0;overflow:visible;z-index:2147483647;pointer-events:none;font-family:'Microsoft JhengHei UI','Noto Sans TC','Segoe UI',sans-serif;";
      const shadow = dragDrawerHost.attachShadow({ mode: "open" });
      shadow.innerHTML = `
        <style>
          * { box-sizing: border-box; }
          #vtpulse-drag-drawer {
            --vp-bg: rgba(13, 20, 36, 0.92);
            --vp-border: rgba(56, 189, 248, 0.36);
            --vp-shadow: 0 20px 50px rgba(2, 6, 23, 0.60), inset 0 1px 0 rgba(255, 255, 255, 0.08);
            --vp-fg: #e2e8f0;
            --vp-fg-strong: #f8fafc;
            --vp-muted: #94a3b8;
            --vp-divider: rgba(148, 163, 184, 0.16);
            --vp-item-bg: rgba(30, 41, 59, 0.68);
            --vp-item-border: rgba(148, 163, 184, 0.16);
            --vp-item-hover-bg: rgba(37, 99, 235, 0.42);
            --vp-item-hover-border: #60a5fa;
            --vp-item-hover-fg: #ffffff;
            --vp-input-bg: rgba(15, 23, 42, 0.78);
            --vp-input-border: rgba(148, 163, 184, 0.28);
            --vp-root-bg: linear-gradient(135deg, rgba(14, 165, 233, 0.22), rgba(99, 102, 241, 0.18));
            --vp-root-border: rgba(56, 189, 248, 0.40);
            --vp-root-hover-bg: linear-gradient(135deg, rgba(14, 165, 233, 0.44), rgba(99, 102, 241, 0.34));
            --vp-kind-bg: rgba(14, 165, 233, 0.22);
            --vp-kind-fg: #bae6fd;
            --vp-kind-border: rgba(56, 189, 248, 0.35);
            --vp-new-bg: rgba(16, 185, 129, 0.16);
            --vp-new-border: rgba(52, 211, 153, 0.38);
            --vp-new-fg: #a7f3d0;
            --vp-new-hover-bg: rgba(16, 185, 129, 0.34);
            --vp-new-hover-fg: #ecfdf5;
            --vp-create-bg: rgba(15, 23, 42, 0.90);
            --vp-cancel-bg: #334155;
            --vp-cancel-fg: #e2e8f0;
            --vp-thumb-bg: #0f172a;
            --vp-dot-default: #94a3b8;
            position: fixed;
            z-index: 2147483647;
            pointer-events: auto;
            width: 268px;
            max-height: 78vh;
            display: flex;
            flex-direction: column;
            gap: 8px;
            padding: 12px;
            color: var(--vp-fg);
            background: var(--vp-bg);
            backdrop-filter: blur(18px) saturate(145%);
            -webkit-backdrop-filter: blur(18px) saturate(145%);
            border: 1px solid var(--vp-border);
            border-radius: 16px;
            box-shadow: var(--vp-shadow);
            font-size: 12.5px;
            line-height: 1.4;
          }
          #vtpulse-drag-drawer[data-theme="light"] {
            --vp-bg: rgba(255, 255, 255, 0.95);
            --vp-border: rgba(148, 163, 184, 0.45);
            --vp-shadow: 0 16px 40px rgba(15, 23, 42, 0.18), inset 0 1px 0 rgba(255, 255, 255, 0.9);
            --vp-fg: #1e293b;
            --vp-fg-strong: #0f172a;
            --vp-muted: #64748b;
            --vp-divider: rgba(203, 213, 225, 0.7);
            --vp-item-bg: #f8fafc;
            --vp-item-border: #e2e8f0;
            --vp-item-hover-bg: #dbeafe;
            --vp-item-hover-border: #3b82f6;
            --vp-item-hover-fg: #1d4ed8;
            --vp-input-bg: #ffffff;
            --vp-input-border: #cbd5e1;
            --vp-root-bg: linear-gradient(135deg, #eff6ff, #eef2ff);
            --vp-root-border: #93c5fd;
            --vp-root-hover-bg: linear-gradient(135deg, #dbeafe, #e0e7ff);
            --vp-kind-bg: #e0f2fe;
            --vp-kind-fg: #0369a1;
            --vp-kind-border: #7dd3fc;
            --vp-new-bg: #ecfdf5;
            --vp-new-border: #6ee7b7;
            --vp-new-fg: #047857;
            --vp-new-hover-bg: #d1fae5;
            --vp-new-hover-fg: #065f46;
            --vp-create-bg: #f8fafc;
            --vp-cancel-bg: #e2e8f0;
            --vp-cancel-fg: #334155;
            --vp-thumb-bg: #e2e8f0;
            --vp-dot-default: #64748b;
          }
          .vp-head {
            display: flex;
            align-items: center;
            gap: 8px;
            padding-bottom: 8px;
            border-bottom: 1px solid var(--vp-divider);
          }
          .vp-thumb {
            width: 38px;
            height: 38px;
            border-radius: 9px;
            object-fit: cover;
            background: var(--vp-thumb-bg);
            border: 1px solid rgba(56, 189, 248, 0.45);
            flex-shrink: 0;
          }
          .vp-head-meta {
            display: flex;
            flex-direction: column;
            gap: 3px;
            min-width: 0;
            flex: 1;
          }
          .vp-badge-row {
            display: flex;
            align-items: center;
            gap: 6px;
          }
          .vp-dot {
            width: 7px;
            height: 7px;
            border-radius: 999px;
            background: #38bdf8;
            box-shadow: 0 0 8px rgba(56, 189, 248, 0.85);
            flex-shrink: 0;
          }
          .vp-badge {
            font-weight: 700;
            font-size: 12.5px;
            color: var(--vp-fg-strong);
            white-space: nowrap;
            overflow: hidden;
            text-overflow: ellipsis;
          }
          .vp-kind {
            display: inline-block;
            align-self: flex-start;
            padding: 1px 7px;
            border-radius: 999px;
            font-size: 10.5px;
            font-weight: 700;
            color: var(--vp-kind-fg);
            background: var(--vp-kind-bg);
            border: 1px solid var(--vp-kind-border);
          }
          .vp-close {
            border: 0;
            background: transparent;
            color: var(--vp-muted);
            cursor: pointer;
            font-size: 16px;
            line-height: 1;
            padding: 2px 5px;
            border-radius: 6px;
            flex-shrink: 0;
          }
          .vp-close:hover {
            color: var(--vp-fg-strong);
            background: rgba(148, 163, 184, 0.18);
          }
          .vp-middle {
            display: flex;
            flex-direction: column;
            gap: 8px;
            min-width: 0;
          }
          .vp-root-slot {
            padding: 9px 11px;
            border-radius: 10px;
            background: var(--vp-root-bg);
            border: 1px solid var(--vp-root-border);
            color: var(--vp-fg-strong);
            font-weight: 600;
            cursor: pointer;
            transition: transform .12s, background .12s, border-color .12s;
            white-space: nowrap;
          }
          .vp-root-slot.is-over, .vp-root-slot:hover {
            background: var(--vp-root-hover-bg);
            border-color: #38bdf8;
            transform: translateY(-1px);
          }
          .vp-search {
            width: 100%;
            padding: 6px 9px;
            border-radius: 8px;
            border: 1px solid var(--vp-input-border);
            background: var(--vp-input-bg);
            color: var(--vp-fg-strong);
            font-size: 12px;
            outline: none;
          }
          .vp-search:focus {
            border-color: #38bdf8;
          }
          .vp-folder-list {
            display: flex;
            flex-direction: column;
            gap: 4px;
            max-height: 230px;
            overflow-y: auto;
            padding-right: 2px;
          }
          .vp-folder-item {
            display: flex;
            align-items: center;
            gap: 7px;
            padding: 7px 10px;
            border-radius: 9px;
            background: var(--vp-item-bg);
            border: 1px solid var(--vp-item-border);
            color: var(--vp-fg);
            cursor: pointer;
            transition: transform .1s, background .1s, border-color .1s;
            min-width: 0;
          }
          .vp-folder-item.is-over, .vp-folder-item:hover {
            background: var(--vp-item-hover-bg);
            border-color: var(--vp-item-hover-border);
            color: var(--vp-item-hover-fg);
            transform: translateY(-1px);
          }
          .vp-folder-dot {
            width: 9px;
            height: 9px;
            border-radius: 3px;
            background: var(--vp-dot-default);
            box-shadow: inset 0 0 0 1px rgba(0, 0, 0, 0.16);
            flex-shrink: 0;
          }
          .vp-folder-label {
            white-space: nowrap;
            overflow: hidden;
            text-overflow: ellipsis;
            min-width: 0;
          }
          .vp-empty {
            text-align: center;
            color: var(--vp-muted);
            font-size: 11.5px;
            padding: 12px 6px;
          }
          .vp-actions {
            display: flex;
            flex-direction: column;
            gap: 6px;
            flex-shrink: 0;
          }
          .vp-new-slot {
            padding: 8px 10px;
            border-radius: 10px;
            background: var(--vp-new-bg);
            border: 1px solid var(--vp-new-border);
            color: var(--vp-new-fg);
            font-weight: 600;
            text-align: center;
            cursor: pointer;
            white-space: nowrap;
            transition: background .12s, border-color .12s;
          }
          .vp-new-slot.is-over, .vp-new-slot:hover {
            background: var(--vp-new-hover-bg);
            border-color: #34d399;
            color: var(--vp-new-hover-fg);
          }
          .vp-create-box {
            display: none;
            flex-direction: column;
            gap: 6px;
            padding: 8px;
            border-radius: 10px;
            background: var(--vp-create-bg);
            border: 1px solid rgba(52, 211, 153, 0.48);
          }
          .vp-new-input {
            width: 100%;
            padding: 6px 8px;
            border-radius: 7px;
            border: 1px solid var(--vp-input-border);
            background: var(--vp-input-bg);
            color: var(--vp-fg-strong);
            font-size: 12px;
            outline: none;
          }
          .vp-new-input:focus {
            border-color: #34d399;
          }
          .vp-create-actions {
            display: flex;
            gap: 6px;
          }
          .vp-create-confirm, .vp-create-cancel {
            flex: 1;
            border: 0;
            border-radius: 7px;
            padding: 6px 8px;
            font-size: 12px;
            font-weight: 600;
            cursor: pointer;
          }
          .vp-create-confirm {
            background: #059669;
            color: #ffffff;
          }
          .vp-create-cancel {
            background: var(--vp-cancel-bg);
            color: var(--vp-cancel-fg);
          }
          .vp-close-bottom {
            display: none;
          }

          /* 置底精簡橫向快存列（高權重 ID + 屬性選擇器覆蓋基礎直式卡片） */
          #vtpulse-drag-drawer[data-mode="bottom"] {
            position: fixed;
            left: 50%;
            bottom: 16px;
            top: auto;
            right: auto;
            transform: translateX(-50%);
            width: min(92vw, 760px);
            max-width: calc(100vw - 24px);
            max-height: none;
            flex-direction: row;
            align-items: center;
            gap: 10px;
            padding: 9px 12px;
            border-radius: 16px;
          }
          #vtpulse-drag-drawer[data-mode="bottom"] .vp-head {
            padding-bottom: 0;
            padding-right: 10px;
            border-bottom: 0;
            border-right: 1px solid var(--vp-divider);
            flex-shrink: 0;
          }
          #vtpulse-drag-drawer[data-mode="bottom"] .vp-badge-row {
            display: none;
          }
          #vtpulse-drag-drawer[data-mode="bottom"] .vp-head .vp-close {
            display: none;
          }
          #vtpulse-drag-drawer[data-mode="bottom"] .vp-middle {
            flex: 1;
            min-width: 0;
            flex-direction: row;
            align-items: center;
            gap: 6px;
            overflow-x: auto;
            padding: 2px 0;
          }
          #vtpulse-drag-drawer[data-mode="bottom"] .vp-search {
            display: none;
          }
          #vtpulse-drag-drawer[data-mode="bottom"] .vp-root-slot {
            padding: 6px 11px;
            border-radius: 999px;
            font-size: 12px;
            flex-shrink: 0;
          }
          #vtpulse-drag-drawer[data-mode="bottom"] .vp-folder-list {
            flex-direction: row;
            align-items: center;
            flex-wrap: nowrap;
            gap: 6px;
            max-height: none;
            overflow: visible;
            padding-right: 0;
          }
          #vtpulse-drag-drawer[data-mode="bottom"] .vp-folder-item.vp-pill {
            padding: 6px 11px;
            border-radius: 999px;
            font-size: 12px;
            flex-shrink: 0;
            max-width: 210px;
          }
          #vtpulse-drag-drawer[data-mode="bottom"] .vp-actions {
            flex-direction: row;
            align-items: center;
            gap: 6px;
          }
          #vtpulse-drag-drawer[data-mode="bottom"] .vp-new-slot {
            padding: 6px 11px;
            border-radius: 999px;
            font-size: 12px;
          }
          #vtpulse-drag-drawer[data-mode="bottom"] .vp-create-box {
            flex-direction: row;
            align-items: center;
            padding: 4px 6px;
          }
          #vtpulse-drag-drawer[data-mode="bottom"] .vp-new-input {
            width: 170px;
          }
          #vtpulse-drag-drawer[data-mode="bottom"] .vp-close-bottom {
            display: inline-flex;
          }
        </style>
        <div id="vtpulse-drag-drawer" class="vp-drawer vp-mode-popup vp-theme-dark" data-mode="popup" data-theme="dark" role="region" aria-label="VTPulse Quick Save">
          <div class="vp-head">
            <img class="vp-thumb" alt="" />
            <div class="vp-head-meta">
              <div class="vp-badge-row">
                <span class="vp-dot"></span>
                <span class="vp-badge"></span>
              </div>
              <span class="vp-kind"></span>
            </div>
            <button class="vp-close" type="button" aria-label="Close">×</button>
          </div>
          <div class="vp-middle">
            <div class="vp-root-slot" data-folder=""></div>
            <input class="vp-search" type="text" autocomplete="off" />
            <div class="vp-folder-list"></div>
          </div>
          <div class="vp-actions">
            <div class="vp-new-slot"></div>
            <div class="vp-create-box">
              <input class="vp-new-input" type="text" autocomplete="off" />
              <div class="vp-create-actions">
                <button class="vp-create-confirm" type="button"></button>
                <button class="vp-create-cancel" type="button"></button>
              </div>
            </div>
            <button class="vp-close vp-close-bottom" type="button" aria-label="Close">×</button>
          </div>
        </div>`;

      const rootSlot = shadow.querySelector(".vp-root-slot");
      _bindDropZone(rootSlot, () => {
        const snap = activeDraggedTarget || pendingCreateTarget;
        closeDragSaveDrawer();
        saveTargetToFolder(snap, "");
      });
      rootSlot.addEventListener("click", () => {
        const snap = activeDraggedTarget || pendingCreateTarget;
        if (!snap) return;
        closeDragSaveDrawer();
        saveTargetToFolder(snap, "");
      });

      const newSlot = shadow.querySelector(".vp-new-slot");
      _bindDropZone(newSlot, () => {
        _enterDrawerCreateMode(shadow, activeDraggedTarget);
      });
      newSlot.addEventListener("click", () => {
        _enterDrawerCreateMode(shadow, activeDraggedTarget);
      });

      const searchInput = shadow.querySelector(".vp-search");
      searchInput.addEventListener("input", () => {
        dragFilterText = String(searchInput.value || "");
        _renderDragDrawerFolders();
      });

      const newInput = shadow.querySelector(".vp-new-input");
      newInput.addEventListener("keydown", (e) => {
        if (e && e.key === "Enter") {
          if (typeof e.preventDefault === "function") e.preventDefault();
          submitNewFolderAndSave(newInput.value, pendingCreateTarget || activeDraggedTarget);
        } else if (e && e.key === "Escape") {
          if (typeof e.preventDefault === "function") e.preventDefault();
          closeDragSaveDrawer();
        }
      });

      shadow.querySelector(".vp-create-confirm").addEventListener("click", () => {
        submitNewFolderAndSave(newInput.value, pendingCreateTarget || activeDraggedTarget);
      });
      shadow.querySelector(".vp-create-cancel").addEventListener("click", () => {
        closeDragSaveDrawer();
      });
      shadow.querySelector(".vp-close").addEventListener("click", () => {
        closeDragSaveDrawer();
      });
      const closeBottomBtn = shadow.querySelector(".vp-close-bottom");
      if (closeBottomBtn) {
        closeBottomBtn.addEventListener("click", () => {
          closeDragSaveDrawer();
        });
      }

      document.documentElement.appendChild(dragDrawerHost);
    }

    const sr = dragDrawerHost.shadowRoot;
    const thumb = sr.querySelector(".vp-thumb");
    if (thumb) {
      thumb.src = target.previewUrl || target.url;
      thumb.setAttribute("src", target.previewUrl || target.url);
    }
    const createBox = sr.querySelector(".vp-create-box");
    const newSlot = sr.querySelector(".vp-new-slot");
    const searchInput = sr.querySelector(".vp-search");
    if (createBox && createBox.style) createBox.style.display = "none";
    if (newSlot && newSlot.style) newSlot.style.display = "block";
    if (searchInput) searchInput.value = "";

    _applyDragDrawerThemeAndMode(target);
    applyDragDrawerI18n();
    _armDragAutoCloseTimer(20000);
  }

  function refreshImageFoldersSilently() {
    if (!isExtensionContextAlive()) return;
    send("bridge.get_media_folders", { scope: "image" }).then((res) => {
      if (res && res.ok && Array.isArray(res.folders)) {
        cachedImageFolders = _normalizeFolderCacheList(res.folders);
        if (res.folder_colors && typeof res.folder_colors === "object") {
          cachedImageFolderColors = _normalizeFolderColorsCache(res.folder_colors);
        }
        if (dragDrawerHost && dragDrawerHost.isConnected) {
          _renderDragDrawerFolders();
        }
      }
    }).catch(() => {});
  }

  document.addEventListener("dragstart", (event) => {
    if (dragSaveMode === "off") return;
    const target = extractDraggedImageTarget(event);
    if (!target) return;
    openDragSaveDrawer(target);
    refreshImageFoldersSilently();
  }, true);

  document.addEventListener("dragend", () => {
    if (dragDrawerHost && dragDrawerHost.isConnected && !dragDrawerPinnedForCreate) {
      closeDragSaveDrawer();
    }
  }, true);

  if (typeof window !== "undefined") {
    window.__vtpulseDragSave = {
      upgradeDraggedImageUrl,
      extractDraggedImageTarget,
      openDragSaveDrawer,
      closeDragSaveDrawer,
      saveTargetToFolder,
      submitNewFolderAndSave,
      computePopupDrawerPosition,
      sanitizeFolderColorHex,
      normalizeDragSaveMode,
      normalizeDragDrawerTheme,
      resolveEffectiveDrawerTheme,
      isDrawerOpen: () => Boolean(dragDrawerHost && dragDrawerHost.isConnected),
      getDrawerHost: () => dragDrawerHost,
      getDrawerPanel: _getDrawerPanel,
      getCachedFolders: () => cachedImageFolders.slice(),
      getCachedFolderColors: () => ({ ...cachedImageFolderColors }),
      setCachedFolderColors: (map) => {
        cachedImageFolderColors = _normalizeFolderColorsCache(map);
        if (dragDrawerHost && dragDrawerHost.isConnected) _renderDragDrawerFolders();
      },
      getMode: () => dragSaveMode,
      setMode: (mode) => {
        dragSaveMode = normalizeDragSaveMode(mode);
        if (dragSaveMode === "off") {
          closeDragSaveDrawer();
        } else if (dragDrawerHost && dragDrawerHost.isConnected) {
          _applyDragDrawerThemeAndMode(activeDraggedTarget);
          _renderDragDrawerFolders();
        }
      },
      getTheme: () => dragDrawerTheme,
      setTheme: (theme) => {
        dragDrawerTheme = normalizeDragDrawerTheme(theme);
        if (dragDrawerHost && dragDrawerHost.isConnected) {
          _applyDragDrawerThemeAndMode(activeDraggedTarget);
        }
      },
      setEnabled: (flag) => {
        dragSaveMode = flag ? (dragSaveMode === "off" ? "popup" : dragSaveMode) : "off";
        if (dragSaveMode === "off") closeDragSaveDrawer();
      }
    };
  }

  function _applyLiveDragSettingsUpdate(nextMode, nextTheme) {
    let modeChanged = false;
    let themeChanged = false;
    if (typeof nextMode === "string") {
      const normMode = normalizeDragSaveMode(nextMode);
      if (normMode !== dragSaveMode) {
        dragSaveMode = normMode;
        modeChanged = true;
      }
      if (dragSaveMode === "off") {
        closeDragSaveDrawer();
        return;
      }
    }
    if (typeof nextTheme === "string") {
      const normTheme = normalizeDragDrawerTheme(nextTheme);
      if (normTheme !== dragDrawerTheme) {
        dragDrawerTheme = normTheme;
        themeChanged = true;
      }
    }
    if ((modeChanged || themeChanged) && dragDrawerHost && dragDrawerHost.isConnected) {
      _applyDragDrawerThemeAndMode(activeDraggedTarget);
      if (modeChanged) _renderDragDrawerFolders();
    }
  }

  // 載入時主動讀取目前語系、收藏模式、外觀主題與資料夾／顏色快取，並向 background.js 拉取最新語系
  if (isExtensionContextAlive()) {
    safeStorageGet([
      "uiLang",
      "vtpulseDragSaveMode",
      "vtpulseDragDrawerTheme",
      "vtpulseDragSaveEnabled",
      "dragImageSaveEnabled",
      IMAGE_FOLDERS_CACHE_KEY,
      IMAGE_FOLDER_COLORS_CACHE_KEY
    ]).then((st) => {
      const data = st && typeof st === "object" ? st : {};
      syncContentLanguage(data.uiLang || "zh-TW");
      dragSaveMode = normalizeDragSaveMode(
        data.vtpulseDragSaveMode,
        data.vtpulseDragSaveEnabled,
        data.dragImageSaveEnabled
      );
      dragDrawerTheme = normalizeDragDrawerTheme(data.vtpulseDragDrawerTheme);
      cachedImageFolders = _normalizeFolderCacheList(data[IMAGE_FOLDERS_CACHE_KEY]);
      cachedImageFolderColors = _normalizeFolderColorsCache(data[IMAGE_FOLDER_COLORS_CACHE_KEY]);
    }).catch(() => {});
    try {
      chrome.runtime.sendMessage({ type: "bridge.status" }).then((detail) => {
        if (detail && detail.ui_language) {
          syncContentLanguage(detail.ui_language);
        }
      }).catch(() => {});
    } catch (_err) {}
  }

  // 監聽主程式或彈窗觸發的語系、收藏模式、主題與資料夾／顏色快取變更，免重整網頁即刻套用
  if (isExtensionContextAlive() && chrome.storage && chrome.storage.onChanged) {
    try {
      chrome.storage.onChanged.addListener((changes, areaName) => {
        if (areaName !== "local" || !changes) return;
        if (changes.uiLang && changes.uiLang.newValue) {
          syncContentLanguage(changes.uiLang.newValue);
        }
        if (Object.prototype.hasOwnProperty.call(changes, "vtpulseDragSaveMode")) {
          _applyLiveDragSettingsUpdate(changes.vtpulseDragSaveMode.newValue, undefined);
        } else if (
          Object.prototype.hasOwnProperty.call(changes, "vtpulseDragSaveEnabled") ||
          Object.prototype.hasOwnProperty.call(changes, "dragImageSaveEnabled")
        ) {
          const vtpVal = Object.prototype.hasOwnProperty.call(changes, "vtpulseDragSaveEnabled")
            ? changes.vtpulseDragSaveEnabled.newValue
            : undefined;
          const legacyVal = Object.prototype.hasOwnProperty.call(changes, "dragImageSaveEnabled")
            ? changes.dragImageSaveEnabled.newValue
            : undefined;
          if (vtpVal === false || legacyVal === false) {
            _applyLiveDragSettingsUpdate("off", undefined);
          } else if ((vtpVal === true || legacyVal === true) && dragSaveMode === "off") {
            _applyLiveDragSettingsUpdate("popup", undefined);
          }
        }
        if (Object.prototype.hasOwnProperty.call(changes, "vtpulseDragDrawerTheme")) {
          _applyLiveDragSettingsUpdate(undefined, changes.vtpulseDragDrawerTheme.newValue);
        }
        if (Object.prototype.hasOwnProperty.call(changes, IMAGE_FOLDERS_CACHE_KEY)) {
          cachedImageFolders = _normalizeFolderCacheList(changes[IMAGE_FOLDERS_CACHE_KEY].newValue);
          if (dragDrawerHost && dragDrawerHost.isConnected) {
            _renderDragDrawerFolders();
          }
        }
        if (Object.prototype.hasOwnProperty.call(changes, IMAGE_FOLDER_COLORS_CACHE_KEY)) {
          cachedImageFolderColors = _normalizeFolderColorsCache(changes[IMAGE_FOLDER_COLORS_CACHE_KEY].newValue);
          if (dragDrawerHost && dragDrawerHost.isConnected) {
            _renderDragDrawerFolders();
          }
        }
      });
    } catch (_err) {}
  }
  if (isExtensionContextAlive()) {
    try {
      chrome.runtime.onMessage.addListener((message) => {
        if (!message || typeof message.type !== "string") return;
        if (message.type === "vtpulse.langChanged" && message.uiLang) {
          syncContentLanguage(message.uiLang);
        } else if (message.type === "vtpulse.dragSettingsChanged") {
          _applyLiveDragSettingsUpdate(message.mode, message.theme);
        }
      });
    } catch (_err) {}
  }

  // 已開啟的支援平台播放頁以短輪詢接收主程式的單頁跳轉；每頁同時只保留一個請求。
  let seekPollPending = false;
  let seekPollTimer = null;
  function isSeekablePagePath() {
    const h = (location.hostname || "").toLowerCase();
    if (/youtube\.com$/.test(h)) {
      const p = location.pathname || "";
      return p === "/watch" || /^\/(?:live|shorts|embed)\//.test(p);
    }
    return /(?:twitch\.tv|bilibili\.com|x\.com|twitter\.com)$/.test(h);
  }
  if (/(?:youtube\.com|twitch\.tv|bilibili\.com|x\.com|twitter\.com)$/.test(location.hostname)) {
    seekPollTimer = setInterval(() => {
      if (!isExtensionContextAlive()) {
        if (seekPollTimer !== null) {
          clearInterval(seekPollTimer);
          seekPollTimer = null;
        }
        seekPollPending = false;
        return;
      }
      if (seekPollPending || document.visibilityState === "prerender" || !isSeekablePagePath()) return;
      seekPollPending = true;
      try {
        chrome.runtime.sendMessage({ type: "bridge.poll_seek" })
          .catch(() => {})
          .finally(() => { seekPollPending = false; });
      } catch (_err) {
        if (seekPollTimer !== null) {
          clearInterval(seekPollTimer);
          seekPollTimer = null;
        }
        seekPollPending = false;
      }
    }, 250);
  }
})();
