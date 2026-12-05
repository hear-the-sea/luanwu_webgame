const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const SCRIPT_PATH = path.resolve(__dirname, "..", "warehouse-item-pool.js");
const SCRIPT_SOURCE = fs.readFileSync(SCRIPT_PATH, "utf8");

function makeInput({ key, owned, priority, disabled = false }) {
  return {
    value: "0",
    disabled,
    dataset: { itemKey: key, owned: String(owned), autoPriority: String(priority) },
    closest(selector) {
      return selector === ".js-item-pool-input" ? this : null;
    },
    getClientRects() {
      return [{ width: 10, height: 10 }];
    },
    focus() {},
  };
}

function createModalEnv({ targetTotal = 200, hasEnough = true, inputs = [] }) {
  const listeners = new Map();
  const submitButton = { disabled: true, focus() {}, getClientRects: () => [{ width: 10, height: 10 }] };
  const closeButton = { focusCalls: 0, focus() { this.focusCalls += 1; }, getClientRects: () => [{ width: 10, height: 10 }] };
  const selectedEl = { textContent: "0" };
  const form = {
    dataset: { targetTotal: String(targetTotal), hasEnough: hasEnough ? "true" : "false" },
    reset() {
      inputs.forEach((i) => {
        i.value = "0";
      });
    },
  };
  const modal = {
    id: "item-pool-modal-1-unbound",
    isConnected: true,
    style: { display: "none" },
    dataset: {},
    attrs: {},
    setAttribute(name, value) {
      this.attrs[name] = value;
    },
    querySelector(selector) {
      if (selector === "form") return form;
      if (selector === "[data-item-pool-selected]") return selectedEl;
      if (selector === ".js-item-pool-submit") return submitButton;
      if (selector === ".js-close-item-pool-modal") return closeButton;
      return null;
    },
    querySelectorAll(selector) {
      if (selector === ".js-item-pool-input") return inputs;
      if (selector === "button:not(:disabled), input:not(:disabled)") return [closeButton, ...inputs, submitButton];
      return [];
    },
    addEventListener(type, handler) {
      listeners.set(`modal:${type}`, handler);
    },
  };
  const trigger = {
    dataset: { itemPoolModal: modal.id },
    focusCalls: 0,
    focus() {
      this.focusCalls += 1;
    },
    addEventListener(type, handler) {
      listeners.set(`trigger:${type}`, handler);
    },
  };

  const document = {
    body: { style: { overflow: "" } },
    activeElement: null,
    getElementById(id) {
      return id === modal.id ? modal : null;
    },
    querySelectorAll(selector) {
      if (selector === ".js-open-item-pool-modal") return [trigger];
      if (selector === ".js-item-pool-modal") return [modal];
      return [];
    },
    addEventListener(type, handler) {
      listeners.set(`doc:${type}`, handler);
    },
  };

  vm.runInNewContext(SCRIPT_SOURCE, { document });
  listeners.get("doc:DOMContentLoaded")();

  return { modal, trigger, inputs, submitButton, selectedEl, listeners };
}

test("warehouse item pool modal autofills prioritizing occupied unique purples over orange card", () => {
  const inputs = [
    makeInput({ key: "sengoku_card_oda_nobunaga", owned: 100, priority: 3 }),
    makeInput({ key: "sengoku_card_uesugi_kenshin", owned: 120, priority: 2 }),
    makeInput({ key: "sengoku_card_tokugawa_ieyasu", owned: 110, priority: 1 }),
  ];
  const env = createModalEnv({ targetTotal: 200, hasEnough: true, inputs });

  env.listeners.get("trigger:click")();

  assert.equal(env.modal.style.display, "flex");
  assert.equal(env.selectedEl.textContent, "200");
  assert.equal(env.submitButton.disabled, false);
  // 优先用满已仕官的德川家康 110 张，再用在野的上杉谦信 90 张，不动织田信长橙卡
  assert.equal(inputs[2].value, "110");
  assert.equal(inputs[1].value, "90");
  assert.equal(inputs[0].value, "0");
});

test("warehouse item pool modal disables submit when sum mismatches target and clamps over-owned input", () => {
  const inputs = [
    makeInput({ key: "sengoku_card_tokugawa_ieyasu", owned: 120, priority: 1 }),
    makeInput({ key: "sengoku_card_uesugi_kenshin", owned: 100, priority: 2 }),
  ];
  const env = createModalEnv({ targetTotal: 200, hasEnough: true, inputs });

  env.listeners.get("trigger:click")();
  inputs[0].value = "999";
  inputs[1].value = "10";
  env.listeners.get("modal:input")({ target: inputs[0] });

  assert.equal(inputs[0].value, "120");
  assert.equal(env.selectedEl.textContent, "130");
  assert.equal(env.submitButton.disabled, true);
});
