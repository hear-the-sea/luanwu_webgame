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
