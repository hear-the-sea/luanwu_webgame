const test = require("node:test");
const assert = require("node:assert/strict");

const LoginPage = require("../login-page.js");

const VALID_COOKIE_1 = "a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6";
const VALID_COOKIE_2 = "z9y8x7w6v5u4t3s2r1q0p9o8n7m6l5k4";

function createLoginHarness(options = {}) {
  const formListeners = {};
  const windowListeners = {};
  const timers = new Map();
  let nextTimerId = 1;
  let reloadCalls = 0;

  const csrfInput = {
    value: options.initialInputToken || "masked-initial-token",
  };
  const csrfMeta = {
    content: options.initialMetaToken || "masked-initial-token",
    setAttribute(name, value) {
      if (name === "content") {
        this.content = value;
      }
    },
  };
  const submitButton = {
    disabled: false,
    textContent: "登录",
    dataset: { submittingText: "登录中…" },
    attributes: {},
    setAttribute(name, value) {
      this.attributes[name] = value;
    },
    removeAttribute(name) {
      delete this.attributes[name];
    },
  };
  const form = {
    dataset: {},
    valid: options.valid !== false,
    checkValidity() {
      return this.valid;
    },
    querySelector(selector) {
      if (selector.includes("data-login-submit")) {
        return submitButton;
      }
      if (selector === 'input[name="csrfmiddlewaretoken"]') {
        return csrfInput;
      }
      return null;
    },
    addEventListener(type, listener) {
      formListeners[type] = listener;
    },
    removeEventListener(type, listener) {
      if (formListeners[type] === listener) {
        delete formListeners[type];
      }
    },
  };

  const documentObj = {
    cookie: options.initialCookie !== undefined ? options.initialCookie : `csrftoken=${VALID_COOKIE_1}`,
    querySelector(selector) {
      if (selector === "form[data-login-form]") {
        return form;
      }
      if (selector === 'meta[name="csrf-token"]') {
        return csrfMeta;
      }
      return null;
    },
    querySelectorAll(selector) {
      if (selector === "form[data-login-form]") {
        return [form];
      }
      return [];
    },
  };

  const windowObj = {
    location: {
      reload() {
        reloadCalls += 1;
      },
    },
    addEventListener(type, listener) {
      windowListeners[type] = listener;
    },
    removeEventListener(type, listener) {
      if (windowListeners[type] === listener) {
        delete windowListeners[type];
      }
    },
  };

  const controller = LoginPage.initLoginPage({
    documentObj,
    windowObj,
    resetDelayMs: options.resetDelayMs || 15000,
    setTimeoutFn(callback, delay) {
      const id = nextTimerId;
      nextTimerId += 1;
      timers.set(id, { callback, delay });
      return id;
    },
    clearTimeoutFn(id) {
      timers.delete(id);
    },
  });

  function dispatchSubmit(extraEvent = {}) {
    let prevented = Boolean(extraEvent.defaultPrevented);
    formListeners.submit({
      defaultPrevented: prevented,
      preventDefault() {
        prevented = true;
      },
    });
    return { prevented };
  }

  return {
    controller,
    documentObj,
    windowObj,
    form,
    submitButton,
    csrfInput,
    csrfMeta,
    formListeners,
    windowListeners,
    timers,
    dispatchSubmit,
    getReloadCalls: () => reloadCalls,
  };
}

test("readCsrfCookie parses csrftoken with or without spaces around semicolons", () => {
  assert.equal(LoginPage.readCsrfCookie(`sessionid=abc; csrftoken=${VALID_COOKIE_1}`), VALID_COOKIE_1);
  assert.equal(LoginPage.readCsrfCookie("other=1;csrftoken=encoded%20tok;foo=bar"), "encoded tok");
  assert.equal(LoginPage.readCsrfCookie("sessionid=abc"), "");
  assert.equal(LoginPage.readCsrfCookie(""), "");
});

test("isValidCsrfToken accepts 32/64-char alphanumeric tokens and rejects malformed values", () => {
  assert.equal(LoginPage.isValidCsrfToken(VALID_COOKIE_1), true);
  assert.equal(LoginPage.isValidCsrfToken(VALID_COOKIE_1 + VALID_COOKIE_2), true);
  assert.equal(LoginPage.isValidCsrfToken("short-token"), false);
  assert.equal(LoginPage.isValidCsrfToken("bad!chars-invalid-length-32-xxxx"), false);
  assert.equal(LoginPage.isValidCsrfToken(""), false);
});

test("first valid submit syncs valid cookie token, disables button, and blocks duplicate submits", () => {
  const harness = createLoginHarness();

  const first = harness.dispatchSubmit();
  assert.equal(first.prevented, false);
  assert.equal(harness.form.dataset.submitting, "1");
  assert.equal(harness.submitButton.disabled, true);
  assert.equal(harness.submitButton.textContent, "登录中…");
  assert.equal(harness.submitButton.attributes["aria-busy"], "true");
  assert.equal(harness.csrfInput.value, VALID_COOKIE_1);
  assert.equal(harness.csrfMeta.content, VALID_COOKIE_1);

  const second = harness.dispatchSubmit();
  assert.equal(second.prevented, true);
  assert.equal(harness.submitButton.disabled, true);
});

test("submit syncs rotated cookie even if cookie changed after load or before init, and keeps input when cookie missing/invalid", () => {
  const harness = createLoginHarness({ initialCookie: `csrftoken=${VALID_COOKIE_1}` });
  harness.documentObj.cookie = `sessionid=xyz; csrftoken=${VALID_COOKIE_2}`;

  const result = harness.dispatchSubmit();
  assert.equal(result.prevented, false);
  assert.equal(harness.csrfInput.value, VALID_COOKIE_2);
  assert.equal(harness.csrfMeta.content, VALID_COOKIE_2);

  const missingCookieHarness = createLoginHarness({ initialCookie: "", initialInputToken: "server-masked-token" });
  missingCookieHarness.dispatchSubmit();
  assert.equal(missingCookieHarness.csrfInput.value, "server-masked-token");

  const malformedCookieHarness = createLoginHarness({ initialCookie: "csrftoken=not-valid", initialInputToken: "server-masked-token" });
  malformedCookieHarness.dispatchSubmit();
  assert.equal(malformedCookieHarness.csrfInput.value, "server-masked-token");
});

test("invalid or already-prevented submit does not lock button", () => {
  const invalidHarness = createLoginHarness({ valid: false });
  assert.equal(invalidHarness.dispatchSubmit().prevented, false);
  assert.equal(invalidHarness.form.dataset.submitting, undefined);
  assert.equal(invalidHarness.submitButton.disabled, false);
  assert.equal(invalidHarness.timers.size, 0);

  const preventedHarness = createLoginHarness();
  assert.equal(preventedHarness.dispatchSubmit({ defaultPrevented: true }).prevented, true);
  assert.equal(preventedHarness.form.dataset.submitting, undefined);
  assert.equal(preventedHarness.submitButton.disabled, false);
});

test("pageshow resets button state and reloads when restored from bfcache", () => {
  const harness = createLoginHarness();
  harness.dispatchSubmit();
  assert.equal(harness.submitButton.disabled, true);

  harness.windowListeners.pageshow({ persisted: false });
  assert.equal(harness.submitButton.disabled, false);
  assert.equal(harness.submitButton.textContent, "登录");
  assert.equal(harness.form.dataset.submitting, undefined);
  assert.equal(harness.getReloadCalls(), 0);

  harness.dispatchSubmit();
  harness.windowListeners.pageshow({ persisted: true });
  assert.equal(harness.submitButton.disabled, false);
  assert.equal(harness.getReloadCalls(), 1);
});

test("fallback timer unlocks stalled submit and pagehide cancels timer", () => {
  const harness = createLoginHarness({ resetDelayMs: 5000 });
  harness.dispatchSubmit();
  assert.equal(harness.timers.size, 1);

  const [[timerId, timer]] = Array.from(harness.timers.entries());
  assert.equal(timer.delay, 5000);
  harness.timers.delete(timerId);
  timer.callback();
  assert.equal(harness.submitButton.disabled, false);
  assert.equal(harness.submitButton.textContent, "登录");
  assert.equal(harness.form.dataset.submitting, undefined);

  harness.dispatchSubmit();
  assert.equal(harness.timers.size, 1);
  harness.windowListeners.pagehide();
  assert.equal(harness.timers.size, 0);
});
