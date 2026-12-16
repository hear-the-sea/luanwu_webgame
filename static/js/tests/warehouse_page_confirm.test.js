const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

function readScript(relativePath) {
  return fs.readFileSync(path.resolve(__dirname, "..", relativePath), "utf8");
}

function createWarehouseTestEnv({
  confirmText = "确认使用卷轴？",
  worldUniqueStatusSummary = "",
  worldUniqueGuestName = "",
  worldUniqueExtraNotice = "",
  requiredItemsSummary = "",
  confirmResult = true,
  useGameConfirm = true,
  useGameDialogConfirm = true,
  fetchPayloads = [{ success: true, message: "操作成功" }],
} = {}) {
  const source = readScript("warehouse-page.js");
  const listeners = new Map();
  const calls = {
    fetch: [],
    gameConfirm: [],
    dialogConfirm: [],
    success: [],
    successDetails: [],
    error: [],
    reload: 0,
    preventDefault: 0,
  };

  const submitButton = {
    textContent: "使用",
    disabled: false,
  };

  const form = {
    action: "/warehouse/use/1/",
    dataset: {},
    querySelector(selector) {
      if (selector === 'button[type="submit"]') {
        return submitButton;
      }
      return null;
    },
    addEventListener(type, handler) {
      listeners.set(`form:${type}`, handler);
    },
  };

  if (confirmText) {
    form.dataset.confirmText = confirmText;
    form.dataset.confirmTitle = "使用确认";
    form.dataset.confirmOkText = "确认使用";
  }
  if (worldUniqueStatusSummary) {
    form.dataset.worldUniqueStatusSummary = worldUniqueStatusSummary;
    form.dataset.worldUniqueGuestName = worldUniqueGuestName || "吕布";
  }
  if (worldUniqueExtraNotice) {
    form.dataset.worldUniqueExtraNotice = worldUniqueExtraNotice;
  }
  if (requiredItemsSummary) {
    form.dataset.requiredItemsSummary = requiredItemsSummary;
  }

  const document = {
    documentElement: { scrollTop: 0 },
    addEventListener(type, handler) {
      listeners.set(type, handler);
    },
    querySelector(selector) {
      if (selector === ".tw-warehouse-card") {
        return { dataset: {} };
      }
      return null;
    },
    querySelectorAll(selector) {
      if (selector === ".tw-warehouse-actions form, .tw-action-return-form, #target-item-use-form, .js-player-choice-use-form") {
        return [form];
      }
      return [];
    },
    getElementById() {
      return null;
    },
  };

  const sessionStorage = {
    _data: new Map(),
    getItem(key) {
      return this._data.has(key) ? this._data.get(key) : null;
    },
    setItem(key, value) {
      this._data.set(key, String(value));
    },
    removeItem(key) {
      this._data.delete(key);
    },
  };

  const windowObject = {
    WarehousePageCore: {
      formatSoulFusionRequirementHint() {
        return "";
      },
      buildWarehouseFilterState() {
        return {};
      },
      shouldGuestMatchWarehouseFilter() {
        return true;
      },
    },
    gameDialog: {
      success(message, options) {
        calls.success.push(message);
        calls.successDetails.push({ message, options });
        return Promise.resolve();
      },
      error(message) {
        calls.error.push(message);
        return Promise.resolve();
      },
    },
    location: {
      reload() {
        calls.reload += 1;
      },
    },
    scrollY: 0,
    scrollTo() {},
  };

  if (useGameConfirm) {
    windowObject.gameConfirm = (message, options) => {
      calls.gameConfirm.push({ message, options });
      return Promise.resolve(confirmResult);
    };
  }

  if (useGameDialogConfirm) {
    windowObject.gameDialog.confirm = (message, options) => {
      calls.dialogConfirm.push({ message, options });
      return Promise.resolve(confirmResult);
    };
  }

  const context = {
    window: windowObject,
    document,
    sessionStorage,
    FormData: function FakeFormData(target) {
      this.target = target;
      this.values = new Map();
      this.set = (key, value) => this.values.set(key, String(value));
      this.get = (key) => this.values.get(key) ?? null;
      this.append = (key, value) => this.values.set(key, String(value));
    },
    fetch(url, options) {
      const responseIndex = calls.fetch.length;
      calls.fetch.push({ url, options });
      const payload = fetchPayloads[responseIndex] || fetchPayloads[fetchPayloads.length - 1];
      return Promise.resolve({
        json: () => Promise.resolve(payload),
      });
    },
    alert() {},
    console,
    setTimeout,
    clearTimeout,
  };

  function runWarehouseScript() {
    vm.runInNewContext(source, context, { filename: "warehouse-page.js" });
    const onReady = listeners.get("DOMContentLoaded");
    assert.equal(typeof onReady, "function");
    onReady();
  }

  async function dispatchSubmit() {
    const handler = listeners.get("form:submit");
    assert.equal(typeof handler, "function");
    await handler({
      preventDefault() {
        calls.preventDefault += 1;
      },
    });
  }

  return {
    calls,
    dispatchSubmit,
    form,
    runWarehouseScript,
    submitButton,
  };
}

test("warehouse page confirms configured forms before submitting", async () => {
  const env = createWarehouseTestEnv({ confirmResult: true });

  env.runWarehouseScript();
  await env.dispatchSubmit();

  assert.equal(env.calls.preventDefault, 1);
  assert.equal(env.calls.gameConfirm.length, 1);
  assert.equal(env.calls.dialogConfirm.length, 0);
  assert.equal(env.calls.fetch.length, 1);
  assert.equal(env.calls.reload, 1);
  assert.equal(env.submitButton.disabled, true);
  assert.equal(env.submitButton.textContent, "处理中...");
});

test("warehouse page shows the world-unique guest status in the use confirmation", async () => {
  const env = createWarehouseTestEnv({
    confirmText: "",
    worldUniqueStatusSummary: "仕官（甲庄园，坐标[并州] (1, 2)）",
    worldUniqueGuestName: "吕布",
  });

  env.runWarehouseScript();
  await env.dispatchSubmit();

  assert.equal(env.calls.gameConfirm.length, 1);
  assert.equal(
    env.calls.gameConfirm[0].message,
    "吕布当前状态：仕官（甲庄园，坐标[并州] (1, 2)）\n\n确认使用吕布召唤卷轴？",
  );
  assert.equal(env.calls.fetch.length, 1);
});

test("warehouse page shows both world-unique service status and required card progress", async () => {
  const env = createWarehouseTestEnv({
    confirmText: "确认消耗本卷轴与 200 张「德川家康人物卡」，召唤全服唯一紫色门客「德川家康」？",
    worldUniqueStatusSummary: "在野",
    worldUniqueGuestName: "德川家康",
    requiredItemsSummary: "德川家康人物卡：180 / 200 张",
  });

  env.runWarehouseScript();
  await env.dispatchSubmit();

  assert.equal(env.calls.gameConfirm.length, 1);
  assert.equal(
    env.calls.gameConfirm[0].message,
    "德川家康当前状态：在野\n所需材料：德川家康人物卡：180 / 200 张\n\n确认消耗本卷轴与 200 张「德川家康人物卡」，召唤全服唯一紫色门客「德川家康」？",
  );
  assert.equal(env.calls.fetch.length, 1);
});

test("warehouse page shows world-unique extra protection notice in confirmation", async () => {
  const env = createWarehouseTestEnv({
    confirmText: "",
    worldUniqueStatusSummary: "在野",
    worldUniqueGuestName: "吕布",
    worldUniqueExtraNotice: "注意：召唤吕布将立即解除您当前的免战牌保护状态！",
  });

  env.runWarehouseScript();
  await env.dispatchSubmit();

  assert.equal(env.calls.gameConfirm.length, 1);
  assert.equal(
    env.calls.gameConfirm[0].message,
    "吕布当前状态：在野\n注意：召唤吕布将立即解除您当前的免战牌保护状态！\n\n确认使用吕布召唤卷轴？",
  );
  assert.equal(env.calls.fetch.length, 1);
});

test("warehouse page aborts submit when confirmation is cancelled", async () => {
  const env = createWarehouseTestEnv({ confirmResult: false });

  env.runWarehouseScript();
  await env.dispatchSubmit();

  assert.equal(env.calls.preventDefault, 1);
  assert.equal(env.calls.gameConfirm.length, 1);
  assert.equal(env.calls.fetch.length, 0);
  assert.equal(env.calls.reload, 0);
  assert.equal(env.submitButton.disabled, false);
  assert.equal(env.submitButton.textContent, "使用");
});

test("warehouse page submits immediately when no confirm metadata is configured", async () => {
  const env = createWarehouseTestEnv({ confirmText: "" });

  env.runWarehouseScript();
  await env.dispatchSubmit();

  assert.equal(env.calls.gameConfirm.length, 0);
  assert.equal(env.calls.dialogConfirm.length, 0);
  assert.equal(env.calls.fetch.length, 1);
  assert.equal(env.calls.reload, 1);
});

test("warehouse page falls back to gameDialog.confirm when gameConfirm is unavailable", async () => {
  const env = createWarehouseTestEnv({
    confirmResult: true,
    useGameConfirm: false,
    useGameDialogConfirm: true,
  });

  env.runWarehouseScript();
  await env.dispatchSubmit();

  assert.equal(env.calls.gameConfirm.length, 0);
  assert.equal(env.calls.dialogConfirm.length, 1);
  assert.equal(env.calls.fetch.length, 1);
});

test("warehouse page retries with explicit confirmation when resources would overflow", async () => {
  const env = createWarehouseTestEnv({
    confirmText: "",
    confirmResult: true,
    fetchPayloads: [
      {
        success: false,
        requires_confirmation: true,
        confirmation_type: "resource_overflow",
        confirmation_title: "资源溢出确认",
        confirmation_message: "银两+500将因容量上限无法获得，道具仍会消耗1个。",
        confirmation_ok_text: "仍然使用",
        confirmation_token: "signed-snapshot-1",
      },
      { success: true, message: "实际获得：无；因容量上限未获得：银两+500" },
    ],
  });

  env.runWarehouseScript();
  await env.dispatchSubmit();

  assert.equal(env.calls.gameConfirm.length, 1);
  assert.equal(env.calls.gameConfirm[0].options.title, "资源溢出确认");
  assert.equal(env.calls.gameConfirm[0].options.okText, "仍然使用");
  assert.equal(env.calls.gameConfirm[0].options.danger, true);
  assert.equal(env.calls.fetch.length, 2);
  assert.equal(env.calls.fetch[1].options.body.get("resource_overflow_confirmation"), "signed-snapshot-1");
  assert.equal(env.calls.success.length, 1);
  assert.equal(env.calls.reload, 1);
});

test("warehouse page keeps the resource pack when overflow confirmation is cancelled", async () => {
  const env = createWarehouseTestEnv({
    confirmText: "",
    confirmResult: false,
    fetchPayloads: [
      {
        success: false,
        requires_confirmation: true,
        confirmation_type: "resource_overflow",
        confirmation_message: "资源将溢出。",
        confirmation_token: "signed-snapshot-1",
      },
    ],
  });

  env.runWarehouseScript();
  await env.dispatchSubmit();

  assert.equal(env.calls.gameConfirm.length, 1);
  assert.equal(env.calls.fetch.length, 1);
  assert.equal(env.calls.success.length, 0);
  assert.equal(env.calls.error.length, 0);
  assert.equal(env.calls.reload, 0);
  assert.equal(env.submitButton.disabled, false);
  assert.equal(env.submitButton.textContent, "使用");
});

test("warehouse page asks again when the server refreshes a stale overflow snapshot", async () => {
  const env = createWarehouseTestEnv({
    confirmText: "",
    confirmResult: true,
    fetchPayloads: [
      {
        success: false,
        requires_confirmation: true,
        confirmation_type: "resource_overflow",
        confirmation_message: "将损失银两+300。",
        confirmation_token: "signed-snapshot-1",
      },
      {
        success: false,
        requires_confirmation: true,
        confirmation_type: "resource_overflow",
        confirmation_message: "资源状态已变化，将损失银两+400。",
        confirmation_token: "signed-snapshot-2",
      },
      { success: true, message: "实际获得：银两+100；因容量上限未获得：银两+400" },
    ],
  });

  env.runWarehouseScript();
  await env.dispatchSubmit();

  assert.equal(env.calls.gameConfirm.length, 2);
  assert.equal(env.calls.gameConfirm[1].message, "资源状态已变化，将损失银两+400。");
  assert.equal(env.calls.fetch.length, 3);
  assert.equal(env.calls.fetch[2].options.body.get("resource_overflow_confirmation"), "signed-snapshot-2");
  assert.equal(env.calls.success.length, 1);
  assert.equal(env.calls.reload, 1);
});

function createInPlaceWarehouseEnv({
  initialQuantity = 14,
  initialBatchMax = 10,
  fetchResponses = [],
} = {}) {
  const source = readScript("warehouse-page.js");
  const listeners = new Map();
  const calls = {
    fetch: [],
    success: [],
    successDetails: [],
    error: [],
    reload: 0,
  };

  let rowRemoved = false;
  let qtyInputRemoved = false;
  let batchBtnRemoved = false;
  const appendedEmptyRows = [];

  const quantityCell = { textContent: String(initialQuantity) };
  const treasuryInput = { value: "10", max: String(initialQuantity) };
  const useQtyInput = {
    value: "8",
    max: String(initialBatchMax),
    remove() {
      qtyInputRemoved = true;
    },
  };
  const submitButton = { textContent: "使用", disabled: false };
  const batchMaxButton = {
    textContent: `开${initialBatchMax}个`,
    disabled: false,
    dataset: { batchMax: String(initialBatchMax) },
    addEventListener(type, handler) {
      listeners.set(`batchBtn:${type}`, handler);
    },
    remove() {
      batchBtnRemoved = true;
    },
  };
  const sidebarGrain = { textContent: "100/5000" };
  const sidebarSilver = { textContent: "200/50000" };
  const formClasses = new Set(initialBatchMax > 1 ? ["tw-use-batch-form"] : []);

  const tbody = {
    querySelectorAll(selector) {
      if (selector === "tr:not(.tw-empty-row)") {
        return rowRemoved ? [] : [row];
      }
      return [];
    },
    appendChild(node) {
      appendedEmptyRows.push(node);
    },
  };

  const row = {
    parentElement: tbody,
    remove() {
      rowRemoved = true;
    },
    querySelector(selector) {
      if (selector === "[data-warehouse-quantity-cell]") {
        return quantityCell;
      }
      if (selector === '.tw-action-treasury input[name="quantity"]') {
        return treasuryInput;
      }
      return null;
    },
  };

  const form = {
    action: "/warehouse/use/9/",
    dataset: {},
    classList: {
      remove(cls) {
        formClasses.delete(cls);
      },
      has(cls) {
        return formClasses.has(cls);
      },
    },
    closest(selector) {
      return selector === "tr" ? row : null;
    },
    querySelector(selector) {
      if (selector === 'button[type="submit"]') {
        return submitButton;
      }
      if (selector === ".tw-use-quantity-input") {
        return qtyInputRemoved ? null : useQtyInput;
      }
      if (selector === ".js-batch-open-max") {
        return batchBtnRemoved ? null : batchMaxButton;
      }
      return null;
    },
    addEventListener(type, handler) {
      listeners.set(`form:${type}`, handler);
    },
  };

  const document = {
    documentElement: { scrollTop: 0 },
    addEventListener(type, handler) {
      listeners.set(type, handler);
    },
    createElement(tag) {
      return {
        tagName: tag.toUpperCase(),
        className: "",
        textContent: "",
        children: [],
        appendChild(child) {
          this.children.push(child);
        },
      };
    },
    querySelector(selector) {
      if (selector === ".tw-warehouse-card") return { dataset: {} };
      if (selector === "[data-sidebar-grain]") return sidebarGrain;
      if (selector === "[data-sidebar-silver]") return sidebarSilver;
      return null;
    },
    querySelectorAll(selector) {
      if (selector === ".tw-warehouse-actions form, .tw-action-return-form, #target-item-use-form, .js-player-choice-use-form") {
        return [form];
      }
      return [];
    },
    getElementById() {
      return null;
    },
  };

  const sessionStorage = {
    getItem() { return null; },
    setItem() {},
    removeItem() {},
  };

  const windowObject = {
    WarehousePageCore: {
      formatSoulFusionRequirementHint() { return ""; },
      buildWarehouseFilterState() { return {}; },
      shouldGuestMatchWarehouseFilter() { return true; },
    },
    gameDialog: {
      success(message, options) {
        calls.success.push(message);
        calls.successDetails.push({ message, options });
        return Promise.resolve();
      },
      error(message) {
        calls.error.push(message);
        return Promise.resolve();
      },
    },
    location: {
      reload() {
        calls.reload += 1;
      },
    },
    scrollY: 0,
    scrollTo() {},
  };

  const context = {
    window: windowObject,
    document,
    sessionStorage,
    FormData: function FakeFormData(target) {
      this.target = target;
      this.values = new Map();
      this.set = (key, value) => this.values.set(key, String(value));
      this.get = (key) => this.values.get(key) ?? null;
      this.append = (key, value) => this.values.set(key, String(value));
    },
    fetch(url, options) {
      const idx = calls.fetch.length;
      calls.fetch.push({ url, options });
      const spec = fetchResponses[idx] || fetchResponses[fetchResponses.length - 1];
      if (spec instanceof Error) {
        return Promise.reject(spec);
      }
      if (spec.nonJsonStatus) {
        return Promise.resolve({
          status: spec.nonJsonStatus,
          json: () => Promise.reject(new SyntaxError("Unexpected token <")),
        });
      }
      return Promise.resolve({
        status: spec.status || 200,
        json: () => Promise.resolve(spec.payload),
      });
    },
    alert() {},
    console,
    setTimeout,
    clearTimeout,
  };

  vm.runInNewContext(source, context, { filename: "warehouse-page.js" });
  listeners.get("DOMContentLoaded")();

  return {
    appendedEmptyRows,
    batchMaxButton,
    calls,
    clickBatchMax: () => listeners.get("batchBtn:click")(),
    dispatchSubmit: () => listeners.get("form:submit")({ preventDefault() {} }),
    formClasses,
    isBatchBtnRemoved: () => batchBtnRemoved,
    isQtyInputRemoved: () => qtyInputRemoved,
    isRowRemoved: () => rowRemoved,
    quantityCell,
    sidebarGrain,
    sidebarSilver,
    submitButton,
    treasuryInput,
    useQtyInput,
  };
}

test("warehouse loot box batch open updates row and sidebar in place without reloading", async () => {
  const env = createInPlaceWarehouseEnv({
    initialQuantity: 14,
    initialBatchMax: 10,
    fetchResponses: [
      {
        payload: {
          success: true,
          in_place_update: true,
          message: "演武宝箱 使用成功：开启 10 个宝箱获得：银两+1000",
          remaining_quantity: 4,
          max_batch_quantity: 4,
          sidebar: {
            grain_label: "250/5000",
            silver_label: "1200/50000",
          },
        },
      },
      {
        payload: {
          success: true,
          in_place_update: true,
          message: "演武宝箱 使用成功：开启 3 个宝箱获得：银两+300",
          remaining_quantity: 1,
          max_batch_quantity: 1,
          sidebar: {
            grain_label: "250/5000",
            silver_label: "1500/50000",
          },
        },
      },
      {
        payload: {
          success: true,
          in_place_update: true,
          message: "演武宝箱 使用成功：打开宝箱获得：银两+100",
          remaining_quantity: 0,
          max_batch_quantity: 0,
          sidebar: {
            grain_label: "250/5000",
            silver_label: "1600/50000",
          },
        },
      },
    ],
  });

  // 1) 点击「开10个」
  await env.clickBatchMax();
  assert.equal(env.calls.reload, 0);
  assert.equal(env.calls.fetch[0].options.body.get("quantity"), "10");
  assert.equal(env.quantityCell.textContent, "4");
  assert.equal(env.useQtyInput.max, "4");
  assert.equal(env.useQtyInput.value, "4");
  assert.equal(env.batchMaxButton.dataset.batchMax, "4");
  assert.equal(env.batchMaxButton.textContent, "开4个");
  assert.equal(env.treasuryInput.max, "4");
  assert.equal(env.treasuryInput.value, "4");
  assert.equal(env.sidebarGrain.textContent, "250/5000");
  assert.equal(env.sidebarSilver.textContent, "1200/50000");
  assert.equal(env.submitButton.disabled, false);
  assert.equal(env.submitButton.textContent, "使用");
  assert.equal(env.batchMaxButton.disabled, false);

  // 2) 剩余降至 1 个时保留输入框与「开1个」按钮，维持操作列对齐
  await env.dispatchSubmit();
  assert.equal(env.calls.reload, 0);
  assert.equal(env.quantityCell.textContent, "1");
  assert.equal(env.isQtyInputRemoved(), false);
  assert.equal(env.isBatchBtnRemoved(), false);
  assert.equal(env.formClasses.has("tw-use-batch-form"), true);
  assert.equal(env.useQtyInput.max, "1");
  assert.equal(env.useQtyInput.value, "1");
  assert.equal(env.batchMaxButton.dataset.batchMax, "1");
  assert.equal(env.batchMaxButton.textContent, "开1个");
  assert.equal(env.batchMaxButton.disabled, false);
  assert.equal(env.submitButton.disabled, false);

  // 3) 点击「开1个」将剩余归零，移除行并插入空状态提示，仍然不整页刷新
  await env.clickBatchMax();
  assert.equal(env.calls.reload, 0);
  assert.equal(env.calls.fetch[2].options.body.get("quantity"), "1");
  assert.equal(env.isRowRemoved(), true);
  assert.equal(env.appendedEmptyRows.length, 1);
  assert.equal(env.sidebarSilver.textContent, "1600/50000");
  assert.equal(env.calls.success.length, 3);
});

test("warehouse action form shows friendly error on 429 HTML or network error without reloading", async () => {
  const env = createInPlaceWarehouseEnv({
    initialQuantity: 5,
    initialBatchMax: 5,
    fetchResponses: [
      { nonJsonStatus: 429 },
      new Error("network down"),
    ],
  });

  await env.dispatchSubmit();
  assert.equal(env.calls.reload, 0);
  assert.equal(env.calls.error[0], "操作过于频繁，请稍后再试");
  assert.equal(env.submitButton.disabled, false);
  assert.equal(env.submitButton.textContent, "使用");

  await env.dispatchSubmit();
  assert.equal(env.calls.reload, 0);
  assert.equal(env.calls.error[1], "网络请求失败，请稍后重试");
  assert.equal(env.submitButton.disabled, false);
  assert.equal(env.submitButton.textContent, "使用");
});

test("warehouse action form shows extra_messages sequentially after primary success dialog", async () => {
  const env = createWarehouseTestEnv({
    confirmText: "",
    fetchPayloads: [
      {
        success: true,
        message: "阿拉丁神灯 使用成功：\n烟雾缭绕。\n\n获得：洗髓丹 ×1",
        extra_messages: [
          {
            title: "奇遇 · 灯神现身",
            message: "哈哈！多谢你唤醒了我！\n\n额外获得：灯神门客卡 ×1",
          },
        ],
      },
    ],
  });

  env.runWarehouseScript();
  await env.dispatchSubmit();

  assert.equal(env.calls.successDetails.length, 2);
  assert.equal(
    env.calls.successDetails[0].message,
    "阿拉丁神灯 使用成功：\n烟雾缭绕。\n\n获得：洗髓丹 ×1",
  );
  assert.equal(env.calls.successDetails[0].options, undefined);
  assert.equal(
    env.calls.successDetails[1].message,
    "哈哈！多谢你唤醒了我！\n\n额外获得：灯神门客卡 ×1",
  );
  assert.equal(env.calls.successDetails[1].options.title, "奇遇 · 灯神现身");
  assert.equal(env.calls.reload, 1);
});

test("global style preserves multiline spacing in game dialogs and flash messages", () => {
  const css = fs.readFileSync(path.resolve(__dirname, "..", "..", "css", "style.css"), "utf8");
  assert.match(css, /\.game-dialog-message\s*\{[^}]*white-space:\s*pre-line;/);
  assert.match(css, /\.flash\s*\{[^}]*white-space:\s*pre-line;/);
});
