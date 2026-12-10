const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

function createFakeElement(attrs = {}, { complete = false, frame = null, skip = false, closedDetails = false } = {}) {
  const map = new Map(Object.entries(attrs));
  const listeners = new Map();
  return {
    complete,
    getAttribute(name) {
      return map.has(name) ? map.get(name) : null;
    },
    setAttribute(name, value) {
      map.set(name, String(value));
    },
    removeAttribute(name) {
      map.delete(name);
    },
    closest(selector) {
      if (selector === ".season-building") {
        return skip ? {} : null;
      }
      if (selector === "details:not([open])") {
        return closedDetails ? { tagName: "DETAILS", open: false } : null;
      }
      return frame;
    },
    addEventListener(type, fn) {
      listeners.set(type, fn);
    },
    trigger(type) {
      const fn = listeners.get(type);
      if (fn) {
        listeners.delete(type);
        fn();
      }
    },
  };
}

function createFakeFrame(loadingImagesRef) {
  const attrs = new Map();
  return {
    getAttribute(name) {
      return attrs.has(name) ? attrs.get(name) : null;
    },
    setAttribute(name, value) {
      attrs.set(name, String(value));
    },
    removeAttribute(name) {
      attrs.delete(name);
    },
    querySelector(selector) {
      if (selector === 'img[data-img-state="loading"]') {
        return loadingImagesRef().find((img) => img.getAttribute("data-img-state") === "loading") || null;
      }
      return null;
    },
  };
}

function loadImageExperience({ images = [], registerCalls = [] } = {}) {
  const scriptPath = path.resolve(__dirname, "..", "image_experience.js");
  const scriptSource = fs.readFileSync(scriptPath, "utf8");
  const docListeners = new Map();
  const winListeners = new Map();

  const document = {
    readyState: "interactive",
    querySelectorAll(selector) {
      return selector === "img" ? images : [];
    },
    getElementById() {
      return document;
    },
    addEventListener(type, fn) {
      docListeners.set(type, fn);
    },
  };

  const context = {
    setTimeout,
    clearTimeout,
    document,
    navigator: {
      serviceWorker: {
        register(url, opts) {
          registerCalls.push({ url, opts });
          return Promise.resolve();
        },
      },
    },
    window: {
      location: { protocol: "https:", hostname: "luanwu.top" },
      addEventListener(type, fn) {
        winListeners.set(type, fn);
      },
    },
  };
  context.window.window = context.window;

  vm.createContext(context);
  vm.runInContext(scriptSource, context, { filename: scriptPath });
  return { context, docListeners, winListeners };
}

test("cached complete images skip skeleton and stay immediately visible", () => {
  const imgs = [];
  const frame = createFakeFrame(() => imgs);
  const cachedImg = createFakeElement({ src: "/static/images/buildings/农田.webp" }, { complete: true, frame });
  imgs.push(cachedImg);

  loadImageExperience({ images: imgs });

  assert.equal(cachedImg.getAttribute("data-img-enhanced"), "1");
  assert.equal(cachedImg.getAttribute("data-img-state"), null);
  assert.equal(frame.getAttribute("data-img-skeleton"), null);
});

test("pending images show warm skeleton and fade to ready on load", () => {
  const imgs = [];
  const frame = createFakeFrame(() => imgs);
  const pendingImg = createFakeElement({ src: "/static/images/buildings/冶炼坊.webp" }, { complete: false, frame });
  imgs.push(pendingImg);

  loadImageExperience({ images: imgs });

  assert.equal(pendingImg.getAttribute("data-img-state"), "loading");
  assert.equal(frame.getAttribute("data-img-skeleton"), "1");

  pendingImg.complete = true;
  pendingImg.trigger("load");

  assert.equal(pendingImg.getAttribute("data-img-state"), "ready");
  assert.equal(frame.getAttribute("data-img-skeleton"), null);
});

test("transparent season building overlays are skipped", () => {
  const imgs = [];
  const frame = createFakeFrame(() => imgs);
  const overlayImg = createFakeElement({ src: "/static/season-assets/river/town.webp" }, { complete: false, frame, skip: true });
  imgs.push(overlayImg);

  loadImageExperience({ images: imgs });

  assert.equal(overlayImg.getAttribute("data-img-enhanced"), null);
  assert.equal(overlayImg.getAttribute("data-img-state"), null);
  assert.equal(frame.getAttribute("data-img-skeleton"), null);
});

test("lazy images inside closed details are skipped without setting opacity 0", () => {
  const imgs = [];
  const frame = createFakeFrame(() => imgs);
  const chestImg = createFakeElement(
    { src: "/media/items/equip_hupixue.webp", loading: "lazy" },
    { complete: false, frame, closedDetails: true }
  );
  imgs.push(chestImg);

  loadImageExperience({ images: imgs });

  assert.equal(chestImg.getAttribute("data-img-enhanced"), "1");
  assert.equal(chestImg.getAttribute("data-img-state"), null);
  assert.equal(frame.getAttribute("data-img-skeleton"), null);
});

test("registers root service worker on window load", () => {
  const registerCalls = [];
  const { winListeners } = loadImageExperience({ registerCalls });
  const loadHandler = winListeners.get("load");
  assert.ok(loadHandler);
  loadHandler();

  assert.equal(registerCalls.length, 1);
  assert.equal(registerCalls[0].url, "/sw.js");
  assert.equal(registerCalls[0].opts.scope, "/");
});

test("enhanceImages batches layout reads before attribute writes to avoid layout thrashing", () => {
  const ops = [];
  const imgs = [];
  const frame = createFakeFrame(() => imgs);

  for (let i = 0; i < 3; i += 1) {
    const img = createFakeElement(
      { src: `/media/items/item_${i}.webp`, loading: "lazy" },
      { complete: false, frame }
    );
    const originalSetAttr = img.setAttribute.bind(img);
    img.setAttribute = (name, value) => {
      ops.push(`write:${i}:${name}`);
      originalSetAttr(name, value);
    };
    img.getBoundingClientRect = () => {
      ops.push(`read:${i}`);
      return { top: 100, bottom: 200 };
    };
    imgs.push(img);
  }

  loadImageExperience({ images: imgs });

  const lastReadIndex = ops.reduce((acc, op, idx) => (op.startsWith("read:") ? idx : acc), -1);
  const firstWriteIndex = ops.findIndex((op) => op.startsWith("write:"));
  assert.ok(lastReadIndex >= 0, "expected lazy images to be measured");
  assert.ok(firstWriteIndex > lastReadIndex, `expected all reads before writes, got ${ops.join(", ")}`);
});
