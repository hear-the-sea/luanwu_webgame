const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

function loadArenaScrollMemory({ pathname = "/manor/arena/ladder/", initialScrollTop = 0, flashes = [] } = {}) {
  const storage = new Map();
  const scrollCalls = [];
  const toasts = [];
  const container = { scrollTop: initialScrollTop };
  const toastContainer = {
    appendChild(node) {
      toasts.push(node);
      return node;
    },
  };
  const flashNodes = flashes.map((item) => ({
    textContent: item.text,
    classList: {
      contains(cls) {
        return item.classes.includes(cls);
      },
    },
  }));

  const documentObj = {
    querySelector(selector) {
      if (selector === "main.content-area") {
        return container;
      }
      return null;
    },
    querySelectorAll(selector) {
      if (selector === ".flash-messages .flash:not(.global-announcement-banner)") {
        return flashNodes;
      }
      return [];
    },
    getElementById(id) {
      if (id === "toast-container") {
        return toastContainer;
      }
      return null;
    },
    createElement(tagName) {
      return {
        tagName,
        className: "",
        textContent: "",
        children: [],
        attrs: {},
        appendChild(child) {
          this.children.push(child);
          return child;
        },
        setAttribute(k, v) {
          this.attrs[k] = v;
        },
        addEventListener() {},
        classList: { add() {} },
        remove() {},
      };
    },
  };

  const windowObj = {
    location: { pathname },
    scrollY: 0,
    pageYOffset: 0,
    sessionStorage: {
      getItem(key) {
        return storage.has(key) ? storage.get(key) : null;
      },
      setItem(key, val) {
        storage.set(key, String(val));
      },
      removeItem(key) {
        storage.delete(key);
      },
    },
    scrollTo(x, y) {
      scrollCalls.push([x, y]);
      windowObj.scrollY = y;
    },
    requestAnimationFrame(cb) {
      cb();
      return 1;
    },
    setTimeout() {
      return 1;
    },
  };

  const context = {
    window: windowObj,
    document: documentObj,
    Date,
    Number,
    Boolean,
    Math,
    JSON,
  };
  const scriptPath = path.join(__dirname, "..", "arena-scroll-memory.js");
  const code = fs.readFileSync(scriptPath, "utf8");
  vm.runInNewContext(code, context, { filename: scriptPath });

  return {
    api: windowObj.ArenaScrollMemory,
    container,
    windowObj,
    storage,
    scrollCalls,
    toasts,
  };
}

test("ArenaScrollMemory saves and restores content-area scrollTop once and mirrors flash toast", () => {
  const env = loadArenaScrollMemory({
    pathname: "/manor/arena/ladder/",
    initialScrollTop: 420,
    flashes: [{ text: "排位挑战胜利！积分 +20", classes: ["flash", "success"] }],
  });

  env.api.save("arena:scroll:ladder", { showFlashToast: true });
  env.container.scrollTop = 0;

  const restored = env.api.restore("arena:scroll:ladder");
  assert.equal(restored, true);
  assert.equal(env.container.scrollTop, 420);
  assert.equal(env.toasts.length, 1);
  assert.equal(env.toasts[0].className, "toast toast-success");
  const contentNode = env.toasts[0].children.find((node) => node.className === "toast-content");
  assert.ok(contentNode);
  const titleNode = contentNode.children.find((node) => node.className === "toast-title");
  const bodyNode = contentNode.children.find((node) => node.className === "toast-body");
  assert.equal(titleNode.textContent, "操作成功");
  assert.equal(bodyNode.textContent, "排位挑战胜利！积分 +20");

  // Second restore is a no-op because storage entry was consumed
  env.container.scrollTop = 0;
  assert.equal(env.api.restore("arena:scroll:ladder"), false);
  assert.equal(env.container.scrollTop, 0);
});

test("ArenaScrollMemory ignores scroll state saved for a different pathname", () => {
  const env = loadArenaScrollMemory({
    pathname: "/manor/arena/trial/",
    initialScrollTop: 310,
  });

  env.api.save("arena:scroll:trial", { showFlashToast: true });
  env.windowObj.location.pathname = "/manor/arena/ladder/";
  env.container.scrollTop = 0;

  assert.equal(env.api.restore("arena:scroll:trial"), false);
  assert.equal(env.container.scrollTop, 0);
});
