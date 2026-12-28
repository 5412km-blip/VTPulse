"use strict";

const assert = require("assert");
const fs = require("fs");
const vm = require("vm");
const path = require("path");

const contentSource = fs.readFileSync(
  path.join(__dirname, "..", "browser_extension", "content.js"),
  "utf8"
);

class FakeElement {
  constructor(tagName) {
    this.tagName = tagName ? tagName.toUpperCase() : "DIV";
    this.isConnected = false;
    this.isContentEditable = false;
    this.style = {};
    this.className = "";
    this.textContent = "";
    this.value = "";
    this.listeners = {};
    this.children = [];
    this.classList = {
      add: () => {},
      remove: () => {},
      toggle: () => {},
    };
    this.id = "";
    this.attributes = {};
  }

  set innerHTML(val) {
    if (val === "") this.children = [];
  }

  setAttribute(name, value) {
    this.attributes[name] = String(value);
  }

  attachShadow() {
    this.shadowRoot = new FakeShadowRoot();
    return this.shadowRoot;
  }

  addEventListener(type, callback) {
    this.listeners[type] = callback;
  }

  appendChild(child) {
    this.children.push(child);
    child.isConnected = true;
    return child;
  }

  remove() {
    this.isConnected = false;
  }

  focus() {}
}

class FakeShadowRoot {
  constructor() {
    this.elements = new Map();
  }

  set innerHTML(_value) {}

  querySelector(selector) {
    if (!this.elements.has(selector)) {
      const tag = selector === "input" ? "INPUT" : "DIV";
      this.elements.set(selector, new FakeElement(tag));
    }
    return this.elements.get(selector);
  }
}

function makeEnvironment(url, videoTime, seed, live, bridgeConnected, trimResponse) {
  const storage = Object.assign({}, seed || {});
  const video = { currentTime: videoTime, duration: 1000, paused: false, ended: false, clientWidth: 800, clientHeight: 450 };
  const documentListeners = {};
  const sentMessages = [];
  const runtimeListeners = [];
  const html = new FakeElement("html");
  const document = {
    title: "offline test",
    documentElement: html,
    addEventListener(type, callback) { documentListeners[type] = callback; },
    createElement(tag) { return new FakeElement(tag); },
    querySelectorAll(selector) { return selector === "video" ? [video] : []; },
    querySelector(selector) {
      if (selector === ".html5-video-player" && live) return { classList: { contains: (name) => name === "ytp-live" } };
      return null;
    },
  };
  const chrome = {
    runtime: {
      id: "test-vtpulse-ext",
      lastError: null,
      onMessage: { addListener(listener) { runtimeListeners.push(listener); } },
      sendMessage(message, callback) {
        sentMessages.push(message);
        const response = message.type === "bridge.cloud_trim_point" && trimResponse
          ? trimResponse
          : message.type === "bridge.add_marker" && bridgeConnected === false
          ? { ok: false, error: "Failed to fetch" }
          : { ok: true };
        if (callback) callback(response);
        return Promise.resolve(response);
      },
    },
    storage: {
      local: {
        async get(defaults) { return Object.assign({}, defaults || {}, storage); },
        async set(values) { Object.assign(storage, values); },
      },
      onChanged: { addListener() {} },
    },
  };
  const translations = [];
  const window = {
    VTPulseI18n: {
      setLang() {},
      t(key, values) {
        translations.push({ key, values: values || {} });
        const args = Object.entries(values || {}).map(([k, v]) => `${k}=${v}`).join(",");
        return args ? `${key} ${args}` : key;
      },
    },
  };
  const context = {
    chrome,
    document,
    window,
    location: { href: url, hostname: "www.youtube.com", pathname: "/watch" },
    URL,
    console,
    Date,
    Math,
    Number,
    String,
    Object,
    Array,
    Set,
    Promise,
    setTimeout: () => 1,
    clearTimeout() {},
    setInterval: () => 1,
    clearInterval() {},
    getComputedStyle: () => ({ display: "block" }),
  };
  const location = context.location;
  vm.runInNewContext(contentSource, context, { filename: "content.js" });

  function keydown(key, options) {
    const opts = options || {};
    let prevented = false;
    let stopped = false;
    const event = {
      key,
      altKey: true,
      ctrlKey: false,
      metaKey: false,
      shiftKey: Boolean(opts.shiftKey),
      repeat: false,
      isComposing: Boolean(opts.isComposing),
      target: opts.target || null,
      composedPath: () => opts.path || [],
      preventDefault() { prevented = true; },
      stopPropagation() { stopped = true; },
    };
    documentListeners.keydown(event);
    return { prevented, stopped };
  }

  async function settle() {
    for (let index = 0; index < 6; index += 1) {
      await Promise.resolve();
    }
    await new Promise((resolve) => setImmediate(resolve));
  }

  function contentMessage(message) {
    let response = null;
    for (const listener of runtimeListeners) listener(message, {}, (value) => { response = value; });
    return response;
  }

  return { storage, video, document, html, location, sentMessages, translations, keydown, settle, contentMessage };
}

async function run() {
  {
    const source = fs.readFileSync(path.join(__dirname, "..", "browser_extension", "background.js"), "utf8");
    const start = source.indexOf("function normalizedSeekKey(");
    const end = source.indexOf("async function openSettings(", start);
    const seekFunctions = source.slice(start, end);
    for (const state of ["maximized", "minimized"]) {
      const calls = [];
      const target = { id: 7, windowId: 3, title: "Target stream", url: "https://www.youtube.com/watch?v=focus-seek" };
      const chrome = {
        tabs: {
          async query() { return [target]; },
          async update(id, info) { calls.push(["tabs.update", id, info]); return target; },
          async sendMessage(id, message) { calls.push(["sendMessage", id, message]); return { ok: true }; },
        },
        windows: {
          async get(id) { calls.push(["windows.get", id]); return { id, state }; },
          async update(id, info) { calls.push(["windows.update", id, info]); return { id, state }; },
        },
      };
      const sandbox = {
        chrome, URL, encodeURIComponent, String, Number,
        async bridgeRequest(path, payload) {
          calls.push(["bridge", path, payload]);
          if (path.startsWith("/api/seek_next")) {
            return { command: { seq: "23", url: target.url, seek_sec: 74 } };
          }
          return { ok: true };
        },
      };
      const result = await vm.runInNewContext(
        `${seekFunctions}\npollSeekForTab({ id: 99, url: ${JSON.stringify(target.url)} })`, sandbox
      );
      assert.strictEqual(result.pending, false);
      const tabActivation = calls.findIndex((call) => call[0] === "tabs.update");
      const windowFocus = calls.findIndex((call) => call[0] === "windows.update");
      const seek = calls.findIndex((call) => call[0] === "sendMessage");
      assert.ok(tabActivation >= 0 && windowFocus > tabActivation && seek > windowFocus, "activate tab and focus browser before seeking");
      assert.strictEqual(JSON.stringify(calls[tabActivation][2]), JSON.stringify({ active: true }));
      assert.strictEqual(JSON.stringify(calls[windowFocus][2]), JSON.stringify({ focused: true }));
      assert.ok(!Object.prototype.hasOwnProperty.call(calls[windowFocus][2], "state"), "focusing must preserve maximized state");
      const ack = calls.find((call) => call[0] === "bridge" && call[1] === "/api/seek_ack")[2];
      assert.strictEqual(ack.tab_title, target.title);
      assert.strictEqual(ack.window_focused, true);
      assert.strictEqual(ack.tab_found, true);
    }
  }

  {
    const env = makeEnvironment("https://www.youtube.com/watch?v=seek-reuse", 12);
    env.video.play = () => Promise.resolve();
    const result = env.contentMessage({ type: "SEEK_VIDEO", seek_sec: 321, autoplay: true });
    assert.strictEqual(result.ok, true, "SEEK_VIDEO must ACK successful in-tab seeks");
    assert.strictEqual(env.video.currentTime, 321, "SEEK_VIDEO must update the existing player's currentTime");
    const content = fs.readFileSync(path.join(__dirname, "..", "browser_extension", "content.js"), "utf8");
    assert.match(content, /position:fixed;top:14px;right:16px;z-index:2147483647/, "The marker bar must remain fixed at the page's top right");
    const background = fs.readFileSync(path.join(__dirname, "..", "browser_extension", "background.js"), "utf8");
    assert.match(background, /chrome\.tabs\.query\(\{\}\)/, "The worker must search existing tabs before acknowledging a seek");
    assert.match(background, /\/api\/seek_next\?video_key=/);
    assert.match(background, /\/api\/seek_ack/);
  }

  {
    const url = "https://www.youtube.com/watch?v=trim-sync";
    const env = makeEnvironment(url, 65, {}, false, true, { ok: true, synced: true, target: "cloud_trim", action: "in", time_sec: 65 });
    env.keydown("i");
    await env.settle();
    assert.ok(env.sentMessages.some((message) => message.type === "bridge.cloud_trim_point" && message.payload.action === "in"));
    assert.ok(env.translations.some((entry) => entry.key === "toast_trim_synced"));
    assert.strictEqual(env.storage.clipperRangesByUrl, undefined, "Successful cloud trim sync must not update extension draft storage");
  }

  {
    const url = "https://www.youtube.com/watch?v=trim-offline";
    const env = makeEnvironment(url, 530, {}, false, true, { ok: true, synced: false });
    env.keydown("o");
    await env.settle();
    assert.ok(env.sentMessages.some((message) => message.type === "bridge.cloud_trim_point" && message.payload.action === "out"));
    assert.strictEqual(env.storage.clipperRangesByUrl[url].out_sec, 530, "Unsynced cloud trim must fall back to the existing extension draft");
  }

  {
    const env = makeEnvironment("https://www.youtube.com/watch?v=bar-vod", 10);
    env.keydown("m", { shiftKey: true });
    await env.settle();
    const bar = env.html.children.find((item) => item.id === "vtuber-clipper-marker-host");
    const input = bar.shadowRoot.querySelector("input");
    input.value = "VOD 備註";
    await bar.shadowRoot.querySelector(".in").listeners.click();
    assert.strictEqual(input.value, "VOD 備註", "Setting IN must retain note text");
    env.video.currentTime = 25;
    await bar.shadowRoot.querySelector(".out").listeners.click();
    const sent = env.sentMessages.find((message) => message.type === "bridge.send_range");
    assert.strictEqual(sent.payload.note, "VOD 備註", "VOD range request must carry note");
    assert.strictEqual(input.value, "", "Successful VOD range request must clear note");
  }

  {
    const url = "https://www.youtube.com/watch?v=live-note";
    const env = makeEnvironment(url, 20, { clipperRangesByUrl: { [url]: { ranges: [{ start_sec: 10, end_sec: 25, note: "原備註" }] } } }, true);
    env.keydown("m", { shiftKey: true });
    await env.settle();
    const bar = env.html.children.find((item) => item.id === "vtuber-clipper-marker-host");
    const input = bar.shadowRoot.querySelector("input");
    assert.match(bar.shadowRoot.querySelector(".out").textContent, /bar_out_live_btn/);
    await bar.shadowRoot.querySelector(".in").listeners.click();
    input.value = "新備註";
    assert.strictEqual(input.value, "新備註", "Setting live IN must retain note text");
    env.video.currentTime = 30;
    await bar.shadowRoot.querySelector(".out").listeners.click();
    const ranges = env.storage.clipperRangesByUrl[url].ranges;
    assert.deepStrictEqual(JSON.parse(JSON.stringify(ranges)), [{ start_sec: 10, end_sec: 30, note: "原備註／新備註" }]);
    assert.strictEqual(input.value, "", "Successful live range save must clear note");
    const sent = env.sentMessages.find((message) => message.type === "bridge.add_marker");
    assert.ok(sent, "Live OUT must send an interval marker to the app");
    assert.strictEqual(sent.payload.start_sec, 20);
    assert.strictEqual(sent.payload.end_sec, 30);
    assert.strictEqual(sent.payload.time_sec, 20);
    assert.strictEqual(sent.payload.note, "新備註");
    assert.ok(Number.isFinite(sent.payload.in_created_at));
    assert.ok(Number.isFinite(sent.payload.out_created_at));
    assert.ok(!env.sentMessages.some((message) => message.type === "bridge.send_range"), "Live OUT must not request VOD download");
    assert.ok(env.translations.some((entry) => entry.key === "bar_live_marker_sent"));
  }

  {
    const url = "https://www.youtube.com/watch?v=live-offline";
    const env = makeEnvironment(url, 5, {}, true, false);
    env.keydown("m", { shiftKey: true });
    await env.settle();
    const bar = env.html.children.find((item) => item.id === "vtuber-clipper-marker-host");
    const input = bar.shadowRoot.querySelector("input");
    await bar.shadowRoot.querySelector(".in").listeners.click();
    input.value = "離線備註";
    env.video.currentTime = 15;
    await bar.shadowRoot.querySelector(".out").listeners.click();
    assert.strictEqual(env.storage.clipperRangesByUrl[url].ranges[0].note, "離線備註");
    assert.strictEqual(input.value, "");
    assert.ok(env.translations.some((entry) => entry.key === "bar_live_marker_offline"));
    assert.ok(env.sentMessages.some((message) => message.type === "bridge.add_marker"));
  }

  {
    const env = makeEnvironment("https://www.youtube.com/watch?v=bad-out", 10);
    env.keydown("m", { shiftKey: true });
    await env.settle();
    const bar = env.html.children.find((item) => item.id === "vtuber-clipper-marker-host");
    const input = bar.shadowRoot.querySelector("input");
    input.value = "保留這段文字";
    await bar.shadowRoot.querySelector(".in").listeners.click();
    env.video.currentTime = 10;
    await bar.shadowRoot.querySelector(".out").listeners.click();
    assert.strictEqual(input.value, "保留這段文字", "Invalid OUT must retain note text");
    assert.ok(!env.sentMessages.some((message) => message.type === "bridge.send_range"));
  }

  {
    const env = makeEnvironment("https://www.youtube.com/watch?v=typing", 12);
    const input = new FakeElement("input");
    const result = env.keydown("i", { target: input, path: [input] });
    assert.strictEqual(result.prevented, false, "Shadow DOM text input must suppress shortcuts");
    env.keydown("o", { isComposing: true });
    await env.settle();
    assert.strictEqual(env.storage.clipperRangesByUrl, undefined, "IME composition must not save shortcut points");
  }

  {
    const env = makeEnvironment("https://www.youtube.com/watch?v=old", 42, {
      clipperRangesByUrl: {
        "https://www.youtube.com/watch?v=old": { in_sec: 8, out_sec: null, ranges: [] },
      },
    });
    env.location.href = "https://www.youtube.com/watch?v=new";
    env.keydown("i");
    await env.settle();
    env.keydown("m", { shiftKey: true });
    await env.settle();
    const bar = env.html.children.find((item) => item.id === "vtuber-clipper-marker-host");
    assert.ok(bar, "Alt+Shift+M opens the marker bar");
    assert.strictEqual(bar.shadowRoot.querySelector(".range-label").textContent, "bar_in_label time=00:00:42");
    assert.strictEqual(env.storage.clipperRangesByUrl["https://www.youtube.com/watch?v=old"].in_sec, 8);
    assert.strictEqual(env.storage.clipperRangesByUrl["https://www.youtube.com/watch?v=new"].in_sec, 42);
  }

  {
    const url = "https://www.youtube.com/watch?v=merge";
    const env = makeEnvironment(url, 15, {
      clipperRangesByUrl: {
        [url]: {
          in_sec: null,
          out_sec: null,
          editing_idx: 1,
          ranges: [{ start_sec: 10, end_sec: 20 }, { start_sec: 21, end_sec: 30 }],
        },
      },
    });
    env.keydown("i");
    await env.settle();
    const saved = env.storage.clipperRangesByUrl[url];
    assert.deepStrictEqual(JSON.parse(JSON.stringify(saved.ranges)), [{ start_sec: 10, end_sec: 30 }]);
    assert.strictEqual(saved.editing_idx, 0, "editing_idx must follow the merged range");
  }

  {
    const url = "https://www.youtube.com/watch?v=add";
    const env = makeEnvironment(url, 0, {
      clipperRangesByUrl: {
        [url]: { in_sec: 20, out_sec: 35, ranges: [] },
      },
    });
    env.keydown("a");
    await env.settle();
    const toastHost = env.html.children.find((item) => item.id === "vtpulse-quick-toast-host");
    assert.ok(toastHost);
    assert.match(toastHost.shadowRoot.querySelector(".qtoast").textContent, /^toast_range_added count=1$/);
    assert.ok(!env.translations.some((entry) => entry.key === "toast_out_added"));
  }

  {
    const contentSource = fs.readFileSync(path.join(__dirname, "..", "browser_extension", "content.js"), "utf8");
    assert.ok(contentSource.includes("function isExtensionContextAlive()"), "content.js must define isExtensionContextAlive");
    assert.ok(contentSource.includes("let seekPollTimer = null;"), "content.js must store seekPollTimer handle");
    assert.ok(contentSource.includes("clearInterval(seekPollTimer)"), "content.js must clearInterval(seekPollTimer) when context is invalidated");
    assert.ok(contentSource.includes("async function safeStorageGet("), "content.js must guard chrome.storage.local.get");
    assert.ok(contentSource.includes("async function safeStorageSet("), "content.js must guard chrome.storage.local.set");
  }

  // --- #26: 看台標記列直播 OUT 須走 enqueueStorageOp 並裁切至 50 筆上限 ---
  {
    const seedMap = {};
    for (let i = 0; i < 55; i += 1) {
      seedMap[`https://www.youtube.com/watch?v=seed${i}`] = {
        in_sec: null,
        out_sec: null,
        ranges: [{ start_sec: 1, end_sec: 5 }],
        updated_at: 1000 + i,
      };
    }
    const url = "https://www.youtube.com/watch?v=live-trim-50";
    const env = makeEnvironment(url, 10, { clipperRangesByUrl: seedMap }, true, true);
    env.keydown("m", { shiftKey: true });
    await env.settle();
    const bar = env.html.children.find((item) => item.id === "vtuber-clipper-marker-host");
    await bar.shadowRoot.querySelector(".in").listeners.click();
    env.video.currentTime = 25;
    await bar.shadowRoot.querySelector(".out").listeners.click();
    const savedKeys = Object.keys(env.storage.clipperRangesByUrl);
    assert.strictEqual(savedKeys.length, 50, "Live marker bar storage write must trim clipperRangesByUrl to 50 entries");
    assert.ok(env.storage.clipperRangesByUrl[url], "Newest live URL entry must be retained after 50-entry trim");
  }

  // --- #27: YouTube SPA 從首頁導航至 /live/ 或 /shorts/ 後 seekPollTimer 須自動送出 bridge.poll_seek ---
  {
    const intervals = [];
    const polled = [];
    const loc = { href: "https://www.youtube.com/", hostname: "www.youtube.com", pathname: "/" };
    const ctx = {
      chrome: {
        runtime: {
          id: "test-spa-seek",
          lastError: null,
          onMessage: { addListener() {} },
          sendMessage(msg) {
            if (msg && msg.type === "bridge.poll_seek") polled.push(loc.pathname);
            return Promise.resolve({ ok: true });
          },
        },
        storage: {
          local: {
            async get(defaults) { return Object.assign({}, defaults || {}); },
            async set() {},
          },
          onChanged: { addListener() {} },
        },
      },
      document: {
        title: "YT Home",
        visibilityState: "visible",
        documentElement: new FakeElement("html"),
        addEventListener() {},
        createElement(tag) { return new FakeElement(tag); },
        querySelectorAll() { return []; },
        querySelector() { return null; },
      },
      window: { VTPulseI18n: { setLang() {}, t: (k) => k } },
      location: loc,
      URL,
      console,
      Date,
      Math,
      Number,
      String,
      Object,
      Array,
      Set,
      Promise,
      setTimeout: () => 1,
      clearTimeout() {},
      setInterval(fn) { intervals.push(fn); return intervals.length; },
      clearInterval() {},
    };
    vm.runInNewContext(contentSource, ctx);
    assert.ok(intervals.length >= 1, "seekPollTimer must initialize on youtube.com home page");
    const pollTick = intervals[intervals.length - 1];
    pollTick();
    await Promise.resolve();
    assert.strictEqual(polled.length, 0, "Home page (/) must not emit bridge.poll_seek");

    loc.pathname = "/live/abc12345678";
    loc.href = "https://www.youtube.com/live/abc12345678";
    pollTick();
    await new Promise((r) => setTimeout(r, 0));
    assert.deepStrictEqual(polled, ["/live/abc12345678"]);

    loc.pathname = "/shorts/xyz12345678";
    loc.href = "https://www.youtube.com/shorts/xyz12345678";
    pollTick();
    await new Promise((r) => setTimeout(r, 0));
    assert.deepStrictEqual(polled, ["/live/abc12345678", "/shorts/xyz12345678"]);
  }

  // --- #25: popup.js 手動輸入 "01:" 觸發 persistRangeForTarget 時不可被自我 storage.onChanged 清空，且保留外部同步 ---
  {
    const popupSource = fs.readFileSync(path.join(__dirname, "..", "browser_extension", "popup.js"), "utf8");
    const popupEls = new Map();
    const getEl = (id) => {
      if (!popupEls.has(id)) {
        const el = new FakeElement(id.endsWith("Input") || id === "port" || id === "token" ? "INPUT" : "DIV");
        el.id = id;
        el.disabled = false;
        popupEls.set(id, el);
      }
      return popupEls.get(id);
    };
    const popupStorage = { clipperRangesByUrl: {} };
    const onChangedListeners = [];
    const tabUrl = "https://www.youtube.com/watch?v=popup-edit";
    const popupDoc = {
      activeElement: null,
      getElementById: getEl,
      createElement: (tag) => new FakeElement(tag),
      body: new FakeElement("body"),
    };
    const popupCtx = {
      document: popupDoc,
      window: { VTPulseI18n: { setLang: (l) => l, getLang: () => "zh-TW", normalizeLang: (l) => l, t: (k) => k, applyPopupDom() {} } },
      navigator: { clipboard: { readText: async () => "" } },
      chrome: {
        runtime: {
          getURL: (p) => p,
          sendMessage: async () => ({ ok: true, connected: true, busy: false, active_lives: [], queued_count: 0 }),
        },
        tabs: {
          query: async () => [{ id: 1, url: tabUrl, title: "Popup Test" }],
          sendMessage: async () => ({ ok: true, isLive: false }),
        },
        storage: {
          local: {
            async get(defaults) { return Object.assign({}, defaults || {}, popupStorage); },
            async set(values) {
              Object.assign(popupStorage, values);
              if (values.clipperRangesByUrl) {
                for (const fn of onChangedListeners) {
                  fn({ clipperRangesByUrl: { newValue: values.clipperRangesByUrl } }, "local");
                }
              }
            },
          },
          onChanged: { addListener(fn) { onChangedListeners.push(fn); } },
        },
      },
      fetch: async () => ({ ok: false }),
      URL,
      console,
      Date,
      Math,
      Number,
      String,
      Object,
      Array,
      Set,
      Promise,
      setTimeout,
      clearTimeout,
      setInterval: () => 1,
      clearInterval() {},
    };
    vm.runInNewContext(popupSource, popupCtx);
    await new Promise((r) => setTimeout(r, 20));

    const inInput = getEl("inTimeInput");
    popupDoc.activeElement = inInput;
    inInput.value = "01:";
    inInput.listeners.input();
    await new Promise((r) => setTimeout(r, 20));
    assert.strictEqual(inInput.value, "01:", "Self storage.onChanged must not wipe partially typed IN timecode");

    // 模擬其他視窗寫入新區間清單，焦點中的 inTimeInput 仍須保留，而區間清單應同步更新
    popupStorage.clipperRangesByUrl[tabUrl] = {
      in_sec: null,
      out_sec: null,
      ranges: [{ start_sec: 10, end_sec: 25 }],
      updated_at: Date.now(),
    };
    for (const fn of onChangedListeners) {
      fn({ clipperRangesByUrl: { newValue: popupStorage.clipperRangesByUrl } }, "local");
    }
    await new Promise((r) => setTimeout(r, 20));
    assert.strictEqual(inInput.value, "01:", "External storage.onChanged must preserve focused IN input");
    assert.strictEqual(getEl("rangeListBox").children.length, 1, "External storage.onChanged must still sync range list");

    // 17. 離線狀態下切換語言為 en，所有狀態列與任務區文字必須同步重繪為英文（零殘留中文）
    const i18nSource = fs.readFileSync(
      path.join(__dirname, "..", "browser_extension", "i18n.js"),
      "utf8"
    );
    const offlineEls = new Map();
    const getOfflineEl = (id) => {
      if (!offlineEls.has(id)) {
        const el = new FakeElement("div");
        el.id = id;
        offlineEls.set(id, el);
      }
      return offlineEls.get(id);
    };
    const offlineStorage = { uiLang: "zh-TW", uiLangManual: false, clipperRangesByUrl: {} };
    const offlineDoc = {
      activeElement: null,
      getElementById: (id) => getOfflineEl(id),
      createElement: (tag) => new FakeElement(tag),
      addEventListener() {},
    };
    const offlineWindow = { document: offlineDoc };
    const offlineCtx = {
      window: offlineWindow,
      globalThis: offlineWindow,
      document: offlineDoc,
      chrome: {
        tabs: { query: async () => [{ id: 1, url: tabUrl, title: "VOD" }] },
        runtime: {
          getURL: (p) => `chrome-extension://test/${p}`,
          sendMessage: async (msg) => {
            if (msg.type === "bridge.set_language") return { ok: false, offline: true, ui_language: msg.uiLang };
            return { ok: false };
          },
          onMessage: { addListener() {} },
        },
        storage: {
          local: {
            async get(defaults) { return Object.assign({}, defaults || {}, offlineStorage); },
            async set(values) { Object.assign(offlineStorage, values); },
          },
          onChanged: { addListener() {} },
        },
      },
      fetch: async () => ({ ok: false }),
      URL,
      console,
      Date,
      Math,
      Number,
      String,
      Object,
      Array,
      Set,
      Promise,
      setTimeout,
      clearTimeout,
      setInterval: () => 1,
      clearInterval() {},
    };
    vm.runInNewContext(i18nSource, offlineCtx);
    vm.runInNewContext(popupSource, offlineCtx);
    await new Promise((r) => setTimeout(r, 25));

    const langSelect = getOfflineEl("langSelect");
    langSelect.value = "en";
    await langSelect.listeners.change({ target: langSelect });
    await new Promise((r) => setTimeout(r, 25));
    const cjkRe = /[\u4e00-\u9fff]/;
    assert.strictEqual(getOfflineEl("connection").textContent, "Disconnected", "Offline language switch must update connection label");
    assert.strictEqual(cjkRe.test(getOfflineEl("streamInfo").textContent), false, "Offline streamInfo must not retain Chinese");
    assert.strictEqual(getOfflineEl("stopAllTasksBtn").textContent, "⏹ Stop All", "Offline stopAllTasksBtn must update to English");
    assert.strictEqual(getOfflineEl("activeTasksList").children[0].textContent, "No active tasks", "Offline activeTasksList empty state must update to English");
    assert.strictEqual(offlineStorage.uiLang, "en", "Offline manual switch must persist en");
    assert.strictEqual(offlineStorage.uiLangManual, true, "Offline manual switch must set uiLangManual=true");

    // 18. background.js 讀取含 zh-TW 的 bridge_config.json 時，不得覆寫使用者已手動切換的 en 語系
    const bgSource = fs.readFileSync(
      path.join(__dirname, "..", "browser_extension", "background.js"),
      "utf8"
    );
    const bgStorage = { uiLang: "en", uiLangManual: true };
    const bgCtx = {
      globalThis: {},
      importScripts() {},
      chrome: {
        runtime: {
          getURL: (p) => `chrome-extension://test/${p}`,
          onInstalled: { addListener() {} },
          onStartup: { addListener() {} },
          onMessage: { addListener() {} },
        },
        contextMenus: {
          removeAll(cb) { if (cb) cb(); },
          create() {},
          onClicked: { addListener() {} },
        },
        tabs: {
          query: async () => [],
          onActivated: { addListener() {} },
          onUpdated: { addListener() {} },
        },
        storage: {
          local: {
            async get(defaults) { return Object.assign({}, defaults || {}, bgStorage); },
            async set(values) { Object.assign(bgStorage, values); },
          },
        },
      },
      fetch: async () => ({
        ok: true,
        async json() { return { port: 17865, token: "tok", ui_language: "zh-TW" }; },
      }),
      URL,
      console,
      Number,
      String,
      Object,
      Array,
      Promise,
      setTimeout,
      clearTimeout,
    };
    bgCtx.globalThis = bgCtx;
    vm.runInNewContext(i18nSource, bgCtx);
    vm.runInNewContext(bgSource, bgCtx);
    await bgCtx.readPairingFile();
    await new Promise((r) => setTimeout(r, 20));
    assert.strictEqual(bgStorage.uiLang, "en", "readPairingFile must not overwrite manual en language with zh-TW from bridge_config.json");

    // 19. 離線從插件啟動主程式（launchMainAppAndWait）連上後，必須以插件語言主動同步給主程式
    const launchRequests = [];
    const bgLaunchStorage = { uiLang: "en", uiLangManual: true };
    const bgLaunchCtx = {
      globalThis: {},
      importScripts() {},
      chrome: {
        runtime: {
          getURL: (p) => `chrome-extension://test/${p}`,
          onInstalled: { addListener() {} },
          onStartup: { addListener() {} },
          onMessage: { addListener() {} },
        },
        contextMenus: {
          removeAll(cb) { if (cb) cb(); },
          create() {},
          onClicked: { addListener() {} },
        },
        tabs: {
          query: async () => [],
          create: async () => ({ id: 99 }),
          remove: async () => {},
          onActivated: { addListener() {} },
          onUpdated: { addListener() {} },
        },
        storage: {
          local: {
            async get(defaults) { return Object.assign({}, defaults || {}, bgLaunchStorage); },
            async set(values) { Object.assign(bgLaunchStorage, values); },
          },
        },
      },
      fetch: async (url, opts) => {
        const u = String(url);
        if (u.endsWith("bridge_config.json")) {
          return { ok: true, async json() { return { port: 17865, token: "tok", ui_language: "zh-TW" }; } };
        }
        if (u.endsWith("/api/ping")) {
          return { ok: true, async json() { return { ok: true, busy: false }; } };
        }
        if (u.endsWith("/api/set_language")) {
          const parsed = JSON.parse(opts.body);
          launchRequests.push(parsed);
          return { ok: true, async json() { return { ok: true, ui_language: parsed.ui_language, locked: false }; } };
        }
        return { ok: false, status: 404, async json() { return { ok: false }; } };
      },
      URL,
      console,
      Number,
      String,
      Object,
      Array,
      Promise,
      Date,
      setTimeout: (fn) => { fn(); return 1; },
      clearTimeout() {},
    };
    bgLaunchCtx.globalThis = bgLaunchCtx;
    vm.runInNewContext(i18nSource, bgLaunchCtx);
    vm.runInNewContext(bgSource, bgLaunchCtx);
    const launchRes = await bgLaunchCtx.launchMainAppAndWait(5000, true);
    assert.strictEqual(launchRes.ok, true, "launchMainAppAndWait should succeed");
    assert.strictEqual(launchRequests.length, 1, "launchMainAppAndWait must push plugin language to /api/set_language");
    assert.strictEqual(launchRequests[0].ui_language, "en", "launchMainAppAndWait must sync plugin language (en) to main app");
    assert.strictEqual(bgLaunchStorage.uiLangManual, false, "uiLangManual should reset to false after syncing with app");

    // 20. 離線手動切換 en 後，主程式首次上線回傳 zh-TW，refreshStatus 須優先將 en 推給主程式且不覆寫插件回中文
    const pushedLangs = [];
    const syncEls = new Map();
    const getSyncEl = (id) => {
      if (!syncEls.has(id)) {
        const el = new FakeElement("div");
        el.id = id;
        syncEls.set(id, el);
      }
      return syncEls.get(id);
    };
    const syncStorage = { uiLang: "en", uiLangManual: true, clipperRangesByUrl: {} };
    const syncDoc = {
      activeElement: null,
      getElementById: (id) => getSyncEl(id),
      createElement: (tag) => new FakeElement(tag),
      addEventListener() {},
    };
    const syncWindow = { document: syncDoc };
    const syncCtx = {
      window: syncWindow,
      globalThis: syncWindow,
      document: syncDoc,
      chrome: {
        tabs: { query: async () => [{ id: 1, url: tabUrl, title: "VOD" }] },
        runtime: {
          getURL: (p) => `chrome-extension://test/${p}`,
          sendMessage: async (msg) => {
            if (msg.type === "bridge.status") {
              return { ok: true, busy: false, ui_language: "zh-TW", language_locked: false, active_lives: [], active_vod: null, queued_count: 0 };
            }
            if (msg.type === "bridge.set_language") {
              pushedLangs.push(msg.uiLang);
              return { ok: true, ui_language: msg.uiLang, locked: false };
            }
            return { ok: true };
          },
          onMessage: { addListener() {} },
        },
        storage: {
          local: {
            async get(defaults) { return Object.assign({}, defaults || {}, syncStorage); },
            async set(values) { Object.assign(syncStorage, values); },
          },
          onChanged: { addListener() {} },
        },
      },
      fetch: async () => ({ ok: false }),
      URL,
      console,
      Date,
      Math,
      Number,
      String,
      Object,
      Array,
      Set,
      Promise,
      setTimeout,
      clearTimeout,
      setInterval: () => 1,
      clearInterval() {},
    };
    vm.runInNewContext(i18nSource, syncCtx);
    vm.runInNewContext(popupSource, syncCtx);
    await new Promise((r) => setTimeout(r, 30));
    assert.deepStrictEqual(pushedLangs, ["en"], "refreshStatus must push manual offline plugin language (en) to newly connected app");
    assert.strictEqual(getSyncEl("connection").textContent, "Connected", "Popup must remain in English after pushing language");
    assert.strictEqual(syncStorage.uiLang, "en", "Storage language must remain en");
    assert.strictEqual(syncStorage.uiLangManual, false, "uiLangManual must clear once synced with main app");
  }

  // --- 任務二 & 任務三第一層：YouTube blob: 右鍵修復、UDN / Riyar Digital 內嵌影片與網路嗅探、頭像圖片攔截 ---
  {
    const bgSource = fs.readFileSync(path.join(__dirname, "..", "browser_extension", "background.js"), "utf8");
    const i18nSrc = fs.readFileSync(path.join(__dirname, "..", "browser_extension", "i18n.js"), "utf8");
    const removedListeners = [];
    const updatedListeners = [];
    const webReqBefore = [];
    const webReqHeaders = [];
    const bgCtx = {
      chrome: {
        storage: {
          local: {
            async get(defaults) { return Object.assign({}, defaults || {}); },
            async set() {},
          },
        },
        runtime: {
          onInstalled: { addListener() {} },
          onStartup: { addListener() {} },
          onMessage: { addListener() {} },
          getURL: (p) => `chrome-extension://test/${p}`,
        },
        contextMenus: {
          removeAll(cb) { if (cb) cb(); },
          create() {},
          onClicked: { addListener() {} },
        },
        tabs: {
          onActivated: { addListener() {} },
          onRemoved: { addListener(fn) { removedListeners.push(fn); } },
          onUpdated: { addListener(fn) { updatedListeners.push(fn); } },
          query: async () => [],
          sendMessage: async () => ({}),
        },
        webRequest: {
          onBeforeRequest: { addListener(fn) { webReqBefore.push(fn); } },
          onHeadersReceived: { addListener(fn) { webReqHeaders.push(fn); } },
        },
        scripting: {
          executeScript: async () => [],
        },
      },
      navigator: { userAgent: "Mozilla/5.0 TestChrome/131.0" },
      importScripts() {},
      fetch: async () => ({ ok: false }),
      URL,
      Map,
      Set,
      Date,
      Math,
      Number,
      String,
      Object,
      Array,
      Promise,
      console,
      setTimeout,
      clearTimeout,
    };
    bgCtx.globalThis = bgCtx;
    vm.runInNewContext(i18nSrc, bgCtx, { filename: "i18n.js" });
    vm.runInNewContext(bgSource, bgCtx, { filename: "background.js" });

    // 1. YouTube 播放器右鍵 srcUrl 為 blob: 時，應退回 pageUrl / tab.url（不可傳送 blob:）
    const ytRes = bgCtx.resolveContextMenuTarget(
      {
        menuItemId: "clipper-download-video",
        mediaType: "video",
        srcUrl: "blob:https://www.youtube.com/11111111-2222-3333-4444-555555555555",
        pageUrl: "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
      },
      { id: 10, url: "https://www.youtube.com/watch?v=dQw4w9WgXcQ", title: "YT Video" }
    );
    assert.strictEqual(ytRes.ok, true);
    assert.strictEqual(ytRes.action, "download_video");
    assert.strictEqual(ytRes.url, "https://www.youtube.com/watch?v=dQw4w9WgXcQ");
    assert.ok(!ytRes.url.startsWith("blob:"), "Never forward blob: URL to bridge");

    // 2. UDN 新聞站內嵌式影片（DOM 跨框架探測到真實影片或內嵌播放器 iframe）
    const udnRes = bgCtx.resolveContextMenuTarget(
      {
        menuItemId: "clipper-download-video",
        pageUrl: "https://udn.com/news/story/7314/9999999",
      },
      { id: 11, url: "https://udn.com/news/story/7314/9999999", title: "UDN News" },
      {
        domCandidates: [
          { url: "https://video.udn.com/embed/news/123456.mp4", kind: "video", score: 120, frameUrl: "https://udn.com/news/story/7314/9999999" },
        ],
      }
    );
    assert.strictEqual(udnRes.ok, true);
    assert.strictEqual(udnRes.url, "https://video.udn.com/embed/news/123456.mp4");
    assert.strictEqual(udnRes.referer, "https://udn.com/news/story/7314/9999999");
    assert.strictEqual(udnRes.user_agent, "Mozilla/5.0 TestChrome/131.0");

    // 3. Riyar Digital 頁面 DOM 僅有 blob:，透過 webRequest 嗅探取得真實 .m3u8 / audio 串流並支援清理快取
    assert.ok(webReqHeaders.length >= 1, "webRequest.onHeadersReceived listener must be registered");
    webReqHeaders[0]({
      tabId: 12,
      frameId: 0,
      url: "https://cdn.riyardigital.com/deep-sea/healing/master.m3u8",
      responseHeaders: [{ name: "Content-Type", value: "application/vnd.apple.mpegurl" }],
    });
    const sniffed = bgCtx.getTabMediaCandidates(12);
    assert.strictEqual(sniffed.length, 1);
    const riyarRes = bgCtx.resolveContextMenuTarget(
      {
        menuItemId: "clipper-download-video",
        mediaType: "video",
        srcUrl: "blob:https://www.riyardigital.com/abcdef-1234",
        pageUrl: "https://www.riyardigital.com/deep-sea-pass/healing",
      },
      { id: 12, url: "https://www.riyardigital.com/deep-sea-pass/healing", title: "Deep Sea Healing" },
      { domCandidates: [], sniffedCandidates: sniffed }
    );
    assert.strictEqual(riyarRes.ok, true);
    assert.strictEqual(riyarRes.url, "https://cdn.riyardigital.com/deep-sea/healing/master.m3u8");
    assert.strictEqual(riyarRes.referer, "https://www.riyardigital.com/deep-sea-pass/healing");

    // 分頁換頁或關閉應清除快取避免記憶體膨脹
    updatedListeners[0](12, { status: "loading", url: "https://www.riyardigital.com/other" });
    assert.strictEqual(bgCtx.getTabMediaCandidates(12).length, 0, "tab navigation must clear media cache");
    webReqBefore[0]({ tabId: 13, frameId: 0, url: "https://cdn.example.com/clip.mp4" });
    assert.strictEqual(bgCtx.getTabMediaCandidates(13).length, 1);
    removedListeners[0](13);
    assert.strictEqual(bgCtx.getTabMediaCandidates(13).length, 0, "tab close must clear media cache");

    // 4. 對著網頁頭像／圖片誤按「下載影片」應即時攔截並回傳四語提示；但 YouTube 影片縮圖連結應正常解析
    const avatarBlocked = bgCtx.resolveContextMenuTarget(
      {
        menuItemId: "clipper-download-video",
        mediaType: "image",
        srcUrl: "https://yt3.ggpht.com/ytc/avatar_photo=s176-c-k-c0x00ffffff-no-rj",
        linkUrl: "https://www.youtube.com/@SomeChannel",
        pageUrl: "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
      },
      { id: 14, url: "https://www.youtube.com/watch?v=dQw4w9WgXcQ", title: "YT" }
    );
    assert.strictEqual(avatarBlocked.ok, false);
    assert.strictEqual(avatarBlocked.blocked, true);
    assert.ok(avatarBlocked.reason && avatarBlocked.reason.includes("圖片"), "Blocked avatar must explain image reason");

    const thumbLinkOk = bgCtx.resolveContextMenuTarget(
      {
        menuItemId: "clipper-download-video",
        mediaType: "image",
        srcUrl: "https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg",
        linkUrl: "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        pageUrl: "https://www.youtube.com/",
      },
      { id: 15, url: "https://www.youtube.com/", title: "YouTube Home" }
    );
    assert.strictEqual(thumbLinkOk.ok, true);
    assert.strictEqual(thumbLinkOk.url, "https://www.youtube.com/watch?v=dQw4w9WgXcQ");

    // 5. 四語 err_target_is_image 皆已補齊
    for (const lang of ["zh-TW", "en", "ja", "ko"]) {
      assert.ok(bgCtx.VTPulseI18n.MESSAGES[lang].err_target_is_image, `missing err_target_is_image in ${lang}`);
      assert.ok(bgCtx.VTPulseI18n.MESSAGES[lang].menu_download_thumbnail, `missing menu_download_thumbnail in ${lang}`);
      assert.ok(bgCtx.VTPulseI18n.MESSAGES[lang].btn_download_thumbnail, `missing btn_download_thumbnail in ${lang}`);
      assert.ok(bgCtx.VTPulseI18n.MESSAGES[lang].btn_unlock_right_click, `missing btn_unlock_right_click in ${lang}`);
      assert.ok(bgCtx.VTPulseI18n.MESSAGES[lang].err_unlock_protected_page, `missing err_unlock_protected_page in ${lang}`);
      assert.ok(bgCtx.VTPulseI18n.MESSAGES[lang].err_thumbnail_not_found, `missing err_thumbnail_not_found in ${lang}`);
    }

    // 6. 共用內嵌媒體解析器 resolveEmbeddedMediaForTab（去重、排序、透傳 referer / user_agent）
    const embShared = await bgCtx.resolveEmbeddedMediaForTab(
      20,
      "https://www.riyardigital.com/deep-sea-pass/healing",
      {
        domCandidates: [
          { url: "https://cdn.riyardigital.com/deep-sea/healing.mp4", kind: "video", score: 110, frameUrl: "https://www.riyardigital.com/deep-sea-pass/healing" },
        ],
        sniffedCandidates: [
          { url: "https://cdn.riyardigital.com/deep-sea/healing.mp4", kind: "video", score: 85, ts: 100 },
          { url: "https://cdn.riyardigital.com/deep-sea/master.m3u8", kind: "manifest", score: 100, ts: 200 },
        ],
      }
    );
    assert.strictEqual(embShared.ok, true);
    assert.strictEqual(embShared.isMajor, false);
    assert.strictEqual(embShared.candidates.length, 2, "duplicate URLs must be deduplicated");
    assert.strictEqual(embShared.best.url, "https://cdn.riyardigital.com/deep-sea/healing.mp4");
    assert.strictEqual(embShared.referer, "https://www.riyardigital.com/deep-sea-pass/healing");
    assert.strictEqual(embShared.user_agent, "Mozilla/5.0 TestChrome/131.0");

    // 7. 單頁解除右鍵鎖：合法頁面呼叫 allFrames executeScript；chrome:// 與 edge:// 優雅降級
    const execCalls = [];
    bgCtx.chrome.scripting.executeScript = async (opts) => {
      execCalls.push(opts);
      return [{ result: { ok: true, clearedOverlays: 1 } }];
    };
    const unlockOk = await bgCtx.unlockRightClickOnTab(21, "https://www.riyardigital.com/deep-sea-pass/healing");
    assert.strictEqual(unlockOk.ok, true);
    assert.ok(execCalls.some((c) => c.target && c.target.tabId === 21 && c.target.allFrames === true));

    const unlockChrome = await bgCtx.unlockRightClickOnTab(22, "chrome://extensions/");
    assert.strictEqual(unlockChrome.ok, false);
    assert.strictEqual(unlockChrome.protected, true);
    const unlockEdge = await bgCtx.unlockRightClickOnTab(23, "edge://settings/");
    assert.strictEqual(unlockEdge.ok, false);
    assert.strictEqual(unlockEdge.protected, true);

    // 8. 影片封面圖片探測：video poster、og:image、相對路徑正規化、頭像排除、YouTube 與無封面處理
    const thumbDomCtx = {
      URL,
      Array,
      Set,
      String,
      Number,
      location: { href: "https://www.riyardigital.com/deep-sea-pass/healing" },
      document: {
        querySelectorAll(sel) {
          if (sel === "video[poster]") {
            return [{
              poster: "/assets/poster_hd.jpg",
              paused: false,
              ended: false,
              readyState: 4,
              getAttribute: (k) => (k === "poster" ? "/assets/poster_hd.jpg" : ""),
              getBoundingClientRect: () => ({ width: 800, height: 450 }),
            }];
          }
          if (sel === 'meta[property="og:image"]') {
            return [{ getAttribute: (k) => (k === "content" ? "/og/cover.png" : "") }];
          }
          if (sel === 'meta[name="twitter:image"]') {
            return [{ getAttribute: (k) => (k === "content" ? "https://yt3.ggpht.com/ytc/avatar=s176" : "") }];
          }
          return [];
        },
      },
    };
    const probedThumbs = vm.runInNewContext(`(${bgCtx.probeThumbnailInFrame.toString()})("", "")`, thumbDomCtx);
    assert.strictEqual(probedThumbs[0].url, "https://www.riyardigital.com/assets/poster_hd.jpg");
    assert.ok(probedThumbs.some((x) => x.url === "https://www.riyardigital.com/og/cover.png"));
    assert.ok(!probedThumbs.some((x) => x.url.includes("yt3.ggpht.com")), "Avatar URLs must be excluded from thumbnail candidates");

    const ytThumbTarget = bgCtx.resolveThumbnailContextTarget(
      {
        menuItemId: "clipper-download-thumbnail",
        pageUrl: "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
      },
      { id: 30, url: "https://www.youtube.com/watch?v=dQw4w9WgXcQ", title: "YT" }
    );
    assert.strictEqual(ytThumbTarget.ok, true);
    assert.strictEqual(ytThumbTarget.action, "download_thumbnail");
    assert.strictEqual(ytThumbTarget.url, "https://www.youtube.com/watch?v=dQw4w9WgXcQ");

    const noThumbTarget = bgCtx.resolveThumbnailContextTarget(
      { menuItemId: "clipper-download-thumbnail", pageUrl: "chrome://newtab/" },
      { id: 31, url: "chrome://newtab/", title: "New Tab" }
    );
    assert.strictEqual(noThumbTarget.ok, false);
    assert.ok(noThumbTarget.reason, "Missing thumbnail target must report localized error");
  }

  // --- Popup 測試：非主流網站留空下載共用內嵌媒體解析器 + 解除右鍵鎖 + 下載影片封面 ---
  {
    const popupSrc = fs.readFileSync(path.join(__dirname, "..", "browser_extension", "popup.js"), "utf8");
    const i18nSrc2 = fs.readFileSync(path.join(__dirname, "..", "browser_extension", "i18n.js"), "utf8");
    const sentToBg = [];
    const elements = new Map();
    const getEl = (id) => {
      if (!elements.has(id)) {
        const el = new FakeElement(id.includes("Input") ? "INPUT" : (id.includes("Select") ? "SELECT" : "DIV"));
        el.id = id;
        elements.set(id, el);
      }
      return elements.get(id);
    };
    const popCtx = {
      document: {
        getElementById: getEl,
        createElement: (tag) => new FakeElement(tag),
        addEventListener() {},
        body: new FakeElement("BODY"),
      },
      window: {},
      navigator: { userAgent: "Mozilla/5.0 PopupTest/131.0" },
      chrome: {
        tabs: {
          async query() {
            return [{ id: 88, url: "https://www.riyardigital.com/deep-sea-pass/healing", title: "Deep Sea Healing" }];
          },
          async sendMessage() { return { ok: false }; },
        },
        scripting: { async executeScript() { return []; } },
        runtime: {
          getURL: (p) => `chrome-extension://test/${p}`,
          async sendMessage(msg) {
            sentToBg.push(msg);
            if (msg.type === "tab.get_detected_media") {
              return {
                ok: true,
                isMajor: false,
                candidates: [
                  { url: "https://cdn.riyardigital.com/deep-sea/master.m3u8", kind: "manifest", label: "[HLS/DASH] master.m3u8", referer: "https://www.riyardigital.com/deep-sea-pass/healing" },
                ],
                best: { url: "https://cdn.riyardigital.com/deep-sea/master.m3u8", kind: "manifest", referer: "https://www.riyardigital.com/deep-sea-pass/healing" },
                referer: "https://www.riyardigital.com/deep-sea-pass/healing",
                page_url: "https://www.riyardigital.com/deep-sea-pass/healing",
                user_agent: "Mozilla/5.0 PopupTest/131.0",
              };
            }
            if (msg.type === "tab.probe_thumbnails") {
              return { ok: true, thumbnails: [{ url: "https://www.riyardigital.com/assets/poster_hd.jpg" }] };
            }
            if (msg.type === "tab.unlock_context_menu") {
              return { ok: true, message: "unlocked" };
            }
            if (msg.type === "bridge.status") {
              return { ok: true, connected: true, ui_language: "zh-TW", active_lives: [], queued_count: 0 };
            }
            return { ok: true, message: "ok" };
          },
          onMessage: { addListener() {} },
        },
        storage: {
          local: {
            async get(defaults) { return Object.assign({}, defaults || {}); },
            async set() {},
          },
          onChanged: { addListener() {} },
        },
      },
      fetch: async () => ({ ok: false }),
      URL,
      console,
      Date,
      Math,
      Number,
      String,
      Object,
      Array,
      Set,
      Promise,
      setTimeout,
      clearTimeout,
      setInterval: () => 1,
      clearInterval() {},
    };
    popCtx.globalThis = popCtx;
    vm.runInNewContext(i18nSrc2, popCtx, { filename: "i18n.js" });
    vm.runInNewContext(popupSrc, popCtx, { filename: "popup.js" });
    await new Promise((r) => setTimeout(r, 40));

    // 留空直接下載影片應使用偵測到的內嵌串流並帶 referer / user_agent
    await popCtx.sendCurrent("download_video");
    const vidCall = sentToBg.find((m) => m.type === "bridge.send_url" && m.payload.action === "download_video");
    assert.ok(vidCall, "Popup must send download_video via shared embedded media resolver");
    assert.strictEqual(vidCall.payload.url, "https://cdn.riyardigital.com/deep-sea/master.m3u8");
    assert.strictEqual(vidCall.payload.referer, "https://www.riyardigital.com/deep-sea-pass/healing");
    assert.strictEqual(vidCall.payload.user_agent, "Mozilla/5.0 PopupTest/131.0");

    // 留空點擊「下載影片封面」應附帶探測到的 thumbnail_url 與 referer
    await popCtx.sendCurrent("download_thumbnail");
    const thumbCall = sentToBg.find((m) => m.type === "bridge.send_url" && m.payload.action === "download_thumbnail");
    assert.ok(thumbCall, "Popup must send download_thumbnail");
    assert.strictEqual(thumbCall.payload.thumbnail_url, "https://www.riyardigital.com/assets/poster_hd.jpg");
    assert.strictEqual(thumbCall.payload.referer, "https://www.riyardigital.com/deep-sea-pass/healing");

    // 點擊解除本頁右鍵鎖
    await popCtx.unlockCurrentPageRightClick();
    assert.ok(sentToBg.some((m) => m.type === "tab.unlock_context_menu" && m.payload.tabId === 88));
  }

  // --- 任務二 & 任務四：四語右鍵子選單移除 VTPulse 前綴 + Twitch 穿透開台紅框抓頭像 + Popup 一鍵抓頭像 ---
  {
    const i18nSrc3 = fs.readFileSync(path.join(__dirname, "..", "browser_extension", "i18n.js"), "utf8");
    const i18nCtx = {};
    i18nCtx.globalThis = i18nCtx;
    vm.runInNewContext(i18nSrc3, i18nCtx, { filename: "i18n.js" });
    const menuKeys = ["menu_load_stream", "menu_download_video", "menu_download_thumbnail", "menu_download_media"];
    for (const lang of ["zh-TW", "en", "ja", "ko"]) {
      for (const mk of menuKeys) {
        const val = String(i18nCtx.VTPulseI18n.MESSAGES[lang][mk] || "");
        assert.ok(val.length > 0, `missing ${mk} in ${lang}`);
        assert.ok(!/^VT(?:S)?pulse\s*[:：]/i.test(val), `${lang}.${mk} must not have VTPulse prefix: ${val}`);
      }
    }

    // 驗證 Twitch 開台紅框遮罩穿透：contextmenu 點在遮罩 div，透過 parent/elementsFromPoint 找到底層 profile_image
    const twAvatarUrl = "https://static-cdn.jtvnw.net/jtv_user_pictures/demo123-profile_image-70x70.png";
    const docListeners = {};
    const msgListeners = [];
    const avatarImg = {
      tagName: "IMG",
      src: twAvatarUrl,
      currentSrc: twAvatarUrl,
      clientWidth: 64,
      clientHeight: 64,
      naturalWidth: 70,
      naturalHeight: 70,
    };
    const liveRingOverlay = {
      tagName: "DIV",
      parentElement: {
        tagName: "A",
        href: "https://www.twitch.tv/pekora_demo",
        getAttribute: (k) => (k === "href" ? "/pekora_demo" : ""),
        querySelectorAll: (sel) => (sel.includes("jtv_user_pictures") ? [avatarImg] : []),
        parentElement: null,
      },
      querySelectorAll: () => [],
    };
    const twCtx = {
      chrome: {
        runtime: {
          id: "test-tw-ext",
          onMessage: { addListener(fn) { msgListeners.push(fn); } },
          sendMessage() { return Promise.resolve({ ok: true }); },
        },
        storage: {
          local: { async get(d) { return Object.assign({}, d || {}); }, async set() {} },
          onChanged: { addListener() {} },
        },
      },
      document: {
        title: "pekora_demo - Twitch",
        documentElement: new FakeElement("html"),
        addEventListener(type, fn) { docListeners[type] = fn; },
        createElement: (tag) => new FakeElement(tag),
        querySelectorAll: (sel) => (sel.includes("jtv_user_pictures") ? [avatarImg] : []),
        querySelector: () => null,
        elementsFromPoint: () => [liveRingOverlay, avatarImg],
      },
      window: { VTPulseI18n: { setLang() {}, t: (k) => k } },
      location: { href: "https://www.twitch.tv/pekora_demo", hostname: "www.twitch.tv", pathname: "/pekora_demo" },
      URL,
      Date,
      Math,
      Number,
      String,
      Object,
      Array,
      Set,
      Promise,
      console,
      setTimeout: () => 1,
      clearTimeout() {},
      setInterval: () => 1,
      clearInterval() {},
      getComputedStyle: () => ({ display: "block" }),
    };
    vm.runInNewContext(contentSource, twCtx, { filename: "content.js" });
    docListeners.contextmenu({ target: liveRingOverlay, clientX: 50, clientY: 50 });
    let ctxAvatarResp = null;
    for (const fn of msgListeners) {
      fn({ type: "GET_TWITCH_CONTEXT_AVATAR" }, {}, (r) => { ctxAvatarResp = r; });
    }
    assert.ok(ctxAvatarResp && ctxAvatarResp.ok, "Must penetrate Twitch live ring overlay to find avatar");
    assert.strictEqual(ctxAvatarResp.avatarUrl, twAvatarUrl);
    assert.strictEqual(ctxAvatarResp.channel, "pekora_demo");

    let chAvatarResp = null;
    for (const fn of msgListeners) {
      fn({ type: "GET_TWITCH_CHANNEL_AVATAR" }, {}, (r) => { chAvatarResp = r; });
    }
    assert.ok(chAvatarResp && chAvatarResp.ok, "Must detect Twitch channel avatar for Popup");
    assert.strictEqual(chAvatarResp.avatarUrl, twAvatarUrl);

    // 驗證 Popup 在 Twitch 頻道頁留空點擊「直接下載圖片／GIF」時抓取頭像送交橋接
    const popupSrc2 = fs.readFileSync(path.join(__dirname, "..", "browser_extension", "popup.js"), "utf8");
    const twSent = [];
    const twEls = new Map();
    const getTwEl = (id) => {
      if (!twEls.has(id)) {
        const el = new FakeElement(id.includes("Input") ? "INPUT" : "DIV");
        el.id = id;
        twEls.set(id, el);
      }
      return twEls.get(id);
    };
    const twPopCtx = {
      document: { getElementById: getTwEl, createElement: (tag) => new FakeElement(tag), addEventListener() {}, body: new FakeElement("BODY") },
      window: {},
      navigator: { userAgent: "Mozilla/5.0 TwitchPopupTest" },
      chrome: {
        tabs: {
          async query() { return [{ id: 91, url: "https://www.twitch.tv/pekora_demo", title: "pekora_demo - Twitch" }]; },
          async sendMessage() { return { ok: false }; },
        },
        scripting: { async executeScript() { return []; } },
        runtime: {
          getURL: (p) => `chrome-extension://test/${p}`,
          async sendMessage(msg) {
            twSent.push(msg);
            if (msg.type === "tab.get_twitch_channel_avatar") {
              return { ok: true, avatarUrl: twAvatarUrl, channel: "pekora_demo" };
            }
            if (msg.type === "bridge.status") {
              return { ok: true, connected: true, ui_language: "zh-TW", active_lives: [], queued_count: 0 };
            }
            return { ok: true, message: "ok" };
          },
          onMessage: { addListener() {} },
        },
        storage: { local: { async get(d) { return Object.assign({}, d || {}); }, async set() {} }, onChanged: { addListener() {} } },
      },
      fetch: async () => ({ ok: false }),
      URL, Date, Math, Number, String, Object, Array, Set, Promise, console, setTimeout, clearTimeout, setInterval: () => 1, clearInterval() {},
    };
    twPopCtx.globalThis = twPopCtx;
    vm.runInNewContext(i18nSrc3, twPopCtx, { filename: "i18n.js" });
    vm.runInNewContext(popupSrc2, twPopCtx, { filename: "popup.js" });
    await new Promise((r) => setTimeout(r, 40));
    await twPopCtx.sendCurrent("download_media");
    const mediaSend = twSent.find((m) => m.type === "bridge.send_url" && m.payload.action === "download_media");
    assert.ok(mediaSend, "Popup on Twitch channel must send download_media");
    assert.strictEqual(mediaSend.payload.url, twAvatarUrl);
    assert.strictEqual(mediaSend.payload.custom_filename, "twitch_pekora_demo_avatar");
  }

  // --- Twitch 通用紫色 Logo 過濾 + 排除左側追隨欄 side-nav 其他主播頭像 ---
  {
    const purpleLogo = "https://static-cdn.jtvnw.net/ttv-static-metadata/twitch_logo_share.png";
    const cdnBrandLogo = "https://static.twitchcdn.net/assets/twitch_logo_share.png";
    const realLivePreview = "https://static-cdn.jtvnw.net/previews-ttv/live_user_daoyiti-1920x1080.jpg";

    const twBgSource = fs.readFileSync(path.join(__dirname, "..", "browser_extension", "background.js"), "utf8");
    const twI18nSource = fs.readFileSync(path.join(__dirname, "..", "browser_extension", "i18n.js"), "utf8");
    const twBgCtx = {
      chrome: {
        runtime: {
          onInstalled: { addListener() {} },
          onStartup: { addListener() {} },
          onMessage: { addListener() {} },
          getURL: (p) => `chrome-extension://test/${p}`,
        },
        contextMenus: { removeAll(cb) { if (cb) cb(); }, create() {}, onClicked: { addListener() {} } },
        storage: { local: { async get(d) { return Object.assign({}, d || {}); }, async set() {} } },
        tabs: { onActivated: { addListener() {} }, onRemoved: { addListener() {} }, onUpdated: { addListener() {} }, query: async () => [], sendMessage: async () => ({}) },
        webRequest: { onBeforeRequest: { addListener() {} }, onHeadersReceived: { addListener() {} } },
        scripting: { executeScript: async () => [] },
      },
      navigator: { userAgent: "Mozilla/5.0 TestChrome/131.0" },
      importScripts() {},
      fetch: async () => ({ ok: false }),
      URL, Map, Set, Date, Math, Number, String, Object, Array, Promise, console, setTimeout, clearTimeout,
    };
    twBgCtx.globalThis = twBgCtx;
    vm.runInNewContext(twI18nSource, twBgCtx, { filename: "i18n.js" });
    vm.runInNewContext(twBgSource, twBgCtx, { filename: "background.js" });

    // 1. probeThumbnailInFrame 必須排除 Twitch 通用紫色 Logo
    const twThumbDomCtx = {
      URL,
      location: { href: "https://www.twitch.tv/daoyiti" },
      document: {
        querySelectorAll(sel) {
          if (sel === 'meta[property="og:image"]') {
            return [{ getAttribute: (k) => (k === "content" ? purpleLogo : "") }];
          }
          if (sel === 'meta[name="twitter:image"]') {
            return [{ getAttribute: (k) => (k === "content" ? cdnBrandLogo : "") }];
          }
          return [];
        },
      },
    };
    const twProbed = vm.runInNewContext(`(${twBgCtx.probeThumbnailInFrame.toString()})("${purpleLogo}", "")`, twThumbDomCtx);
    assert.strictEqual(twProbed.length, 0, "Twitch generic purple logo must be excluded from probeThumbnailInFrame");

    // 2. resolveThumbnailContextTarget 亦須過濾紫色 Logo，只保留真實封面
    const twResolvedThumb = twBgCtx.resolveThumbnailContextTarget(
      {
        menuItemId: "clipper-download-thumbnail",
        pageUrl: "https://www.twitch.tv/daoyiti",
        mediaType: "image",
        srcUrl: purpleLogo,
      },
      { id: 92, url: "https://www.twitch.tv/daoyiti", title: "稻乙緹 - Twitch" },
      {
        domThumbnails: [
          { url: purpleLogo, score: 99, frameUrl: "https://www.twitch.tv/daoyiti" },
          { url: realLivePreview, score: 80, frameUrl: "https://www.twitch.tv/daoyiti" },
        ],
      }
    );
    assert.strictEqual(twResolvedThumb.ok, true);
    assert.strictEqual(twResolvedThumb.thumbnail_url, realLivePreview);

    const twResolvedLogoOnly = twBgCtx.resolveThumbnailContextTarget(
      {
        menuItemId: "clipper-download-thumbnail",
        pageUrl: "https://www.twitch.tv/daoyiti",
        mediaType: "image",
        srcUrl: purpleLogo,
      },
      { id: 93, url: "https://www.twitch.tv/daoyiti", title: "稻乙緹 - Twitch" },
      { domThumbnails: [{ url: purpleLogo, score: 99, frameUrl: "https://www.twitch.tv/daoyiti" }] }
    );
    assert.strictEqual(twResolvedLogoOnly.ok, true);
    assert.strictEqual(twResolvedLogoOnly.thumbnail_url, "", "Generic purple logo must not be selected as thumbnail_url");

    // 3. content.js GET_TWITCH_CHANNEL_AVATAR：排除左側追隨欄 side-nav 較大頭像，鎖定主區塊目前頻道頭像
    const otherSideNavAvatar = "https://static-cdn.jtvnw.net/jtv_user_pictures/other999-profile_image-300x300.png";
    const mainChannelAvatar = "https://static-cdn.jtvnw.net/jtv_user_pictures/daoyiti123-profile_image-70x70.png";
    const sideNavContainer = {
      tagName: "DIV",
      className: "side-nav side-nav--expanded",
      id: "side-nav",
      getAttribute: (k) => (k === "data-a-target" ? "side-nav-bar" : ""),
      parentElement: null,
    };
    const sideNavImg = {
      tagName: "IMG",
      src: otherSideNavAvatar,
      currentSrc: otherSideNavAvatar,
      clientWidth: 200,
      clientHeight: 200,
      naturalWidth: 300,
      naturalHeight: 300,
      parentElement: {
        tagName: "A",
        href: "https://www.twitch.tv/other_streamer",
        getAttribute: (k) => (k === "href" ? "/other_streamer" : ""),
        parentElement: sideNavContainer,
      },
    };
    const mainChannelContainer = {
      tagName: "MAIN",
      className: "channel-root__info channel-info-content",
      getAttribute: () => "",
      parentElement: null,
    };
    const mainChannelImg = {
      tagName: "IMG",
      src: mainChannelAvatar,
      currentSrc: mainChannelAvatar,
      clientWidth: 64,
      clientHeight: 64,
      naturalWidth: 70,
      naturalHeight: 70,
      parentElement: {
        tagName: "A",
        href: "https://www.twitch.tv/daoyiti",
        getAttribute: (k) => (k === "href" ? "/daoyiti" : ""),
        parentElement: mainChannelContainer,
      },
    };

    const runChannelAvatarCheck = (imgsList) => {
      const listeners = [];
      const ctx = {
        chrome: {
          runtime: {
            id: "test-tw-sidenav",
            onMessage: { addListener(fn) { listeners.push(fn); } },
            sendMessage() { return Promise.resolve({ ok: true }); },
          },
          storage: {
            local: { async get(d) { return Object.assign({}, d || {}); }, async set() {} },
            onChanged: { addListener() {} },
          },
        },
        document: {
          title: "稻乙緹 - Twitch",
          documentElement: new FakeElement("html"),
          addEventListener() {},
          createElement: (tag) => new FakeElement(tag),
          querySelectorAll: (sel) => (sel.includes("jtv_user_pictures") ? imgsList : []),
          querySelector: (sel) => (
            sel === 'meta[property="og:image"]'
              ? { getAttribute: (k) => (k === "content" ? purpleLogo : "") }
              : null
          ),
        },
        window: { VTPulseI18n: { setLang() {}, t: (k) => k } },
        location: { href: "https://www.twitch.tv/daoyiti", hostname: "www.twitch.tv", pathname: "/daoyiti" },
        URL, Date, Math, Number, String, Object, Array, Set, Promise, console,
        setTimeout: () => 1, clearTimeout() {}, setInterval: () => 1, clearInterval() {},
        getComputedStyle: () => ({ display: "block" }),
      };
      vm.runInNewContext(contentSource, ctx, { filename: "content.js" });
      let resp = null;
      for (const fn of listeners) {
        fn({ type: "GET_TWITCH_CHANNEL_AVATAR" }, {}, (r) => { resp = r; });
      }
      return resp;
    };

    const mainPick = runChannelAvatarCheck([sideNavImg, mainChannelImg]);
    assert.ok(mainPick && mainPick.ok, "Must pick main channel avatar while excluding side-nav");
    assert.strictEqual(mainPick.avatarUrl, mainChannelAvatar);
    assert.strictEqual(mainPick.channel, "daoyiti");

    // 僅有 side-nav 其他主播頭像＋紫色 Logo og:image 時，絕不可誤抓兩者任一
    const sideNavOnlyPick = runChannelAvatarCheck([sideNavImg]);
    assert.strictEqual(sideNavOnlyPick.ok, false, "Must not fall back to side-nav avatar or generic purple logo");
    assert.strictEqual(sideNavOnlyPick.avatarUrl, "");
  }

  {
    const source = fs.readFileSync(path.join(__dirname, "..", "browser_extension", "i18n.js"), "utf8");
    const menu = [...source.matchAll(/menu_download_thumbnail:\s*"([^"]+)"/g)];
    const buttons = [...source.matchAll(/btn_download_thumbnail:\s*"([^"]+)"/g)];
    const directMenu = [...source.matchAll(/menu_download_video:\s*"([^"]+)"/g)];
    const directButtons = [...source.matchAll(/btn_download_direct:\s*"([^"]+)"/g)];
    const mediaTitles = [...source.matchAll(/card_detected_media:\s*"([^"]+)"/g)];
    assert.strictEqual(menu.length, 4);
    assert.strictEqual(buttons.length, 4);
    assert.strictEqual(directMenu.length, 4);
    assert.strictEqual(directButtons.length, 4);
    assert.strictEqual(mediaTitles.length, 4);
    for (const match of mediaTitles) {
      assert.ok(match[1].startsWith("📡 "), "Detected media titles should use the antenna icon");
    }
    for (const match of [...menu, ...buttons]) {
      assert.ok(match[1].startsWith("⬇️ "), "Thumbnail labels should use the download icon");
      assert.ok(!/VTPulse:|VTSpulse:/.test(match[1]));
    }
    for (const match of [...directMenu, ...directButtons]) {
      assert.ok(match[1].startsWith("🎞️ "), "Direct video labels should use the film icon");
    }
    for (const lang of ["zh_TW", "en", "ja", "ko"]) {
      const messages = JSON.parse(fs.readFileSync(path.join(__dirname, "..", "browser_extension", "_locales", lang, "messages.json"), "utf8"));
      assert.ok(messages.menu_download_video.message.startsWith("🎞️ "));
      assert.ok(messages.menu_download_thumbnail.message.startsWith("⬇️ "));
      assert.strictEqual(messages.menu_download_screenshot, undefined, `menu_download_screenshot should be removed in ${lang}`);
      assert.ok(messages.card_detected_media.message.startsWith("📡 "));
      assert.ok(!/VTPulse:|VTSpulse:/.test(messages.menu_download_video.message + messages.menu_download_thumbnail.message));
    }
    const bgSrc = fs.readFileSync(path.join(__dirname, "..", "browser_extension", "background.js"), "utf8");
    const i18nSrc = fs.readFileSync(path.join(__dirname, "..", "browser_extension", "i18n.js"), "utf8");
    assert.strictEqual(bgSrc.indexOf("clipper-download-screenshot"), -1, "background.js should not register clipper-download-screenshot");
    assert.strictEqual(bgSrc.indexOf("download_screenshot"), -1, "background.js should not dispatch download_screenshot");
    assert.strictEqual(i18nSrc.indexOf("menu_download_screenshot"), -1, "i18n.js should not contain menu_download_screenshot");
  }
  {
    const popupHtml = fs.readFileSync(path.join(__dirname, "..", "browser_extension", "popup.html"), "utf8");
    const popupJs = fs.readFileSync(path.join(__dirname, "..", "browser_extension", "popup.js"), "utf8");
    const activeTasksIdx = popupHtml.indexOf('id="activeTasksCard"');
    const rangeTitleIdx = popupHtml.indexOf('id="cardRangeTitle"');
    assert.ok(activeTasksIdx > -1, "popup.html should contain activeTasksCard");
    assert.ok(rangeTitleIdx > -1, "popup.html should contain cardRangeTitle");
    assert.ok(activeTasksIdx < rangeTitleIdx, "activeTasksCard should appear above IN/OUT range card");
    assert.strictEqual(popupHtml.indexOf("refreshDetectedMediaBtn"), -1, "popup.html should not contain refreshDetectedMediaBtn");
    assert.strictEqual(popupJs.indexOf("refreshDetectedMediaBtn"), -1, "popup.js should not reference refreshDetectedMediaBtn");
    assert.strictEqual(popupHtml.indexOf("resetUrlBtn"), -1, "popup.html should not contain resetUrlBtn");
    assert.strictEqual(popupJs.indexOf("resetUrlBtn"), -1, "popup.js should not reference resetUrlBtn");
  }
  process.stdout.write("browser extension offline regression tests: passed\n");
}

run().catch((error) => {
  process.stderr.write(`${error.stack || error}\n`);
  process.exitCode = 1;
});
