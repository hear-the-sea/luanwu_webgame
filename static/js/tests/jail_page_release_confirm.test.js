const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const coreModule = require("../jail_page_core.js");
const source = fs.readFileSync(path.join(__dirname, "..", "jail-page.js"), "utf8");

const flushPromises = () => new Promise((resolve) => setImmediate(resolve));

function createHarness({
  confirmed = false,
  deferred = false,
  sharedDialog = true,
  fetchPayload = null,
  deferredFetch = false,
  fetchError = "",
  deferredErrorDialog = false,
  confirmError = "",
  storage = new Map(),
  contentTop = 0,
  windowTop = 0,
  storageDisabled = false,
} = {}) {
  const listeners = {};
  const confirmCalls = [];
  const successCalls = [];
  const errorCalls = [];
  const alertCalls = [];
  const fetchCalls = [];
  let reloadCalls = 0;
  let resolveConfirmation;
  let resolveFetch;
  let resolveErrorDialog;
  const confirmationPromise = deferred
    ? new Promise((resolve) => {
        resolveConfirmation = resolve;
      })
    : null;
  const errorDialogPromise = deferredErrorDialog
    ? new Promise((resolve) => {
        resolveErrorDialog = resolve;
      })
    : null;
  const fetchResponse = () => ({
    ok: !fetchError,
    json: async () => (fetchError ? { success: false, error: fetchError } : fetchPayload),
  });
  const fetchPromise = deferredFetch
    ? new Promise((resolve) => {
        resolveFetch = () => resolve(fetchResponse());
      })
    : null;
  const root = {
    dataset: {},
    addEventListener(type, handler) {
      listeners[type] = handler;
    },
  };
  const content = { scrollTop: contentTop, scrollLeft: 0 };
  const windowObject = {
    scrollY: windowTop,
    scrollX: 0,
    sessionStorage: {
      getItem(key) {
        if (storageDisabled) throw new Error("Storage disabled");
        return storage.get(key) ?? null;
      },
      setItem(key, value) {
        if (storageDisabled) throw new Error("Storage disabled");
        storage.set(key, value);
      },
      removeItem(key) {
        storage.delete(key);
      },
    },
    scrollTo(position) {
      windowObject.scrollY = position.top;
      windowObject.scrollX = position.left;
    },
    requestAnimationFrame(callback) { callback(); },
    JailPageCore: {
      buildInteractionPayload(method) {
        return { method };
      },
      formatDeltaSummary() {
        return "";
      },
      formatRecruitmentSummary(payload) {
        return payload?.recruited === true && payload.initial_loyalty != null
          ? `已成为 1 级门客｜初始忠诚 ${payload.initial_loyalty}`
          : "";
      },
      formatHistoryEntries() {
        return "尚无招降记录。";
      },
    },
    alert() {},
    confirm(message) {
      confirmCalls.push({ message, options: null, source: "native" });
      return confirmed;
    },
    location: {
      pathname: "/jail/",
      reload() {
        reloadCalls += 1;
      },
    },
  };
  if (sharedDialog) {
    windowObject.gameConfirm = (message, options) => {
      confirmCalls.push({ message, options, source: "shared" });
      if (confirmError) {
        return Promise.reject(new Error(confirmError));
      }
      return confirmationPromise || Promise.resolve(confirmed);
    };
    windowObject.gameDialog = {
      success(message, options) {
        successCalls.push({ message, options });
        return Promise.resolve();
      },
      error(message, options) {
        errorCalls.push({ message, options });
        return errorDialogPromise || Promise.resolve();
      },
      alert(message, options) {
        alertCalls.push({ message, options });
        return Promise.resolve();
      },
    };
  }
  const documentObject = {
    querySelector(selector) {
      if (selector === ".content-area") return content;
      return selector === '[data-jail-root="1"]' ? root : null;
    },
  };

  vm.runInNewContext(source, {
    window: windowObject,
    document: documentObject,
    Promise,
    Array,
    Error,
    Number,
    String,
    JSON,
    fetch: async (url, options) => {
      fetchCalls.push({ url, options });
      return fetchPromise || fetchResponse();
    },
  }, { filename: "jail-page.js" });

  return {
    listeners,
    confirmCalls,
    successCalls,
    errorCalls,
    alertCalls,
    fetchCalls,
    reloadCalls: () => reloadCalls,
    resolveConfirmation,
    resolveFetch,
    resolveErrorDialog,
    content,
    storage,
    windowObject,
  };
}

function createReleaseSubmission(prisonerName = "成昆", dossierState = createDossier(), initiallyDisabled = false) {
  let submitted = 0;
  let focusCalls = 0;
  const releaseButton = {
    dataset: {},
    disabled: initiallyDisabled,
    focus() {
      focusCalls += 1;
    },
  };
  const form = {
    dataset: { releasePrisonerName: prisonerName },
    closest(selector) {
      if (selector === "form[data-jail-release-form]") {
        return form;
      }
      if (selector === "[data-prisoner-id]") {
        return dossierState.dossier;
      }
      return null;
    },
    querySelector(selector) {
      return selector === 'button[type="submit"]' ? releaseButton : null;
    },
    submit() {
      submitted += 1;
    },
  };
  dossierState.buttons.push(releaseButton);
  const event = {
    target: form,
    defaultPrevented: false,
    preventDefault() {
      event.defaultPrevented = true;
    },
  };

  return {
    dossier: dossierState.dossier,
    event,
    focusCalls: () => focusCalls,
    form,
    releaseButton,
    submitted: () => submitted,
  };
}

function createExecuteSubmission(prisonerName = "成昆", dossierState = createDossier(), initiallyDisabled = false) {
  let submitted = 0;
  let focusCalls = 0;
  const executeButton = {
    dataset: {},
    disabled: initiallyDisabled,
    focus() {
      focusCalls += 1;
    },
  };
  const form = {
    dataset: { executePrisonerName: prisonerName },
    closest(selector) {
      if (selector === "form[data-jail-execute-form]") {
        return form;
      }
      if (selector === "[data-prisoner-id]") {
        return dossierState.dossier;
      }
      return null;
    },
    querySelector(selector) {
      return selector === 'button[type="submit"]' ? executeButton : null;
    },
    submit() {
      submitted += 1;
    },
  };
  dossierState.buttons.push(executeButton);
  const event = {
    target: form,
    defaultPrevented: false,
    preventDefault() {
      event.defaultPrevented = true;
    },
  };

  return {
    dossier: dossierState.dossier,
    event,
    focusCalls: () => focusCalls,
    form,
    executeButton,
    submitted: () => submitted,
  };
}

function createDossier() {
  const buttons = [];
  const classNames = new Set();
  const historyEntries = [];
  const dossier = {
    dataset: {},
    classList: {
      add(name) {
        classNames.add(name);
      },
      remove(name) {
        classNames.delete(name);
      },
      contains(name) {
        return classNames.has(name);
      },
    },
    querySelectorAll(selector) {
      if (selector === "button") {
        return buttons;
      }
      if (selector === "button[data-jail-action]") {
        return buttons.filter((button) => button.dataset.jailAction);
      }
      return selector === "[data-jail-history-item]" ? historyEntries : [];
    },
  };
  return { buttons, dossier, historyEntries };
}

function createActionClick({
  action = "recruit",
  dossierState = createDossier(),
  initiallyDisabled = false,
  mode = "standard",
} = {}) {
  let focusCalls = 0;
  const button = {
    dataset: {
      jailAction: action,
      mode,
      actionUrl: "/jail/1/recruit/api/",
    },
    disabled: initiallyDisabled,
    closest(selector) {
      if (selector === "button[data-jail-action]") {
        return button;
      }
      if (selector === "[data-prisoner-id]") {
        return dossierState.dossier;
      }
      return null;
    },
    focus() {
      focusCalls += 1;
    },
  };
  dossierState.buttons.push(button);
  const event = {
    target: button,
    defaultPrevented: false,
    preventDefault() {
      event.defaultPrevented = true;
    },
  };
  return {
    button,
    dossier: dossierState.dossier,
    dossierState,
    event,
    focusCalls: () => focusCalls,
  };
}

function createRecruitClick(dossierState = createDossier()) {
  return createActionClick({ dossierState });
}

function createHistoryClick(dossierState = createDossier()) {
  const button = {
    dataset: { prisonerName: "成昆" },
    disabled: false,
    closest(selector) {
      if (selector === "button[data-jail-history-open]") {
        return button;
      }
      if (selector === "[data-prisoner-id]") {
        return dossierState.dossier;
      }
      return null;
    },
  };
  dossierState.buttons.push(button);
  const event = {
    target: button,
    defaultPrevented: false,
    preventDefault() {
      event.defaultPrevented = true;
    },
  };
  return { button, dossier: dossierState.dossier, event };
}

test("release cancellation keeps the prisoner and names the irreversible action", async () => {
  const harness = createHarness({ confirmed: false });
  const submission = createReleaseSubmission();

  assert.equal(typeof harness.listeners.submit, "function");
  harness.listeners.submit(submission.event);
  await flushPromises();

  assert.equal(submission.event.defaultPrevented, true);
  assert.equal(submission.submitted(), 0);
  assert.equal(harness.confirmCalls.length, 1);
  assert.match(harness.confirmCalls[0].message, /成昆/);
  assert.match(harness.confirmCalls[0].message, /无法撤回/);
  assert.equal(harness.confirmCalls[0].options.title, "确认释放");
  assert.equal(harness.confirmCalls[0].options.okText, "确认释放");
  assert.equal(submission.focusCalls(), 1);
  assert.equal(submission.dossier.dataset.jailActionPending, undefined);
});

test("release confirmation ignores duplicate submits and submits the form once", async () => {
  const harness = createHarness({ deferred: true });
  const submission = createReleaseSubmission("西门吹雪");

  assert.equal(typeof harness.listeners.submit, "function");
  harness.listeners.submit(submission.event);
  harness.listeners.submit(submission.event);
  assert.equal(harness.confirmCalls.length, 1);
  assert.equal(submission.dossier.dataset.jailActionPending, "1");

  harness.resolveConfirmation(true);
  await flushPromises();

  assert.equal(submission.submitted(), 1);
  assert.equal(submission.dossier.dataset.jailActionPending, "1");
});

test("release confirmation falls back to the native confirm dialog", async () => {
  const harness = createHarness({ confirmed: true, sharedDialog: false });
  const submission = createReleaseSubmission("花满楼");

  assert.equal(typeof harness.listeners.submit, "function");
  harness.listeners.submit(submission.event);
  await flushPromises();

  assert.equal(harness.confirmCalls[0].source, "native");
  assert.equal(submission.submitted(), 1);
});

test("recruit failure shows only its story and reloads after acknowledgement", async () => {
  const story = "他沉默许久，最终仍未应允。";
  const harness = createHarness({
    confirmed: true,
    fetchPayload: {
      success: true,
      recruited: false,
      guest_id: null,
      mode: "standard",
      initial_loyalty: null,
      gold_cost: 1,
      copy_key: "recruitment.failure.standard.1",
      copy_params: { prisoner_name: "成昆", new_loyalty: 0 },
      text: story,
    },
  });
  const click = createRecruitClick();

  harness.listeners.click(click.event);
  await flushPromises();
  await flushPromises();

  assert.equal(click.event.defaultPrevented, true);
  assert.equal(harness.fetchCalls.length, 1);
  assert.equal(harness.successCalls.length, 1);
  assert.equal(harness.successCalls[0].options.title, "归附未成");
  assert.equal(harness.successCalls[0].message, story);
  assert.equal(harness.reloadCalls(), 1);
});

test("recruit confirmation explains both costs without exposing odds", async () => {
  const harness = createHarness({ confirmed: false });
  const click = createRecruitClick();

  harness.listeners.click(click.event);
  await flushPromises();

  assert.equal(harness.confirmCalls.length, 1);
  assert.match(harness.confirmCalls[0].message, /消耗所示金条/);
  assert.match(harness.confirmCalls[0].message, /今日的归附尝试/);
  assert.doesNotMatch(harness.confirmCalls[0].message, /概率|胜算|[%％]/);
  assert.equal(harness.fetchCalls.length, 0);
});

test("cancelled recruit confirmation ignores repeats and restores focus", async () => {
  const harness = createHarness({ deferred: true });
  const click = createRecruitClick();

  harness.listeners.click(click.event);
  harness.listeners.click(click.event);
  assert.equal(harness.confirmCalls.length, 1);

  harness.resolveConfirmation(false);
  await flushPromises();

  assert.equal(click.focusCalls(), 1);
  assert.equal(click.dossier.dataset.jailActionPending, undefined);
});

test("pending request blocks every action for the same prisoner", async () => {
  const harness = createHarness({ confirmed: true, deferredFetch: true, fetchPayload: { success: true } });
  const dossierState = createDossier();
  const recruit = createRecruitClick(dossierState);
  const observe = createActionClick({ action: "observe", dossierState });

  harness.listeners.click(recruit.event);
  await flushPromises();

  assert.equal(harness.fetchCalls.length, 1);
  assert.equal(recruit.dossier.classList.contains("jail-action-pending"), true);
  assert.equal(recruit.button.disabled, true);
  assert.equal(observe.button.disabled, true);

  harness.listeners.click(observe.event);
  await flushPromises();
  assert.equal(harness.fetchCalls.length, 1);

  harness.resolveFetch();
  await flushPromises();
  await flushPromises();
});

test("request error restores prior controls after the dialog and focuses its trigger", async () => {
  const harness = createHarness({
    confirmed: true,
    fetchError: "请求失败",
    deferredErrorDialog: true,
  });
  const dossierState = createDossier();
  const recruit = createRecruitClick(dossierState);
  const availableAction = createActionClick({ action: "observe", dossierState });
  const serverDisabledAction = createActionClick({
    action: "observe",
    dossierState,
    initiallyDisabled: true,
  });

  harness.listeners.click(recruit.event);
  await flushPromises();
  await flushPromises();

  assert.equal(harness.errorCalls.length, 1);
  assert.equal(recruit.focusCalls(), 0);
  assert.equal(recruit.button.disabled, true);
  assert.equal(availableAction.button.disabled, true);
  assert.equal(serverDisabledAction.button.disabled, true);

  harness.resolveErrorDialog();
  await flushPromises();

  assert.equal(recruit.button.disabled, false);
  assert.equal(availableAction.button.disabled, false);
  assert.equal(serverDisabledAction.button.disabled, true);
  assert.equal(recruit.focusCalls(), 1);
  assert.equal(recruit.dossier.dataset.jailActionPending, undefined);
});

test("pending JSON request blocks release submit and history dialog for its prisoner", async () => {
  const harness = createHarness({ confirmed: true, deferredFetch: true, fetchPayload: { success: true } });
  const dossierState = createDossier();
  const recruit = createRecruitClick(dossierState);
  const release = createReleaseSubmission("成昆", dossierState);
  const history = createHistoryClick(dossierState);

  harness.listeners.click(recruit.event);
  await flushPromises();

  assert.equal(release.releaseButton.disabled, true);
  assert.equal(history.button.disabled, true);
  harness.listeners.submit(release.event);
  harness.listeners.click(history.event);
  await flushPromises();

  assert.equal(release.event.defaultPrevented, true);
  assert.equal(history.event.defaultPrevented, true);
  assert.equal(harness.confirmCalls.length, 1);
  assert.equal(release.submitted(), 0);
  assert.equal(harness.alertCalls.length, 0);

  harness.resolveFetch();
  await flushPromises();
  await flushPromises();
});

test("pending release confirmation blocks JSON actions for its prisoner", async () => {
  const harness = createHarness({ deferred: true });
  const dossierState = createDossier();
  const release = createReleaseSubmission("成昆", dossierState);
  const recruit = createRecruitClick(dossierState);

  harness.listeners.submit(release.event);
  harness.listeners.click(recruit.event);
  await flushPromises();

  assert.equal(harness.confirmCalls.length, 1);
  assert.equal(harness.fetchCalls.length, 0);
  assert.equal(release.dossier.dataset.jailActionPending, "1");

  harness.resolveConfirmation(false);
  await flushPromises();
});

test("release confirmation error clears its locks and restores submit focus", async () => {
  const harness = createHarness({ confirmError: "确认弹窗失败" });
  const submission = createReleaseSubmission();

  harness.listeners.submit(submission.event);
  await flushPromises();
  await flushPromises();

  assert.equal(harness.errorCalls.length, 1);
  assert.equal(submission.submitted(), 0);
  assert.equal(submission.form.dataset.releaseConfirmPending, undefined);
  assert.equal(submission.dossier.dataset.jailActionPending, undefined);
  assert.equal(submission.focusCalls(), 1);
});

test("successful JSON action restores both scroll areas once after reload", async () => {
  const harness = createHarness({
    fetchPayload: { success: true }, contentTop: 920, windowTop: 180,
  });
  const click = createActionClick({ action: "observe" });
  harness.listeners.click(click.event);
  await flushPromises();
  await flushPromises();

  assert.equal(harness.reloadCalls(), 1);
  const nextPage = createHarness({ storage: harness.storage });
  assert.equal(nextPage.content.scrollTop, 920);
  assert.equal(nextPage.windowObject.scrollY, 180);
  assert.equal(nextPage.storage.size, 0);
  const laterVisit = createHarness({ storage: harness.storage });
  assert.equal(laterVisit.content.scrollTop, 0);
});

test("release saves scroll only after confirmation", async () => {
  const accepted = createHarness({ confirmed: true, contentTop: 820 });
  accepted.listeners.submit(createReleaseSubmission().event);
  await flushPromises();
  assert.equal(createHarness({ storage: accepted.storage }).content.scrollTop, 820);

  const cancelled = createHarness({ confirmed: false, contentTop: 820 });
  cancelled.listeners.submit(createReleaseSubmission().event);
  await flushPromises();
  assert.equal(cancelled.storage.size, 0);
});

test("storage restrictions do not prevent actions or reload", async () => {
  const harness = createHarness({ storageDisabled: true, fetchPayload: { success: true } });
  harness.listeners.click(createActionClick({ action: "observe" }).event);
  await flushPromises();
  await flushPromises();
  assert.equal(harness.reloadCalls(), 1);
  assert.equal(harness.errorCalls.length, 0);
});

test("request failures do not leave a scroll record for a later visit", async () => {
  const harness = createHarness({ fetchError: "请求失败", contentTop: 820 });
  harness.listeners.click(createActionClick({ action: "observe" }).event);
  await flushPromises();
  await flushPromises();
  assert.equal(harness.reloadCalls(), 0);
  assert.equal(harness.storage.size, 0);
});

class FakeElement {
  constructor(tagName) {
    this.tagName = String(tagName).toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.dataset = {};
    this.attributes = new Map();
    this.style = {};
    this.disabled = false;
    this.hidden = false;
    this.value = "";
    this.selected = false;
    this.id = "";
    this.type = "";
    this._textContent = "";
    this._classes = new Set();
    this.classList = {
      add: (...names) => names.forEach((n) => this._classes.add(n)),
      remove: (...names) => names.forEach((n) => this._classes.delete(n)),
      contains: (name) => this._classes.has(name),
    };
  }

  get className() {
    return Array.from(this._classes).join(" ");
  }

  set className(value) {
    this._classes = new Set(String(value || "").split(/\s+/).filter(Boolean));
  }

  get firstChild() {
    return this.children[0] || null;
  }

  get textContent() {
    if (this.children.length === 0) {
      return this._textContent;
    }
    return this.children.map((child) => child.textContent).join("");
  }

  set textContent(value) {
    this.children = [];
    this._textContent = String(value ?? "");
  }

  get options() {
    return this.children.filter((child) => child.tagName === "OPTION");
  }

  get selectedOptions() {
    return this.options.filter((option) => option.selected || (this.value && option.value === this.value));
  }

  setAttribute(name, value) {
    const str = String(value);
    this.attributes.set(name, str);
    if (name === "id") this.id = str;
    if (name === "type") this.type = str;
    if (name === "class") this.className = str;
    if (name.startsWith("data-")) {
      const camel = name.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
      this.dataset[camel] = str;
    }
  }

  getAttribute(name) {
    if (name.startsWith("data-")) {
      const camel = name.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
      if (camel in this.dataset) return this.dataset[camel];
    }
    return this.attributes.get(name) ?? null;
  }

  appendChild(child) {
    child.parentNode = this;
    this.children.push(child);
    return child;
  }

  removeChild(child) {
    const idx = this.children.indexOf(child);
    if (idx >= 0) {
      this.children.splice(idx, 1);
      child.parentNode = null;
    }
    return child;
  }

  remove() {
    if (this.parentNode) {
      this.parentNode.removeChild(this);
    }
  }

  focus() {}

  matches(selector) {
    const trimmed = selector.trim();
    if (trimmed === "button") return this.tagName === "BUTTON";
    if (trimmed === 'button[type="submit"]') return this.tagName === "BUTTON" && this.type === "submit";
    if (trimmed === 'form[data-jail-release-form] button[type="submit"]') {
      return this.tagName === "BUTTON" && this.type === "submit" && this.parentNode?.tagName === "FORM" && "jailReleaseForm" in this.parentNode.dataset;
    }
    if (trimmed === 'form[data-jail-execute-form] button[type="submit"]') {
      return this.tagName === "BUTTON" && this.type === "submit" && this.parentNode?.tagName === "FORM" && "jailExecuteForm" in this.parentNode.dataset;
    }
    const attrMatches = [...trimmed.matchAll(/\[([^\]=]+)(?:="([^"]*)")?\]/g)];
    const tagMatch = trimmed.match(/^([a-z]+)/i);
    if (tagMatch && this.tagName !== tagMatch[1].toUpperCase()) {
      return false;
    }
    if (!attrMatches.length) {
      return Boolean(tagMatch);
    }
    return attrMatches.every(([, attr, expected]) => {
      const actual = this.getAttribute(attr);
      if (expected === undefined) return actual !== null;
      return actual === expected;
    });
  }

  closest(selector) {
    let cur = this;
    while (cur) {
      if (cur.matches(selector)) return cur;
      cur = cur.parentNode;
    }
    return null;
  }

  querySelectorAll(selector) {
    const results = [];
    const visit = (node) => {
      for (const child of node.children) {
        if (child.matches(selector)) results.push(child);
        visit(child);
      }
    };
    visit(this);
    return results;
  }

  querySelector(selector) {
    return this.querySelectorAll(selector)[0] || null;
  }
}

function createDynamicWorkspace({ fetchPayload, confirmed = true } = {}) {
  const listeners = {};
  const successCalls = [];
  const errorCalls = [];
  let reloadCalls = 0;

  const root = new FakeElement("section");
  root.setAttribute("data-jail-root", "1");
  root.setAttribute("data-jail-capacity", "3");
  root.addEventListener = (type, handler) => {
    listeners[type] = handler;
  };

  const countEl = new FakeElement("strong");
  countEl.setAttribute("data-jail-count", "");
  countEl.textContent = "2 / 3";
  root.appendChild(countEl);

  const listEl = new FakeElement("div");
  listEl.setAttribute("data-jail-prisoner-list", "");
  root.appendChild(listEl);

  const emptyEl = new FakeElement("section");
  emptyEl.setAttribute("data-jail-empty-panel", "");
  emptyEl.hidden = true;
  root.appendChild(emptyEl);

  const makeCard = (id, slot) => {
    const card = new FakeElement("article");
    card.setAttribute("data-prisoner-id", String(id));
    card.setAttribute("data-jail-dynamic", "1");
    card.setAttribute("data-observe-url", `/jail/${id}/observe/api/`);
    card.setAttribute("data-milestone-url", `/jail/${id}/milestone/api/`);

    const slotLabel = new FakeElement("span");
    slotLabel.setAttribute("data-jail-slot-label", "");
    slotLabel.textContent = `牢位 ${slot}`;
    card.appendChild(slotLabel);

    const historyBtn = new FakeElement("button");
    historyBtn.setAttribute("data-jail-history-open", "");
    card.appendChild(historyBtn);

    const releaseForm = new FakeElement("form");
    releaseForm.setAttribute("data-jail-release-form", "");
    const releaseBtn = new FakeElement("button");
    releaseBtn.type = "submit";
    releaseForm.appendChild(releaseBtn);
    card.appendChild(releaseForm);

    const executeForm = new FakeElement("form");
    executeForm.setAttribute("data-jail-execute-form", "");
    const executeBtn = new FakeElement("button");
    executeBtn.type = "submit";
    executeForm.appendChild(executeBtn);
    card.appendChild(executeForm);

    for (const prefix of ["heart", "affinity"]) {
      const val = new FakeElement("strong");
      val.setAttribute(`data-jail-${prefix}-value`, "");
      val.textContent = "50";
      const track = new FakeElement("div");
      track.setAttribute(`data-jail-${prefix}-track`, "");
      const fill = new FakeElement("span");
      fill.setAttribute(`data-jail-${prefix}-fill`, "");
      track.appendChild(fill);
      card.appendChild(val);
      card.appendChild(track);
    }

    const rem = new FakeElement("strong");
    rem.setAttribute("data-jail-remaining-actions", "");
    rem.textContent = "2 / 2";
    card.appendChild(rem);

    const feed = new FakeElement("section");
    feed.setAttribute("data-jail-dialogue-feed", "");
    feed.hidden = true;
    const feedCount = new FakeElement("span");
    feedCount.setAttribute("data-jail-dialogue-count", "");
    const feedList = new FakeElement("div");
    feedList.setAttribute("data-jail-dialogue-list", "");
    feed.appendChild(feedCount);
    feed.appendChild(feedList);
    card.appendChild(feed);

    const milestoneSlot = new FakeElement("div");
    milestoneSlot.setAttribute("data-jail-milestone-slot", "");
    card.appendChild(milestoneSlot);

    const clueCount = new FakeElement("span");
    clueCount.setAttribute("data-jail-clue-count", "");
    const obsBody = new FakeElement("div");
    obsBody.setAttribute("data-jail-observation-body", "");
    card.appendChild(clueCount);
    card.appendChild(obsBody);

    const methodsRem = new FakeElement("span");
    methodsRem.setAttribute("data-jail-methods-remaining", "");
    card.appendChild(methodsRem);

    for (const methodKey of ["kindness", "bribe", "reason", "might"]) {
      const mCard = new FakeElement("div");
      mCard.setAttribute("data-method-card", methodKey);
      const note = new FakeElement("span");
      note.setAttribute("data-method-note", "");
      const cost = new FakeElement("span");
      cost.setAttribute("data-method-cost", "");
      const streak = new FakeElement("span");
      streak.setAttribute("data-method-streak", "");
      streak.hidden = true;
      const usedToday = new FakeElement("span");
      usedToday.setAttribute("data-method-used-today", "");
      usedToday.hidden = true;
      mCard.appendChild(note);
      mCard.appendChild(cost);
      mCard.appendChild(streak);
      mCard.appendChild(usedToday);

      if (methodKey === "reason" || methodKey === "might") {
        const select = new FakeElement("select");
        select.setAttribute("data-speaker-select", methodKey);
        const opt = new FakeElement("option");
        opt.value = "42";
        opt.dataset.speakerName = "纵横客";
        opt.dataset.speakerArchetype = "文";
        opt.dataset.speakerAssessment = "略占上风";
        opt.textContent = "纵横客（文 · 略占上风）";
        opt.selected = true;
        select.value = "42";
        select.appendChild(opt);
        mCard.appendChild(select);
      }

      const btn = new FakeElement("button");
      btn.setAttribute("data-jail-action", "interact");
      btn.setAttribute("data-method", methodKey);
      btn.setAttribute("data-action-url", `/jail/${id}/interact/api/`);
      mCard.appendChild(btn);
      card.appendChild(mCard);
    }

    const subtitle = new FakeElement("span");
    subtitle.setAttribute("data-jail-recruitment-subtitle", "");
    card.appendChild(subtitle);

    for (const mode of ["standard", "negotiated", "heartfelt"]) {
      const btn = new FakeElement("button");
      btn.setAttribute("data-jail-action", "recruit");
      btn.setAttribute("data-mode", mode);
      btn.setAttribute("data-action-url", `/jail/${id}/recruit/api/`);
      const conf = new FakeElement("em");
      conf.setAttribute("data-offer-confidence", "");
      const cond = new FakeElement("span");
      cond.setAttribute("data-offer-condition", "");
      const reward = new FakeElement("span");
      reward.setAttribute("data-offer-reward", "");
      btn.appendChild(conf);
      btn.appendChild(cond);
      btn.appendChild(reward);
      card.appendChild(btn);
    }

    const historyData = new FakeElement("div");
    historyData.setAttribute("data-jail-history-data", "");
    card.appendChild(historyData);

    listEl.appendChild(card);
    return card;
  };

  const firstCard = makeCard(1, 1);
  const secondCard = makeCard(2, 2);

  const windowObject = {
    scrollY: 300,
    scrollX: 0,
    sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    scrollTo() {},
    requestAnimationFrame(cb) { cb(); },
    JailPageCore: coreModule,
    gameConfirm: async () => confirmed,
    gameDialog: {
      success: async (message, options) => { successCalls.push({ message, options }); },
      error: async (message, options) => { errorCalls.push({ message, options }); },
      alert: async () => {},
    },
    location: {
      pathname: "/jail/",
      reload() { reloadCalls += 1; },
    },
  };
  const documentObject = {
    createElement: (tag) => new FakeElement(tag),
    querySelector: (selector) => (selector === '[data-jail-root="1"]' ? root : null),
  };

  vm.runInNewContext(source, {
    window: windowObject,
    document: documentObject,
    Promise,
    Array,
    Error,
    Number,
    String,
    Boolean,
    JSON,
    fetch: async () => ({
      ok: true,
      json: async () => fetchPayload,
    }),
  }, { filename: "jail-page.js" });

  return {
    root,
    listEl,
    emptyEl,
    countEl,
    firstCard,
    secondCard,
    listeners,
    successCalls,
    errorCalls,
    reloadCalls: () => reloadCalls,
  };
}

test("dynamic interaction updates dossier in place without reload and syncs used speaker across cards", async () => {
  const updatedPrisoner = {
    id: 1,
    heart: 42,
    affinity: 38,
    observed: true,
    revealed_level: 2,
    clues: [{ text: "线索一" }, { text: "线索二" }],
    daily_limit: 2,
    remaining_actions: 1,
    can_interact: false,
    recruitment_attempted_today: false,
    pending_milestone: {
      title: "沙盘问势",
      threshold: 35,
      prompt: "对方询问下一步取舍。",
      choices: [
        { key: "aligned", label: "展开地图", hint: "缓图归心" },
        { key: "alternative", label: "直断大势", hint: "急破心防" },
      ],
    },
    methods: {
      kindness: { label: "礼贤下士", cost_text: "80,000 银两", note_status: "untested", note_label: "尚未试探", streak: 0, diminishing_next: false, used_today: false },
      bribe: { label: "许以重利", cost_text: "1 根金条", note_status: "taboo", note_label: "已踩雷·忌讳", streak: 0, diminishing_next: false, used_today: false },
      reason: { label: "陈明大势", cost_text: "无额外消耗", note_status: "matched", note_label: "已验证·契合", streak: 2, diminishing_next: true, used_today: true },
      might: { label: "以武慑服", cost_text: "无额外消耗", note_status: "untested", note_label: "尚未试探", streak: 0, diminishing_next: false, used_today: false },
    },
    speaker_options: {
      reason: [{ id: 42, name: "纵横客", archetype_label: "文", assessment: "略占上风", used_today: true, available: false }],
      might: [{ id: 42, name: "纵横客", archetype_label: "文", assessment: "难以奏效", used_today: true, available: false }],
    },
    recruitment_offers: {
      standard: { mode: "standard", eligible: false, gold_cost: 1, initial_loyalty: 35, starting_level: 1, reward_summary: "标准随机", confidence_tier: "low", confidence_label: "勉强一试", heart_max: 30, affinity_min: 0 },
      negotiated: { mode: "negotiated", eligible: false, gold_cost: 1, initial_loyalty: 50, starting_level: 3, reward_summary: "属性择优", confidence_tier: "medium", confidence_label: "五五之数", heart_max: 45, affinity_min: 60 },
      heartfelt: { mode: "heartfelt", eligible: false, gold_cost: 2, initial_loyalty: 65, starting_level: 5, reward_summary: "属性择优 · 运势保底", confidence_tier: "high", confidence_label: "十拿九稳", heart_max: 100, affinity_min: 100 },
    },
    history: [
      { method_label: "陈明大势", outcome: "matched", outcome_label: "投其所好", text: "对方频频点头。", heart_delta: -6, affinity_delta: 12, speaker_name: "纵横客", speaker_loyalty_delta: 0 },
    ],
  };
  const ws = createDynamicWorkspace({
    fetchPayload: { success: true, used_speaker_id: 42, result: { text: "对方频频点头。", heart_delta: -6, affinity_delta: 12 }, prisoner: updatedPrisoner },
  });

  const reasonBtn = ws.firstCard.querySelector('button[data-jail-action="interact"][data-method="reason"]');
  ws.listeners.click({ target: reasonBtn, preventDefault() {} });
  await flushPromises();
  await flushPromises();

  assert.equal(ws.reloadCalls(), 0);
  assert.equal(ws.successCalls.length, 0);
  assert.equal(ws.errorCalls.length, 0);
  assert.equal(ws.firstCard.querySelector("[data-jail-heart-value]").textContent, "42");
  assert.equal(ws.firstCard.querySelector("[data-jail-affinity-value]").textContent, "38");
  assert.equal(ws.firstCard.querySelector("[data-jail-dialogue-feed]").hidden, false);
  assert.match(ws.firstCard.querySelector("[data-jail-dialogue-list]").textContent, /对方频频点头/);

  const milestoneBtns = ws.firstCard.querySelectorAll('button[data-jail-action="milestone"]');
  assert.equal(milestoneBtns.length, 2);
  assert.equal(milestoneBtns[0].className, "tw-btn-secondary jail-milestone-choice");
  assert.equal(milestoneBtns[1].className, "tw-btn-secondary jail-milestone-choice");

  const reasonCard = ws.firstCard.querySelector('[data-method-card="reason"]');
  assert.equal(reasonCard.querySelector("[data-method-note]").textContent, "已验证·契合");
  assert.equal(reasonCard.querySelector("[data-method-streak]").hidden, false);
  assert.equal(reasonCard.querySelector("[data-method-used-today]").hidden, false);

  const otherReasonSelect = ws.secondCard.querySelector('select[data-speaker-select="reason"]');
  assert.equal(otherReasonSelect.options[0].disabled, true);
  assert.match(otherReasonSelect.options[0].textContent, /今日已用/);
  assert.equal(otherReasonSelect.value, "");
  assert.equal(ws.firstCard.querySelector("button[data-jail-history-open]").disabled, false);
  assert.equal(ws.firstCard.querySelector('form[data-jail-release-form] button[type="submit"]').disabled, false);
  assert.equal(ws.firstCard.querySelector('form[data-jail-execute-form] button[type="submit"]').disabled, false);
});

test("execute cancellation keeps the prisoner and warns of permanent destruction", async () => {
  const harness = createHarness({ confirmed: false });
  const submission = createExecuteSubmission("成昆");

  harness.listeners.submit(submission.event);
  await flushPromises();

  assert.equal(submission.event.defaultPrevented, true);
  assert.equal(submission.submitted(), 0);
  assert.equal(harness.confirmCalls.length, 1);
  assert.match(harness.confirmCalls[0].message, /成昆/);
  assert.match(harness.confirmCalls[0].message, /直接销毁/);
  assert.match(harness.confirmCalls[0].message, /不会返回原庄园/);
  assert.match(harness.confirmCalls[0].message, /无法撤回/);
  assert.equal(harness.confirmCalls[0].options.title, "确认处决");
  assert.equal(harness.confirmCalls[0].options.okText, "确认处决");
  assert.equal(harness.confirmCalls[0].options.danger, true);
  assert.equal(submission.focusCalls(), 1);
  assert.equal(submission.dossier.dataset.jailActionPending, undefined);
});

test("execute confirmation ignores duplicate submits, saves scroll, and submits once", async () => {
  const harness = createHarness({ deferred: true, contentTop: 740 });
  const submission = createExecuteSubmission("西门吹雪");

  harness.listeners.submit(submission.event);
  harness.listeners.submit(submission.event);
  assert.equal(harness.confirmCalls.length, 1);
  assert.equal(submission.dossier.dataset.jailActionPending, "1");

  harness.resolveConfirmation(true);
  await flushPromises();

  assert.equal(submission.submitted(), 1);
  assert.equal(submission.dossier.dataset.jailActionPending, "1");
  assert.equal(createHarness({ storage: harness.storage }).content.scrollTop, 740);
});

test("pending execute confirmation blocks JSON actions and pending JSON request blocks execute submit", async () => {
  const confirmHarness = createHarness({ deferred: true });
  const confirmDossier = createDossier();
  const execSub = createExecuteSubmission("成昆", confirmDossier);
  const recruitClick = createRecruitClick(confirmDossier);

  confirmHarness.listeners.submit(execSub.event);
  confirmHarness.listeners.click(recruitClick.event);
  await flushPromises();

  assert.equal(confirmHarness.confirmCalls.length, 1);
  assert.equal(confirmHarness.fetchCalls.length, 0);
  confirmHarness.resolveConfirmation(false);
  await flushPromises();

  const fetchHarness = createHarness({ confirmed: true, deferredFetch: true, fetchPayload: { success: true } });
  const fetchDossier = createDossier();
  const recruit = createRecruitClick(fetchDossier);
  const execute = createExecuteSubmission("成昆", fetchDossier);

  fetchHarness.listeners.click(recruit.event);
  await flushPromises();

  assert.equal(execute.executeButton.disabled, true);
  fetchHarness.listeners.submit(execute.event);
  await flushPromises();
  assert.equal(execute.event.defaultPrevented, true);
  assert.equal(execute.submitted(), 0);
  assert.equal(fetchHarness.confirmCalls.length, 1);

  fetchHarness.resolveFetch();
  await flushPromises();
  await flushPromises();
});

test("dynamic successful recruitment shows starting level and removes card without reload", async () => {
  const ws = createDynamicWorkspace({
    fetchPayload: {
      success: true,
      recruited: true,
      guest_id: 99,
      mode: "heartfelt",
      starting_level: 5,
      initial_loyalty: 65,
      gold_cost: 2,
      text: "对方推开牢门郑重行礼。",
      prisoner: null,
    },
  });

  const heartfeltBtn = ws.firstCard.querySelector('button[data-jail-action="recruit"][data-mode="heartfelt"]');
  ws.listeners.click({ target: heartfeltBtn, preventDefault() {} });
  await flushPromises();
  await flushPromises();

  assert.equal(ws.reloadCalls(), 0);
  assert.equal(ws.successCalls.length, 1);
  assert.equal(ws.successCalls[0].options.title, "归附完成");
  assert.match(ws.successCalls[0].message, /已成为 5 级门客｜初始忠诚 65/);
  assert.equal(ws.listEl.children.length, 1);
  assert.equal(ws.secondCard.querySelector("[data-jail-slot-label]").textContent, "牢位 1");
  assert.equal(ws.countEl.textContent, "1 / 3");
});
