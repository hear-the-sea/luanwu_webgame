const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const reconnectPolicyApi = require("../websocket_reconnect.js");

function createNotificationsHarness() {
  const toastContainer = {
    children: [],
    appendChild(child) {
      this.children.push(child);
      return child;
    },
  };
  const docListeners = new Map();
  const sidebarLink = { dataset: { unread: "3" }, textContent: "消息 (3)" };
  const topBadge = { className: "nav-badge", textContent: "3", style: { display: "" } };
  const topLink = {
    dataset: { unread: "3" },
    appendChild() {},
    querySelector(sel) {
      return sel === ".nav-badge" ? topBadge : null;
    },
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
        add(v) {
          classes.add(v);
          el.className = Array.from(classes).join(" ");
        },
        contains(v) {
          return classes.has(v);
        },
      },
      appendChild(c) {
        el.children.push(c);
        return c;
      },
      remove() {
        const idx = toastContainer.children.indexOf(el);
        if (idx >= 0) toastContainer.children.splice(idx, 1);
      },
      setAttribute(k, v) {
        attrs.set(k, String(v));
      },
      getAttribute(k) {
        return attrs.get(k) ?? null;
      },
      addEventListener(type, fn) {
        listeners.set(type, fn);
      },
      dispatchEvent(ev) {
        listeners.get(ev.type)?.(ev);
      },
    };
    return el;
  }

  let socketInstance = null;
  class FakeWS {
    static CONNECTING = 0;
    static OPEN = 1;
    static CLOSED = 3;

    constructor() {
      this.readyState = 1;
      socketInstance = this;
    }

    close() {}
  }

  const assignedUrls = [];
  const context = {
    URL,
    document: {
      body: createEl("body"),
      getElementById(id) {
        if (id === "toast-container") return toastContainer;
        if (id === "nav-messages-link") return sidebarLink;
        if (id === "nav-messages-link-top") return topLink;
        return null;
      },
      createElement: createEl,
      addEventListener(type, fn) {
        docListeners.set(type, fn);
        if (type === "DOMContentLoaded") fn();
      },
    },
    window: {
      addEventListener() {},
      location: {
        protocol: "https:",
        host: "example.test",
        pathname: "/",
        assign(url) {
          assignedUrls.push(url);
        },
      },
      setTimeout() {
        return 1;
      },
      clearTimeout() {},
      WebSocket: FakeWS,
      WebSocketReconnectPolicy: reconnectPolicyApi,
    },
    WebSocket: FakeWS,
    setTimeout() {
      return 1;
    },
    clearTimeout() {},
  };
  context.window.window = context.window;
  context.window.document = context.document;
  vm.createContext(context);
  vm.runInContext(fs.readFileSync(path.resolve(__dirname, "..", "notifications.js"), "utf8"), context);

  return {
    assignedUrls,
    docListeners,
    sidebarLink,
    socket: socketInstance,
    toastContainer,
    topBadge,
    topLink,
  };
}

test("sanitizeToastUrl rejects backslash, protocol-relative, control chars, and cross-origin URLs", () => {
  const blockedUrls = [
    "/\\evil.com",
    "/\\evil.com/phish",
    "\\\\evil.com",
    "\\evil.com",
    "//evil.com",
    "//example.test/manor/",
    "/\t/evil.com",
    "/manor/\r\nSet-Cookie:a=b",
    "/manor/\u0000evil",
    "javascript:alert(1)",
    "data:text/html,<script>alert(1)</script>",
    "https://evil.com/manor/",
    "http://example.test/manor/",
  ];

  for (const rawUrl of blockedUrls) {
    const harness = createNotificationsHarness();
    harness.socket.onmessage({
      data: JSON.stringify({ kind: "system", title: "测试", url: rawUrl }),
    });
    const toast = harness.toastContainer.children[0];
    assert.equal(toast.getAttribute("data-toast-url"), null, `expected blocked URL: ${JSON.stringify(rawUrl)}`);
    assert.equal(toast.classList.contains("is-clickable"), false);
  }
});

test("sanitizeToastUrl allows safe relative and same-origin http/https URLs", () => {
  const cases = [
    { input: "/manor/", expected: "/manor/" },
    { input: "/manor/messages/?category=battle#top", expected: "/manor/messages/?category=battle#top" },
    { input: "https://example.test/trade/?tab=shop", expected: "/trade/?tab=shop" },
    { input: "  /guilds/  ", expected: "/guilds/" },
  ];

  for (const { input, expected } of cases) {
    const harness = createNotificationsHarness();
    harness.socket.onmessage({
      data: JSON.stringify({ kind: "system", title: "安全跳转", url: input }),
    });
    const toast = harness.toastContainer.children[0];
    assert.equal(toast.getAttribute("data-toast-url"), expected);
    toast.dispatchEvent({ type: "click", target: { closest: () => null } });
    assert.deepEqual(harness.assignedUrls, [expected]);
  }
});

test("notifications keeps internal unread count in sync on messages:unread-count-sync", () => {
  const harness = createNotificationsHarness();
  harness.docListeners.get("messages:unread-count-sync")({ detail: { count: 1 } });
  assert.equal(harness.sidebarLink.textContent, "消息 (1)");
  assert.equal(harness.topBadge.textContent, "1");

  harness.socket.onmessage({ data: JSON.stringify({ kind: "system", title: "新消息" }) });
  assert.equal(harness.sidebarLink.textContent, "消息 (2)");
  assert.equal(harness.topBadge.textContent, "2");
});
