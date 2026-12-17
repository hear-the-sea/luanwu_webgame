const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");

const source = fs.readFileSync(path.join(__dirname, "../landing-page.js"), "utf8");

async function runUpdate({ deadline, revision, updated }) {
  let replaced = false;
  let removed = false;
  let requests = 0;
  const row = {
    dataset: { seasonDeadline: deadline, seasonHomeEvent: "42", seasonRevision: revision },
    isConnected: true,
    contains: () => false,
    querySelector: () => null,
    replaceWith: () => { replaced = true; },
    remove: () => { removed = true; },
    parentElement: { querySelector: () => ({}) },
  };
  const document = {
    visibilityState: "visible", cookie: "", activeElement: null,
    querySelector: () => null,
    querySelectorAll: (selector) => selector === "[data-season-home-event]" ? [row] : [],
  };
  const window = {
    GameHttp: require("../game_http.js"),
    localStorage: { getItem: () => null }, location: { href: "https://example.test/" },
    setInterval: () => 1, setTimeout: () => 1, clearTimeout: () => {},
  };
  const context = {
    document, window, console, AbortController, Date,
    DOMParser: class { parseFromString() { return { querySelector: () => updated }; } },
    fetch: async () => { requests += 1; return { ok: true, redirected: false, text: async () => "" }; },
  };
  vm.runInNewContext(source, context);
  await new Promise((resolve) => setImmediate(resolve));
  return { requests, replaced, removed };
}

test("due season rows update when the server advances them", async () => {
  const result = await runUpdate({ deadline: "2020-01-01T00:00:00Z", revision: "old", updated: { dataset: { seasonRevision: "new" } } });
  assert.deepEqual(result, { requests: 1, replaced: true, removed: false });
});

test("a completed season row disappears and future rows do not poll", async () => {
  assert.deepEqual(await runUpdate({ deadline: "2020-01-01T00:00:00Z", revision: "old", updated: null }), { requests: 1, replaced: false, removed: true });
  assert.deepEqual(await runUpdate({ deadline: "2999-01-01T00:00:00Z", revision: "old", updated: null }), { requests: 0, replaced: false, removed: false });
});

test("an unchanged waiting row is left in place", async () => {
  const result = await runUpdate({ deadline: "2020-01-01T00:00:00Z", revision: "same", updated: { dataset: { seasonRevision: "same" } } });
  assert.deepEqual(result, { requests: 1, replaced: false, removed: false });
});

test("resource node home recall button posts confirm_flee payload and reloads on success", async () => {
  let clickHandler = null;
  let fetchArgs = null;
  let reloaded = false;
  const button = {
    dataset: {
      rnHomeAction: "recall",
      actionUrl: "/manor/api/map/resource-nodes/occupations/7/recall/",
      confirmFlee: "1",
      keepPercent: "80",
      inFlightGuests: "1",
    },
    disabled: false,
    textContent: "弃点撤军",
    addEventListener(type, fn) {
      if (type === "click") clickHandler = fn;
    },
  };
  const document = {
    visibilityState: "visible",
    cookie: "csrftoken=test-csrf",
    activeElement: null,
    querySelector: () => null,
    querySelectorAll: (selector) => (selector === "[data-rn-home-action]" ? [button] : []),
  };
  const window = {
    GameHttp: require("../game_http.js"),
    localStorage: { getItem: () => null },
    location: { href: "https://example.test/", reload: () => { reloaded = true; } },
    gameConfirm: async (msg) => {
      assert.match(msg, /弃点撤军/);
      assert.match(msg, /在途的增援部队/);
      return true;
    },
    setInterval: () => 1,
    setTimeout: () => 1,
    clearTimeout: () => {},
  };
  const context = {
    document,
    window,
    console,
    AbortController,
    Date,
    fetch: async (url, init) => {
      fetchArgs = { url, init };
      return { ok: true, redirected: false, json: async () => ({ success: true }) };
    },
  };
  vm.runInNewContext(source, context);
  assert.equal(typeof clickHandler, "function");
  await clickHandler();
  assert.equal(fetchArgs.url, "/manor/api/map/resource-nodes/occupations/7/recall/");
  assert.equal(fetchArgs.init.method, "POST");
  assert.deepEqual(JSON.parse(fetchArgs.init.body), { confirm_flee: true });
  assert.equal(reloaded, true);
});

test("resource node home action reloads page after 400 conflict error to refresh stale state", async () => {
  let clickHandler = null;
  let reloaded = false;
  let shownError = null;
  const button = {
    dataset: {
      rnHomeAction: "recall",
      actionUrl: "/manor/api/map/resource-nodes/occupations/8/recall/",
      confirmFlee: "0",
      keepPercent: "80",
      inFlightGuests: "0",
    },
    disabled: false,
    textContent: "召回",
    addEventListener(type, fn) {
      if (type === "click") clickHandler = fn;
    },
  };
  const document = {
    visibilityState: "visible",
    cookie: "csrftoken=test-csrf",
    activeElement: null,
    querySelector: () => null,
    querySelectorAll: (selector) => (selector === "[data-rn-home-action]" ? [button] : []),
  };
  const window = {
    GameHttp: require("../game_http.js"),
    localStorage: { getItem: () => null },
    location: { href: "https://example.test/", reload: () => { reloaded = true; } },
    gameConfirm: async () => true,
    gameDialog: {
      error: async (msg) => { shownError = msg; },
    },
    setInterval: () => 1,
    setTimeout: () => 1,
    clearTimeout: () => {},
  };
  const context = {
    document,
    window,
    console,
    AbortController,
    Date,
    fetch: async () => ({
      ok: false,
      status: 400,
      redirected: false,
      json: async () => ({ success: false, error: "当前有敌军正在赶来抢夺，请确认弃点撤军" }),
    }),
  };
  vm.runInNewContext(source, context);
  assert.equal(typeof clickHandler, "function");
  await clickHandler();
  assert.match(shownError || "", /敌军正在赶来抢夺/);
  assert.equal(reloaded, true);
});

test("landing-page.js flee confirmation reads data-robbery-percent instead of hardcoding 70%", async () => {
  const source = fs.readFileSync(path.resolve(__dirname, "..", "landing-page.js"), "utf8");
  let clickHandler = null;
  let capturedPrompt = "";
  const button = {
    dataset: {
      rnHomeAction: "recall",
      actionUrl: "/manor/api/map/resource-nodes/occupations/9/recall/",
      confirmFlee: "1",
      keepPercent: "80",
      robberyPercent: "65",
      inFlightGuests: "0",
    },
    disabled: false,
    textContent: "弃点撤军",
    addEventListener(type, fn) {
      if (type === "click") clickHandler = fn;
    },
  };
  const document = {
    visibilityState: "visible",
    cookie: "csrftoken=test-csrf",
    activeElement: null,
    querySelector: () => null,
    querySelectorAll: (selector) => (selector === "[data-rn-home-action]" ? [button] : []),
  };
  const window = {
    GameHttp: require("../game_http.js"),
    localStorage: { getItem: () => null },
    location: { href: "https://example.test/", reload: () => {} },
    gameConfirm: async (msg) => {
      capturedPrompt = msg;
      return false;
    },
    setInterval: () => 1,
    setTimeout: () => 1,
    clearTimeout: () => {},
  };
  vm.runInNewContext(source, { document, window, console, AbortController, Date, fetch: async () => ({}) });
  assert.equal(typeof clickHandler, "function");
  await clickHandler();
  assert.match(capturedPrompt, /遗落 65% 未归队收益/);
});
