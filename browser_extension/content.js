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
    if (!isExtensionContextAlive() || !chrome.storage || !chrome.storage.local) {
      return { ...(defaults || {}) };
    }
    try {
      return await chrome.storage.local.get(defaults);
    } catch (_err) {
      return { ...(defaults || {}) };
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

  // Alt+I/O 設定時間點、Alt+A 加入清單、Alt+M 循環設定 IN -> OUT，Alt+Shift+M 開啟備註標記列
  document.addEventListener("keydown", (event) => {
    if (event.repeat) return;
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
  }

  // 載入時主動讀取目前語系並向 background.js 拉取一次主程式最新語系
  if (isExtensionContextAlive()) {
    safeStorageGet({ uiLang: "zh-TW" }).then((st) => {
      syncContentLanguage(st.uiLang || "zh-TW");
    }).catch(() => {});
    try {
      chrome.runtime.sendMessage({ type: "bridge.status" }).then((detail) => {
        if (detail && detail.ui_language) {
          syncContentLanguage(detail.ui_language);
        }
      }).catch(() => {});
    } catch (_err) {}
  }

  // 監聽主程式或彈窗觸發的語系變更，免重整網頁即刻重繪所有注入元件
  if (isExtensionContextAlive() && chrome.storage && chrome.storage.onChanged) {
    try {
      chrome.storage.onChanged.addListener((changes, areaName) => {
        if (areaName === "local" && changes.uiLang && changes.uiLang.newValue) {
          syncContentLanguage(changes.uiLang.newValue);
        }
      });
    } catch (_err) {}
  }
  if (isExtensionContextAlive()) {
    try {
      chrome.runtime.onMessage.addListener((message) => {
        if (message && message.type === "vtpulse.langChanged" && message.uiLang) {
          syncContentLanguage(message.uiLang);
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
