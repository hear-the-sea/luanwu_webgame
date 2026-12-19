const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");

const source = fs.readFileSync(path.join(__dirname, "../landing-page.js"), "utf8");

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
    textContent: "召回",
    addEventListener(type, fn) {
      if (type === "click") clickHandler = fn;
    },
  };
  const document = {
    cookie: "csrftoken=test-csrf",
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
  };
  const context = {
    document,
    window,
    console,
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
    cookie: "csrftoken=test-csrf",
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
  };
  const context = {
    document,
    window,
    console,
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
    textContent: "召回",
    addEventListener(type, fn) {
      if (type === "click") clickHandler = fn;
    },
  };
  const document = {
    cookie: "csrftoken=test-csrf",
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
  };
  vm.runInNewContext(source, { document, window, console, fetch: async () => ({}) });
  assert.equal(typeof clickHandler, "function");
  await clickHandler();
  assert.match(capturedPrompt, /遗落 65% 未归队收益/);
});

test("landing-page.js caps events list height to the first three rows and toggles scrolling", () => {
  const makeClassList = () => {
    const set = new Set();
    return {
      add: (name) => set.add(name),
      remove: (name) => set.delete(name),
      contains: (name) => set.has(name),
    };
  };
  const runWithRows = (heights) => {
    const tbody = {
      style: { maxHeight: "", overflowY: "" },
      classList: makeClassList(),
      querySelectorAll: (selector) =>
        selector === "tr"
          ? heights.map((height) => ({
              parentElement: tbody,
              offsetHeight: height,
              getBoundingClientRect: () => ({ height }),
            }))
          : [],
    };
    const document = {
      cookie: "",
      querySelector: (selector) => (selector === ".landing-dashboard .events-table tbody" ? tbody : null),
      querySelectorAll: () => [],
    };
    const window = {
      localStorage: { getItem: () => null },
      location: { href: "https://example.test/", reload: () => {} },
    };
    vm.runInNewContext(source, { document, window, console });
    return tbody;
  };

  const scrollable = runWithRows([55, 72.4, 58, 60]);
  assert.equal(scrollable.style.maxHeight, "186px");
  assert.equal(scrollable.style.overflowY, "scroll");
  assert.equal(scrollable.classList.contains("is-scrollable"), true);

  const compact = runWithRows([55, 60, 55]);
  assert.equal(compact.style.maxHeight, "none");
  assert.equal(compact.style.overflowY, "visible");
  assert.equal(compact.classList.contains("is-scrollable"), false);
});
