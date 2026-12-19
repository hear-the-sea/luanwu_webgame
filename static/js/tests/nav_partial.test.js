const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

function createElement(id, attributes = {}) {
  return {
    id,
    replacedBy: null,
    _attributes: new Map(Object.entries(attributes)),
    getAttribute(name) {
      return this._attributes.get(name) ?? null;
    },
    setAttribute(name, value) {
      this._attributes.set(name, String(value));
    },
    replaceWith(nextEl) {
      this.replacedBy = nextEl;
    },
  };
}

function createMetaTag(content) {
  return {
    _content: content,
    getAttribute(name) {
      return name === "content" ? this._content : null;
    },
    setAttribute(name, value) {
      if (name === "content") {
        this._content = value;
      }
    },
  };
}

function createDocument(options) {
  const {
    title = "春秋乱世庄园主",
    navLinks = [],
    csrfContent = "",
    titleText = title,
    extraScripts = null,
    authenticated = true,
    includeAuthenticatedMarker = true,
    missingSectionIds = [],
  } = options || {};
  const elements = new Map();
  for (const id of ["main-nav", "info-bar", "page-shell"]) {
    if (missingSectionIds.includes(id)) continue;
    const attributes = id === "page-shell" && includeAuthenticatedMarker
      ? { "data-authenticated": authenticated ? "1" : "0" }
      : {};
    elements.set(id, createElement(id, attributes));
  }
  const csrfMeta = createMetaTag(csrfContent);

  if (extraScripts) {
    elements.set("page-extra-scripts", extraScripts);
  }

  return {
    title,
    documentElement: {
      dataset: {},
    },
    head: {
      childNodes: [],
      insertBefore() {},
      appendChild(node) {
        return node;
      },
    },
    body: {
      appendChild(node) {
        return node;
      },
    },
    createElement() {
      const classes = new Set();
      return {
        id: "",
        className: "",
        textContent: "",
        isConnected: true,
        classList: {
          add(...names) {
            names.forEach((name) => classes.add(name));
          },
          remove(...names) {
            names.forEach((name) => classes.delete(name));
          },
          contains(name) {
            return classes.has(name);
          },
        },
        setAttribute() {},
        addEventListener() {},
        remove() {},
      };
    },
    querySelectorAll(selector) {
      if (selector === '.game-nav a.nav-tab[data-partial-nav="1"]') {
        return navLinks;
      }
      if (selector === "script[src]") {
        return [];
      }
      return [];
    },
    querySelector(selector) {
      if (selector === "title") {
        return { textContent: titleText };
      }
      if (selector === 'meta[name="csrf-token"]') {
        return csrfMeta;
      }
      return null;
    },
    getElementById(id) {
      return elements.get(id) || null;
    },
    addEventListener(type, listener) {
      this._listeners.set(type, listener);
    },
    dispatchEvent(event) {
      this._events.push(event);
      return true;
    },
    _listeners: new Map(),
    _events: [],
    _csrfMeta: csrfMeta,
    _elements: elements,
  };
}

function createNavLink(href, attributes = {}) {
  const classes = new Set();
  const attrMap = new Map(Object.entries(attributes));
  return {
    href,
    target: "",
    classList: {
      add(name) {
        classes.add(name);
      },
      remove(name) {
        classes.delete(name);
      },
      toggle(name, force) {
        if (force === undefined) {
          if (classes.has(name)) {
            classes.delete(name);
            return false;
          }
          classes.add(name);
          return true;
        }
        if (force) {
          classes.add(name);
          return true;
        }
        classes.delete(name);
        return false;
      },
      contains(name) {
        return classes.has(name);
      },
    },
    getAttribute(name) {
      if (name === "href") {
        return href;
      }
      return attrMap.has(name) ? String(attrMap.get(name)) : null;
    },
    hasAttribute(name) {
      return name === "href" || attrMap.has(name);
    },
  };
}

function createClickEvent(link) {
  return {
    button: 0,
    metaKey: false,
    ctrlKey: false,
    shiftKey: false,
    altKey: false,
    defaultPrevented: false,
    preventDefault() {
      this.defaultPrevented = true;
    },
    target: {
      closest(selector) {
        if (selector === '.game-nav a.nav-tab[data-partial-nav="1"]') {
          return link;
        }
        return null;
      },
    },
  };
}

async function flushAsyncWork() {
  await new Promise((resolve) => setTimeout(resolve, 0));
}

function createPartialNavHarness({
  initialHref = "https://example.com/manor/dashboard/",
  allowedHrefs = [
    "https://example.com/manor/guests/",
    "https://example.com/manor/warehouse/",
  ],
  linkAttributesByHref = {},
  runPageScripts = null,
  navigatorObj = undefined,
  enableTimers = false,
} = {}) {
  const scriptPath = path.resolve(__dirname, "..", "nav_partial.js");
  const scriptSource = fs.readFileSync(scriptPath, "utf8");
  const navLinks = allowedHrefs.map((href) => createNavLink(href, linkAttributesByHref[href] || {}));
  const currentDocument = createDocument({
    title: "春秋乱世庄园主",
    navLinks,
    csrfContent: "old-token",
  });
  const fetchCalls = [];
  const historyCalls = [];
  const scriptCalls = [];
  const consoleErrors = [];
  const windowListeners = new Map();
  const responseQueue = [];
  const parsedDocuments = new Map();
  let fetchImplementation = null;
  let responseSequence = 0;

  const location = {
    href: initialHref,
    origin: new URL(initialHref).origin,
  };

  const context = {
    AbortController,
    ...(enableTimers ? { setTimeout, clearTimeout } : {}),
    ...(navigatorObj !== undefined ? { navigator: navigatorObj } : {}),
    console: {
      error(...args) {
        consoleErrors.push(args);
      },
    },
    URL,
    Node: {
      COMMENT_NODE: 8,
      ELEMENT_NODE: 1,
    },
    Event: class Event {
      constructor(type) {
        this.type = type;
      }
    },
    CustomEvent: class CustomEvent {
      constructor(type, init) {
        this.type = type;
        this.detail = init && init.detail;
      }
    },
    DOMParser: class DOMParser {
      parseFromString(html) {
        return parsedDocuments.get(html);
      }
    },
    fetch: async (url) => {
      fetchCalls.push(url);
      if (fetchImplementation) return fetchImplementation(url);
      assert.ok(responseQueue.length > 0, `missing response for ${url}`);
      return responseQueue.shift();
    },
    document: currentDocument,
    window: {
      AbortController,
      fetch: true,
      DOMParser: true,
      location,
      history: {
        pushState(_state, _unused, url) {
          historyCalls.push(url);
          location.href = new URL(url, location.href).href;
        },
      },
      addEventListener(type, listener) {
        windowListeners.set(type, listener);
      },
      scrollTo() {},
      PartialNavCore: {
        async runPageScripts(options) {
          scriptCalls.push(options);
          if (runPageScripts) {
            await runPageScripts(options);
          }
        },
      },
    },
  };
  context.window.window = context.window;
  context.window.document = currentDocument;

  vm.createContext(context);
  vm.runInContext(scriptSource, context, { filename: scriptPath });

  const clickListener = currentDocument._listeners.get("click");
  assert.ok(clickListener, "expected nav_partial.js to register a click listener");
  const pointerDownListener = currentDocument._listeners.get("pointerdown");
  const pointerOverListener = currentDocument._listeners.get("pointerover");
  const pointerOutListener = currentDocument._listeners.get("pointerout");

  return {
    consoleErrors,
    currentDocument,
    fetchCalls,
    historyCalls,
    location,
    navLinks,
    pressDown(href, { pointerType = "touch", button = 0, isPrimary = true, linkAttributes = {} } = {}) {
      const link = navLinks.find((item) => item.href === href) || createNavLink(href, linkAttributes);
      if (pointerDownListener) {
        pointerDownListener({
          pointerType,
          button,
          isPrimary,
          metaKey: false,
          ctrlKey: false,
          shiftKey: false,
          altKey: false,
          target: {
            closest(selector) {
              return selector === '.game-nav a.nav-tab[data-partial-nav="1"]' ? link : null;
            },
          },
        });
      }
      return link;
    },
    hover(href, { pointerType = "mouse" } = {}) {
      const link = createNavLink(href);
      if (pointerOverListener) {
        pointerOverListener({
          pointerType,
          target: {
            closest(selector) {
              return selector === '.game-nav a.nav-tab[data-partial-nav="1"]' ? link : null;
            },
          },
        });
      }
      return link;
    },
    leave(link) {
      if (pointerOutListener) {
        pointerOutListener({
          relatedTarget: null,
          target: {
            closest(selector) {
              return selector === '.game-nav a.nav-tab[data-partial-nav="1"]' ? link : null;
            },
          },
        });
      }
    },
    makeResponse(nextDocument, {
      redirected = false,
      responseUrl = "",
      ok = true,
      contentType = "text/html; charset=utf-8",
    } = {}) {
      responseSequence += 1;
      const htmlKey = `response-${responseSequence}`;
      parsedDocuments.set(htmlKey, nextDocument);
      return {
        ok,
        redirected,
        url: responseUrl,
        headers: {
          get(name) {
            return name === "content-type" ? contentType : null;
          },
        },
        async text() {
          return htmlKey;
        },
      };
    },
    navigate(href) {
      clickListener(createClickEvent(createNavLink(href)));
    },
    queueResponse(response) {
      responseQueue.push(response);
    },
    scriptCalls,
    setFetchImplementation(implementation) {
      fetchImplementation = implementation;
    },
  };
}

function assertNoPartialMutation(harness) {
  for (const id of ["main-nav", "info-bar", "page-shell"]) {
    assert.equal(harness.currentDocument._elements.get(id).replacedBy, null);
  }
  assert.deepEqual(harness.historyCalls, []);
  assert.equal(harness.scriptCalls.length, 0);
  assert.equal(
    harness.currentDocument._events.filter((event) => event.type === "partial-nav:loaded").length,
    0,
  );
}

test("partial navigation syncs browser title to the target document title and falls back when empty", async () => {
  const harness = createPartialNavHarness();
  const nextDocument = createDocument({ titleText: "门客列表", csrfContent: "new-token" });
  harness.queueResponse(harness.makeResponse(nextDocument));

  harness.navigate("https://example.com/manor/guests/");
  await flushAsyncWork();

  assert.deepEqual(harness.fetchCalls, ["https://example.com/manor/guests/"]);
  assert.deepEqual(harness.historyCalls, ["https://example.com/manor/guests/"]);
  assert.equal(harness.currentDocument.title, "门客列表");
  assert.equal(harness.currentDocument._csrfMeta.getAttribute("content"), "new-token");

  const emptyTitleDoc = createDocument({ title: "", titleText: "   ", csrfContent: "fallback-token" });
  harness.queueResponse(harness.makeResponse(emptyTitleDoc));
  harness.navigate("https://example.com/manor/warehouse/");
  await flushAsyncWork();

  assert.equal(harness.currentDocument.title, "春秋乱世庄园主");
  assert.equal(harness.currentDocument._csrfMeta.getAttribute("content"), "fallback-token");
});

test("redirected login response hard navigates before partial mutation", async () => {
  const harness = createPartialNavHarness();
  const loginUrl = "https://example.com/accounts/login/?next=/manor/guests/";
  const loginDocument = createDocument({ authenticated: false, extraScripts: {} });
  harness.queueResponse(harness.makeResponse(loginDocument, { redirected: true, responseUrl: loginUrl }));

  harness.navigate("https://example.com/manor/guests/");
  await flushAsyncWork();

  assert.equal(harness.location.href, loginUrl);
  assertNoPartialMutation(harness);
});

test("mismatched final response URL hard navigates even without redirected flag", async () => {
  const harness = createPartialNavHarness();
  const finalUrl = "https://example.com/accounts/login/?next=/manor/guests/#expired";
  const nextDocument = createDocument({ extraScripts: {} });
  harness.queueResponse(harness.makeResponse(nextDocument, { redirected: false, responseUrl: finalUrl }));

  harness.navigate("https://example.com/manor/guests/");
  await flushAsyncWork();

  assert.equal(harness.location.href, finalUrl);
  assertNoPartialMutation(harness);
});

test("final response URL comparison ignores hash-only differences", async () => {
  const harness = createPartialNavHarness();
  const targetUrl = "https://example.com/manor/guests/";
  const nextDocument = createDocument();
  harness.queueResponse(harness.makeResponse(nextDocument, { responseUrl: `${targetUrl}#details` }));

  harness.navigate(targetUrl);
  await flushAsyncWork();

  assert.deepEqual(harness.historyCalls, [targetUrl]);
  assert.equal(harness.location.href, targetUrl);
  assert.notEqual(harness.currentDocument._elements.get("page-shell").replacedBy, null);
});

test("document without authenticated shell marker hard navigates before side effects", async () => {
  const harness = createPartialNavHarness();
  const nextDocument = createDocument({ includeAuthenticatedMarker: false, extraScripts: {} });
  harness.queueResponse(harness.makeResponse(nextDocument));

  harness.navigate("https://example.com/manor/guests/");
  await flushAsyncWork();

  assert.equal(harness.location.href, "https://example.com/manor/guests/");
  assertNoPartialMutation(harness);
});

test("missing core section aborts atomically without replacing earlier sections", async () => {
  const harness = createPartialNavHarness();
  const nextDocument = createDocument({ missingSectionIds: ["info-bar"] });
  harness.queueResponse(harness.makeResponse(nextDocument));

  harness.navigate("https://example.com/manor/guests/");
  await flushAsyncWork();

  assert.equal(harness.location.href, "https://example.com/manor/guests/");
  assertNoPartialMutation(harness);
});

test("stale failed response cannot hard navigate over a newer navigation", async () => {
  const harness = createPartialNavHarness();
  let rejectFirstRequest;
  const firstResponse = new Promise((_resolve, reject) => {
    rejectFirstRequest = reject;
  });
  const secondDocument = createDocument();
  const secondResponse = harness.makeResponse(secondDocument);
  let requestCount = 0;
  harness.setFetchImplementation(() => {
    requestCount += 1;
    return requestCount === 1 ? firstResponse : secondResponse;
  });

  harness.navigate("https://example.com/manor/guests/");
  harness.navigate("https://example.com/manor/warehouse/");
  await flushAsyncWork();
  rejectFirstRequest(new Error("stale request failed"));
  await flushAsyncWork();

  assert.deepEqual(harness.historyCalls, ["https://example.com/manor/warehouse/"]);
  assert.equal(harness.location.href, "https://example.com/manor/warehouse/");
});

test("stale script execution cannot publish navigation after a newer navigation", async () => {
  let resolveFirstScripts;
  const firstScripts = new Promise((resolve) => {
    resolveFirstScripts = resolve;
  });
  let scriptRunCount = 0;
  const harness = createPartialNavHarness({
    async runPageScripts() {
      scriptRunCount += 1;
      if (scriptRunCount === 1) {
        await firstScripts;
      }
    },
  });
  const firstUrl = "https://example.com/manor/guests/";
  const secondUrl = "https://example.com/manor/warehouse/";
  harness.queueResponse(harness.makeResponse(createDocument({ extraScripts: {} })));
  harness.queueResponse(harness.makeResponse(createDocument({ extraScripts: {} })));

  harness.navigate(firstUrl);
  await flushAsyncWork();
  assert.equal(harness.scriptCalls.length, 1);

  harness.navigate(secondUrl);
  await flushAsyncWork();
  assert.deepEqual(harness.historyCalls, [secondUrl]);

  resolveFirstScripts();
  await flushAsyncWork();

  assert.deepEqual(harness.historyCalls, [secondUrl]);
  assert.equal(harness.location.href, secondUrl);
  assert.deepEqual(
    harness.currentDocument._events
      .filter((event) => event.type === "partial-nav:loaded")
      .map((event) => event.detail.url),
    [secondUrl],
  );
});

test("new navigation aborts the stale page script signal before it can add side effects", async () => {
  let resolveFirstScripts;
  const firstScripts = new Promise((resolve) => {
    resolveFirstScripts = resolve;
  });
  let firstSignal;
  let staleSideEffects = 0;
  let scriptRunCount = 0;
  const harness = createPartialNavHarness({
    async runPageScripts(options) {
      scriptRunCount += 1;
      if (scriptRunCount !== 1) return;
      firstSignal = options.signal;
      await firstScripts;
      if (!options.signal.aborted) {
        staleSideEffects += 1;
      }
    },
  });
  harness.queueResponse(harness.makeResponse(createDocument({ extraScripts: {} })));
  harness.queueResponse(harness.makeResponse(createDocument({ extraScripts: {} })));

  harness.navigate("https://example.com/manor/guests/");
  await flushAsyncWork();
  assert.ok(firstSignal);
  assert.equal(firstSignal.aborted, false);

  harness.navigate("https://example.com/manor/warehouse/");
  await flushAsyncWork();
  assert.equal(firstSignal.aborted, true);

  resolveFirstScripts();
  await flushAsyncWork();

  assert.equal(staleSideEffects, 0);
  assert.deepEqual(harness.historyCalls, ["https://example.com/manor/warehouse/"]);
});

test("debounced hover prefetch reuses fetched document on click without duplicate request", async () => {
  const harness = createPartialNavHarness({ enableTimers: true });
  const targetUrl = "https://example.com/manor/guests/";
  harness.queueResponse(harness.makeResponse(createDocument({ csrfContent: "prefetched-token" })));

  harness.hover(targetUrl);
  await new Promise((resolve) => setTimeout(resolve, 180));
  assert.deepEqual(harness.fetchCalls, [targetUrl]);

  harness.navigate(targetUrl);
  await flushAsyncWork();

  assert.deepEqual(harness.fetchCalls, [targetUrl]);
  assert.deepEqual(harness.historyCalls, [targetUrl]);
  assert.equal(harness.currentDocument._csrfMeta.getAttribute("content"), "prefetched-token");
});

test("leaving nav tab before debounce delay cancels prefetch", async () => {
  const harness = createPartialNavHarness({ enableTimers: true });
  const targetUrl = "https://example.com/manor/guests/";

  const link = harness.hover(targetUrl);
  harness.leave(link);
  await new Promise((resolve) => setTimeout(resolve, 180));

  assert.deepEqual(harness.fetchCalls, []);
});

test("saveData network setting skips hover prefetch", async () => {
  const harness = createPartialNavHarness({
    enableTimers: true,
    navigatorObj: { connection: { saveData: true } },
  });
  harness.hover("https://example.com/manor/guests/");
  await new Promise((resolve) => setTimeout(resolve, 180));

  assert.deepEqual(harness.fetchCalls, []);
});

test("touch pointerdown starts immediate prefetch and click reuses single request", async () => {
  let resolveFetch;
  const pendingResponse = new Promise((resolve) => {
    resolveFetch = resolve;
  });
  const harness = createPartialNavHarness();
  const targetUrl = "https://example.com/manor/guests/";
  harness.setFetchImplementation(() => pendingResponse);

  harness.pressDown(targetUrl, { pointerType: "touch" });
  assert.deepEqual(harness.fetchCalls, [targetUrl]);

  harness.navigate(targetUrl);
  assert.equal(harness.currentDocument.documentElement.dataset.partialNavLoading, "1");
  assert.equal(harness.navLinks[0].classList.contains("nav-tab--loading"), true);

  resolveFetch(harness.makeResponse(createDocument({ csrfContent: "touch-token" })));
  await flushAsyncWork();

  assert.deepEqual(harness.fetchCalls, [targetUrl]);
  assert.deepEqual(harness.historyCalls, [targetUrl]);
  assert.equal(harness.currentDocument._csrfMeta.getAttribute("content"), "touch-token");
  assert.equal(harness.currentDocument.documentElement.dataset.partialNavLoading, undefined);
  assert.equal(harness.navLinks[0].classList.contains("nav-tab--loading"), false);
});

test("touch pointerdown respects data-no-prefetch and saveData", () => {
  const targetUrl = "https://example.com/guilds/";
  const harness = createPartialNavHarness({
    allowedHrefs: [targetUrl, "https://example.com/manor/guests/"],
    linkAttributesByHref: {
      [targetUrl]: { "data-no-prefetch": "1" },
    },
  });

  harness.pressDown(targetUrl, { pointerType: "touch" });
  assert.deepEqual(harness.fetchCalls, []);

  const saveDataHarness = createPartialNavHarness({
    navigatorObj: { connection: { saveData: true } },
  });
  saveDataHarness.pressDown("https://example.com/manor/guests/", { pointerType: "touch" });
  assert.deepEqual(saveDataHarness.fetchCalls, []);
});

test("whitelisted data-partial-redirect-prefix swaps DOM and pushes final URL without hard reload", async () => {
  const hallUrl = "https://example.com/guilds/";
  const guildDetailUrl = "https://example.com/guilds/11/";
  const harness = createPartialNavHarness({
    allowedHrefs: [hallUrl, "https://example.com/manor/guests/"],
    linkAttributesByHref: {
      [hallUrl]: { "data-no-prefetch": "1", "data-partial-redirect-prefix": "/guilds/" },
    },
  });
  harness.queueResponse(
    harness.makeResponse(createDocument({ csrfContent: "guild-token" }), {
      redirected: true,
      responseUrl: guildDetailUrl,
    }),
  );

  harness.navigate(hallUrl);
  await flushAsyncWork();

  assert.deepEqual(harness.historyCalls, [guildDetailUrl]);
  assert.equal(harness.location.href, guildDetailUrl);
  assert.equal(harness.currentDocument._csrfMeta.getAttribute("content"), "guild-token");
  assert.notEqual(harness.currentDocument._elements.get("page-shell").replacedBy, null);
});

test("whitelisted redirect still hard navigates when redirected outside allowed prefix", async () => {
  const hallUrl = "https://example.com/guilds/";
  const loginUrl = "https://example.com/accounts/login/?next=/guilds/";
  const harness = createPartialNavHarness({
    allowedHrefs: [hallUrl],
    linkAttributesByHref: {
      [hallUrl]: { "data-no-prefetch": "1", "data-partial-redirect-prefix": "/guilds/" },
    },
  });
  harness.queueResponse(
    harness.makeResponse(createDocument({ authenticated: false }), {
      redirected: true,
      responseUrl: loginUrl,
    }),
  );

  harness.navigate(hallUrl);
  await flushAsyncWork();

  assert.equal(harness.location.href, loginUrl);
  assertNoPartialMutation(harness);
});
