const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const pvpTravel = require("../pvp-travel.js");
const { initRaidConfigPage } = require("../raid-config-page.js");
const { initGuildPvpPage } = require("../guild-pvp-page.js");

function createClassList() {
  const classes = new Set();
  return {
    add: (name) => classes.add(name),
    remove: (name) => classes.delete(name),
    toggle: (name, force) => {
      if (force === undefined ? !classes.has(name) : force) classes.add(name);
      else classes.delete(name);
    },
    contains: (name) => classes.has(name),
  };
}

function createEl({ value = "", checked = false, dataset = {}, max = "", attrs = {} } = {}) {
  const listeners = new Map();
  return {
    value,
    checked,
    max,
    disabled: false,
    textContent: "",
    dataset: { ...dataset },
    classList: createClassList(),
    submitted: 0,
    getAttribute: (name) => (name in attrs ? attrs[name] : null),
    setAttribute: (name, nextVal) => {
      attrs[name] = String(nextVal);
    },
    addEventListener(type, handler) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(handler);
      this[`on_${type}`] = handler;
    },
    dispatch(type, event = { preventDefault() {} }) {
      return Promise.all((listeners.get(type) || []).map((fn) => fn(event)));
    },
    submit() {
      this.submitted += 1;
    },
  };
}

test("guest detail forget skill form requires danger confirmation before submitting", async () => {
  const dangerCalls = [];
  let confirmResult = false;
  const forgetForm = createEl({ attrs: { "data-skill-name": "破军斩" } });
  const detailRoot = { dataset: {} };
  const docStub = {
    readyState: "complete",
    querySelector: (selector) => (selector === ".guest-detail" ? detailRoot : null),
    querySelectorAll: (selector) => (selector === ".forget-skill-form" ? [forgetForm] : []),
    addEventListener(type, cb) {
      if (type === "DOMContentLoaded") cb();
    },
    getElementById: () => null,
  };
  const winStub = {
    document: docStub,
    gameDialog: {
      async danger(message, options) {
        dangerCalls.push({ message, options });
        return confirmResult;
      },
    },
    setTimeout,
    clearTimeout,
    addEventListener() {},
  };
  const script = fs.readFileSync(path.join(__dirname, "../guest-detail.js"), "utf8");
  vm.runInContext(script, vm.createContext({ window: winStub, document: docStub, console, URL, FormData: function () {}, fetch() {}, alert() {} }));

  await forgetForm.dispatch("submit");
  assert.equal(dangerCalls.length, 1);
  assert.match(dangerCalls[0].message, /永久遗忘该技能且不返还技能书/);
  assert.match(dangerCalls[0].message, /破军斩/);
  assert.equal(forgetForm.submitted, 0);

  confirmResult = true;
  await forgetForm.dispatch("submit");
  assert.equal(forgetForm.submitted, 1);
});

test("calculateMissionTravelTime matches unified agility curve, march buffs, floor, and timeScale", () => {
  assert.equal(
    pvpTravel.calculateMissionTravelTime({ baseTime: 600, guestAgilities: [0] }).scaledSeconds,
    600
  );
  assert.equal(
    pvpTravel.calculateMissionTravelTime({ baseTime: 600, guestAgilities: [120] }).scaledSeconds,
    540
  );
  assert.equal(
    pvpTravel.calculateMissionTravelTime({ baseTime: 600, guestAgilities: [720, 900] }).scaledSeconds,
    240
  );
  assert.equal(
    pvpTravel.calculateMissionTravelTime({
      baseTime: 600,
      guestAgilities: [240],
      marchSpeedBonus: 0.25,
      marchTimeMultiplier: 0.8,
    }).scaledSeconds,
    Math.trunc(Math.trunc((600 * 0.8) / 1.25) * 0.8)
  );
  assert.equal(
    pvpTravel.calculateMissionTravelTime({ baseTime: 15, guestAgilities: [720], timeScale: 10 }).scaledSeconds,
    10
  );
});

test("tasks page prioritizes healthy guests on select-all and updates live travel preview", () => {
  const source = fs.readFileSync(path.resolve(__dirname, "..", "tasks-page.js"), "utf8");
  const guestInputs = [
    createEl({ value: "1", dataset: { agility: "0", troopCapacity: "100", healthy: "0" } }),
    createEl({ value: "2", dataset: { agility: "200", troopCapacity: "150", healthy: "1" } }),
    createEl({ value: "3", dataset: { agility: "400", troopCapacity: "200", healthy: "1" } }),
  ];
  const selectedCount = createEl();
  const troopTotal = createEl();
  const troopCapacity = createEl();
  const capacityStatus = createEl();
  const travelOneway = createEl();
  const travelRoundtrip = createEl();
  const avgAgility = createEl();
  const submitButton = createEl();
  const selectAllButton = createEl();
  const clearGuestsButton = createEl();
  const singleMap = new Map([
    ["#selected-guest-count", selectedCount],
    ["[data-task-troop-total]", troopTotal],
    ["[data-task-troop-capacity]", troopCapacity],
    ["[data-task-capacity-status]", capacityStatus],
    ["[data-task-travel-oneway]", travelOneway],
    ["[data-task-travel-roundtrip]", travelRoundtrip],
    ["[data-task-avg-agility]", avgAgility],
    ["[data-task-submit]", submitButton],
    ["[data-task-select-all]", selectAllButton],
    ["[data-task-clear-guests]", clearGuestsButton],
  ]);
  const multiMap = new Map([
    ["[data-task-guest]", guestInputs],
    ["[data-task-troop]", []],
    ["[data-task-adjust]", []],
    ["[data-task-fill]", []],
  ]);
  const form = createEl({
    dataset: {
      maxSquadSize: "2",
      missionBaseTime: "600",
      missionMarchBonus: "0",
      missionMarchMult: "1",
      missionTimeScale: "1",
    },
  });
  form.querySelector = (sel) => singleMap.get(sel) || null;
  form.querySelectorAll = (sel) => multiMap.get(sel) || [];
  const docListeners = new Map();
  const doc = {
    addEventListener: (type, fn) => docListeners.set(type, fn),
    querySelector: (sel) => (sel === ".tw-mission-tabs" ? {} : sel === "[data-task-loadout]" ? form : null),
    querySelectorAll: () => [],
  };
  const win = Object.assign(new EventTarget(), { PvpTravel: pvpTravel, gameAlert() {} });
  vm.runInNewContext(source, { document: doc, window: win, Event }, { filename: "tasks-page.js" });
  docListeners.get("DOMContentLoaded")();

  selectAllButton.on_click();
  assert.deepEqual(guestInputs.map((g) => g.checked), [false, true, true]);
  assert.equal(avgAgility.textContent, "300");
  assert.equal(travelOneway.textContent, "7分钟30秒");
  assert.equal(travelRoundtrip.textContent, "15分钟");
});

test("raid config recalculates troop summary and travel preview immediately on input", () => {
  const guestInput = createEl({ checked: true, value: "1", dataset: { agility: "0", troopCapacity: "500" } });
  const troopInput = createEl({ value: "0", max: "500", dataset: { troopKey: "guard", max: "500", previousValue: "0" } });
  const selectedCount = createEl();
  const summaryGuests = createEl();
  const summaryTroops = createEl();
  const troopCapacity = createEl();
  const capacityStatus = createEl();
  const intelTravel = createEl();
  const summaryArrival = createEl();
  const summaryReturn = createEl();
  const submitButton = createEl();
  const singleMap = new Map([
    ["[data-raid-selected-count]", selectedCount],
    ["[data-raid-summary-guests]", summaryGuests],
    ["[data-raid-summary-troops]", summaryTroops],
    ["[data-raid-troop-capacity]", troopCapacity],
    ["[data-raid-capacity-status]", capacityStatus],
    ["[data-raid-intel-travel]", intelTravel],
    ["[data-raid-summary-arrival]", summaryArrival],
    ["[data-raid-summary-return]", summaryReturn],
    ["[data-raid-submit]", submitButton],
  ]);
  const multiMap = new Map([
    ["[data-raid-guest]", [guestInput]],
    ["[data-raid-troop]", [troopInput]],
    ["[data-raid-adjust]", []],
    ["[data-raid-fill]", []],
  ]);
  const root = createEl({
    dataset: {
      maxSquadSize: "2",
      pvpRouteSeconds: "1800",
      pvpRegionFactor: "1.5",
      pvpMarchFactor: "1",
      pvpTimeScale: "1",
    },
  });
  root.querySelector = (sel) => singleMap.get(sel) || null;
  root.querySelectorAll = (sel) => multiMap.get(sel) || [];
  const doc = { querySelector: (sel) => (sel === "[data-raid-config-page]" ? root : null) };

  initRaidConfigPage(doc, {});
  const initialArrival = summaryArrival.textContent;
  troopInput.value = "400";
  troopInput.on_input();
  assert.equal(summaryTroops.textContent, "400");
  assert.notEqual(summaryArrival.textContent, initialArrival);
  assert.equal(intelTravel.textContent, summaryArrival.textContent);
});

test("guild pvp quick buttons support +10, -10, fill, and zero with live updates", () => {
  const radio = createEl({ value: "1", checked: true });
  const targetOption = createEl({ dataset: { targetId: "1", displayStatus: "attackable", targetRegion: "qi", targetSearch: "alpha" } });
  targetOption.querySelector = (sel) => (sel === "[data-target-radio]" ? radio : null);
  const guest = createEl({ checked: true, dataset: { agility: "100", troopCapacity: "50" } });
  const troop = createEl({ value: "0", max: "120", dataset: { troopKey: "guard" } });
  const plusTen = createEl({ dataset: { adjustTroop: "10", troopKey: "guard" } });
  const minusTen = createEl({ dataset: { adjustTroop: "-10", troopKey: "guard" } });
  const fillBtn = createEl({ dataset: { fillTroop: "guard" } });
  const zeroBtn = createEl({ dataset: { zeroTroop: "guard" } });
  const troopSummary = createEl();
  const capacityStatus = createEl();
  const arrival = createEl();
  const ret = createEl();
  const submit = createEl();
  const root = createEl({
    dataset: {
      dispatchLimit: "2",
      defaultTargetId: "1",
      pvpBaseSeconds: "3600",
      pvpMarchFactor: "1",
      pvpTimeScale: "1",
    },
  });
  root.querySelector = (sel) => ({
    "[data-guild-troop-summary]": troopSummary,
    "[data-guild-capacity-status]": capacityStatus,
    "[data-guild-travel-arrival]": arrival,
    "[data-guild-travel-return]": ret,
    "[data-launch-submit]": submit,
  })[sel] || null;
  root.querySelectorAll = (sel) => ({
    "[data-target-option]": [targetOption],
    "[data-target-radio]": [radio],
    "[data-guest-option]": [guest],
    "[data-troop-input]": [troop],
    "[data-adjust-troop]": [plusTen, minusTen],
    "[data-fill-troop]": [fillBtn],
    "[data-zero-troop]": [zeroBtn],
  })[sel] || [];

  initGuildPvpPage({ querySelector: (sel) => (sel === "[data-guild-pvp-page]" ? root : null) });

  plusTen.on_click();
  assert.equal(troop.value, "10");
  assert.equal(troopSummary.textContent, "10 / 50");

  minusTen.on_click();
  assert.equal(troop.value, "0");

  // 选满按当前队伍剩余带兵上限 50 截断，不超过库存 120 且不超带兵
  fillBtn.on_click();
  assert.equal(troop.value, "50");
  assert.equal(troopSummary.textContent, "50 / 50");
  assert.equal(submit.disabled, false);

  zeroBtn.on_click();
  assert.equal(troop.value, "0");
  assert.equal(troopSummary.textContent, "0 / 50");
});

test("work page recall confirm clarifies action points are not refunded", async () => {
  const calls = [];
  const form = createEl();
  const doc = {
    querySelectorAll: (sel) => (sel === ".recall-form" ? [form] : []),
    addEventListener() {},
  };
  const win = {
    gameDialog: {
      async danger(message, options) {
        calls.push({ message, options });
        return false;
      },
    },
  };
  const script = fs.readFileSync(path.join(__dirname, "../work-page.js"), "utf8");
  vm.runInContext(script, vm.createContext({ window: win, document: doc, console }));

  await form.dispatch("submit");
  assert.equal(calls.length, 1);
  assert.match(calls[0].message, /不退还已消耗的行动力/);
  assert.equal(form.submitted, 0);
});

test("production cost preview formats hm duration and fills max quantity", () => {
  const input = createEl({
    value: "1",
    max: "120",
    dataset: {
      unitDuration: "60",
      durationTarget: "duration-dao",
      durationFormat: "hm",
    },
  });
  const durationEl = createEl();
  const maxBtn = createEl({
    dataset: {
      quantityMaxTarget: "quantity-dao",
      maxQuantity: "120",
    },
  });
  const doc = {
    querySelectorAll: (sel) => {
      if (sel.includes("data-duration-target")) return [input];
      if (sel === "[data-quantity-max-target]") return [maxBtn];
      return [];
    },
    getElementById: (id) => {
      if (id === "quantity-dao") return input;
      if (id === "duration-dao") return durationEl;
      return null;
    },
    addEventListener() {},
  };
  const script = fs.readFileSync(path.join(__dirname, "../production-cost-preview.js"), "utf8");
  vm.runInContext(script, vm.createContext({ document: doc }));

  maxBtn.on_click();
  assert.equal(input.value, "120");
  assert.equal(durationEl.textContent, "2小时0分钟");

  input.value = "3";
  input.on_input();
  assert.equal(durationEl.textContent, "0小时3分钟");
});
