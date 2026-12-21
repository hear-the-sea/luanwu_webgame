(function () {
  const COLLAPSE_STORAGE_KEY = "manor-collapse-states";

  function getCollapseStates() {
    try {
      return JSON.parse(window.localStorage.getItem(COLLAPSE_STORAGE_KEY) || "{}");
    } catch (error) {
      console.warn("读取首页折叠状态失败:", error);
      return {};
    }
  }

  function saveCollapseStates(states) {
    try {
      window.localStorage.setItem(COLLAPSE_STORAGE_KEY, JSON.stringify(states));
    } catch (error) {
      console.warn("保存首页折叠状态失败:", error);
    }
  }

  function getCSRFToken() {
    return window.GameHttp ? window.GameHttp.getCSRFToken(document) : "";
  }

  async function confirmAction(message, options) {
    if (typeof window.gameConfirm === "function") {
      return window.gameConfirm(message, options);
    }
    return window.confirm(message);
  }

  function safeBrowserErrorMessage(raw, fallback) {
    if (window.PlayerFacingCopy && typeof window.PlayerFacingCopy.browserErrorMessage === "function") {
      return window.PlayerFacingCopy.browserErrorMessage(raw, fallback);
    }
    const text = raw && typeof raw.message === "string" ? raw.message : raw;
    if (typeof text === "string") {
      const trimmed = text.trim();
      if (
        trimmed &&
        /[\u3400-\u9fff]/u.test(trimmed) &&
        !/(?:^|[\s(])(?:TypeError|ReferenceError|SyntaxError|RangeError|URIError|EvalError|ValueError|KeyError|AttributeError|RuntimeError|NameError|ZeroDivisionError|IntegrityError|OperationalError|ValidationError|Traceback)\s*:/i.test(trimmed)
      ) {
        return trimmed;
      }
    }
    return fallback;
  }

  function initMobileCollapses() {
    const isMobile = () => window.innerWidth <= 768;
    const states = getCollapseStates();

    document.querySelectorAll('[data-toggle="collapse"]').forEach((trigger) => {
      if (trigger.dataset.collapseBound === "1") {
        return;
      }
      const targetId = trigger.dataset.target;
      const target = targetId ? document.getElementById(targetId) : null;
      if (!target) {
        return;
      }
      trigger.dataset.collapseBound = "1";

      if (isMobile()) {
        const shouldCollapse = states[targetId] !== undefined ? states[targetId] : true;
        if (shouldCollapse) {
          trigger.classList.add("collapsed");
          target.classList.add("collapsed");
        }
      }

      trigger.addEventListener("click", () => {
        if (!isMobile()) {
          return;
        }

        const collapsed = trigger.classList.toggle("collapsed");
        target.classList.toggle("collapsed", collapsed);
        states[targetId] = collapsed;
        saveCollapseStates(states);
      });
    });
  }

  function initScoutRetreatForms() {
    document.querySelectorAll(".scout-retreat-form").forEach((form) => {
      if (form.dataset.scoutRetreatBound === "1") {
        return;
      }
      form.dataset.scoutRetreatBound = "1";
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        form.dataset.confirming = "true";
        form.dataset.actionPending = "1";
        let actionSubmitted = false;
        try {
          const confirmed = await confirmAction("确定要撤退侦察吗？探子将立即返程。", { title: "撤退确认" });
          if (confirmed) {
            form.submit();
            actionSubmitted = true;
          }
        } catch (error) {
          console.error("撤退确认失败:", error);
        } finally {
          delete form.dataset.confirming;
          if (!actionSubmitted) {
            delete form.dataset.actionPending;
          }
        }
      });
    });
  }

  function initRaidRetreatButtons() {
    document.querySelectorAll("[data-retreat-raid]").forEach((button) => {
      if (button.dataset.raidRetreatBound === "1") {
        return;
      }
      button.dataset.raidRetreatBound = "1";
      button.addEventListener("click", async () => {
        const retreatUrl = button.dataset.retreatUrl;
        if (!retreatUrl) {
          return;
        }

        button.dataset.confirming = "true";
        let confirmed;
        try {
          confirmed = await confirmAction("确定要撤退吗？部队将立即返程。", { title: "撤退确认" });
        } finally {
          delete button.dataset.confirming;
        }
        if (!confirmed) {
          return;
        }

        button.dataset.actionPending = "1";
        button.disabled = true;
        button.textContent = "撤退中...";

        try {
          const csrfToken = getCSRFToken();
          const response = await fetch(retreatUrl, {
            method: "POST",
            headers: csrfToken ? { "X-CSRFToken": csrfToken } : {},
          });
          const data = await response.json();
          if (data.success) {
            window.location.reload();
            return;
          }

          const errMsg = safeBrowserErrorMessage(data?.error, "请稍后重试");
          if (window.gameDialog?.error) {
            await window.gameDialog.error(`撤退失败：${errMsg}`, { title: "撤退失败" });
          } else if (typeof window.gameAlert === "function") {
            await window.gameAlert(`撤退失败：${errMsg}`, { title: "撤退失败" });
          } else {
            window.alert(`撤退失败：${errMsg}`);
          }
        } catch (error) {
          console.error("撤退请求失败:", error);
          if (window.gameDialog?.error) {
            await window.gameDialog.error("请求失败，请稍后重试", { title: "撤退失败" });
          } else if (typeof window.gameAlert === "function") {
            await window.gameAlert("请求失败，请稍后重试", { title: "撤退失败" });
          } else {
            window.alert("请求失败，请稍后重试");
          }
        }

        button.disabled = false;
        button.textContent = "撤退";
        delete button.dataset.actionPending;
      });
    });
  }

  function initResourceNodeHomeActions() {
    document.querySelectorAll("[data-rn-home-action]").forEach((button) => {
      if (button.dataset.rnActionBound === "1") {
        return;
      }
      button.dataset.rnActionBound = "1";
      button.addEventListener("click", async () => {
        if (button.dataset.confirming === "true" || button.dataset.actionPending === "1") {
          return;
        }
        const actionType = button.dataset.rnHomeAction || "";
        const actionUrl = button.dataset.actionUrl || "";
        if (!actionUrl) {
          return;
        }
        const idleText = button.textContent || "操作";
        let promptText = "确定要中途撤退吗？部队将按已行军时间折返。";
        let promptTitle = "确认撤退";
        let confirmOptions = { okText: "确认撤退", cancelText: "暂不撤退" };
        let payload = {};
        if (actionType === "recall") {
          const confirmFlee = button.dataset.confirmFlee === "1";
          const parsedKeepPct = Number.parseInt(button.dataset.keepPercent ?? "80", 10);
          const keepPct = Number.isFinite(parsedKeepPct) ? parsedKeepPct : 80;
          const lossPct = 100 - keepPct;
          const parsedRobberyPct = Number.parseInt(button.dataset.robberyPercent ?? "70", 10);
          const robberyPct = Number.isFinite(parsedRobberyPct) ? parsedRobberyPct : 70;
          const inFlightGuests = Number.parseInt(button.dataset.inFlightGuests || "0", 10) || 0;
          const reinfNote = inFlightGuests > 0 ? "\n（同时在途的增援部队也将自动零损折返）" : "";
          promptText = confirmFlee
            ? `当前有敌军正在赶来抢夺！弃点撤军将遗落 ${robberyPct}% 未归队收益在点位上，确定弃点吗？${reinfNote}`
            : `确定要提前召回驻守部队吗？无敌情主动召回将带回 ${keepPct}% 当前已采收益（损耗 ${lossPct}%），且不会在采空时惊动隐士。${reinfNote}`;
          promptTitle = confirmFlee ? "确认弃点撤军" : "确认提前召回";
          confirmOptions = {
            okText: confirmFlee ? "确认弃点" : "确认召回",
            cancelText: "暂不",
            danger: confirmFlee,
          };
          payload = { confirm_flee: confirmFlee };
        }

        button.dataset.confirming = "true";
        let confirmed;
        try {
          confirmed = await confirmAction(promptText, { title: promptTitle, ...confirmOptions });
        } finally {
          delete button.dataset.confirming;
        }
        if (!confirmed) {
          return;
        }

        button.dataset.actionPending = "1";
        button.disabled = true;
        button.textContent = "处理中...";
        try {
          const csrfToken = getCSRFToken();
          const response = await fetch(actionUrl, {
            method: "POST",
            headers: {
              "Content-Type": "application/json",
              ...(csrfToken ? { "X-CSRFToken": csrfToken } : {}),
            },
            body: JSON.stringify(payload),
          });
          if (response.redirected && response.url) {
            window.location.assign(response.url);
            return;
          }
          const data = await response.json().catch(() => ({}));
          if (response.ok && data.success) {
            window.location.reload();
            return;
          }
          const errMsg = safeBrowserErrorMessage(data?.error, "请稍后重试");
          if (window.gameDialog?.error) {
            await window.gameDialog.error(`操作失败：${errMsg}`, { title: "操作失败" });
          } else if (typeof window.gameAlert === "function") {
            await window.gameAlert(`操作失败：${errMsg}`, { title: "操作失败" });
          } else {
            window.alert(`操作失败：${errMsg}`);
          }
          if (response.status === 400 || response.status === 409) {
            window.location.reload();
            return;
          }
        } catch (error) {
          console.error("资源点操作请求失败:", error);
          if (window.gameDialog?.error) {
            await window.gameDialog.error("请求失败，请稍后重试", { title: "操作失败" });
          } else if (typeof window.gameAlert === "function") {
            await window.gameAlert("请求失败，请稍后重试", { title: "操作失败" });
          } else {
            window.alert("请求失败，请稍后重试");
          }
        }

        button.disabled = false;
        button.textContent = idleText;
        delete button.dataset.actionPending;
      });
    });
  }

  const EVENTS_VISIBLE_ROWS = 3;
  let eventsResizeBound = false;

  function syncEventsScrollHeight() {
    const tbody =
      typeof document.querySelector === "function"
        ? document.querySelector(".landing-dashboard .events-table tbody")
        : null;
    if (!tbody || !tbody.style) {
      return;
    }
    const rows =
      typeof tbody.querySelectorAll === "function"
        ? Array.from(tbody.querySelectorAll("tr")).filter((row) => !row.parentElement || row.parentElement === tbody)
        : [];
    if (rows.length <= EVENTS_VISIBLE_ROWS) {
      tbody.style.maxHeight = "none";
      tbody.style.overflowY = "visible";
      if (tbody.classList && typeof tbody.classList.remove === "function") {
        tbody.classList.remove("is-scrollable");
      }
      const thead =
        typeof document.querySelector === "function"
          ? document.querySelector(".landing-dashboard .events-table thead")
          : null;
      if (thead && thead.style) {
        thead.style.paddingRight = "";
      }
      return;
    }
    const visibleHeight = rows.slice(0, EVENTS_VISIBLE_ROWS).reduce((total, row) => {
      if (typeof row.getBoundingClientRect === "function") {
        const rect = row.getBoundingClientRect();
        if (rect && Number.isFinite(rect.height) && rect.height > 0) {
          return total + rect.height;
        }
      }
      return total + (Number(row.offsetHeight) || 0);
    }, 0);
    if (visibleHeight > 0) {
      tbody.style.maxHeight = `${Math.ceil(visibleHeight)}px`;
    }
    if (tbody.classList && typeof tbody.classList.add === "function") {
      tbody.classList.add("is-scrollable");
    }
    tbody.style.overflowY = "scroll";
    const thead =
      typeof document.querySelector === "function"
        ? document.querySelector(".landing-dashboard .events-table thead")
        : null;
    if (thead && thead.style) {
      const scrollbarWidth = Math.max(0, (Number(tbody.offsetWidth) || 0) - (Number(tbody.clientWidth) || 0));
      thead.style.paddingRight = scrollbarWidth > 0 ? `${scrollbarWidth}px` : "";
    }
  }

  function initEventsScrollHeight() {
    syncEventsScrollHeight();
    if (!eventsResizeBound && typeof window.addEventListener === "function") {
      eventsResizeBound = true;
      let rafId = null;
      window.addEventListener("resize", () => {
        if (typeof window.requestAnimationFrame === "function") {
          if (rafId !== null) return;
          rafId = window.requestAnimationFrame(() => {
            rafId = null;
            syncEventsScrollHeight();
          });
        } else {
          syncEventsScrollHeight();
        }
      });
    }
  }

  function initLandingPage() {
    initMobileCollapses();
    initScoutRetreatForms();
    initRaidRetreatButtons();
    initResourceNodeHomeActions();
    initEventsScrollHeight();
  }

  initLandingPage();
  if (typeof document.addEventListener === "function") {
    document.addEventListener("partial-nav:loaded", initLandingPage);
  }
})();
