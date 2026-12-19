const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const chatCore = require("../chat_widget_core.js");
const reconnectPolicyApi = require("../websocket_reconnect.js");

function flushAsyncWork() {
  return new Promise((resolve) => setImmediate(resolve));
}

test("chat_widget_core safely decodes legacy HTML entities in a single pass without double-decoding", () => {
  assert.equal(
    chatCore.unescapeLegacyHtmlEntities("&lt;b&gt;hi&lt;/b&gt; &amp; &quot;ok&quot; &#x27;x&#39;"),
    "<b>hi</b> & \"ok\" 'x'",
  );
  assert.equal(chatCore.unescapeLegacyHtmlEntities("&amp;lt;b&amp;gt;"), "&lt;b&gt;");
  const msg = chatCore.normalizeIncomingMessage(
    { type: "message", id: 1, sender: { id: 2, name: "甲" }, text: "&lt;script&gt;alert(1)&lt;/script&gt;", ts: 100 },
    3,
  );
  assert.equal(msg.text, "<script>alert(1)</script>");
});

test("chat_widget does not auto-focus on restore, supports pin toggle, and updates trumpet count", () => {
  const docListeners = new Map();
  const winListeners = new Map();
  const storage = new Map([["chat:world:open", "1"]]);
  const rafQueue = [];
  let focusCalls = 0;
  let capturedConnectionConfig = null;
  let widgetContainsTarget = false;

  function makeEl(id, extra = {}) {
    const classes = new Set();
    const attrs = new Map();
    const elListeners = new Map();
    return {
      id,
      dataset: {},
      value: "",
      title: "",
      textContent: "",
      disabled: false,
      hidden: false,
      scrollTop: 0,
      scrollHeight: 100,
      classList: {
        toggle(name, force) {
          const next = force === undefined ? !classes.has(name) : Boolean(force);
          if (next) classes.add(name); else classes.delete(name);
          return next;
        },
        add(name) { classes.add(name); },
        remove(name) { classes.delete(name); },
        contains(name) { return classes.has(name); },
      },
      setAttribute(k, v) { attrs.set(k, String(v)); },
      getAttribute(k) { return attrs.get(k) ?? null; },
      addEventListener(type, fn) { elListeners.set(type, fn); },
      dispatch(type, event) { elListeners.get(type)?.(event || {}); },
      focus() { focusCalls += 1; },
      contains() { return widgetContainsTarget; },
      querySelector() { return elements.get("chat-header"); },
      ...extra,
    };
  }

  const elements = new Map();
  for (const id of [
    "chat-widget", "chat-fab", "chat-fab-badge", "chat-panel", "chat-status",
    "chat-messages", "chat-input", "chat-send", "chat-close", "chat-clear",
    "chat-pin", "chat-trumpet-bar", "chat-trumpet-count", "chat-header",
  ]) {
    elements.set(id, makeEl(id));
  }
  elements.get("chat-widget").dataset.trumpetCount = "3";

  const context = {
    document: {
      visibilityState: "visible",
      getElementById(id) { return elements.get(id) || null; },
      addEventListener(type, fn) { docListeners.set(type, fn); },
    },
    localStorage: {
      getItem(k) { return storage.has(k) ? storage.get(k) : null; },
      setItem(k, v) { storage.set(k, String(v)); },
    },
    requestAnimationFrame(fn) { rafQueue.push(fn); },
    setInterval() { return 1; },
    clearInterval() {},
    window: {
      WebSocket() {},
      location: { protocol: "https:", host: "example.test" },
      addEventListener(type, fn) { winListeners.set(type, fn); },
      WorldChatWidgetCore: {
        buildWebSocketUrl() { return "wss://example.test/ws/chat/world/"; },
        normalizeOutgoingText(v) { return String(v || "").trim(); },
      },
      WorldChatWidgetRenderer: {
        createRenderer() {
          return { pruneOldMessages() {}, clearMessages() {}, appendSystem() {} };
        },
      },
      WorldChatWidgetLayout: {
        createLayoutController() {
          return { loadWidgetPos() {}, layoutPanel() {}, handlePointerDown() {}, shouldSuppressClick() { return false; } };
        },
      },
      WorldChatWidgetConnection: {
        createConnectionController(cfg) {
          capturedConnectionConfig = cfg;
          return { connect() {}, suspend() {}, resume() {}, wake() {}, sendText() { return true; } };
        },
      },
    },
  };

  vm.runInNewContext(fs.readFileSync(path.resolve(__dirname, "..", "chat_widget.js"), "utf8"), context);
  while (rafQueue.length) rafQueue.shift()();
  assert.equal(elements.get("chat-panel").classList.contains("is-open"), true);
  assert.equal(focusCalls, 0);

  // Pin window -> clicking outside does not close.
  elements.get("chat-pin").dispatch("click");
  assert.equal(elements.get("chat-pin").getAttribute("aria-pressed"), "true");
  docListeners.get("mousedown")({ target: {} });
  assert.equal(elements.get("chat-panel").classList.contains("is-open"), true);

  // Unpin -> clicking outside closes.
  elements.get("chat-pin").dispatch("click");
  assert.equal(elements.get("chat-pin").getAttribute("aria-pressed"), "false");
  docListeners.get("mousedown")({ target: {} });
  assert.equal(elements.get("chat-panel").classList.contains("is-open"), false);

  // Clicking FAB opens and focuses input.
  elements.get("chat-fab").dispatch("click");
  while (rafQueue.length) rafQueue.shift()();
  assert.equal(elements.get("chat-panel").classList.contains("is-open"), true);
  assert.equal(focusCalls, 1);

  // Trumpet count updates on send_ack and no_trumpet.
  capturedConnectionConfig.onSendAck({ created: true, trumpet_count: 2 });
  assert.equal(elements.get("chat-trumpet-count").textContent, "2");
  capturedConnectionConfig.onNoTrumpet({ code: "no_trumpet" });
  assert.equal(elements.get("chat-trumpet-count").textContent, "0");
  assert.equal(elements.get("chat-trumpet-bar").classList.contains("is-empty"), true);
});

test("dashboard pauses reload while an input element is focused", async () => {
  const timeoutHandles = [];
  let reloadCalls = 0;
  const activeInput = { tagName: "INPUT", disabled: false };
  const attrs = new Map([
    ["data-countdown", new Date(Date.now() - 2000).toISOString()],
    ["data-refresh", "1"],
    ["data-refresh-url", "/runtime/refresh/"],
    ["data-refresh-method", "post"],
  ]);
  const countdownEl = {
    nodeType: 1,
    isConnected: true,
    textContent: "计算中",
    classList: { add() {}, remove() {}, contains() { return false; } },
    getAttribute(n) { return attrs.get(n) ?? null; },
    hasAttribute(n) { return attrs.has(n); },
    setAttribute(n, v) { attrs.set(n, String(v)); },
    removeAttribute(n) { attrs.delete(n); },
    closest() { return null; },
    querySelectorAll() { return []; },
  };
  const pageShell = { querySelectorAll(s) { return s === "[data-countdown]" ? [countdownEl] : []; } };
  const doc = {
    readyState: "complete",
    visibilityState: "visible",
    activeElement: activeInput,
    body: { contains(el) { return el === countdownEl; } },
    querySelector(s) {
      if (s === "#page-shell") return pageShell;
      if (s === 'meta[name="csrf-token"]') return { getAttribute: () => "tok" };
      return null;
    },
    querySelectorAll(s) { return s === "[data-countdown]" ? [countdownEl] : []; },
    addEventListener() {},
  };
  const win = {
    AbortController,
    location: { pathname: "/", reload() { reloadCalls += 1; }, assign() {} },
    sessionStorage: { getItem() { return null; }, setItem() {} },
    setInterval() { return 1; },
    setTimeout(callback, delay) {
      const h = { callback, delay, cleared: false, fired: false };
      timeoutHandles.push(h);
      return h;
    },
    clearTimeout(h) { h.cleared = true; },
  };
  win.window = win;
  win.document = doc;
  win.GameHttp = require("../game_http.js");
  const ctx = {
    console: { error() {} },
    document: doc,
    window: win,
    Node: { ELEMENT_NODE: 1 },
    MutationObserver: class { observe() {} },
    fetch: async () => ({ ok: true, json: async () => ({ success: true, refreshed: 1 }) }),
    setInterval: win.setInterval,
  };
  vm.createContext(ctx);
  vm.runInContext(fs.readFileSync(path.resolve(__dirname, "..", "dashboard.js"), "utf8"), ctx);
  await flushAsyncWork();

  const reloadTimer = timeoutHandles.find((h) => !h.cleared && !h.fired);
  reloadTimer.fired = true;
  reloadTimer.callback();
  assert.equal(reloadCalls, 0);

  doc.activeElement = { tagName: "BODY" };
  const retryTimer = timeoutHandles.find((h) => !h.cleared && !h.fired);
  retryTimer.fired = true;
  retryTimer.callback();
  assert.equal(reloadCalls, 1);
});

test("notifications limit visible toasts to 3 and navigate safely on toast click", () => {
  const assignedUrls = [];
  const toastContainer = {
    children: [],
    appendChild(child) { this.children.push(child); return child; },
  };
  function createEl(tagName) {
    const listeners = new Map();
    const classes = new Set();
    const attrs = new Map();
    const el = {
      tagName,
      className: "",
      textContent: "",
      children: [],
      dataset: {},
      style: {},
      classList: {
        add(v) { classes.add(v); el.className = Array.from(classes).join(" "); },
        contains(v) { return classes.has(v); },
      },
      appendChild(c) { el.children.push(c); return c; },
      remove() {
        const idx = toastContainer.children.indexOf(el);
        if (idx >= 0) toastContainer.children.splice(idx, 1);
      },
      setAttribute(k, v) { attrs.set(k, String(v)); },
      getAttribute(k) { return attrs.get(k) ?? null; },
      addEventListener(type, fn) { listeners.set(type, fn); },
      dispatchEvent(ev) { listeners.get(ev.type)?.(ev); },
      querySelector(sel) {
        const cls = sel.startsWith(".") ? sel.slice(1) : sel;
        return el.children.find((c) => c.className.split(" ").includes(cls)) || null;
      },
    };
    return el;
  }

  let socketInstance = null;
  class FakeWS {
    static CONNECTING = 0;
    static OPEN = 1;
    static CLOSED = 3;
    constructor() { this.readyState = 1; socketInstance = this; }
    close() {}
  }

  const context = {
    URL,
    document: {
      body: createEl("body"),
      getElementById(id) { return id === "toast-container" ? toastContainer : null; },
      createElement: createEl,
      addEventListener(type, fn) { if (type === "DOMContentLoaded") fn(); },
    },
    window: {
      addEventListener() {},
      location: {
        protocol: "https:",
        host: "example.test",
        pathname: "/",
        assign(u) { assignedUrls.push(u); },
      },
      setTimeout() { return 1; },
      clearTimeout() {},
      WebSocket: FakeWS,
      WebSocketReconnectPolicy: reconnectPolicyApi,
    },
    WebSocket: FakeWS,
    setTimeout() { return 1; },
    clearTimeout() {},
  };
  context.window.window = context.window;
  context.window.document = context.document;
  vm.createContext(context);
  vm.runInContext(fs.readFileSync(path.resolve(__dirname, "..", "notifications.js"), "utf8"), context);

  socketInstance.onmessage({ data: JSON.stringify({ kind: "system", title: "第1条", url: "/manor/" }) });
  socketInstance.onmessage({ data: JSON.stringify({ kind: "system", title: "第2条", url: "javascript:alert(1)" }) });
  socketInstance.onmessage({ data: JSON.stringify({ kind: "battle", title: "第3条", data: { battle_report_id: 99 } }) });
  socketInstance.onmessage({ data: JSON.stringify({ kind: "auction_won", title: "第4条" }) });

  assert.equal(toastContainer.children.length, 3);
  assert.equal(toastContainer.children[0].getAttribute("data-toast-url"), null);
  assert.equal(toastContainer.children[1].getAttribute("data-toast-url"), "/battle/report/99/");
  assert.equal(toastContainer.children[2].getAttribute("data-toast-url"), "/trade/");

  toastContainer.children[1].dispatchEvent({ type: "click", target: { closest() { return null; } } });
  assert.deepEqual(assignedUrls, ["/battle/report/99/"]);
});

test("messages-page select-all toggles checkboxes and AJAX claim replaces button in place", async () => {
  const listeners = new Map();
  const fetchCalls = [];
  const cb1 = { checked: false, dataset: {}, addEventListener(t, fn) { listeners.set(`cb1:${t}`, fn); } };
  const cb2 = { checked: false, dataset: {}, addEventListener(t, fn) { listeners.set(`cb2:${t}`, fn); } };
  const selectAll = {
    checked: false,
    indeterminate: false,
    dataset: {},
    addEventListener(t, fn) { listeners.set(`all:${t}`, fn); },
  };
  let replacedNode = null;
  const parentChildren = [];
  const claimBtn = {
    dataset: { claimUrl: "/manor/messages/7/claim/" },
    textContent: "领取",
    disabled: false,
    parentElement: { appendChild(el) { parentChildren.push(el); } },
    addEventListener(t, fn) { listeners.set(`claim:${t}`, fn); },
    replaceWith(node) { replacedNode = node; },
  };
  const unreadCount = { dataset: { unread: "3" }, textContent: "3" };
  const doc = {
    addEventListener(t, fn) { listeners.set(t, fn); },
    createElement(tag) { return { tag, className: "", textContent: "", parentElement: claimBtn.parentElement }; },
    querySelector(s) {
      if (s === ".dashboard") return {};
      if (s === "input[name='csrfmiddlewaretoken']") return { value: "tok" };
      return null;
    },
    querySelectorAll(s) {
      if (s === ".msg-select-checkbox") return [cb1, cb2];
      if (s === ".js-claim-attachment") return [claimBtn];
      return [];
    },
    getElementById(id) {
      if (id === "message-form") return { dataset: { markReadUrl: "/manor/messages/mark/" } };
      if (id === "msg-select-all") return selectAll;
      if (id === "unread-count") return unreadCount;
      return null;
    },
  };
  const context = {
    window: { addEventListener() {}, location: {} },
    document: doc,
    fetch(url, options) {
      fetchCalls.push({ url, options });
      return Promise.resolve({
        ok: true,
        json: async () => ({ success: true, summary: "银两×100", unread_count: 2 }),
      });
    },
    console,
  };
  vm.runInNewContext(fs.readFileSync(path.resolve(__dirname, "..", "messages-page.js"), "utf8"), context);
  listeners.get("DOMContentLoaded")();

  selectAll.checked = true;
  listeners.get("all:change")();
  assert.equal(cb1.checked, true);
  assert.equal(cb2.checked, true);

  cb1.checked = false;
  listeners.get("cb1:change")();
  assert.equal(selectAll.checked, false);
  assert.equal(selectAll.indeterminate, true);

  await listeners.get("claim:click")();
  assert.equal(fetchCalls.length, 1);
  assert.equal(fetchCalls[0].url, "/manor/messages/7/claim/");
  assert.equal(fetchCalls[0].options.headers.Accept, "application/json");
  assert.equal(replacedNode.textContent, "已领");
  assert.equal(unreadCount.textContent, "2");
  assert.equal(parentChildren[0].textContent, "已领：银两×100");
});

test("chat_widget guards zero trumpet, retains draft until send_ack, and restores on errors", () => {
  const docListeners = new Map();
  const winListeners = new Map();
  const storage = new Map();
  const sentTexts = [];
  const systemMessages = [];
  const timers = new Map();
  let nextTimerId = 1;
  let capturedConnectionConfig = null;

  function makeEl(id) {
    const classes = new Set();
    const attrs = new Map();
    const elListeners = new Map();
    return {
      id,
      dataset: {},
      value: "",
      title: "",
      textContent: "",
      disabled: false,
      hidden: false,
      scrollTop: 0,
      scrollHeight: 100,
      classList: {
        toggle(name, force) {
          const next = force === undefined ? !classes.has(name) : Boolean(force);
          if (next) classes.add(name); else classes.delete(name);
          return next;
        },
        add(name) { classes.add(name); },
        remove(name) { classes.delete(name); },
        contains(name) { return classes.has(name); },
      },
      setAttribute(k, v) { attrs.set(k, String(v)); },
      getAttribute(k) { return attrs.get(k) ?? null; },
      addEventListener(type, fn) { elListeners.set(type, fn); },
      dispatch(type, event) { elListeners.get(type)?.(event || {}); },
      focus() {},
      contains() { return false; },
      querySelector() { return elements.get("chat-header"); },
    };
  }

  const elements = new Map();
  for (const id of [
    "chat-widget", "chat-fab", "chat-fab-badge", "chat-panel", "chat-status",
    "chat-messages", "chat-input", "chat-send", "chat-close", "chat-clear",
    "chat-pin", "chat-trumpet-bar", "chat-trumpet-count", "chat-header",
  ]) {
    elements.set(id, makeEl(id));
  }
  elements.get("chat-widget").dataset.trumpetCount = "0";

  const context = {
    document: {
      visibilityState: "visible",
      getElementById(id) { return elements.get(id) || null; },
      addEventListener(type, fn) { docListeners.set(type, fn); },
    },
    localStorage: {
      getItem(k) { return storage.has(k) ? storage.get(k) : null; },
      setItem(k, v) { storage.set(k, String(v)); },
    },
    requestAnimationFrame(fn) { fn(); },
    setTimeout(fn, delay) {
      const id = nextTimerId++;
      timers.set(id, { fn, delay });
      return id;
    },
    clearTimeout(id) { timers.delete(id); },
    setInterval() { return 1; },
    clearInterval() {},
    window: {
      WebSocket() {},
      location: { protocol: "https:", host: "example.test" },
      addEventListener(type, fn) { winListeners.set(type, fn); },
      WorldChatWidgetCore: {
        buildWebSocketUrl() { return "wss://example.test/ws/chat/world/"; },
        normalizeOutgoingText(v) { return String(v || "").trim(); },
      },
      WorldChatWidgetRenderer: {
        createRenderer() {
          return {
            pruneOldMessages() {},
            clearMessages() {},
            appendSystem(msg, opts) { systemMessages.push({ msg, opts }); },
            handlePayload(payload) {
              if (payload && payload.type === "error") {
                systemMessages.push({ msg: payload.message || payload.code, opts: { kind: "error" } });
              }
            },
          };
        },
      },
      WorldChatWidgetLayout: {
        createLayoutController() {
          return { loadWidgetPos() {}, layoutPanel() {}, handlePointerDown() {}, shouldSuppressClick() { return false; } };
        },
      },
      WorldChatWidgetConnection: {
        createConnectionController(cfg) {
          capturedConnectionConfig = cfg;
          return {
            connect() {},
            suspend() {},
            resume() {},
            wake() {},
            sendText(text) {
              sentTexts.push(text);
              return true;
            },
          };
        },
      },
    },
  };

  vm.runInNewContext(fs.readFileSync(path.resolve(__dirname, "..", "chat_widget.js"), "utf8"), context);
  const inputEl = elements.get("chat-input");
  const sendBtn = elements.get("chat-send");

  // No trumpet: warns without sending or clearing input.
  inputEl.value = "测试消息";
  inputEl.dispatch("input");
  sendBtn.dispatch("click");
  assert.equal(sentTexts.length, 0);
  assert.equal(inputEl.value, "测试消息");
  assert.match(systemMessages[0].msg, /小喇叭不足/);

  // Sync trumpet count > 0 and send: keeps draft until send_ack, blocks duplicates.
  docListeners.get("chat:trumpet-count-sync")({ detail: { count: 2 } });
  sendBtn.dispatch("click");
  sendBtn.dispatch("click");
  assert.deepEqual(sentTexts, ["测试消息"]);
  assert.equal(inputEl.value, "测试消息");
  assert.equal(sendBtn.disabled, true);

  // rate_limited keeps draft and unlocks sending.
  capturedConnectionConfig.renderer.handlePayload({ type: "error", code: "rate_limited", message: "发送过快" });
  assert.equal(inputEl.value, "测试消息");
  assert.equal(sendBtn.disabled, false);

  // chat_unavailable restores draft even if input was cleared externally.
  sendBtn.dispatch("click");
  inputEl.value = "";
  capturedConnectionConfig.renderer.handlePayload({ type: "error", code: "chat_unavailable", message: "暂不可用" });
  assert.equal(inputEl.value, "测试消息");
  assert.equal(sendBtn.disabled, false);

  // no_trumpet restores draft and zeroes trumpet count.
  sendBtn.dispatch("click");
  inputEl.value = "";
  capturedConnectionConfig.onNoTrumpet({ code: "no_trumpet" });
  assert.equal(inputEl.value, "测试消息");
  assert.equal(elements.get("chat-trumpet-count").textContent, "0");
  assert.equal(sendBtn.disabled, false);

  // Normal send_ack clears matching draft and disables send.
  docListeners.get("chat:trumpet-count-sync")({ detail: { count: 1 } });
  sendBtn.dispatch("click");
  assert.equal(timers.size, 1);
  capturedConnectionConfig.onSendAck({ created: true, trumpet_count: 0 });
  assert.equal(timers.size, 0);
  assert.equal(inputEl.value, "");
  assert.equal(sendBtn.disabled, true);
  assert.equal(elements.get("chat-trumpet-count").textContent, "0");

  // Silent drop timeout unlocks send, keeps draft, and notifies user.
  docListeners.get("chat:trumpet-count-sync")({ detail: { count: 1 } });
  inputEl.value = "超时消息";
  inputEl.dispatch("input");
  sendBtn.dispatch("click");
  assert.equal(sendBtn.disabled, true);
  assert.equal(timers.size, 1);
  const [timeoutEntry] = Array.from(timers.values());
  assert.equal(timeoutEntry.delay, 15000);
  timers.clear();
  timeoutEntry.fn();
  assert.equal(inputEl.value, "超时消息");
  assert.equal(sendBtn.disabled, false);
  assert.match(systemMessages.at(-1).msg, /发送超时未收到确认/);
});

test("messages-page syncs nav badges, reuses GameHttp CSRF, and avoids fallback POST on redirect/non-JSON", async () => {
  const listeners = new Map();
  const dispatched = [];
  const assignedUrls = [];
  const appendedForms = [];
  const fetchCalls = [];
  const makeClaimBtn = (url) => {
    const parentChildren = [];
    const btn = {
      dataset: { claimUrl: url },
      textContent: "领取",
      disabled: false,
      parentElement: { appendChild(el) { parentChildren.push(el); } },
      _children: parentChildren,
      addEventListener(t, fn) { listeners.set(`claim:${url}:${t}`, fn); },
      replaceWith() {},
    };
    return btn;
  };
  const okBtn = makeClaimBtn("/manor/messages/1/claim/");
  const redirectBtn = makeClaimBtn("/manor/messages/2/claim/");
  const htmlBtn = makeClaimBtn("/manor/messages/3/claim/");
  const crossOriginRedirectBtn = makeClaimBtn("/manor/messages/4/claim/");
  const unreadCount = { dataset: { unread: "1" }, textContent: "1" };
  const sidebarLink = { dataset: { unread: "1" }, textContent: "消息 (1)" };
  const topBadge = { className: "nav-badge", textContent: "1", style: { display: "" } };
  const topLink = {
    dataset: { unread: "1" },
    querySelector(s) { return s === ".nav-badge" ? topBadge : null; },
    appendChild() {},
  };
  const doc = {
    addEventListener(t, fn) { listeners.set(t, fn); },
    dispatchEvent(ev) { dispatched.push(ev); },
    createElement(tag) {
      if (tag === "form") {
        const form = { children: [], appendChild(c) { this.children.push(c); }, submit() { appendedForms.push(this); } };
        return form;
      }
      return { tag, className: "", textContent: "", style: {} };
    },
    body: { appendChild() {} },
    querySelector(s) {
      if (s === ".dashboard") return {};
      if (s === 'meta[name="csrf-token"]') return { getAttribute: () => "meta-csrf" };
      return null;
    },
    querySelectorAll(s) {
      if (s === ".js-claim-attachment") return [okBtn, redirectBtn, htmlBtn, crossOriginRedirectBtn];
      return [];
    },
    getElementById(id) {
      if (id === "message-form") return { dataset: { markReadUrl: "/manor/messages/mark/" } };
      if (id === "unread-count") return unreadCount;
      if (id === "nav-messages-link") return sidebarLink;
      if (id === "nav-messages-link-top") return topLink;
      return null;
    },
  };
  const context = {
    URL,
    CustomEvent: class FakeCustomEvent {
      constructor(type, init) {
        this.type = type;
        this.detail = init?.detail;
      }
    },
    window: {
      GameHttp: require("../game_http.js"),
      addEventListener() {},
      location: { origin: "https://example.test", assign(url) { assignedUrls.push(url); } },
    },
    document: doc,
    fetch(url, options) {
      fetchCalls.push({ url, options });
      if (url.includes("/1/")) {
        return Promise.resolve({
          ok: true,
          redirected: false,
          headers: { get: () => "application/json" },
          json: async () => ({ success: true, summary: "银两×10", unread_count: 0 }),
        });
      }
      if (url.includes("/2/")) {
        return Promise.resolve({
          ok: true,
          redirected: true,
          url: "https://example.test/accounts/login/?next=/manor/messages/",
          headers: { get: () => "text/html" },
          json: async () => { throw new Error("not json"); },
        });
      }
      if (url.includes("/4/")) {
        return Promise.resolve({
          ok: true,
          redirected: true,
          url: "https://evil.example/accounts/login/",
          headers: { get: () => "text/html" },
          json: async () => { throw new Error("not json"); },
        });
      }
      return Promise.resolve({
        ok: true,
        redirected: false,
        headers: { get: () => "text/html; charset=utf-8" },
        json: async () => { throw new Error("not json"); },
      });
    },
    console,
  };
  vm.runInNewContext(fs.readFileSync(path.resolve(__dirname, "..", "messages-page.js"), "utf8"), context);
  listeners.get("DOMContentLoaded")();

  await listeners.get("claim:/manor/messages/1/claim/:click")();
  assert.equal(fetchCalls[0].options.headers["X-CSRFToken"], "meta-csrf");
  assert.equal(unreadCount.textContent, "0");
  assert.equal(sidebarLink.textContent, "消息");
  assert.equal(sidebarLink.dataset.unread, "0");
  assert.equal(topLink.dataset.unread, "0");
  assert.equal(topBadge.style.display, "none");
  assert.equal(dispatched[0].type, "messages:unread-count-sync");
  assert.equal(dispatched[0].detail.count, 0);

  await listeners.get("claim:/manor/messages/2/claim/:click")();
  assert.deepEqual(assignedUrls, ["https://example.test/accounts/login/?next=/manor/messages/"]);
  assert.equal(appendedForms.length, 0);

  await listeners.get("claim:/manor/messages/3/claim/:click")();
  assert.equal(appendedForms.length, 0);
  assert.equal(htmlBtn.disabled, false);
  assert.equal(htmlBtn.textContent, "领取");
  assert.match(htmlBtn._children[0].textContent, /响应格式异常/);

  await listeners.get("claim:/manor/messages/4/claim/:click")();
  assert.deepEqual(assignedUrls, ["https://example.test/accounts/login/?next=/manor/messages/"]);
  assert.equal(appendedForms.length, 0);
  assert.equal(crossOriginRedirectBtn.disabled, false);
  assert.equal(crossOriginRedirectBtn.textContent, "领取");
  assert.match(crossOriginRedirectBtn._children[0].textContent, /登录状态已失效/);
});

test("production-cancel restores dataset flags and button state on bfcache pageshow", async () => {
  const docListeners = new Map();
  const winListeners = new Map();
  const cancelBtn = { disabled: false };
  const alreadyDisabledBtn = { disabled: true };
  const form = {
    dataset: {},
    querySelectorAll: () => [cancelBtn, alreadyDisabledBtn],
    submit() {},
  };
  const context = {
    document: {
      addEventListener(type, fn) { docListeners.set(type, fn); },
      querySelectorAll(sel) { return sel === ".js-production-cancel-form" ? [form] : []; },
    },
    window: {
      addEventListener(type, fn) { winListeners.set(type, fn); },
      gameDialog: { danger: async () => true },
    },
    console,
  };
  vm.runInNewContext(fs.readFileSync(path.resolve(__dirname, "..", "production-cancel.js"), "utf8"), context);
  await docListeners.get("submit")({
    target: { closest: (sel) => (sel === ".js-production-cancel-form" ? form : null) },
    submitter: cancelBtn,
    preventDefault() {},
  });
  assert.equal(form.dataset.actionPending, "1");
  assert.equal(form.dataset.confirmed, "true");
  assert.equal(cancelBtn.disabled, true);
  assert.equal(alreadyDisabledBtn.disabled, true);

  winListeners.get("pageshow")({ persisted: true });
  assert.equal(form.dataset.actionPending, undefined);
  assert.equal(form.dataset.confirmed, undefined);
  assert.equal(cancelBtn.disabled, false);
  assert.equal(alreadyDisabledBtn.disabled, true);
});
