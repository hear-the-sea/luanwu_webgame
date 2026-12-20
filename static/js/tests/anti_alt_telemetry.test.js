const test = require("node:test");
const assert = require("node:assert/strict");

const AntiAltTelemetry = require("../anti-alt-telemetry.js");

function createStorage() {
  const map = new Map();
  return {
    getItem(key) {
      return map.has(key) ? map.get(key) : null;
    },
    setItem(key, value) {
      map.set(key, String(value));
    },
  };
}

function createHarness(options = {}) {
  const localStorage = options.localStorage || createStorage();
  const sessionStorage = options.sessionStorage || createStorage();
  const docListeners = {};
  const fetchCalls = [];
  const hiddenInputs = [];

  const form = {
    querySelector(selector) {
      if (selector === 'input[name="_client_fp"]') {
        return hiddenInputs[0] || null;
      }
      return null;
    },
    appendChild(el) {
      hiddenInputs.push(el);
    },
  };

  const pageShell = {
    dataset: {
      authenticated: options.authenticated ? "1" : "0",
      userId: options.userId || "42",
    },
  };

  const documentObj = {
    visibilityState: "visible",
    cookie: "csrftoken=testtoken1234567890abcdef12345678",
    createElement(tag) {
      if (tag === "input") {
        return { type: "", name: "", value: "" };
      }
      if (tag === "canvas") {
        return {
          width: 0,
          height: 0,
          getContext(kind) {
            if (kind === "2d") {
              return {
                fillRect() {},
                fillText() {},
                beginPath() {},
                arc() {},
                fill() {},
                measureText(text) {
                  return { width: this.font.includes("Microsoft YaHei") ? text.length * 12.5 : text.length * 10 };
                },
              };
            }
            if (kind === "webgl") {
              return {
                MAX_TEXTURE_SIZE: 1,
                MAX_VERTEX_ATTRIBS: 2,
                MAX_RENDERBUFFER_SIZE: 3,
                VERSION: 4,
                getExtension() {
                  return { UNMASKED_VENDOR_WEBGL: 10, UNMASKED_RENDERER_WEBGL: 11 };
                },
                getParameter(param) {
                  if (param === 10) return "NVIDIA Corporation";
                  if (param === 11) return "NVIDIA GeForce RTX 4060";
                  return `p:${param}`;
                },
                getSupportedExtensions() {
                  return ["EXT_a", "EXT_b"];
                },
              };
            }
            return null;
          },
          toDataURL() {
            return options.canvasDataUrl || "data:image/png;base64,AAAA1234";
          },
        };
      }
      return {};
    },
    getElementById(id) {
      return id === "page-shell" ? pageShell : null;
    },
    querySelector(selector) {
      if (selector === 'meta[name="csrf-token"]') {
        return { getAttribute: () => "meta_csrf_1234567890abcdef123456" };
      }
      return null;
    },
    querySelectorAll(selector) {
      if (selector.includes("data-login-form")) {
        return [form];
      }
      return [];
    },
    addEventListener(type, fn) {
      docListeners[type] = fn;
    },
    removeEventListener(type, fn) {
      if (docListeners[type] === fn) {
        delete docListeners[type];
      }
    },
  };

  const windowObj = {
    localStorage,
    sessionStorage,
    devicePixelRatio: 1.25,
    screen: { width: 2560, height: 1440, availWidth: 2560, availHeight: 1400, colorDepth: 24 },
    navigator: {
      userAgent: options.userAgent || "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0",
      language: "zh-CN",
      languages: ["zh-CN", "en-US"],
      platform: "Win32",
      hardwareConcurrency: 16,
      deviceMemory: 8,
      maxTouchPoints: options.maxTouchPoints || 0,
    },
    crypto: {
      getRandomValues(arr) {
        for (let i = 0; i < arr.length; i += 1) {
          arr[i] = (i * 17 + 5) & 255;
        }
        return arr;
      },
    },
  };

  const fetchFn = (url, init) => {
    fetchCalls.push({ url, init });
    return Promise.resolve({ ok: true });
  };

  return { documentObj, windowObj, fetchFn, fetchCalls, hiddenInputs, docListeners };
}

test("collectFingerprint produces identical stable_hash across different browsers on same PC", () => {
  const chrome = createHarness({
    userAgent: "Mozilla/5.0 (Windows NT 10.0) Chrome/131.0.0.0",
    canvasDataUrl: "data:image/png;base64,CHROME_RENDER",
  });
  const edge = createHarness({
    userAgent: "Mozilla/5.0 (Windows NT 10.0) Edg/131.0.0.0",
    canvasDataUrl: "data:image/png;base64,EDGE_RENDER",
  });

  const fpChrome = AntiAltTelemetry.collectFingerprint(chrome);
  const fpEdge = AntiAltTelemetry.collectFingerprint(edge);

  assert.equal(fpChrome.stable_hash, fpEdge.stable_hash);
  assert.notEqual(fpChrome.exact_hash, fpEdge.exact_hash);
  assert.equal(fpChrome.is_mobile, false);
  assert.match(fpChrome.ls_did, /^[0-9a-f]{32}$/);
});

test("initAntiAltTelemetry populates hidden auth form field and deduplicates session reports", () => {
  const harness = createHarness({ authenticated: true });
  let clock = 100000;
  const controller = AntiAltTelemetry.initAntiAltTelemetry({
    documentObj: harness.documentObj,
    windowObj: harness.windowObj,
    fetchFn: harness.fetchFn,
    nowFn: () => clock,
  });

  assert.equal(controller.reported, true);
  assert.equal(harness.hiddenInputs.length, 1);
  const parsedHidden = JSON.parse(harness.hiddenInputs[0].value);
  assert.equal(parsedHidden.stable_hash, controller.payload.stable_hash);
  assert.equal(harness.fetchCalls.length, 1);
  assert.equal(harness.fetchCalls[0].url, "/accounts/telemetry/client/");

  // Re-initializing within same session skips duplicate POST.
  const second = AntiAltTelemetry.initAntiAltTelemetry({
    documentObj: harness.documentObj,
    windowObj: harness.windowObj,
    fetchFn: harness.fetchFn,
    nowFn: () => clock,
  });
  assert.equal(second.reported, false);
  assert.equal(harness.fetchCalls.length, 1);

  // Throttled focus beacon triggers when page returns to visible.
  controller.handleVisibilityChange();
  assert.equal(harness.fetchCalls.length, 2);
  const beaconBody = JSON.parse(harness.fetchCalls[1].init.body);
  assert.equal(beaconBody.focus_event, true);

  // Within 30s throttle window, second focus event is suppressed.
  clock += 5000;
  controller.handleVisibilityChange();
  assert.equal(harness.fetchCalls.length, 2);

  // Switching to another account in the same browser tab triggers a fresh FP report for the new user.
  harness.documentObj.getElementById("page-shell").dataset.userId = "99";
  const switched = AntiAltTelemetry.initAntiAltTelemetry({
    documentObj: harness.documentObj,
    windowObj: harness.windowObj,
    fetchFn: harness.fetchFn,
    nowFn: () => clock,
  });
  assert.equal(switched.reported, true);
  assert.equal(harness.fetchCalls.length, 3);

  controller.destroy();
  switched.destroy();
});

test("collectFingerprint degrades gracefully when storage, canvas, and WebGL fail or throw", () => {
  const brokenStorage = {
    getItem() {
      throw new Error("SecurityError");
    },
    setItem() {
      throw new Error("SecurityError");
    },
  };
  const documentObj = {
    visibilityState: "visible",
    cookie: "",
    createElement() {
      return {
        getContext() {
          throw new Error("blocked");
        },
      };
    },
    getElementById() {
      return null;
    },
    querySelector() {
      return null;
    },
    querySelectorAll() {
      return [];
    },
  };
  const windowObj = {
    localStorage: brokenStorage,
    sessionStorage: brokenStorage,
    screen: { width: 390, height: 844, colorDepth: 24 },
    navigator: {
      userAgent: "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0) Safari/604.1",
      language: "zh-CN",
      platform: "iPhone",
      maxTouchPoints: 5,
      webdriver: true,
    },
  };

  const fp = AntiAltTelemetry.collectFingerprint({ documentObj, windowObj });
  assert.match(fp.stable_hash, /^[0-9a-f]{32}$/);
  assert.match(fp.exact_hash, /^[0-9a-f]{32}$/);
  assert.notEqual(fp.exact_hash, fp.stable_hash);
  assert.equal(fp.ls_did, "");
  assert.equal(fp.is_mobile, true);
  assert.equal(fp.webdriver, true);
  assert.equal(fp.webgl2, false);
});

test("collectFingerprint normalizes screen rotation/DPR and captures webgl2 + Client Hints", async () => {
  const portrait = createHarness({ userAgent: "Mozilla/5.0 (Linux; Android 10; K) Chrome/131.0.0.0 Mobile" });
  portrait.windowObj.screen = { width: 390, height: 844, availWidth: 390, availHeight: 800, colorDepth: 24 };
  portrait.windowObj.devicePixelRatio = 3;

  const landscape = createHarness({ userAgent: "Mozilla/5.0 (Linux; Android 10; K) Chrome/131.0.0.0 Mobile" });
  landscape.windowObj.screen = { width: 844, height: 390, availWidth: 800, availHeight: 390, colorDepth: 24 };
  landscape.windowObj.devicePixelRatio = 1.5;

  const fpPortrait = AntiAltTelemetry.collectFingerprint(portrait);
  const fpLandscape = AntiAltTelemetry.collectFingerprint(landscape);
  assert.equal(fpPortrait.stable_hash, fpLandscape.stable_hash);

  // WebGL2 context should be preferred and reflected in exact_hash.
  const webgl2Harness = createHarness();
  const origCreateElement = webgl2Harness.documentObj.createElement.bind(webgl2Harness.documentObj);
  webgl2Harness.documentObj.createElement = (tag) => {
    const el = origCreateElement(tag);
    if (tag === "canvas") {
      const origGetContext = el.getContext.bind(el);
      el.getContext = (kind) => (kind === "webgl2" ? origGetContext("webgl") : origGetContext(kind));
    }
    return el;
  };
  webgl2Harness.windowObj.navigator.userAgentData = {
    platform: "Windows",
    mobile: false,
    brands: [{ brand: "Chromium", version: "131" }],
    async getHighEntropyValues() {
      return { model: "", platformVersion: "15.0.0", architecture: "x86" };
    },
  };
  const fpBase = AntiAltTelemetry.collectFingerprint(createHarness());
  const fpGl2 = AntiAltTelemetry.collectFingerprint(webgl2Harness);
  assert.equal(fpGl2.webgl2, true);
  assert.equal(fpGl2.ch_low.platform, "Windows");
  assert.notEqual(fpGl2.exact_hash, fpBase.exact_hash);

  const controller = AntiAltTelemetry.initAntiAltTelemetry({
    documentObj: webgl2Harness.documentObj,
    windowObj: webgl2Harness.windowObj,
    fetchFn: webgl2Harness.fetchFn,
  });
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(controller.payload.ch_high.architecture, "x86");
  const updatedHidden = JSON.parse(webgl2Harness.hiddenInputs[0].value);
  assert.equal(updatedHidden.ch_high.platformVersion, "15.0.0");

  // Failed high-entropy Client Hints resolve silently to null.
  const failingHintsWindow = {
    navigator: {
      userAgentData: {
        getHighEntropyValues() {
          return Promise.reject(new Error("NotAllowedError"));
        },
      },
    },
  };
  assert.equal(await AntiAltTelemetry.collectHighEntropyClientHints(failingHintsWindow), null);
});

test("initAntiAltTelemetry listens to window.focus with shared throttle and cleans up on destroy", () => {
  const harness = createHarness({ authenticated: true });
  const winListeners = {};
  harness.windowObj.addEventListener = (type, fn) => {
    winListeners[type] = fn;
  };
  harness.windowObj.removeEventListener = (type, fn) => {
    if (winListeners[type] === fn) {
      delete winListeners[type];
    }
  };
  let clock = 200000;
  const controller = AntiAltTelemetry.initAntiAltTelemetry({
    documentObj: harness.documentObj,
    windowObj: harness.windowObj,
    fetchFn: harness.fetchFn,
    nowFn: () => clock,
  });
  assert.equal(typeof winListeners.focus, "function");
  assert.equal(harness.fetchCalls.length, 1);

  winListeners.focus();
  assert.equal(harness.fetchCalls.length, 2);
  assert.equal(JSON.parse(harness.fetchCalls[1].init.body).focus_event, true);

  // Within 30s throttle window, repeated focus events are suppressed.
  clock += 10000;
  winListeners.focus();
  assert.equal(harness.fetchCalls.length, 2);

  clock += 25000;
  winListeners.focus();
  assert.equal(harness.fetchCalls.length, 3);

  controller.destroy();
  assert.equal(winListeners.focus, undefined);
});

test("Client Hints are truncated safely and submit fallback uses latest ch_high snapshot", async () => {
  const harness = createHarness();
  const submitListeners = [];
  const form = harness.documentObj.querySelectorAll("form[data-login-form]")[0];
  form.addEventListener = (type, fn) => {
    if (type === "submit") {
      submitListeners.push(fn);
    }
  };
  harness.windowObj.navigator.userAgentData = {
    platform: "P".repeat(200),
    mobile: false,
    brands: Array.from({ length: 8 }, (_, idx) => ({ brand: `B${idx}_${"x".repeat(60)}`, version: "9".repeat(30) })),
    async getHighEntropyValues() {
      return { model: "M".repeat(200), platformVersion: "V".repeat(200), architecture: "A".repeat(200) };
    },
  };

  const controller = AntiAltTelemetry.initAntiAltTelemetry({
    documentObj: harness.documentObj,
    windowObj: harness.windowObj,
    fetchFn: harness.fetchFn,
  });
  await new Promise((resolve) => setImmediate(resolve));

  assert.equal(controller.payload.ch_low.platform.length, 64);
  assert.ok(controller.payload.ch_low.brands.length <= 128);
  assert.equal(controller.payload.ch_high.model.length, 64);
  assert.equal(controller.payload.ch_high.platformVersion.length, 64);
  assert.equal(controller.payload.ch_high.architecture.length, 64);

  // If the hidden input is cleared before submit, the bound listener must restore the latest payload (with ch_high).
  harness.hiddenInputs[0].value = "";
  assert.equal(submitListeners.length, 1);
  submitListeners[0]();
  const restored = JSON.parse(harness.hiddenInputs[0].value);
  assert.equal(restored.ch_high.architecture.length, 64);
});
