const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

function createFakeResponse(body, { status = 200, type = "basic", contentType = "image/webp", redirected = false } = {}) {
  return {
    body,
    status,
    ok: status >= 200 && status < 300,
    type,
    redirected,
    headers: {
      get(key) {
        return key.toLowerCase() === "content-type" ? contentType : null;
      },
    },
    clone() {
      return createFakeResponse(body, { status, type, contentType, redirected });
    },
  };
}

test("sw.js evicts stale media image on 404 and handles cache-first network failure", async () => {
  const scriptPath = path.resolve(__dirname, "..", "sw.js");
  const scriptSource = fs.readFileSync(scriptPath, "utf8");
  const listeners = new Map();
  const buckets = new Map();
  let mode = "ok";

  const caches = {
    async open(name) {
      if (!buckets.has(name)) buckets.set(name, new Map());
      const store = buckets.get(name);
      return {
        async match(req) {
          return store.get(req.url) || undefined;
        },
        async put(req, res) {
          store.set(req.url, res);
        },
        async keys() {
          return Array.from(store.keys()).map((url) => ({ url }));
        },
        async delete(req) {
          return store.delete(req.url);
        },
      };
    },
    async keys() {
      return Array.from(buckets.keys());
    },
    async delete(name) {
      return buckets.delete(name);
    },
  };

  const context = {
    self: {
      location: { origin: "https://luanwu.top" },
      addEventListener(type, fn) {
        listeners.set(type, fn);
      },
      skipWaiting: async () => {},
      clients: { claim: async () => {} },
    },
    URL,
    caches,
    Response: class Response {
      constructor(body, init) {
        this.body = body;
        this.status = (init && init.status) || 200;
        this.ok = this.status >= 200 && this.status < 300;
      }
    },
    fetch: async () => {
      if (mode === "404") return createFakeResponse("missing", { status: 404 });
      if (mode === "throw") throw new Error("offline");
      return createFakeResponse("img-v1", { status: 200 });
    },
  };
  vm.createContext(context);
  vm.runInContext(scriptSource, context, { filename: scriptPath });

  async function dispatch(request) {
    let responsePromise = null;
    const waits = [];
    listeners.get("fetch")({
      request,
      respondWith(p) {
        responsePromise = p;
      },
      waitUntil(p) {
        waits.push(p);
      },
    });
    const res = await responsePromise;
    await Promise.all(waits);
    return res;
  }

  const mediaReq = { method: "GET", url: "https://luanwu.top/media/items/deleted.webp", destination: "image" };
  assert.equal((await dispatch(mediaReq)).body, "img-v1");
  assert.equal(buckets.get("webgame-img-media-v2").has(mediaReq.url), true);

  mode = "404";
  await dispatch(mediaReq);
  assert.equal(buckets.get("webgame-img-media-v2").has(mediaReq.url), false);

  mode = "throw";
  const staticReq = {
    method: "GET",
    url: "https://luanwu.top/static/images/buildings/offline.abcdef012345.webp",
    destination: "image",
  };
  const failed = await dispatch(staticReq);
  assert.equal(failed.status, 504);
});

test("dialog.js sets prompt input value via DOM property and cleanly unbinds touch listeners", () => {
  const scriptPath = path.resolve(__dirname, "..", "dialog.js");
  const scriptSource = fs.readFileSync(scriptPath, "utf8");
  const docListeners = new Map();
  const createdElements = [];

  function makeEl(tag) {
    const el = {
      tagName: tag.toUpperCase(),
      className: "",
      textContent: "",
      value: "",
      children: [],
      style: {},
      dataset: {},
      classList: {
        add() {},
        remove() {},
      },
      setAttribute() {},
      appendChild(child) {
        child.parentNode = el;
        el.children.push(child);
        return child;
      },
      removeChild(child) {
        el.children = el.children.filter((c) => c !== child);
      },
      querySelector(sel) {
        if (sel === ".game-dialog-header") return el.children[0] || null;
        return null;
      },
      addEventListener() {},
      getBoundingClientRect() {
        return { left: 0, top: 0, width: 100, height: 100 };
      },
    };
    createdElements.push(el);
    return el;
  }

  const context = {
    document: {
      body: makeEl("body"),
      createElement: makeEl,
      addEventListener(type, fn) {
        if (!docListeners.has(type)) docListeners.set(type, new Set());
        docListeners.get(type).add(fn);
      },
      removeEventListener(type, fn) {
        if (docListeners.has(type)) docListeners.get(type).delete(fn);
      },
    },
    window: { innerWidth: 800, innerHeight: 600 },
    setTimeout,
    clearTimeout,
    requestAnimationFrame: (fn) => fn(),
  };
  vm.createContext(context);
  vm.runInContext(scriptSource, context, { filename: scriptPath });

  const dialog = context.window.gameDialog;
  const payload = '" autofocus onfocus="alert(1)';
  dialog._createDialogElement({
    title: "测试",
    message: "请输入",
    showInput: true,
    inputValue: payload,
    buttons: [],
  });

  const inputEl = createdElements.find((el) => el.tagName === "INPUT");
  assert.ok(inputEl);
  assert.equal(inputEl.value, payload);

  dialog._onTouchStart({
    target: { closest: () => null },
    touches: [{ clientX: 10, clientY: 10 }],
    preventDefault() {},
  });
  assert.equal(docListeners.get("touchmove").size, 1);
  assert.equal(docListeners.get("touchend").size, 1);

  dialog._onTouchEnd();
  assert.equal(docListeners.get("touchmove").size, 0);
  assert.equal(docListeners.get("touchend").size, 0);
});

test("dialog.js resolves pending close promise and clears drag class when replaced by new dialog", async () => {
  const scriptPath = path.resolve(__dirname, "..", "dialog.js");
  const scriptSource = fs.readFileSync(scriptPath, "utf8");
  const bodyClasses = new Set();

  function makeEl(tag) {
    const classes = tag === "body" ? bodyClasses : new Set();
    const el = {
      tagName: tag.toUpperCase(),
      className: "",
      textContent: "",
      value: "",
      children: [],
      style: {},
      dataset: {},
      classList: {
        add(name) {
          classes.add(name);
        },
        remove(name) {
          classes.delete(name);
        },
      },
      setAttribute() {},
      appendChild(child) {
        child.parentNode = el;
        el.children.push(child);
        return child;
      },
      removeChild(child) {
        el.children = el.children.filter((c) => c !== child);
      },
      querySelector(sel) {
        if (sel === ".game-dialog-header") return el.children[0] || null;
        if (sel === ".game-dialog-close") return { addEventListener() {} };
        return null;
      },
      querySelectorAll() {
        return [];
      },
      addEventListener() {},
      focus() {},
      select() {},
      getBoundingClientRect() {
        return { left: 0, top: 0, width: 100, height: 100 };
      },
    };
    return el;
  }

  const context = {
    document: {
      body: makeEl("body"),
      createElement: makeEl,
      addEventListener() {},
      removeEventListener() {},
    },
    window: { innerWidth: 800, innerHeight: 600 },
    setTimeout,
    clearTimeout,
    requestAnimationFrame: (fn) => fn(),
  };
  vm.createContext(context);
  vm.runInContext(scriptSource, context, { filename: scriptPath });

  const dialog = context.window.gameDialog;
  // 1) Closing dialog A then immediately opening dialog B must still resolve A with true (not hang)
  const firstPromise = dialog.confirm("First?");
  dialog._close(true);
  const secondPromise = dialog.prompt("Second?");
  assert.equal(await firstPromise, true);

  // 2) Replacing an actively dragged prompt dialog clears body drag class and resolves prompt with null
  dialog._onMouseDown({
    target: { closest: () => null },
    clientX: 10,
    clientY: 10,
    preventDefault() {},
  });
  assert.equal(bodyClasses.has("game-dialog-dragging"), true);
  const thirdPromise = dialog.alert("Third");
  assert.equal(await secondPromise, null);
  assert.equal(bodyClasses.has("game-dialog-dragging"), false);

  dialog._close(true);
  dialog._finalizePendingClose();
  assert.equal(await thirdPromise, true);
});

test("landing-page.js does not start season polling interval when no season rows exist", () => {
  const scriptPath = path.resolve(__dirname, "..", "landing-page.js");
  const scriptSource = fs.readFileSync(scriptPath, "utf8");
  const listeners = new Map();
  let intervalStarts = 0;
  let intervalClears = 0;
  let hasSeasonRows = false;

  const context = {
    document: {
      visibilityState: "visible",
      cookie: "",
      activeElement: null,
      querySelector: () => null,
      querySelectorAll: (selector) => {
        if (selector === "[data-season-home-event]" && hasSeasonRows) {
          return [{ dataset: { seasonDeadline: "2999-01-01T00:00:00Z", seasonHomeEvent: "1" } }];
        }
        return [];
      },
      addEventListener(type, fn) {
        listeners.set(type, fn);
      },
    },
    window: {
      innerWidth: 1200,
      localStorage: { getItem: () => null },
      location: { href: "https://luanwu.top/trade/" },
      setInterval: () => {
        intervalStarts += 1;
        return intervalStarts;
      },
      clearInterval: () => {
        intervalClears += 1;
      },
      setTimeout: () => 1,
      clearTimeout: () => {},
    },
    console,
    AbortController,
    Date,
    DOMParser: class {
      parseFromString() {
        return { querySelector: () => null };
      }
    },
    fetch: async () => ({ ok: true, redirected: false, text: async () => "" }),
  };
  vm.createContext(context);
  vm.runInContext(scriptSource, context, { filename: scriptPath });
  assert.equal(intervalStarts, 0);

  // Partial nav to a page with season rows starts one interval; navigating away clears it and does not restart
  hasSeasonRows = true;
  listeners.get("partial-nav:loaded")();
  assert.equal(intervalStarts, 1);

  listeners.get("partial-nav:started")();
  assert.equal(intervalClears, 1);

  hasSeasonRows = false;
  listeners.get("partial-nav:loaded")();
  assert.equal(intervalStarts, 1);
});

test("dialog.js preempted confirm resolves null and ignores drag during closing fadeout", async () => {
  const scriptPath = path.resolve(__dirname, "..", "dialog.js");
  const scriptSource = fs.readFileSync(scriptPath, "utf8");
  const bodyClasses = new Set();

  function makeEl(tag) {
    const classes = tag === "body" ? bodyClasses : new Set();
    const el = {
      tagName: tag.toUpperCase(),
      className: "",
      textContent: "",
      value: "",
      children: [],
      style: {},
      dataset: {},
      classList: {
        add(name) { classes.add(name); },
        remove(name) { classes.delete(name); },
      },
      setAttribute() {},
      appendChild(child) {
        child.parentNode = el;
        el.children.push(child);
        return child;
      },
      removeChild(child) {
        el.children = el.children.filter((c) => c !== child);
      },
      querySelector(sel) {
        if (sel === ".game-dialog-header") return el.children[0] || null;
        if (sel === ".game-dialog-close") return { addEventListener() {} };
        return null;
      },
      querySelectorAll() { return []; },
      addEventListener() {},
      focus() {},
      select() {},
      getBoundingClientRect() { return { left: 0, top: 0, width: 100, height: 100 }; },
    };
    return el;
  }

  const context = {
    document: {
      body: makeEl("body"),
      createElement: makeEl,
      addEventListener() {},
      removeEventListener() {},
    },
    window: { innerWidth: 800, innerHeight: 600 },
    setTimeout,
    clearTimeout,
    requestAnimationFrame: (fn) => fn(),
  };
  vm.createContext(context);
  vm.runInContext(scriptSource, context, { filename: scriptPath });

  const dialog = context.window.gameDialog;
  // Preempting a confirm() must resolve null (never false, which triggers unbound purchase in Luanwu shop)
  const confirmPromise = dialog.confirm("Buy?");
  const alertPromise = dialog.alert("Rate limited");
  assert.equal(await confirmPromise, null);

  // Starting drag during 200ms fadeout must be ignored (no drag class, no null crash)
  dialog._close(true);
  dialog._onMouseDown({
    target: { closest: () => null },
    clientX: 10,
    clientY: 10,
    preventDefault() {},
  });
  assert.equal(dialog.isDragging, false);
  assert.equal(bodyClasses.has("game-dialog-dragging"), false);
  dialog._finalizePendingClose();
  assert.equal(await alertPromise, true);
});

test("sw.js rejects redirected and non-image HTML responses from image caches", async () => {
  const scriptPath = path.resolve(__dirname, "..", "sw.js");
  const scriptSource = fs.readFileSync(scriptPath, "utf8");
  const listeners = new Map();
  const buckets = new Map();
  let nextResponse = null;

  const caches = {
    async open(name) {
      if (!buckets.has(name)) buckets.set(name, new Map());
      const store = buckets.get(name);
      return {
        async match(req) { return store.get(req.url) || undefined; },
        async put(req, res) { store.set(req.url, res); },
        async keys() { return Array.from(store.keys()).map((url) => ({ url })); },
        async delete(req) { return store.delete(req.url); },
      };
    },
    async keys() { return Array.from(buckets.keys()); },
    async delete(name) { return buckets.delete(name); },
  };

  const context = {
    self: {
      location: { origin: "https://luanwu.top" },
      addEventListener(type, fn) { listeners.set(type, fn); },
      skipWaiting: async () => {},
      clients: { claim: async () => {} },
    },
    URL,
    caches,
    Response: class Response {
      constructor(body, init) {
        this.body = body;
        this.status = (init && init.status) || 200;
        this.ok = this.status >= 200 && this.status < 300;
      }
    },
    fetch: async () => nextResponse,
  };
  vm.createContext(context);
  vm.runInContext(scriptSource, context, { filename: scriptPath });

  async function dispatch(request) {
    let responsePromise = null;
    const waits = [];
    listeners.get("fetch")({
      request,
      respondWith(p) { responsePromise = p; },
      waitUntil(p) { waits.push(p); },
    });
    const res = await responsePromise;
    await Promise.all(waits);
    return res;
  }

  const req = { method: "GET", url: "https://luanwu.top/media/items/sword.webp", destination: "image" };
  nextResponse = {
    body: "<html>login</html>",
    status: 200,
    ok: true,
    type: "basic",
    redirected: true,
    headers: { get: (k) => (k.toLowerCase() === "content-type" ? "text/html" : null) },
    clone() { return this; },
  };
  await dispatch(req);
  assert.equal(buckets.get("webgame-img-media-v2").has(req.url), false);

  // Missing Content-Type responses are also rejected from caching.
  nextResponse = createFakeResponse("unknown-bytes", { contentType: null });
  await dispatch(req);
  assert.equal(buckets.get("webgame-img-media-v2").has(req.url), false);

  // Pre-existing poisoned entry in cache-first static bucket is evicted and refetched.
  const staticReq = {
    method: "GET",
    url: "https://luanwu.top/static/images/buildings/hall.abcdef012345.webp",
    destination: "image",
  };
  const poisonedHtml = createFakeResponse("<html>stale</html>", { contentType: "text/html" });
  buckets.set("webgame-img-static-v2", new Map([[staticReq.url, poisonedHtml]]));
  nextResponse = createFakeResponse("fresh-webp", { contentType: "image/webp" });
  const fresh = await dispatch(staticReq);
  assert.equal(fresh.body, "fresh-webp");
  assert.equal(buckets.get("webgame-img-static-v2").get(staticReq.url).body, "fresh-webp");

  // Activate cleans legacy v1 buckets while preserving active v2 buckets.
  buckets.set("webgame-img-static-v1", new Map([["old", poisonedHtml]]));
  buckets.set("webgame-img-media-v1", new Map([["old", poisonedHtml]]));
  const activateWaits = [];
  listeners.get("activate")({ waitUntil(p) { activateWaits.push(p); } });
  await Promise.all(activateWaits);
  assert.equal(buckets.has("webgame-img-static-v1"), false);
  assert.equal(buckets.has("webgame-img-media-v1"), false);
  assert.equal(buckets.has("webgame-img-static-v2"), true);
});

test("nav_partial.js does not dispatch partial-nav:started on HTTP 429", async () => {
  const scriptPath = path.resolve(__dirname, "..", "nav_partial.js");
  const scriptSource = fs.readFileSync(scriptPath, "utf8");
  const events = [];
  const alerts = [];
  const docListeners = new Map();
  const link = {
    href: "https://luanwu.top/manor/warehouse/",
    target: "",
    getAttribute: (name) => (name === "href" ? "/manor/warehouse/" : null),
    hasAttribute: () => false,
  };
  const currentDoc = {
    documentElement: { dataset: {} },
    querySelectorAll: (sel) => (sel === '.game-nav a.nav-tab[data-partial-nav="1"]' ? [link] : []),
    addEventListener: (type, fn) => docListeners.set(type, fn),
    dispatchEvent: (ev) => { events.push(ev.type); return true; },
  };
  const context = {
    AbortController,
    URL,
    CustomEvent: class CustomEvent { constructor(type, init) { this.type = type; this.detail = init && init.detail; } },
    DOMParser: class {},
    console,
    fetch: async () => ({
      ok: false,
      status: 429,
      redirected: false,
      url: link.href,
      headers: { get: () => "text/html" },
      text: async () => "Too Many Requests",
    }),
    document: currentDoc,
    window: {
      AbortController,
      fetch: true,
      DOMParser: true,
      location: { href: "https://luanwu.top/manor/season/", origin: "https://luanwu.top" },
      history: { pushState() {} },
      addEventListener() {},
      gameDialog: { alert(msg) { alerts.push(msg); } },
      PartialNavCore: { async runPageScripts() {} },
    },
  };
  vm.createContext(context);
  vm.runInContext(scriptSource, context, { filename: scriptPath });

  docListeners.get("click")({
    button: 0,
    metaKey: false,
    ctrlKey: false,
    shiftKey: false,
    altKey: false,
    preventDefault() {},
    target: { closest: () => link },
  });
  await new Promise((resolve) => setTimeout(resolve, 0));

  assert.equal(alerts.length, 1);
  assert.deepEqual(events, []);
});
