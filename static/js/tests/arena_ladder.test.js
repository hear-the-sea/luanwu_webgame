const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

class FakeClassList {
  constructor(initial = []) {
    this._set = new Set(initial);
  }
  add(...names) {
    names.forEach((n) => this._set.add(n));
  }
  remove(...names) {
    names.forEach((n) => this._set.delete(n));
  }
  toggle(name, force) {
    if (force === undefined) {
      if (this._set.has(name)) {
        this._set.delete(name);
        return false;
      }
      this._set.add(name);
      return true;
    }
    if (force) {
      this._set.add(name);
      return true;
    }
    this._set.delete(name);
    return false;
  }
  contains(name) {
    return this._set.has(name);
  }
}

class FakeElement {
  constructor(tagName, classes = [], dataset = {}) {
    this.tagName = tagName.toUpperCase();
    this.classList = new FakeClassList(classes);
    this.dataset = { ...dataset };
    this.attributes = new Map();
    this.children = [];
    this.parentElement = null;
    this.listeners = new Map();
    this.textContent = "";
    this.value = "";
    this.type = "";
    this.name = "";
    this._innerHTML = "";
  }
  get innerHTML() {
    return this._innerHTML;
  }
  set innerHTML(val) {
    this._innerHTML = String(val);
    if (val === "") {
      this.children = [];
    }
  }
  appendChild(child) {
    child.parentElement = this;
    this.children.push(child);
    return child;
  }
  setAttribute(name, value) {
    this.attributes.set(name, String(value));
  }
  getAttribute(name) {
    return this.attributes.has(name) ? this.attributes.get(name) : null;
  }
  removeAttribute(name) {
    this.attributes.delete(name);
  }
  addEventListener(type, handler) {
    if (!this.listeners.has(type)) {
      this.listeners.set(type, []);
    }
    this.listeners.get(type).push(handler);
  }
  dispatch(type, event = {}) {
    const handlers = this.listeners.get(type) || [];
    handlers.forEach((h) => h(event));
  }
  matches(selector) {
    const parts = selector.match(/(\.[a-zA-Z0-9_-]+|\[[^\]]+\]|[a-zA-Z0-9_-]+)/g) || [];
    return parts.every((part) => {
      if (part.startsWith(".")) {
        return this.classList.contains(part.slice(1));
      }
      if (part.startsWith("[") && part.endsWith("]")) {
        const inner = part.slice(1, -1);
        const eqIdx = inner.indexOf("=");
        if (eqIdx === -1) {
          return this.attributes.has(inner);
        }
        const key = inner.slice(0, eqIdx).trim();
        const rawVal = inner.slice(eqIdx + 1).trim().replace(/^['"]|['"]$/g, "");
        if (key === "name") return this.name === rawVal;
        if (key === "data-side") return this.dataset.side === rawVal;
        return this.getAttribute(key) === rawVal;
      }
      return this.tagName === part.toUpperCase();
    });
  }
  closest(selector) {
    let curr = this;
    while (curr) {
      if (curr.matches(selector)) return curr;
      curr = curr.parentElement;
    }
    return null;
  }
  querySelectorAll(selector) {
    const out = [];
    const walk = (node) => {
      node.children.forEach((child) => {
        if (child.matches(selector)) out.push(child);
        walk(child);
      });
    };
    walk(this);
    return out;
  }
  querySelector(selector) {
    return this.querySelectorAll(selector)[0] || null;
  }
}

function createEditor({
  side,
  maxTotal = 20,
  maxPerTeam = 14,
  tierName = "",
  tierMaxGuests = maxTotal,
  tierMaxPerTeam = maxPerTeam,
  guestIds,
  initialTeam1 = "",
  initialTeam2 = "",
}) {
  const editor = new FakeElement("div", ["ladder-lineup-editor"], {
    side,
    maxTotal: String(maxTotal),
    maxPerTeam: String(maxPerTeam),
    tierName,
    tierMaxGuests: String(tierMaxGuests),
    tierMaxPerTeam: String(tierMaxPerTeam),
    initialTeam1,
    initialTeam2,
  });

  const form = new FakeElement("form", ["ladder-lineup-form"]);
  const hiddenContainer = new FakeElement("div", ["ladder-hidden-inputs"]);
  const count1 = new FakeElement("span", ["ladder-team1-count"]);
  const count2 = new FakeElement("span", ["ladder-team2-count"]);
  const countTotal = new FakeElement("span", ["ladder-total-count"]);
  const autoFillBtn = new FakeElement("button", ["ladder-auto-fill"]);
  const copyBtn = new FakeElement("button", ["ladder-copy-attack"]);
  const clearBtn = new FakeElement("button", ["ladder-clear-pick"]);
  form.appendChild(hiddenContainer);
  form.appendChild(count1);
  form.appendChild(count2);
  form.appendChild(countTotal);
  form.appendChild(autoFillBtn);
  form.appendChild(copyBtn);
  form.appendChild(clearBtn);

  const rows = guestIds.map((gid) => {
    const row = new FakeElement("div", ["ladder-guest-row"], { guestId: String(gid) });
    const btn1 = new FakeElement("button", ["ladder-pick-team1"]);
    const btn2 = new FakeElement("button", ["ladder-pick-team2"]);
    const badge = new FakeElement("span", ["ladder-pick-order", "hidden"]);
    row.appendChild(btn1);
    row.appendChild(btn2);
    row.appendChild(badge);
    form.appendChild(row);
    return { row, btn1, btn2, badge };
  });

  editor.appendChild(form);
  return { editor, form, hiddenContainer, count1, count2, countTotal, autoFillBtn, copyBtn, clearBtn, rows };
}

function bootLadderScript(editors) {
  const source = fs.readFileSync(path.resolve(__dirname, "..", "arena-ladder.js"), "utf8");
  const root = new FakeElement("div", ["root"]);
  editors.forEach((ed) => root.appendChild(ed.editor));

  const alerts = [];
  const docListeners = new Map();
  const document = {
    readyState: "complete",
    addEventListener(type, cb) {
      docListeners.set(type, cb);
    },
    getElementById(id) {
      return id === "arena-ladder-root" ? root : null;
    },
    querySelectorAll(selector) {
      return root.querySelectorAll(selector);
    },
    querySelector(selector) {
      return root.querySelector(selector);
    },
    createElement(tag) {
      return new FakeElement(tag);
    },
    body: new FakeElement("body"),
  };

  const windowObject = {
    location: { pathname: "/manor/arena/ladder/" },
    gameDialog: {
      alert(message, opts) {
        alerts.push({ message, title: opts && opts.title });
        return Promise.resolve();
      },
    },
  };

  vm.runInNewContext(source, {
    window: windowObject,
    document,
    HTMLElement: FakeElement,
    Number,
    Set,
    Array,
    Promise,
    Math,
    String,
  });

  const domReady = docListeners.get("DOMContentLoaded");
  if (domReady) domReady();

  return { alerts };
}

test("arena ladder editor enforces per-team and total tier caps and allows cross-team swap", () => {
  const atk = createEditor({
    side: "attack",
    tierName: "游侠",
    tierMaxGuests: 5,
    tierMaxPerTeam: 3,
    guestIds: ["1", "2", "3", "4", "5", "6"],
  });
  const { alerts } = bootLadderScript([atk]);

  // 选满一队 3 人
  atk.editor.dispatch("click", { target: atk.rows[0].btn1 });
  atk.editor.dispatch("click", { target: atk.rows[1].btn1 });
  atk.editor.dispatch("click", { target: atk.rows[2].btn1 });
  assert.equal(atk.count1.textContent, "3");
  assert.equal(atk.rows[3].btn1.classList.contains("is-full"), true);
  assert.equal(atk.rows[3].btn1.getAttribute("aria-disabled"), "true");

  // 第 4 人再点一队触发单队上限提示
  atk.editor.dispatch("click", { target: atk.rows[3].btn1 });
  assert.equal(atk.count1.textContent, "3");
  assert.equal(alerts.length, 1);
  assert.match(alerts[0].message, /单队最多选择 3 名门客/);

  // 选 2 人进二队达到总上限 5 人
  atk.editor.dispatch("click", { target: atk.rows[3].btn2 });
  atk.editor.dispatch("click", { target: atk.rows[4].btn2 });
  assert.equal(atk.countTotal.textContent, "5");
  assert.equal(atk.rows[5].btn2.classList.contains("is-full"), true);

  // 第 6 人试图进二队触发总人数上限提示
  atk.editor.dispatch("click", { target: atk.rows[5].btn2 });
  assert.equal(atk.countTotal.textContent, "5");
  assert.equal(alerts.length, 2);
  assert.match(alerts[1].message, /最多可选择 5 名门客/);

  // 已选中的一队成员可以直接切到未满的二队，不触总人数拦截
  atk.editor.dispatch("click", { target: atk.rows[2].btn2 });
  assert.equal(atk.count1.textContent, "2");
  assert.equal(atk.count2.textContent, "3");
  assert.equal(atk.countTotal.textContent, "5");
  assert.equal(alerts.length, 2);
});

test("arena ladder auto-fill, copy-attack clamping, and submit validation respect tier limits", () => {
  const atk = createEditor({
    side: "attack",
    tierName: "游侠",
    tierMaxGuests: 5,
    tierMaxPerTeam: 3,
    guestIds: ["1", "2", "3", "4", "5", "6", "7"],
    initialTeam1: "1,2,3,4",
    initialTeam2: "5,6",
  });
  const def = createEditor({
    side: "defense",
    tierName: "游侠",
    tierMaxGuests: 5,
    tierMaxPerTeam: 3,
    guestIds: ["1", "2", "3", "4", "5", "6", "7"],
  });
  const { alerts } = bootLadderScript([atk, def]);

  // 历史降段超限快照在提交时被拦截
  let prevented = false;
  atk.form.dispatch("submit", {
    preventDefault() {
      prevented = true;
    },
  });
  assert.equal(prevented, true);
  assert.match(alerts[0].message, /最多可选择 5 名门客/);

  // 防守沿用超限进攻快照时自动按当前段位截断为 3+2=5 人并给出截断提示
  def.editor.dispatch("click", { target: def.copyBtn });
  assert.equal(def.count1.textContent, "3");
  assert.equal(def.count2.textContent, "2");
  assert.equal(def.countTotal.textContent, "5");
  assert.match(alerts[1].message, /已按上限保留前列门客/);

  // 一键推荐严格不超过总上限 5 人且单队不超过 3 人
  atk.editor.dispatch("click", { target: atk.autoFillBtn });
  assert.equal(atk.count1.textContent, "3");
  assert.equal(atk.count2.textContent, "2");
  assert.equal(atk.countTotal.textContent, "5");
});

test("arena ladder unified 20/14 lineup caps enforce 14 per team and 20 total without tier prefix", () => {
  const guestIds = Array.from({ length: 22 }, (_, idx) => String(idx + 1));
  const atk = createEditor({
    side: "attack",
    maxTotal: 20,
    maxPerTeam: 14,
    tierName: "",
    guestIds,
  });
  const { alerts } = bootLadderScript([atk]);

  // 一队最多可非对称选到 14 人
  for (let i = 0; i < 14; i += 1) {
    atk.editor.dispatch("click", { target: atk.rows[i].btn1 });
  }
  assert.equal(atk.count1.textContent, "14");

  // 第 15 名门客点一队触发单队上限 14 人提示（不含“当前段位”旧前缀）
  atk.editor.dispatch("click", { target: atk.rows[14].btn1 });
  assert.equal(atk.count1.textContent, "14");
  assert.equal(alerts.length, 1);
  assert.equal(alerts[0].message, "单队最多选择 14 名门客");

  // 二队补 6 人达到 14+6=20 满编，第 21 人触发总上限 20 人提示
  for (let i = 14; i < 20; i += 1) {
    atk.editor.dispatch("click", { target: atk.rows[i].btn2 });
  }
  assert.equal(atk.count2.textContent, "6");
  assert.equal(atk.countTotal.textContent, "20");
  atk.editor.dispatch("click", { target: atk.rows[20].btn2 });
  assert.equal(alerts.length, 2);
  assert.equal(alerts[1].message, "最多可选择 20 名门客");

  // 一键推荐从 22 名门客中自动均衡选取 10+10=20 人
  atk.editor.dispatch("click", { target: atk.autoFillBtn });
  assert.equal(atk.count1.textContent, "10");
  assert.equal(atk.count2.textContent, "10");
  assert.equal(atk.countTotal.textContent, "20");
});
