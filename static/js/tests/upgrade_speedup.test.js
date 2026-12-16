const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const source = fs.readFileSync(path.resolve(__dirname, "..", "upgrade-speedup.js"), "utf8");

function createFakeElement(tag) {
  const listeners = new Map();
  const children = [];
  const attributes = new Map();
  const el = {
    tagName: String(tag).toUpperCase(),
    className: "",
    id: "",
    textContent: "",
    value: "",
    type: "",
    name: "",
    href: "",
    htmlFor: "",
    hidden: false,
    disabled: false,
    open: false,
    dataset: {},
    children,
    setAttribute(key, val) {
      attributes.set(key, String(val));
      if (key === "open") el.open = true;
    },
    getAttribute(key) {
      return attributes.get(key) ?? null;
    },
    appendChild(child) {
      children.push(child);
      child.parentNode = el;
      return child;
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    dispatchEvent(type, event = {}) {
      const handlers = listeners.get(type) || [];
      handlers.forEach((fn) => fn(event));
    },
    showModal() {
      el.open = true;
    },
    close() {
      if (!el.open) return;
      el.open = false;
      el.dispatchEvent("close");
    },
    getBoundingClientRect() {
      return { left: 0, right: 400, top: 0, bottom: 400 };
    },
    submit() {
      el._submitted = true;
    },
  };
  return el;
}

function findAll(root, predicate, acc = []) {
  if (!root) return acc;
  if (predicate(root)) acc.push(root);
  (root.children || []).forEach((child) => findAll(child, predicate, acc));
  return acc;
}

function createHarness() {
  const docListeners = new Map();
  const winListeners = new Map();
  const bodyChildren = [];
  const submittedForms = [];

  const body = {
    children: bodyChildren,
    appendChild(el) {
      bodyChildren.push(el);
      el.parentNode = body;
      if (el.tagName === "FORM") {
        const origSubmit = el.submit;
        el.submit = () => {
          origSubmit();
          submittedForms.push(el);
        };
      }
      return el;
    },
    contains(el) {
      return bodyChildren.includes(el);
    },
  };

  const document = {
    body,
    createElement: createFakeElement,
    querySelector(selector) {
      if (selector === 'meta[name="csrf-token"]') {
        return { getAttribute: () => "test-csrf-token" };
      }
      return null;
    },
    addEventListener(type, handler) {
      if (!docListeners.has(type)) docListeners.set(type, []);
      docListeners.get(type).push(handler);
    },
  };

  const windowObject = {
    location: { pathname: "/gameplay/technology/", search: "?tab=basic" },
    GameHttp: { getCSRFToken: () => "test-csrf-token" },
    addEventListener(type, handler) {
      if (!winListeners.has(type)) winListeners.set(type, []);
      winListeners.get(type).push(handler);
    },
  };

  const context = { window: windowObject, document, console, Date, Number, Math, String, Object };

  function runScript() {
    vm.runInNewContext(source, context, { filename: "upgrade-speedup.js" });
  }

  function clickTrigger(dataset) {
    const trigger = { dataset };
    const handlers = docListeners.get("click") || [];
    handlers.forEach((fn) =>
      fn({
        target: {
          closest(sel) {
            return sel === "[data-upgrade-speedup-trigger]" ? trigger : null;
          },
        },
        preventDefault() {},
      })
    );
    return bodyChildren.find((el) => el.tagName === "DIALOG");
  }

  function emitDoc(type) {
    (docListeners.get(type) || []).forEach((fn) => fn({}));
  }

  function emitWin(type) {
    (winListeners.get(type) || []).forEach((fn) => fn({}));
  }

  return { runScript, clickTrigger, emitDoc, emitWin, docListeners, submittedForms };
}

test("upgrade speedup installs delegated listener only once across partial nav reloads", () => {
  const harness = createHarness();
  harness.runScript();
  harness.runScript();

  assert.equal((harness.docListeners.get("click") || []).length, 1);
});

test("upgrade speedup dialog shows under-1h overflow warning and submits quantity with tech params", () => {
  const harness = createHarness();
  harness.runScript();

  const completeAt = new Date(Date.now() + 25 * 60 * 1000).toISOString();
  const dialog = harness.clickTrigger({
    speedupUrl: "/gameplay/technology/upgrade/architecture/speedup/",
    nextUrl: "/gameplay/technology/?tab=basic#tech-architecture",
    shopUrl: "/trade/?tab=shop&view=buy&q=建筑科技加速卡",
    targetName: "建筑学",
    currentLevel: "1",
    nextLevel: "2",
    completeAt,
    cardCount: "5",
    dailyUsed: "2",
    dailyRemaining: "6",
    dailyLimit: "8",
    shopPrice: "150000",
    tab: "basic",
  });

  assert.equal(dialog.open, true);
  assert.equal(dialog.dataset.confirming, "true");

  const warnings = findAll(dialog, (el) => el.className === "upgrade-speedup-warning");
  assert.equal(warnings.length, 1);
  assert.equal(warnings[0].hidden, false);
  assert.match(warnings[0].textContent, /不足 1 小时/);

  const confirmBtn = findAll(dialog, (el) => el.textContent === "确认加速")[0];
  confirmBtn.dispatchEvent("click");

  assert.equal(harness.submittedForms.length, 1);
  const fields = Object.fromEntries(harness.submittedForms[0].children.map((i) => [i.name, i.value]));
  assert.equal(fields.csrfmiddlewaretoken, "test-csrf-token");
  assert.equal(fields.quantity, "1");
  assert.equal(fields.tab, "basic");
  assert.equal(fields.next, "/gameplay/technology/?tab=basic#tech-architecture");
});

test("upgrade speedup dialog handles no-cards shop redirect, daily-limit cap, and partial-nav close", () => {
  const harness = createHarness();
  harness.runScript();

  const futureAt = new Date(Date.now() + 3 * 3600 * 1000).toISOString();

  // 无卡 -> 显示前往商铺链接
  const dialogNoCard = harness.clickTrigger({
    speedupUrl: "/gameplay/building/1/upgrade/speedup/",
    shopUrl: "/trade/?tab=shop&view=buy&q=建筑科技加速卡",
    targetName: "税务司",
    completeAt: futureAt,
    cardCount: "0",
    dailyRemaining: "8",
    dailyLimit: "8",
  });
  const shopLinks = findAll(dialogNoCard, (el) => el.tagName === "A");
  assert.equal(shopLinks.length, 1);
  assert.equal(shopLinks[0].href, "/trade/?tab=shop&view=buy&q=建筑科技加速卡");

  // partial-nav:started 关闭弹窗并移除 confirming 标记
  harness.emitDoc("partial-nav:started");
  assert.equal(dialogNoCard.open, false);
  assert.equal(dialogNoCard.dataset.confirming, undefined);

  // 今日限额用满 -> 显示上限提示且无确认提交按钮
  const dialogLimit = harness.clickTrigger({
    speedupUrl: "/gameplay/building/1/upgrade/speedup/",
    targetName: "税务司",
    completeAt: futureAt,
    cardCount: "5",
    dailyRemaining: "0",
    dailyLimit: "8",
  });
  const warnText = findAll(dialogLimit, (el) => el.className === "upgrade-speedup-warning")[0].textContent;
  assert.match(warnText, /已达上限/);
  assert.equal(findAll(dialogLimit, (el) => el.textContent === "确认加速").length, 0);

  // pageshow bfcache 恢复后可再次提交
  harness.emitWin("pageshow");
  const dueDialog = harness.clickTrigger({
    speedupUrl: "/gameplay/building/1/upgrade/speedup/",
    targetName: "税务司",
    completeAt: new Date(Date.now() - 5000).toISOString(),
    cardCount: "0",
    dailyRemaining: "0",
    dailyLimit: "8",
  });
  const freeBtn = findAll(dueDialog, (el) => el.textContent === "免费结算完成")[0];
  freeBtn.dispatchEvent("click");
  assert.equal(harness.submittedForms.length, 1);
  const freeFields = Object.fromEntries(harness.submittedForms[0].children.map((i) => [i.name, i.value]));
  assert.equal(freeFields.quantity, "0");
  assert.equal(freeFields.free_only, "1");
});
