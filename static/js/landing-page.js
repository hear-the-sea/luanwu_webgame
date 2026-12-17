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

  let seasonEventIntervalId = null;
  let seasonEventController = null;
  let seasonEventRunSeq = 0;

  function clearSeasonEventInterval() {
    seasonEventRunSeq += 1;
    if (seasonEventController) {
      seasonEventController.abort();
      seasonEventController = null;
    }
    if (seasonEventIntervalId !== null) {
      if (typeof window.clearInterval === "function") {
        window.clearInterval(seasonEventIntervalId);
      }
      seasonEventIntervalId = null;
    }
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

          if (window.gameDialog?.error) {
            await window.gameDialog.error(`撤退失败: ${data.error || "未知错误"}`, { title: "撤退失败" });
          } else if (typeof window.gameAlert === "function") {
            await window.gameAlert(`撤退失败: ${data.error || "未知错误"}`, { title: "撤退失败" });
          } else {
            window.alert(`撤退失败: ${data.error || "未知错误"}`);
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
            : `确定要提前召回驻守部队吗？无敌情主动召回将带回 ${keepPct}% 当前已采收益（损耗 ${lossPct}%），且不触发采空隐士终极判定。${reinfNote}`;
          promptTitle = confirmFlee ? "确认弃点撤军" : "确认提前召回";
          payload = { confirm_flee: confirmFlee };
        }

        button.dataset.confirming = "true";
        let confirmed;
        try {
          confirmed = await confirmAction(promptText, { title: promptTitle });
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
          const errMsg = data.error || "未知错误";
          if (window.gameDialog?.error) {
            await window.gameDialog.error(`操作失败: ${errMsg}`, { title: "操作失败" });
          } else if (typeof window.gameAlert === "function") {
            await window.gameAlert(`操作失败: ${errMsg}`, { title: "操作失败" });
          } else {
            window.alert(`操作失败: ${errMsg}`);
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

  function initSeasonEventUpdates() {
    clearSeasonEventInterval();
    // 首次局部导航执行页面脚本时尚未 pushState，等待 partial-nav:loaded 后按新 URL 初始化。
    if (document.documentElement && document.documentElement.dataset && document.documentElement.dataset.partialNavPending === "1") {
      return;
    }
    if (!document.querySelectorAll("[data-season-home-event]").length) {
      return;
    }
    const runSeq = seasonEventRunSeq;
    let inFlight = false;
    async function updateDueEvents() {
      if (runSeq !== seasonEventRunSeq || inFlight || document.visibilityState === "hidden") return;
      const allRows = Array.from(document.querySelectorAll("[data-season-home-event]"));
      if (!allRows.length) {
        clearSeasonEventInterval();
        return;
      }
      const dueRows = allRows.filter((row) => {
        const deadline = Date.parse(row.dataset.seasonDeadline || "");
        return Number.isFinite(deadline) && deadline <= Date.now();
      });
      if (!dueRows.length) return;
      inFlight = true;
      const controller = new AbortController();
      seasonEventController = controller;
      const timeout = window.setTimeout(() => controller.abort(), 10000);
      try {
        const response = await fetch(window.location.href, {
          credentials: "same-origin", cache: "no-store", signal: controller.signal,
        });
        if (runSeq !== seasonEventRunSeq || !response.ok || response.redirected) return;
        const html = await response.text();
        if (runSeq !== seasonEventRunSeq) return;
        const page = new DOMParser().parseFromString(html, "text/html");
        for (const row of dueRows) {
          if (!row.isConnected || row.contains(document.activeElement) || row.querySelector("[data-action-pending='1']")) continue;
          const id = row.dataset.seasonHomeEvent;
          if (!/^\d+$/.test(id)) continue;
          const updated = page.querySelector(`[data-season-home-event="${id}"]`);
          if (!updated) {
            const body = row.parentElement;
            row.remove();
            if (body && !body.querySelector("tr")) {
              const empty = document.createElement("tr");
              const cell = document.createElement("td");
              cell.colSpan = 3;
              cell.className = "muted-text events-empty-cell";
              cell.textContent = "暂无进行中的事件";
              empty.appendChild(cell);
              body.appendChild(empty);
            }
          } else if (updated.dataset.seasonRevision !== row.dataset.seasonRevision) {
            row.replaceWith(updated);
          }
        }
      } catch (error) {
        if (runSeq === seasonEventRunSeq && (!error || error.name !== "AbortError")) {
          console.warn("更新赛季队伍状态失败:", error);
        }
      } finally {
        window.clearTimeout(timeout);
        if (seasonEventController === controller) {
          seasonEventController = null;
        }
        inFlight = false;
        if (runSeq === seasonEventRunSeq && !document.querySelectorAll("[data-season-home-event]").length) {
          clearSeasonEventInterval();
        }
      }
    }
    seasonEventIntervalId = window.setInterval(updateDueEvents, 5000);
    updateDueEvents();
  }

  function initLandingPage() {
    initMobileCollapses();
    initScoutRetreatForms();
    initRaidRetreatButtons();
    initResourceNodeHomeActions();
    initSeasonEventUpdates();
  }

  initLandingPage();
  if (typeof document.addEventListener === "function") {
    document.addEventListener("partial-nav:started", clearSeasonEventInterval);
    document.addEventListener("partial-nav:loaded", initLandingPage);
  }
})();
