const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

function createElement({ id = "", dataset = {}, style = {}, action = "", textContent = "" } = {}) {
  const listeners = new Map();
  return {
    id,
    dataset,
    style,
    action,
    textContent,
    disabled: false,
    addEventListener(type, listener) {
      listeners.set(type, listener);
    },
    dispatchEvent(event) {
      const listener = listeners.get(event.type);
      if (listener) {
        listener.call(this, event);
      }
    },
    querySelector() {
      return null;
    },
    querySelectorAll() {
      return [];
    },
  };
}

test("guest roster salary button still works after partial navigation load", () => {
  const scriptPath = path.resolve(__dirname, "..", "guest-roster.js");
  const scriptSource = fs.readFileSync(scriptPath, "utf8");

  const salaryModal = createElement({ id: "salary-modal", style: { display: "none" } });
  const salaryForm = createElement({ id: "salary-form" });
  const salaryGuestName = createElement({ id: "salary-guest-name" });
  const salaryAmount = createElement({ id: "salary-amount" });
  const salaryConfirmBtn = createElement({ id: "salary-confirm-btn" });
  const dashboardRoot = createElement({ id: "dashboard-root", dataset: {} });
  const salaryButton = createElement({
    dataset: {
      guestId: "42",
      guestName: "测试门客",
      salary: "88",
      canPay: "true",
    },
  });

  const documentListeners = new Map();
  const elementById = new Map([
    ["salary-modal", salaryModal],
    ["salary-form", salaryForm],
    ["salary-guest-name", salaryGuestName],
    ["salary-amount", salaryAmount],
    ["salary-confirm-btn", salaryConfirmBtn],
  ]);

  const documentObj = {
    getElementById(id) {
      return elementById.get(id) || null;
    },
    querySelectorAll(selector) {
      if (selector === ".open-salary-modal") {
        return [salaryButton];
      }
      return [];
    },
    querySelector(selector) {
      if (selector === ".dashboard") {
        return dashboardRoot;
      }
      return null;
    },
    addEventListener(type, listener) {
      documentListeners.set(type, listener);
    },
    dispatchEvent(event) {
      const listener = documentListeners.get(event.type);
      if (listener) {
        listener.call(this, event);
      }
      return true;
    },
    createElement() {
      return createElement();
    },
    body: {
      appendChild(node) {
        return node;
      },
      insertBefore(node) {
        return node;
      },
    },
  };

  const context = {
    console,
    document: documentObj,
    window: {
      setTimeout,
      confirm() {
        return true;
      },
    },
    FormData,
    fetch: async () => ({ json: async () => ({ success: true }) }),
  };
  context.window.window = context.window;
  context.window.document = documentObj;
  vm.createContext(context);

  vm.runInContext(scriptSource, context, { filename: "guest-roster.js" });

  documentObj.dispatchEvent({ type: "partial-nav:loaded" });
  salaryButton.dispatchEvent({ type: "click" });

  assert.equal(salaryModal.style.display, "flex");
  assert.equal(salaryForm.action, "/guests/42/pay-salary/");
  assert.equal(salaryGuestName.textContent, "测试门客");
  assert.equal(salaryAmount.textContent, "88 银两");
  assert.equal(salaryConfirmBtn.disabled, false);
});

test("heal-all form prevents double submit, resets on cancel, and clears state on persisted pageshow without leaking listeners", async () => {
  const scriptPath = path.resolve(__dirname, "..", "guest-roster.js");
  const scriptSource = fs.readFileSync(scriptPath, "utf8");

  let resolveConfirm = null;
  let confirmCalls = 0;
  let submitCalls = 0;

  const submitButton = createElement({ textContent: "一键疗伤 (3人)" });
  const healAllForm = createElement({
    id: "heal-all-guests-form",
    dataset: { count: "3", medicineQuantity: "10" },
  });
  healAllForm.querySelector = (selector) => (selector === 'button[type="submit"]' ? submitButton : null);
  healAllForm.submit = () => {
    submitCalls += 1;
  };

  let dashboardRoot = createElement({ id: "dashboard-root", dataset: {} });
  const documentListeners = new Map();
  const windowListeners = new Map();
  let pageshowRegistrations = 0;

  const documentObj = {
    getElementById(id) {
      return id === "heal-all-guests-form" ? healAllForm : null;
    },
    querySelectorAll() {
      return [];
    },
    querySelector(selector) {
      return selector === ".dashboard" ? dashboardRoot : null;
    },
    addEventListener(type, listener) {
      documentListeners.set(type, listener);
    },
    dispatchEvent(event) {
      const listener = documentListeners.get(event.type);
      if (listener) {
        listener.call(this, event);
      }
      return true;
    },
    createElement() {
      return createElement();
    },
    body: {
      appendChild(node) {
        return node;
      },
      insertBefore(node) {
        return node;
      },
    },
  };

  const context = {
    console,
    document: documentObj,
    window: {
      setTimeout,
      addEventListener(type, listener) {
        if (type === "pageshow") {
          pageshowRegistrations += 1;
        }
        windowListeners.set(type, listener);
      },
      gameConfirm() {
        confirmCalls += 1;
        return new Promise((resolve) => {
          resolveConfirm = resolve;
        });
      },
    },
    FormData,
    fetch: async () => ({ json: async () => ({ success: true }) }),
  };
  context.window.window = context.window;
  context.window.document = documentObj;
  vm.createContext(context);

  vm.runInContext(scriptSource, context, { filename: "guest-roster.js" });
  documentObj.dispatchEvent({ type: "partial-nav:loaded" });
  // Simulate navigating back via partial-nav with a fresh dashboard root.
  dashboardRoot = createElement({ id: "dashboard-root-2", dataset: {} });
  documentObj.dispatchEvent({ type: "partial-nav:loaded" });
  assert.equal(pageshowRegistrations, 1);

  // Cancel path: blocks re-entry while confirm modal is open, then resets cleanly.
  healAllForm.dispatchEvent({ type: "submit", preventDefault() {} });
  healAllForm.dispatchEvent({ type: "submit", preventDefault() {} });
  assert.equal(confirmCalls, 1);
  assert.equal(healAllForm.dataset.submitting, "1");
  resolveConfirm(false);
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(healAllForm.dataset.submitting, undefined);
  assert.equal(submitCalls, 0);
  assert.equal(submitButton.disabled, false);

  // Confirm path: locks button and ignores subsequent submits until bfcache pageshow.
  healAllForm.dispatchEvent({ type: "submit", preventDefault() {} });
  resolveConfirm(true);
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(submitCalls, 1);
  assert.equal(submitButton.disabled, true);
  assert.equal(submitButton.textContent, "疗伤中…");

  healAllForm.dispatchEvent({ type: "submit", preventDefault() {} });
  assert.equal(confirmCalls, 2);
  assert.equal(submitCalls, 1);

  windowListeners.get("pageshow")({ persisted: true });
  assert.equal(healAllForm.dataset.submitting, undefined);
  assert.equal(submitButton.disabled, false);
  assert.equal(submitButton.textContent, "一键疗伤 (3人)");
});
