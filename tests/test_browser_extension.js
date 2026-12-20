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

  process.stdout.write("browser extension offline regression tests: 20 passed\n");
}

run().catch((error) => {
  process.stderr.write(`${error.stack || error}\n`);
  process.exitCode = 1;
});
