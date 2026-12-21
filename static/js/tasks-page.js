(() => {
  let taskDetailState = null;

  const initTasksPage = () => {
    if (taskDetailState && !taskDetailState.owner.isConnected) {
      taskDetailState.overlay.remove();
      taskDetailState = null;
    }

    if (!document.querySelector(".tw-mission-tabs")) {
      return;
    }

    const taskDetailOverlay = document.querySelector("[data-task-detail-overlay]");
    if (taskDetailOverlay && taskDetailOverlay.dataset.closeBound !== "1") {
      taskDetailOverlay.dataset.closeBound = "1";
      // 弹窗脱离页面滚动容器，避免移动端多层滚动影响触摸交互。
      taskDetailState = { overlay: taskDetailOverlay, owner: taskDetailOverlay.parentElement };
      document.body.appendChild(taskDetailOverlay);

      taskDetailOverlay.querySelectorAll("[data-task-modal-close]").forEach((link) => {
        link.addEventListener("click", (event) => {
          if (
            event.defaultPrevented
            || event.button !== 0
            || event.metaKey
            || event.ctrlKey
            || event.shiftKey
            || event.altKey
            || !window.history?.pushState
          ) return;

          const closeUrl = new URL(link.href, window.location.href);
          if (closeUrl.origin !== window.location.origin) return;

          event.preventDefault();
          try {
            window.history.pushState({ taskDetailClosed: true }, "", closeUrl.href);
          } catch (error) {
            window.location.href = closeUrl.href;
            return;
          }
          taskDetailOverlay.remove();
          taskDetailState = null;
        });
      });

      let backdropPressed = false;
      taskDetailOverlay.addEventListener("pointerdown", (event) => {
        backdropPressed = event.target === taskDetailOverlay;
      });
      taskDetailOverlay.addEventListener("pointercancel", () => {
        backdropPressed = false;
      });
      taskDetailOverlay.addEventListener("click", (event) => {
        if (event.target === taskDetailOverlay && backdropPressed) {
          taskDetailOverlay.querySelector("[data-task-modal-close]")?.click();
        }
        backdropPressed = false;
      });
    }

    if (typeof window.initItemTooltip === "function") {
      window.initItemTooltip({
        key: "tasks_mission_drops",
        cellSelector: ".tw-drop-entry",
        tooltipSelector: ".tw-item-tooltip",
        trackPointer: false,
        enableTouch: true,
      });
      window.initItemTooltip({
        key: "tasks_mission_enemies",
        cellSelector: ".tw-enemy-avatar-trigger",
        tooltipSelector: ".tw-item-tooltip",
        trackPointer: false,
        enableTouch: true,
      });
    }

    const tabs = document.querySelectorAll(".tw-trade-tab");
    const contents = document.querySelectorAll(".mission-tab-content");
    tabs.forEach((tab) => {
      if (tab.dataset.clickBound === "1") {
        return;
      }
      tab.dataset.clickBound = "1";
      tab.addEventListener("click", () => {
        tabs.forEach((item) => item.classList.remove("active"));
        contents.forEach((content) => {
          content.style.display = "none";
          content.classList.remove("active");
        });
        tab.classList.add("active");
        const tabId = tab.dataset.tab;
        const content = document.getElementById(`tab-${tabId}`);
        if (content) {
          content.style.display = "block";
          window.setTimeout(() => content.classList.add("active"), 10);
        }
        if (window.history && window.history.replaceState && window.TasksPageCore?.buildTaskTabUrl) {
          window.history.replaceState({}, "", window.TasksPageCore.buildTaskTabUrl(window.location.href, tabId));
        }
      });
    });

    const loadoutForm = document.querySelector("[data-task-loadout]");
    if (loadoutForm && loadoutForm.dataset.loadoutInitialized !== "1") {
      loadoutForm.dataset.loadoutInitialized = "1";
      const guestInputs = Array.from(loadoutForm.querySelectorAll("[data-task-guest]"));
      const troopInputs = Array.from(loadoutForm.querySelectorAll("[data-task-troop]"));
      const maxSquadSize = Math.max(0, Number.parseInt(loadoutForm.dataset.maxSquadSize || "0", 10) || 0);
      const selectedCount = loadoutForm.querySelector("#selected-guest-count");
      const troopTotal = loadoutForm.querySelector("[data-task-troop-total]");
      const troopCapacity = loadoutForm.querySelector("[data-task-troop-capacity]");
      const capacityStatus = loadoutForm.querySelector("[data-task-capacity-status]");
      const travelOneway = loadoutForm.querySelector("[data-task-travel-oneway]");
      const travelRoundtrip = loadoutForm.querySelector("[data-task-travel-roundtrip]");
      const avgAgilityNode = loadoutForm.querySelector("[data-task-avg-agility]");
      const submitButton = loadoutForm.querySelector("[data-task-submit]");
      const rescueButton = loadoutForm.querySelector("[data-rescue-button]");
      const baseTravelTime = Number(loadoutForm.dataset.missionBaseTime || 0);
      const marchSpeedBonus = Number(loadoutForm.dataset.missionMarchBonus || 0);
      const marchTimeMultiplier = Number(loadoutForm.dataset.missionMarchMult || 1);
      const timeScale = Number(loadoutForm.dataset.missionTimeScale || 1);
      const parseCount = (value) => Math.max(0, Number.parseInt(value, 10) || 0);
      const checkedGuests = () => guestInputs.filter((input) => input.checked);
      const currentCapacity = () => checkedGuests().reduce(
        (total, input) => total + parseCount(input.dataset.troopCapacity), 0
      );
      const currentTroopTotal = () => troopInputs.reduce(
        (total, input) => total + parseCount(input.value), 0
      );
      const otherTroopTotal = (currentInput) => troopInputs.reduce(
        (total, input) => total + (input === currentInput ? 0 : parseCount(input.value)),
        0
      );
      const maxAllowedForInput = (input) => Math.min(
        parseCount(input.dataset.max),
        Math.max(0, currentCapacity() - otherTroopTotal(input))
      );
      const showAlert = (message, options) => {
        if (typeof window.gameAlert === "function") {
          return window.gameAlert(message, options);
        }
        if (typeof window.alert === "function") {
          window.alert(message);
        }
        return Promise.resolve();
      };
      const requireSelectedGuest = () => {
        if (checkedGuests().length > 0) return true;
        showAlert("请先选择门客", { title: "提示" });
        return false;
      };

      const updateLoadout = () => {
        const guestCount = checkedGuests().length;
        const capacity = currentCapacity();
        const troops = currentTroopTotal();
        if (selectedCount) selectedCount.textContent = String(guestCount);
        if (troopTotal) troopTotal.textContent = String(troops);
        if (troopCapacity) troopCapacity.textContent = String(capacity);
        if (capacityStatus) {
          const overCapacity = troops > capacity;
          const needsWarning = overCapacity || (guestCount === 0 && troops > 0);
          capacityStatus.hidden = !needsWarning;
          capacityStatus.textContent = !needsWarning
            ? ""
            : guestCount === 0
              ? "已携带护院，请先选择门客或全部清零"
              : `已超出带兵上限 ${troops - capacity} 人`;
          capacityStatus.classList.toggle("is-over-limit", overCapacity);
          capacityStatus.setAttribute("role", overCapacity ? "alert" : "status");
        }
        if (submitButton) {
          submitButton.disabled = guestCount === 0 || troops > capacity;
        }
        if (rescueButton) {
          rescueButton.disabled = rescueButton.dataset.ready !== "200" || submitButton.disabled;
        }
        const pvpTravel = window.PvpTravel;
        if (pvpTravel?.calculateMissionTravelTime && baseTravelTime > 0) {
          const hasRudolphExpress = checkedGuests().some((input) => input.dataset.rudolphExpress === "1");
          const estimate = pvpTravel.calculateMissionTravelTime({
            baseTime: baseTravelTime,
            guestAgilities: checkedGuests().map((input) => input.dataset.agility),
            marchSpeedBonus,
            marchTimeMultiplier,
            timeScale,
            hasRudolphExpress,
          });
          if (avgAgilityNode) {
            avgAgilityNode.textContent = String(Math.round(estimate.averageAgility));
          }
          if (travelOneway) {
            travelOneway.textContent = pvpTravel.formatDuration(estimate.scaledSeconds);
          }
          if (travelRoundtrip) {
            travelRoundtrip.textContent = pvpTravel.formatDuration(estimate.scaledSeconds * 2);
          }
        }
      };

      rescueButton?.addEventListener("click", async () => {
        if (!loadoutForm.querySelector("[data-ning]:checked")) {
          await showAlert("抢亲必须派宁采臣出征。", { title: "勇闯鬼门关" });
          return;
        }
        if (!loadoutForm.reportValidity()) return;
        const warning = "本次将消耗200点浩然正气和一次挑战机会，迎亲队更为凶险（迎亲判官护阵、黑山老妖保留倾城一击并有半血群攻），建议为宁采臣佩戴护身饰品。必须获胜且宁采臣存活；战败、平局、撤退或宁采臣阵亡，正气都会归零。确定抢亲？";
        const confirmed = typeof window.gameConfirm === "function"
          ? await window.gameConfirm(warning, { title: "勇闯鬼门关", okText: "消耗200正气抢亲" })
          : window.confirm(warning);
        if (!confirmed || rescueButton.disabled) return;
        const mode = document.createElement("input");
        mode.type = "hidden";
        mode.name = "rescue";
        mode.value = "1";
        loadoutForm.appendChild(mode);
        try {
          loadoutForm.requestSubmit();
        } finally {
          mode.remove();
        }
      });

      loadoutForm.addEventListener("task-loadout:restore", updateLoadout);

      const setTroopValue = (input, requested) => {
        const parsed = parseCount(requested);
        if (parsed > 0 && !requireSelectedGuest()) {
          input.value = "0";
          updateLoadout();
          return;
        }
        const next = Math.min(parsed, maxAllowedForInput(input));
        input.value = String(next);
        updateLoadout();
      };

      guestInputs.forEach((input) => {
        input.addEventListener("change", () => {
          if (checkedGuests().length > maxSquadSize) {
            input.checked = false;
            showAlert(`最多只能选择 ${maxSquadSize} 名门客出征`, { title: "选择限制" });
          }
          updateLoadout();
        });
      });

      loadoutForm.querySelector("[data-task-select-all]")?.addEventListener("click", () => {
        let remaining = maxSquadSize;
        guestInputs.forEach((input) => {
          if (!input.checked) return;
          if (remaining > 0) remaining -= 1;
          else input.checked = false;
        });
        const candidates = guestInputs
          .filter((input) => !input.checked)
          .map((input, index) => ({ input, index }))
          .sort((a, b) => {
            const aHealthy = a.input.dataset?.healthy === "1" ? 1 : 0;
            const bHealthy = b.input.dataset?.healthy === "1" ? 1 : 0;
            return bHealthy - aHealthy || a.index - b.index;
          });
        candidates.forEach(({ input }) => {
          if (remaining > 0) {
            input.checked = true;
            remaining -= 1;
          }
        });
        updateLoadout();
      });

      loadoutForm.querySelector("[data-task-clear-guests]")?.addEventListener("click", () => {
        guestInputs.forEach((input) => { input.checked = false; });
        updateLoadout();
      });

      troopInputs.forEach((input) => {
        input.addEventListener("input", () => {
          const raw = String(input.value ?? "").trim();
          if (raw === "") {
            updateLoadout();
            return;
          }
          const parsed = Number.parseInt(raw, 10);
          if (!Number.isFinite(parsed) || parsed < 0) {
            input.value = "0";
            updateLoadout();
            return;
          }
          if (parsed > 0 && !requireSelectedGuest()) {
            input.value = "0";
            updateLoadout();
            return;
          }
          const maxAllowed = maxAllowedForInput(input);
          if (parsed > maxAllowed) {
            input.value = String(maxAllowed);
          }
          updateLoadout();
        });
        input.addEventListener("change", () => setTroopValue(input, input.value));
      });

      loadoutForm.querySelectorAll("[data-task-adjust]").forEach((button) => {
        button.addEventListener("click", () => {
          const input = troopInputs.find((item) => item.dataset.troopKey === button.dataset.troopKey);
          if (!input) return;
          const delta = Number.parseInt(button.dataset.taskAdjust, 10) || 0;
          if (delta > 0 && !requireSelectedGuest()) return;
          setTroopValue(input, parseCount(input.value) + delta);
        });
      });

      loadoutForm.querySelectorAll("[data-task-fill]").forEach((button) => {
        button.addEventListener("click", () => {
          const input = troopInputs.find((item) => item.dataset.troopKey === button.dataset.taskFill);
          if (!input) return;
          if (!requireSelectedGuest()) return;
          setTroopValue(input, input.dataset.max);
        });
      });

      loadoutForm.querySelector("[data-task-one-each-troops]")?.addEventListener("click", () => {
        if (!requireSelectedGuest()) return;
        const disabledTotal = troopInputs.reduce(
          (total, input) => total + (input.disabled ? parseCount(input.value) : 0),
          0
        );
        let remaining = Math.max(0, currentCapacity() - disabledTotal);
        troopInputs.forEach((input) => {
          if (input.disabled) return;
          const inventoryMax = parseCount(input.dataset.max);
          if (inventoryMax > 0 && remaining > 0) {
            input.value = "1";
            remaining -= 1;
          } else {
            input.value = "0";
          }
        });
        updateLoadout();
      });

      loadoutForm.querySelector("[data-task-clear-troops]")?.addEventListener("click", () => {
        troopInputs.forEach((input) => {
          input.value = "0";
        });
        updateLoadout();
      });

      updateLoadout();
    }

    document.querySelectorAll(".js-mission-card-form").forEach((form) => {
      if (form.dataset.submitBound === "1") {
        return;
      }
      form.dataset.submitBound = "1";
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        if (form.dataset.confirmPending === "1") {
          return;
        }

        const submitButton = form.querySelector('button[type="submit"]');
        const wasDisabled = Boolean(submitButton?.disabled);
        form.dataset.confirmPending = "1";
        if (submitButton) {
          submitButton.disabled = true;
        }

        let submitted = false;
        try {
          const message = window.TasksPageCore?.buildMissionCardConfirmation
            ? window.TasksPageCore.buildMissionCardConfirmation({
                missionName: form.dataset.missionName,
                cardCount: form.dataset.cardCount,
                usedCount: form.dataset.usedCount,
                dailyLimit: form.dataset.dailyLimit,
              })
            : "确定消耗 1 张任务卡，增加 1 次今日挑战次数吗？";
          const options = { title: "使用任务卡", okText: "确认使用" };
          const confirmed = typeof window.gameConfirm === "function"
            ? await window.gameConfirm(message, options)
            : window.gameDialog?.confirm
              ? await window.gameDialog.confirm(message, options)
              : window.confirm(message);
          if (!confirmed) {
            return;
          }

          form.submit();
          submitted = true;
        } finally {
          delete form.dataset.confirmPending;
          if (!submitted && submitButton) {
            submitButton.disabled = wasDisabled;
          }
        }
      });
    });

  };

  document.addEventListener("DOMContentLoaded", initTasksPage);
  document.addEventListener("partial-nav:loaded", initTasksPage);
  if (document.readyState === "interactive" || document.readyState === "complete") {
    initTasksPage();
  }
  window.addEventListener("pageshow", (event) => {
    if (!event.persisted) return;
    const form = document.querySelector("[data-task-loadout]");
    if (!form) return;
    form.dispatchEvent(new Event("task-loadout:restore"));
  });
})();
