const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

function createFakeResponse(
  body,
  { status = 200, type = "basic", contentType = "image/webp", redirected = false, extraHeaders = {} } = {}
) {
  const normalizedHeaders = new Map([["content-type", contentType]]);
  Object.entries(extraHeaders).forEach(([k, v]) => normalizedHeaders.set(k.toLowerCase(), v));
  return {
    body,
    status,
    ok: status >= 200 && status < 300,
    type,
    redirected,
    headers: {
      get(key) {
        const lower = key.toLowerCase();
        return normalizedHeaders.has(lower) ? normalizedHeaders.get(lower) : null;
      },
    },
    clone() {
      return createFakeResponse(body, { status, type, contentType, redirected, extraHeaders });
    },
  };
}

function createSwHarness({ fetchImpl } = {}) {
  const scriptPath = path.resolve(__dirname, "..", "sw.js");
  const scriptSource = fs.readFileSync(scriptPath, "utf8");
  const listeners = new Map();
  const buckets = new Map();
  const fetchCalls = [];

  const caches = {
    async open(name) {
      if (!buckets.has(name)) {
        buckets.set(name, new Map());
      }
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

  const selfObj = {
    location: { origin: "https://luanwu.top" },
    addEventListener(type, fn) {
      listeners.set(type, fn);
    },
    skipWaiting: async () => {},
    clients: { claim: async () => {} },
  };

  const context = {
    self: selfObj,
    URL,
    caches,
    Response: class Response {
      constructor(body, init) {
        this.body = body;
        this.status = (init && init.status) || 200;
        this.ok = this.status >= 200 && this.status < 300;
      }
    },
    fetch: async (req) => {
      fetchCalls.push(req.url);
      return fetchImpl ? fetchImpl(req) : createFakeResponse(`net:${req.url}`);
    },
  };

  vm.createContext(context);
  vm.runInContext(scriptSource, context, { filename: scriptPath });

  return {
    buckets,
    fetchCalls,
    async dispatchFetch(request) {
      let responded = false;
      let responsePromise = null;
      const waitPromises = [];
      const handler = listeners.get("fetch");
      handler({
        request,
        respondWith(promise) {
          responded = true;
          responsePromise = promise;
        },
        waitUntil(p) {
          waitPromises.push(p);
        },
      });
      if (!responded) {
        return { intercepted: false };
      }
      const response = await responsePromise;
      await Promise.all(waitPromises);
      return { intercepted: true, response };
    },
    async dispatchActivate() {
      const waitPromises = [];
      listeners.get("activate")({
        waitUntil(p) {
          waitPromises.push(p);
        },
      });
      await Promise.all(waitPromises);
    },
  };
}

test("ignores HTML, API, POST, and cross-origin requests", async () => {
  const sw = createSwHarness();
  const nonCacheable = [
    { method: "GET", url: "https://luanwu.top/manor/dashboard/", destination: "document" },
    { method: "GET", url: "https://luanwu.top/api/manor/", destination: "" },
    { method: "POST", url: "https://luanwu.top/media/items/a.webp", destination: "image" },
    { method: "GET", url: "https://cdn.other.example/static/images/a.webp", destination: "image" },
    { method: "GET", url: "https://luanwu.top/static/js/nav_partial.js", destination: "script" },
  ];
  for (const req of nonCacheable) {
    const res = await sw.dispatchFetch(req);
    assert.equal(res.intercepted, false, `should not intercept ${req.method} ${req.url}`);
  }
  assert.equal(sw.fetchCalls.length, 0);
});

test("uses cache-first for hashed static images", async () => {
  const sw = createSwHarness();
  const req = {
    method: "GET",
    url: "https://luanwu.top/static/images/buildings/farm.abcdef012345.webp",
    destination: "image",
  };
  const first = await sw.dispatchFetch(req);
  assert.equal(first.intercepted, true);
  assert.equal(sw.fetchCalls.length, 1);

  const second = await sw.dispatchFetch(req);
  assert.equal(second.intercepted, true);
  assert.equal(second.response.body, first.response.body);
  assert.equal(sw.fetchCalls.length, 1);
});

test("uses stale-while-revalidate for media images and cleans old cache versions on activate", async () => {
  let version = 1;
  const sw = createSwHarness({
    fetchImpl: async () => createFakeResponse(`v${version}`),
  });
  sw.buckets.set("webgame-img-old-v0", new Map());
  await sw.dispatchActivate();
  assert.equal(sw.buckets.has("webgame-img-old-v0"), false);

  const req = {
    method: "GET",
    url: "https://luanwu.top/media/items/sword.webp",
    destination: "image",
  };
  const first = await sw.dispatchFetch(req);
  assert.equal(first.response.body, "v1");

  version = 2;
  const second = await sw.dispatchFetch(req);
  // 立即返回本地缓存 v1，同时后台刷新为 v2
  assert.equal(second.response.body, "v1");
  const third = await sw.dispatchFetch(req);
  assert.equal(third.response.body, "v2");
});

test("skips background fetch when media response is still within fresh cache window", async () => {
  const sw = createSwHarness({
    fetchImpl: async () =>
      createFakeResponse("fresh-img", {
        extraHeaders: {
          date: new Date().toUTCString(),
          "cache-control": "public, max-age=604800",
          etag: '"abc123"',
        },
      }),
  });
  const req = {
    method: "GET",
    url: "https://luanwu.top/media/items/fresh.webp",
    destination: "image",
  };

  const first = await sw.dispatchFetch(req);
  assert.equal(first.response.body, "fresh-img");
  assert.equal(sw.fetchCalls.length, 1);

  const second = await sw.dispatchFetch(req);
  assert.equal(second.response.body, "fresh-img");
  assert.equal(sw.fetchCalls.length, 1);
});
