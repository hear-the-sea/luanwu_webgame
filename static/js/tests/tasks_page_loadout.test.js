const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

function element({ dataset = {}, value = "", checked = false } = {}) {
  const classes = new Set();
  const events = new EventTarget();
  return {
    dataset: { ...dataset },
    value,
    checked,
    disabled: false,
    textContent: "",
    classList: {
      toggle(name, active) {
        if (active) classes.add(name);
        else classes.delete(name);
      },
      contains(name) {
        return classes.has(name);
      },
    },
    addEventListener(type, handler, options) {
      this[`on_${type}`] = handler;
      events.addEventListener(type, handler, options);
    },
    dispatchEvent(event) {
      return events.dispatchEvent(event);
    },
    setAttribute(name, value) {
      this[name] = value;
    },
  };
}

function createLoadoutHarness(rescueEnergy) {
  const source = fs.readFileSync(path.resolve(__dirname, "..", "tasks-page.js"), "utf8");
  const alerts = [];
  const guestInputs = [100, 150, 200].map((capacity) => element({
    dataset: { troopCapacity: String(capacity) },
  }));
  const troopInput = element({ dataset: { troopKey: "guard", max: "500" }, value: "0" });
  const archerInput = element({ dataset: { troopKey: "archer", max: "12" }, value: "0" });
  const emptyTroopInput = element({ dataset: { troopKey: "empty", max: "0" }, value: "0" });
  const selectedCount = element();
  const troopTotal = element();
  const troopCapacity = element();
  const capacityStatus = element();
  const submitButton = element();
  const rescueButton = rescueEnergy === undefined ? null : element({ dataset: { ready: String(rescueEnergy) } });
  const submissions = [];
  const selectAllButton = element();
  const clearGuestsButton = element();
  const oneEachTroopsButton = element();
  const clearTroopsButton = element();
  const fillButton = element({ dataset: { taskFill: "guard" } });
  const plusTenButton = element({ dataset: { taskAdjust: "10", troopKey: "guard" } });
  const minusTenButton = element({ dataset: { taskAdjust: "-10", troopKey: "guard" } });
  const singleSelectors = new Map([
    ["#selected-guest-count", selectedCount],
    ["[data-task-troop-total]", troopTotal],
    ["[data-task-troop-capacity]", troopCapacity],
    ["[data-task-capacity-status]", capacityStatus],
    ["[data-task-submit]", submitButton],
    ["[data-rescue-button]", rescueButton],
    ["[data-task-select-all]", selectAllButton],
    ["[data-task-clear-guests]", clearGuestsButton],
    ["[data-task-one-each-troops]", oneEachTroopsButton],
    ["[data-task-clear-troops]", clearTroopsButton],
  ]);
  const multiSelectors = new Map([
    ["[data-task-guest]", guestInputs],
    ["[data-task-troop]", [troopInput, archerInput, emptyTroopInput]],
    ["[data-task-adjust]", [plusTenButton, minusTenButton]],
    ["[data-task-fill]", [fillButton]],
  ]);
  const form = element({ dataset: { maxSquadSize: "2" } });
  form.querySelector = (selector) => selector === "[data-ning]:checked"
    ? guestInputs.find((guest, index) => index === 0 && guest.checked)
    : singleSelectors.get(selector) || null;
  form.reportValidity = () => true;
  form.appendChild = (input) => { form.mode = input; };
  form.requestSubmit = () => submissions.push(form.mode?.value);
  form.querySelectorAll = (selector) => multiSelectors.get(selector) || [];

  const documentListeners = new Map();
  const document = {
    createElement: () => ({ remove() { form.mode = null; } }),
    addEventListener(type, handler) {
      documentListeners.set(type, handler);
    },
    querySelector(selector) {
      if (selector === ".tw-mission-tabs") return {};
      if (selector === "[data-task-loadout]") return form;
      return null;
    },
    querySelectorAll() {
      return [];
    },
  };
  const window = Object.assign(new EventTarget(), {
    gameAlert(message) {
      alerts.push(message);
    },
  });
  vm.runInNewContext(source, { document, window, Event }, { filename: "tasks-page.js" });
  documentListeners.get("DOMContentLoaded")();

  return {
    alerts,
    window,
    rescueButton,
    submissions,
    archerInput,
    capacityStatus,
    clearGuestsButton,
    clearTroopsButton,
    emptyTroopInput,
    fillButton,
    form,
    guestInputs,
    minusTenButton,
    oneEachTroopsButton,
    plusTenButton,
    selectAllButton,
    selectedCount,
    submitButton,
    troopCapacity,
    troopInput,
    troopTotal,
    pageShow(persisted) {
      const event = new Event("pageshow");
      event.persisted = persisted;
      window.dispatchEvent(event);
    },
  };
}

test("抢亲只在满正气、选中宁采臣并确认后提交，普通出征不继承抢亲标记", async () => {
  const low = createLoadoutHarness(199);
  low.selectAllButton.on_click();
  assert.equal(low.rescueButton.disabled, true);
  const ready = createLoadoutHarness(200);
  ready.guestInputs[1].checked = true;
  ready.guestInputs[1].on_change();
  await ready.rescueButton.on_click();
  assert.match(ready.alerts[0], /宁采臣/);
  ready.selectAllButton.on_click();
  ready.window.gameConfirm = async () => false;
  await ready.rescueButton.on_click();
  assert.deepEqual(ready.submissions, []);
  ready.window.gameConfirm = async () => true;
  await ready.rescueButton.on_click();
  ready.form.requestSubmit();
  assert.deepEqual(ready.submissions, ["1", undefined]);
});

test("mission quick selection respects the squad cap and updates troop capacity", () => {
  const harness = createLoadoutHarness();
  assert.equal(harness.submitButton.disabled, true);

  harness.selectAllButton.on_click();
  assert.deepEqual(harness.guestInputs.map((input) => input.checked), [true, true, false]);
  assert.equal(harness.selectedCount.textContent, "2");
  assert.equal(harness.troopCapacity.textContent, "250");
  assert.equal(harness.submitButton.disabled, false);

  harness.guestInputs[2].checked = true;
  harness.guestInputs[2].on_change();
  assert.equal(harness.guestInputs[2].checked, false);
  assert.equal(harness.alerts.length, 1);

  harness.clearGuestsButton.on_click();
  assert.equal(harness.selectedCount.textContent, "0");
  assert.equal(harness.submitButton.disabled, true);
  assert.equal(harness.capacityStatus.hidden, true);
  assert.equal(harness.capacityStatus.textContent, "");
});

test("configuring troops before selecting guests prompts the player and keeps inputs at 0", () => {
  const harness = createLoadoutHarness();

  harness.plusTenButton.on_click();
  assert.equal(harness.troopInput.value, "0");
  assert.equal(harness.troopTotal.textContent, "0");
  assert.deepEqual(harness.alerts, ["请先选择门客"]);

  harness.fillButton.on_click();
  assert.equal(harness.troopInput.value, "0");
  assert.deepEqual(harness.alerts, ["请先选择门客", "请先选择门客"]);

  harness.oneEachTroopsButton.on_click();
  assert.equal(harness.troopInput.value, "0");
  assert.equal(harness.archerInput.value, "0");
  assert.deepEqual(harness.alerts, ["请先选择门客", "请先选择门客", "请先选择门客"]);

  harness.troopInput.value = "15";
  harness.troopInput.on_input();
  assert.equal(harness.troopInput.value, "0");
  assert.equal(harness.alerts.length, 4);
  // Subsequent change event after reset to 0 should not fire a duplicate prompt.
  harness.troopInput.on_change();
  assert.equal(harness.alerts.length, 4);

  harness.minusTenButton.on_click();
  assert.equal(harness.troopInput.value, "0");
  assert.equal(harness.alerts.length, 4);
});

test("troop inputs and buttons clamp automatically to remaining capacity and inventory max", () => {
  const harness = createLoadoutHarness();
  harness.selectAllButton.on_click();
  assert.equal(harness.troopCapacity.textContent, "250");

  // Fill respects remaining capacity (250) rather than exceeding with inventory max (500).
  harness.fillButton.on_click();
  assert.equal(harness.troopInput.value, "250");
  assert.equal(harness.troopTotal.textContent, "250");
  assert.equal(harness.capacityStatus.hidden, true);
  assert.equal(harness.capacityStatus.textContent, "");
  assert.equal(harness.submitButton.disabled, false);

  // Typing a value over the limit clamps immediately on input.
  harness.troopInput.value = "999";
  harness.troopInput.on_input();
  assert.equal(harness.troopInput.value, "250");
  assert.equal(harness.troopTotal.textContent, "250");

  // Inventory max still caps troops when remaining capacity is larger.
  harness.troopInput.value = "200";
  harness.troopInput.on_input();
  harness.archerInput.value = "30";
  harness.archerInput.on_input();
  assert.equal(harness.archerInput.value, "12");
  assert.equal(harness.troopTotal.textContent, "212");

  // Empty string mid-typing is tolerated and normalized to 0 on change.
  harness.archerInput.value = "";
  harness.archerInput.on_input();
  assert.equal(harness.archerInput.value, "");
  assert.equal(harness.troopTotal.textContent, "200");
  harness.archerInput.on_change();
  assert.equal(harness.archerInput.value, "0");

  // Unchecking a guest flags over-limit; adjusting snaps back within new capacity.
  harness.guestInputs[1].checked = false;
  harness.guestInputs[1].on_change();
  assert.equal(harness.capacityStatus.hidden, false);
  assert.equal(harness.capacityStatus.classList.contains("is-over-limit"), true);
  assert.equal(harness.capacityStatus.textContent, "已超出带兵上限 100 人");
  assert.equal(harness.submitButton.disabled, true);

  harness.minusTenButton.on_click();
  assert.equal(harness.troopInput.value, "100");
  assert.equal(harness.capacityStatus.hidden, true);
  assert.equal(harness.submitButton.disabled, false);
  harness.clearTroopsButton.on_click();
  assert.equal(harness.troopInput.value, "0");
  assert.equal(harness.submitButton.disabled, false);
});

test("one-each troop button sets available troops to 1 within capacity and skips empty or disabled inputs", () => {
  const harness = createLoadoutHarness();
  harness.selectAllButton.on_click();
  harness.troopInput.value = "25";
  harness.emptyTroopInput.value = "3";

  harness.oneEachTroopsButton.on_click();

  assert.equal(harness.troopInput.value, "1");
  assert.equal(harness.archerInput.value, "1");
  assert.equal(harness.emptyTroopInput.value, "0");
  assert.equal(harness.troopTotal.textContent, "2");
  assert.equal(harness.capacityStatus.hidden, true);
  assert.equal(harness.capacityStatus.textContent, "");
  assert.equal(harness.submitButton.disabled, false);

  harness.archerInput.disabled = true;
  harness.archerInput.value = "5";
  harness.oneEachTroopsButton.on_click();
  assert.equal(harness.troopInput.value, "1");
  assert.equal(harness.archerInput.value, "5");
  assert.equal(harness.emptyTroopInput.value, "0");
  assert.equal(harness.troopTotal.textContent, "6");

  // Capacity tighter than available troop count still caps one-each allocation.
  harness.archerInput.disabled = false;
  harness.guestInputs[1].checked = false;
  harness.guestInputs[0].dataset.troopCapacity = "1";
  harness.guestInputs[1].on_change();
  harness.oneEachTroopsButton.on_click();
  assert.equal(harness.troopInput.value, "1");
  assert.equal(harness.archerInput.value, "0");
  assert.equal(harness.troopTotal.textContent, "1");

  harness.clearTroopsButton.on_click();
  assert.equal(harness.troopInput.value, "0");
  assert.equal(harness.archerInput.value, "0");
  assert.equal(harness.troopTotal.textContent, "0");
});

for (const [troops, overCapacity] of [[50, false], [200, true]]) {
  test(`persisted pageshow recomputes ${troops} troop loadout from restored controls`, () => {
    const harness = createLoadoutHarness();
    harness.selectAllButton.on_click();
    // Restored controls must be recalculated from current values, not stale counters.
    harness.guestInputs[1].checked = false;
    harness.troopInput.value = String(troops);

    harness.pageShow(true);

    assert.equal(harness.submitButton.disabled, overCapacity);
    assert.equal(harness.selectedCount.textContent, "1");
    assert.equal(harness.troopCapacity.textContent, "100");
    assert.equal(harness.troopTotal.textContent, String(troops));
    assert.equal(harness.capacityStatus.classList.contains("is-over-limit"), overCapacity);
  });
}
