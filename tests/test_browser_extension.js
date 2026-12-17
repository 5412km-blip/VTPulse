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

function makeEnvironment(url, videoTime, seed, live, bridgeConnected) {
  const storage = Object.assign({}, seed || {});
  const video = { currentTime: videoTime, duration: 1000, paused: false, ended: false, clientWidth: 800, clientHeight: 450 };
  const documentListeners = {};
  const sentMessages = [];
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
      lastError: null,
      onMessage: { addListener() {} },
      sendMessage(message, callback) {
        sentMessages.push(message);
        const response = message.type === "bridge.add_marker" && bridgeConnected === false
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

  return { storage, video, document, html, location, sentMessages, translations, keydown, settle };
}

async function run() {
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

  process.stdout.write("browser extension offline regression tests: 8 passed\n");
}

run().catch((error) => {
  process.stderr.write(`${error.stack || error}\n`);
  process.exitCode = 1;
});
