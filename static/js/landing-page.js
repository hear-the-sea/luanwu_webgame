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
    const meta = document.querySelector('meta[name="csrf-token"]');
    const metaToken = meta ? meta.getAttribute("content") : "";
    if (metaToken && metaToken !== "NOTPROVIDED") {
      return metaToken;
    }

    const input = document.querySelector('input[name="csrfmiddlewaretoken"]');
    if (input && input.value) {
      return input.value;
    }

    const cookie = document.cookie
      .split("; ")
      .find((row) => row.startsWith("csrftoken="));
    return cookie ? decodeURIComponent(cookie.split("=")[1]) : "";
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
    initSeasonEventUpdates();
  }

  initLandingPage();
  if (typeof document.addEventListener === "function") {
    document.addEventListener("partial-nav:started", clearSeasonEventInterval);
    document.addEventListener("partial-nav:loaded", initLandingPage);
  }
})();
