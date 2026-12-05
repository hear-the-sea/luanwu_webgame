const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");

const { initBattleReportPassives } = require(path.resolve(__dirname, "..", "battle-report-passives.js"));

class FakeElement {
  constructor(tagName, { classes = [], textContent = "", attrs = {} } = {}) {
    this.tagName = tagName.toUpperCase();
    this._classes = new Set(classes);
    this.children = [];
    this.parentNode = null;
    this.dataset = {};
    this.attrs = { ...attrs };
    this.hidden = Boolean(attrs.hidden);
    this._textContent = textContent;
    this._listeners = new Map();
    this.classList = {
      contains: (name) => this._classes.has(name),
      add: (name) => this._classes.add(name),
      remove: (name) => this._classes.delete(name),
    };
  }

  get className() {
    return [...this._classes].join(" ");
  }

  set className(value) {
    this._classes = new Set(String(value || "").split(/\s+/).filter(Boolean));
  }

  get textContent() {
    if (this._textContent) {
      return this._textContent;
    }
    return this.children.map((child) => child.textContent).join("");
  }

  set textContent(value) {
    this._textContent = String(value);
  }

  setAttribute(name, value) {
    this.attrs[name] = String(value);
  }

  getAttribute(name) {
    return this.attrs[name] ?? null;
  }

  appendChild(child) {
    child.parentNode = this;
    this.children.push(child);
    return child;
  }

  insertBefore(newNode, referenceNode) {
    newNode.parentNode = this;
    const index = this.children.indexOf(referenceNode);
    if (index === -1) {
      this.children.push(newNode);
    } else {
      this.children.splice(index, 0, newNode);
    }
    return newNode;
  }

  addEventListener(type, handler) {
    if (!this._listeners.has(type)) {
      this._listeners.set(type, []);
    }
    this._listeners.get(type).push(handler);
  }

  click() {
    for (const handler of this._listeners.get("click") || []) {
      handler({ target: this });
    }
  }

  _walk(visitor) {
    for (const child of this.children) {
      visitor(child);
      child._walk(visitor);
    }
  }

  querySelectorAll(selector) {
    const matched = [];
    if (selector === ".battle-report-page") {
      this._walk((el) => {
        if (el.classList.contains("battle-report-page")) matched.push(el);
      });
      return matched;
    }
    if (selector === "ul.round-action-list") {
      this._walk((el) => {
        if (el.tagName === "UL" && el.classList.contains("round-action-list")) matched.push(el);
      });
      return matched;
    }
    if (selector === ".round-action-list > li > .tw-muted") {
      this._walk((el) => {
        if (
          el.classList.contains("tw-muted") &&
          el.parentNode?.tagName === "LI" &&
          el.parentNode?.parentNode?.classList.contains("round-action-list")
        ) {
          matched.push(el);
        }
      });
      return matched;
    }
    if (selector === "[data-passive-toggle-all]") {
      this._walk((el) => {
        if ("data-passive-toggle-all" in el.attrs) matched.push(el);
      });
      return matched;
    }
    if (selector === ".event-passive-skill > strong") {
      this._walk((el) => {
        if (el.tagName === "STRONG" && el.parentNode?.classList.contains("event-passive-skill")) {
          matched.push(el);
        }
      });
      return matched;
    }
    if (selector === ".tech-tag") {
      this._walk((el) => {
        if (el.classList.contains("tech-tag")) matched.push(el);
      });
      return matched;
    }
    return matched;
  }

  querySelector(selector) {
    return this.querySelectorAll(selector)[0] || null;
  }
}

function createFakeDocument(page) {
  const root = new FakeElement("body");
  root.appendChild(page);
  return {
    createElement: (tag) => new FakeElement(tag),
    querySelectorAll: (selector) => root.querySelectorAll(selector),
    querySelector: (selector) => root.querySelector(selector),
  };
}

function makePassiveItem(tag, cls, skillName) {
  const item = new FakeElement(tag, { classes: [cls] });
  const skill = new FakeElement("span", { classes: ["tech-tag", "event-passive-skill"] });
  skill.appendChild(new FakeElement("strong", { textContent: skillName }));
  item.appendChild(skill);
  return item;
}

test("battle report passives auto-collapse contiguous rows and inline entries with preview and toggles", () => {
  const page = new FakeElement("section", { classes: ["battle-report-page"] });
  const toggleAll = new FakeElement("button", { attrs: { "data-passive-toggle-all": "", hidden: true } });
  page.appendChild(toggleAll);

  const list = new FakeElement("ul", { classes: ["round-action-list"] });
  const row1 = makePassiveItem("li", "event-passive-row", "铁壁心法");
  const row2 = makePassiveItem("li", "event-passive-row", "招锋引敌");
  const row3 = makePassiveItem("li", "event-passive-row", "铁壁心法");
  list.appendChild(row1);
  list.appendChild(row2);
  list.appendChild(row3);

  const attackLi = new FakeElement("li");
  const detailBox = new FakeElement("div", { classes: ["tw-muted"] });
  const inline1 = makePassiveItem("div", "event-passive-entry", "嗜血狂怒");
  const damageLine = new FakeElement("div", { classes: ["damage-summary"], textContent: "造成伤害 999" });
  const inline2 = makePassiveItem("div", "event-passive-entry", "静水筹谋");
  detailBox.appendChild(inline1);
  detailBox.appendChild(damageLine);
  detailBox.appendChild(inline2);
  attackLi.appendChild(detailBox);
  list.appendChild(attackLi);
  page.appendChild(list);

  const doc = createFakeDocument(page);
  initBattleReportPassives(doc);
  // 再次初始化应幂等
  initBattleReportPassives(doc);

  // 1. 初始状态：5 条被动全部自动折叠，普通攻击伤害行保持可见
  assert.equal(row1.hidden, true);
  assert.equal(row2.hidden, true);
  assert.equal(row3.hidden, true);
  assert.equal(inline1.hidden, true);
  assert.equal(inline2.hidden, true);
  assert.equal(damageLine.hidden, false);

  // 2. 顶部总控按钮可见且显示准确条数
  assert.equal(toggleAll.hidden, false);
  assert.equal(toggleAll.getAttribute("aria-expanded"), "false");
  assert.equal(toggleAll.textContent, "展开全部被动（共 5 条）");

  // 3. 连续 3 条独立被动合并成 1 个折叠栏并带去重技能名预览
  const rowToggleWrapper = list.children[0];
  assert.equal(rowToggleWrapper.classList.contains("event-passive-group-toggle-row"), true);
  const rowToggleBtn = rowToggleWrapper.children[0];
  assert.equal(rowToggleBtn.getAttribute("aria-expanded"), "false");
  assert.match(rowToggleBtn.textContent, /被动技能 ×3（铁壁心法、招锋引敌）/);

  // 4. 点击单个折叠栏：仅展开该组，其它内联组仍保持折叠
  rowToggleBtn.click();
  assert.equal(row1.hidden, false);
  assert.equal(row2.hidden, false);
  assert.equal(row3.hidden, false);
  assert.equal(inline1.hidden, true);
  assert.equal(inline2.hidden, true);
  assert.equal(rowToggleBtn.getAttribute("aria-expanded"), "true");
  assert.equal(toggleAll.getAttribute("aria-expanded"), "false");

  // 5. 点击顶部总控按钮：一键展开剩余所有被动，总按钮变为“收起全部被动”
  toggleAll.click();
  assert.equal(inline1.hidden, false);
  assert.equal(inline2.hidden, false);
  assert.equal(toggleAll.getAttribute("aria-expanded"), "true");
  assert.equal(toggleAll.textContent, "收起全部被动（共 5 条）");

  // 6. 再次点击顶部总控按钮：全部折叠
  toggleAll.click();
  assert.equal(row1.hidden, true);
  assert.equal(inline1.hidden, true);
  assert.equal(inline2.hidden, true);
  assert.equal(toggleAll.getAttribute("aria-expanded"), "false");
  assert.equal(toggleAll.textContent, "展开全部被动（共 5 条）");
});

test("battle report without passives keeps global toggle hidden", () => {
  const page = new FakeElement("section", { classes: ["battle-report-page"] });
  const toggleAll = new FakeElement("button", { attrs: { "data-passive-toggle-all": "", hidden: true } });
  const list = new FakeElement("ul", { classes: ["round-action-list"] });
  list.appendChild(new FakeElement("li", { textContent: "普通攻击" }));
  page.appendChild(toggleAll);
  page.appendChild(list);

  initBattleReportPassives(createFakeDocument(page));
  assert.equal(toggleAll.hidden, true);
});
