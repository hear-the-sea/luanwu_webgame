(function (globalScope) {
  "use strict";

  function parseNonNegativeInt(value) {
    const parsed = Number.parseInt(value, 10);
    return Number.isFinite(parsed) && parsed > 0 ? parsed : 0;
  }

  function calculateGatheringMultiplier(guestCount, troopCount, config) {
    const cfg = config || {};
    const base = Number.isFinite(Number(cfg.base)) ? Number(cfg.base) : 0.6;
    const perGuest = Number.isFinite(Number(cfg.per_guest)) ? Number(cfg.per_guest) : 0.045;
    const maxGuestBonus = Number.isFinite(Number(cfg.max_guest_bonus)) ? Number(cfg.max_guest_bonus) : 0.9;
    const per100Troops = Number.isFinite(Number(cfg.per_100_troops)) ? Number(cfg.per_100_troops) : 0.025;
    const maxTroopBonus = Number.isFinite(Number(cfg.max_troop_bonus)) ? Number(cfg.max_troop_bonus) : 1.0;
    const maxMultiplier = Number.isFinite(Number(cfg.max_multiplier)) ? Number(cfg.max_multiplier) : 2.5;

    const safeGuests = parseNonNegativeInt(guestCount);
    const safeTroops = parseNonNegativeInt(troopCount);
    const guestBonus = Math.min(safeGuests * perGuest, maxGuestBonus);
    const troopBonus = Math.min((safeTroops / 100) * per100Troops, maxTroopBonus);
    return Math.min(maxMultiplier, base + guestBonus + troopBonus);
  }

  function formatEstimatedDepleteSummary(configData, multiplier) {
    const cfg = configData || {};
    const baseHours = Number.isFinite(Number(cfg.pool_base_hours)) ? Number(cfg.pool_base_hours) : 9.0;
    const remRatio = Number.isFinite(Number(cfg.remaining_ratio)) ? Math.max(0, Math.min(1, Number(cfg.remaining_ratio))) : 1.0;
    const hasRemainingHold = cfg.remaining_max_hold_hours !== undefined && cfg.remaining_max_hold_hours !== null && Number.isFinite(Number(cfg.remaining_max_hold_hours));
    const maxHoldGameHours = hasRemainingHold
      ? Math.max(0, Number(cfg.remaining_max_hold_hours))
      : (Number.isFinite(Number(cfg.max_hold_hours)) ? Math.max(0, Number(cfg.max_hold_hours)) : 12.0);
    const maxHoldGameSeconds = maxHoldGameHours * 3600;
    const safeMult = Math.max(0.1, Number(multiplier) || 0.6);
    const effectiveGameSeconds = (baseHours * 3600 * remRatio) / safeMult;

    let rawGameSeconds = effectiveGameSeconds;
    const hasDailyRemaining = cfg.daily_full_remaining_seconds !== undefined
      && cfg.daily_full_remaining_seconds !== null
      && Number.isFinite(Number(cfg.daily_full_remaining_seconds));
    if (hasDailyRemaining) {
      const fullRemaining = Math.max(0, Number(cfg.daily_full_remaining_seconds));
      const overflowEff = Number.isFinite(Number(cfg.daily_overflow_efficiency))
        ? Math.max(0, Math.min(1, Number(cfg.daily_overflow_efficiency)))
        : 0.3;
      if (effectiveGameSeconds > fullRemaining) {
        if (overflowEff <= 0) {
          rawGameSeconds = maxHoldGameSeconds + 1;
        } else {
          rawGameSeconds = fullRemaining + (effectiveGameSeconds - fullRemaining) / overflowEff;
        }
      }
    }

    const rawTimeScale = Number(cfg.time_scale_multiplier);
    const timeScale = Number.isFinite(rawTimeScale) && rawTimeScale > 0 ? rawTimeScale : 1.0;
    const capped = rawGameSeconds > maxHoldGameSeconds;
    const displayRealSeconds = Math.min(rawGameSeconds, maxHoldGameSeconds) / timeScale;
    const totalMins = Math.max(1, Math.round(displayRealSeconds / 60));
    const h = Math.floor(totalMins / 60);
    const m = totalMins % 60;
    if (capped) {
      const capRealHours = maxHoldGameHours / timeScale;
      if (Math.abs(capRealHours - Math.round(capRealHours)) < 1e-6 && Math.round(capRealHours) >= 1) {
        return `驻守 ${Math.round(capRealHours)} 小时达上限（采不完）`;
      }
      const capMins = Math.max(1, Math.round((maxHoldGameSeconds / timeScale) / 60));
      const ch = Math.floor(capMins / 60);
      const cm = capMins % 60;
      const capText = ch > 0 ? (cm > 0 ? `${ch} 小时 ${cm} 分钟` : `${ch} 小时`) : `${cm} 分钟`;
      return `驻守 ${capText}达上限（采不完）`;
    }
    return h > 0 ? (m > 0 ? `约 ${h} 小时 ${m} 分钟采空` : `约 ${h} 小时采空`) : `约 ${m} 分钟采空`;
  }

  function formatDurationCn(seconds, pvpTravel) {
    const api = pvpTravel || globalScope.PvpTravel;
    if (api && typeof api.formatDuration === "function") {
      return api.formatDuration(seconds);
    }
    const total = Math.max(0, Math.trunc(Number(seconds) || 0));
    const hours = Math.floor(total / 3600);
    const minutes = Math.floor((total % 3600) / 60);
    const remainingSeconds = total % 60;
    const parts = [];
    if (hours) parts.push(`${hours}小时`);
    if (minutes) parts.push(`${minutes}分钟`);
    if (remainingSeconds || !parts.length) parts.push(`${remainingSeconds}秒`);
    return parts.join("");
  }

  function calculateResourceNodeTravelTime(configData, guestAgilities, hasRudolphExpress, pvpTravel) {
    const cfg = configData || {};
    const api = pvpTravel || globalScope.PvpTravel;
    const baseSeconds = Number.isFinite(Number(cfg.base_travel_time_seconds))
      ? Math.max(0, Math.trunc(Number(cfg.base_travel_time_seconds)))
      : 1800;
    const agilities = Array.from(guestAgilities || [])
      .map((value) => (value === null || value === undefined || value === "" || typeof value === "boolean" ? Number.NaN : Number(value)))
      .filter(Number.isFinite);
    const averageAgility = agilities.length
      ? agilities.reduce((sum, value) => sum + value, 0) / agilities.length
      : 0;
    const agilityFactor =
      api && typeof api.calculateAgilityFactor === "function"
        ? api.calculateAgilityFactor(averageAgility)
        : Math.min(1, Math.max(0.4, 1 - Math.min(0.6, Math.max(0, averageAgility) / 1200)));
    let seconds = baseSeconds;
    if (agilities.length) {
      seconds = Math.trunc(seconds * agilityFactor + 1e-9);
    }
    if (cfg.is_under_march_order) {
      seconds = Math.ceil(seconds * 0.8);
    }
    if (hasRudolphExpress && seconds > 0) {
      seconds = Math.max(1, Math.trunc(seconds * 0.85 + 1e-9));
    }
    const rawTimeScale = Number(cfg.time_scale_multiplier);
    const timeScale = Number.isFinite(rawTimeScale) && rawTimeScale > 0 ? rawTimeScale : 1.0;
    return {
      averageAgility,
      agilityFactor,
      hasRudolphExpress: Boolean(hasRudolphExpress),
      seconds: seconds > 0 ? Math.max(1, Math.trunc(seconds / timeScale)) : 0,
    };
  }

  function getCSRFToken(doc) {
    if (globalScope.GameHttp && typeof globalScope.GameHttp.getCSRFToken === "function") {
      return globalScope.GameHttp.getCSRFToken(doc);
    }
    return "";
  }

  function safeBrowserErrorMessage(scope, raw, fallback) {
    const api = (scope && scope.PlayerFacingCopy) || (typeof globalThis !== "undefined" ? globalThis.PlayerFacingCopy : null);
    if (api && typeof api.browserErrorMessage === "function") {
      return api.browserErrorMessage(raw, fallback);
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

  function notify(scope, message, kind) {
    if (typeof scope.showGameToast === "function") {
      scope.showGameToast({ body: message, kind: kind || "info", duration: 4000 });
      return;
    }
    if (scope.gameDialog && typeof scope.gameDialog.alert === "function") {
      scope.gameDialog.alert(message, { title: kind === "error" ? "提示" : "操作提示" });
      return;
    }
    if (typeof scope.alert === "function") {
      scope.alert(message);
    }
  }

  function initResourceNodeDeployPage(rootOrDoc, runtime, options) {
    const opts = options || {};
    const scope = runtime || globalScope;
    const container = rootOrDoc || scope.document;
    const currentDoc = container && container.ownerDocument ? container.ownerDocument : (container || scope.document);
    if (!container || typeof container.querySelector !== "function") {
      return null;
    }

    const cancelButtons = Array.from(container.querySelectorAll("[data-rn-cancel]"));
    if (typeof opts.onCancel === "function") {
      cancelButtons.forEach((btn) => {
        if (btn.dataset.rnCancelBound === "1") return;
        btn.dataset.rnCancelBound = "1";
        btn.addEventListener("click", () => {
          opts.onCancel();
        });
      });
    }

    const form = container.querySelector("[data-resource-node-deploy-page]");
    if (!form || form.dataset.rnDeployInitialized === "1") {
      return null;
    }
    form.dataset.rnDeployInitialized = "1";

    const deployApiUrl = form.dataset.deployApiUrl || "";
    const mapUrl = form.dataset.mapUrl || "";
    const nodeId = parseNonNegativeInt(form.dataset.nodeId);
    const hasMaxSquadLimit = form.dataset.maxSquadSize !== undefined && form.dataset.maxSquadSize !== "";
    const maxSquadSize = parseNonNegativeInt(form.dataset.maxSquadSize);

    let configData = { multiplier_config: {} };
    const configEl =
      container.querySelector("#resource-node-deploy-config")
      || (currentDoc && typeof currentDoc.getElementById === "function"
        ? currentDoc.getElementById("resource-node-deploy-config")
        : null);
    if (configEl && configEl.textContent) {
      try {
        configData = JSON.parse(configEl.textContent);
      } catch (_err) {
        configData = { multiplier_config: {} };
      }
    }

    const guestInputs = Array.from(form.querySelectorAll("[data-rn-guest]"));
    const troopInputs = Array.from(form.querySelectorAll("[data-rn-troop]"));
    const adjustButtons = Array.from(form.querySelectorAll("[data-rn-adjust]"));
    const fillButtons = Array.from(form.querySelectorAll("[data-rn-fill]"));
    const selectedCount = form.querySelector("[data-rn-selected-count]");
    const troopCapacityEl = form.querySelector("[data-rn-troop-capacity]");
    const capacityStatus = form.querySelector("[data-rn-capacity-status]");
    const summaryGuests = form.querySelector("[data-rn-summary-guests]");
    const summaryTroops = form.querySelector("[data-rn-summary-troops]");
    const summaryMultiplier = form.querySelector("[data-rn-summary-multiplier]");
    const summaryYield = form.querySelector("[data-rn-summary-yield]");
    const travelPill = container.querySelector("[data-rn-travel-pill]");
    const initialTravelLabel = travelPill ? travelPill.textContent : "";
    const submitBtn = form.querySelector("[data-rn-submit]");
    const selectMaxBtn = form.querySelector("[data-rn-select-max]");
    const clearGuestsBtn = form.querySelector("[data-rn-clear-guests]");
    const autoTroopsBtn = form.querySelector("[data-rn-auto-troops]");
    const clearTroopsBtn = form.querySelector("[data-rn-clear-troops]");

    if (!submitBtn || !selectedCount || !troopCapacityEl || !capacityStatus) {
      return null;
    }

    const existingGuests = parseNonNegativeInt(configData.existing_guest_count);
    const existingTroops = parseNonNegativeInt(configData.existing_troop_count);
    const isReinforcement = Boolean(configData.is_reinforcement);
    const idleSubmitLabel = submitBtn.textContent.trim() || (isReinforcement ? "出兵增援" : "出兵占领");
    let isSubmitting = false;

    function getSelectedGuests() {
      return guestInputs.filter((input) => input.checked);
    }

    function getTroopCapacity() {
      return getSelectedGuests().reduce((sum, input) => sum + parseNonNegativeInt(input.dataset.troopCapacity), 0);
    }

    function getTotalTroops(excludeInput) {
      return troopInputs.reduce((sum, input) => {
        if (excludeInput && input === excludeInput) {
          return sum;
        }
        return sum + parseNonNegativeInt(input.value);
      }, 0);
    }

    function syncState() {
      const chosen = getSelectedGuests();
      const guestCount = chosen.length;
      const capacity = getTroopCapacity();
      const totalTroops = getTotalTroops();
      const overCapacity = totalTroops > capacity;

      selectedCount.textContent = String(guestCount);
      troopCapacityEl.textContent = String(capacity);
      if (summaryGuests) summaryGuests.textContent = `${guestCount} 人`;
      if (summaryTroops) summaryTroops.textContent = String(totalTroops);

      if (guestCount === 0) {
        capacityStatus.textContent = isReinforcement
          ? "请选择至少一名增援门客以计算带兵上限与合流后采集效率"
          : "请选择至少一名门客以计算带兵上限与采集效率";
        if (summaryMultiplier) summaryMultiplier.textContent = "—";
        if (summaryYield) summaryYield.textContent = "请选择门客";
        if (travelPill) {
          travelPill.textContent = initialTravelLabel;
          travelPill.title = "";
        }
      } else {
        if (travelPill && configData.base_travel_time_seconds !== undefined) {
          const agilities = chosen.map((input) => input.dataset.agility);
          const hasRudolph = chosen.some((input) => input.dataset.rudolphExpress === "1");
          const travelEstimate = calculateResourceNodeTravelTime(configData, agilities, hasRudolph, scope.PvpTravel);
          travelPill.textContent = `行军 ${formatDurationCn(travelEstimate.seconds, scope.PvpTravel)}`;
          const reductionPct = Number(((1 - travelEstimate.agilityFactor) * 100).toFixed(1));
          const notes = [`平均敏捷 ${Math.round(travelEstimate.averageAgility)}，减免 ${reductionPct}%`];
          if (configData.is_under_march_order) notes.push("行军令 -20%");
          if (hasRudolph) notes.push("雪夜特急 -15%");
          travelPill.title = notes.join(" · ");
        }
        const mergedGuests = existingGuests + guestCount;
        const mergedTroops = existingTroops + totalTroops;
        const multiplier = calculateGatheringMultiplier(mergedGuests, mergedTroops, configData.multiplier_config);
        if (summaryMultiplier) summaryMultiplier.textContent = `${(multiplier * 100).toFixed(1)}%`;
        if (summaryYield) {
          summaryYield.textContent = formatEstimatedDepleteSummary(configData, multiplier);
        }
        if (overCapacity) {
          capacityStatus.textContent = `护院总数（${totalTroops}）超出带兵上限（${capacity}），请适当减少`;
        } else if (isReinforcement) {
          capacityStatus.textContent = `本队已配护院 ${totalTroops} / ${capacity}（合流后总计 ${mergedGuests} 名门客 / ${mergedTroops} 名护院，效率 ${(multiplier * 100).toFixed(1)}%）`;
        } else {
          capacityStatus.textContent = `已配护院 ${totalTroops} / ${capacity}（当前采集效率 ${(multiplier * 100).toFixed(1)}%）`;
        }
      }

      submitBtn.disabled = isSubmitting || guestCount === 0 || overCapacity;
    }

    guestInputs.forEach((input) => {
      input.addEventListener("change", () => {
        if (input.checked && hasMaxSquadLimit && getSelectedGuests().length > maxSquadSize) {
          input.checked = false;
          notify(
            scope,
            isReinforcement ? `当前最多还可增援 ${maxSquadSize} 名门客` : `最多只能派遣 ${maxSquadSize} 名门客`,
            "warning"
          );
        }
        syncState();
      });
    });

    troopInputs.forEach((input) => {
      input.addEventListener("input", () => {
        const raw = String(input.value ?? "").trim();
        if (raw === "") {
          syncState();
          return;
        }
        const maxVal = parseNonNegativeInt(input.dataset.max);
        let val = parseNonNegativeInt(raw);
        if (val > maxVal) val = maxVal;
        input.value = String(val);
        syncState();
      });
      input.addEventListener("blur", () => {
        if (String(input.value ?? "").trim() === "") {
          input.value = "0";
          syncState();
        }
      });
    });

    adjustButtons.forEach((btn) => {
      btn.addEventListener("click", () => {
        const key = btn.dataset.troopKey;
        const delta = Number.parseInt(btn.dataset.rnAdjust || "0", 10);
        const target = troopInputs.find((input) => input.dataset.troopKey === key);
        if (!target || !Number.isFinite(delta)) return;
        const maxVal = parseNonNegativeInt(target.dataset.max);
        const remainingCap = Math.max(0, getTroopCapacity() - getTotalTroops(target));
        const current = parseNonNegativeInt(target.value);
        let nextVal;
        if (delta > 0) {
          nextVal = current >= remainingCap
            ? Math.min(maxVal, current)
            : Math.min(maxVal, Math.min(current + delta, remainingCap));
        } else {
          nextVal = Math.max(0, Math.min(maxVal, current + delta));
        }
        target.value = String(nextVal);
        syncState();
      });
    });

    fillButtons.forEach((btn) => {
      btn.addEventListener("click", () => {
        const key = btn.dataset.rnFill;
        const target = troopInputs.find((input) => input.dataset.troopKey === key);
        if (!target) return;
        const maxVal = parseNonNegativeInt(target.dataset.max);
        const remainingCap = Math.max(0, getTroopCapacity() - getTotalTroops(target));
        target.value = String(Math.min(maxVal, remainingCap));
        syncState();
      });
    });

    if (selectMaxBtn) {
      selectMaxBtn.addEventListener("click", () => {
        const limit = hasMaxSquadLimit ? maxSquadSize : guestInputs.length;
        guestInputs.forEach((input, idx) => {
          input.checked = idx < limit;
        });
        syncState();
      });
    }

    if (clearGuestsBtn) {
      clearGuestsBtn.addEventListener("click", () => {
        guestInputs.forEach((input) => {
          input.checked = false;
        });
        syncState();
      });
    }

    if (autoTroopsBtn) {
      autoTroopsBtn.addEventListener("click", () => {
        let remaining = getTroopCapacity();
        if (remaining <= 0) {
          notify(scope, "请先选择出征门客再配置护院", "warning");
          return;
        }
        troopInputs.forEach((input) => {
          const maxVal = parseNonNegativeInt(input.dataset.max);
          const take = Math.min(maxVal, remaining);
          input.value = String(take);
          remaining -= take;
        });
        syncState();
      });
    }

    if (clearTroopsBtn) {
      clearTroopsBtn.addEventListener("click", () => {
        troopInputs.forEach((input) => {
          input.value = "0";
        });
        syncState();
      });
    }

    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (isSubmitting || !deployApiUrl || !nodeId) return;

      const guestIds = getSelectedGuests().map((input) => parseNonNegativeInt(input.value)).filter((id) => id > 0);
      if (guestIds.length === 0) {
        notify(scope, "请选择至少一名出征门客", "warning");
        return;
      }
      const troopLoadout = {};
      troopInputs.forEach((input) => {
        const count = parseNonNegativeInt(input.value);
        if (count > 0 && input.dataset.troopKey) {
          troopLoadout[input.dataset.troopKey] = count;
        }
      });

      isSubmitting = true;
      let redirecting = false;
      submitBtn.disabled = true;
      submitBtn.textContent = isReinforcement ? "增援出发中..." : "出征中...";

      try {
        const response = await scope.fetch(deployApiUrl, {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-CSRFToken": getCSRFToken(currentDoc),
          },
          body: JSON.stringify({
            node_id: nodeId,
            guest_ids: guestIds,
            troop_loadout: troopLoadout,
          }),
        });
        if (response.redirected && response.url && scope.location) {
          redirecting = true;
          if (typeof scope.location.assign === "function") {
            scope.location.assign(response.url);
          } else {
            scope.location.href = response.url;
          }
          return;
        }
        const data = await response.json().catch(() => ({}));
        if (response.ok && data.success) {
          notify(scope, data.message || "部队已出发", "success");
          if (typeof opts.onSuccess === "function") {
            redirecting = true;
            opts.onSuccess(data);
            return;
          }
          if (mapUrl) {
            redirecting = true;
            submitBtn.textContent = "已出发，跳转中...";
            scope.setTimeout(() => {
              scope.location.href = mapUrl;
            }, 900);
          }
          return;
        }
        notify(scope, safeBrowserErrorMessage(scope, data?.error, "出征失败，请稍后重试"), "error");
      } catch (err) {
        console.error("Resource node deploy failed:", err);
        notify(scope, "网络请求失败，请稍后重试", "error");
      } finally {
        if (!redirecting) {
          isSubmitting = false;
          submitBtn.textContent = idleSubmitLabel;
          syncState();
        }
      }
    });

    syncState();
    return { syncState };
  }

  const exported = {
    calculateGatheringMultiplier,
    calculateResourceNodeTravelTime,
    formatEstimatedDepleteSummary,
    initResourceNodeDeployPage,
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  }
  globalScope.ResourceNodeDeploy = exported;

  if (globalScope.document) {
    initResourceNodeDeployPage(globalScope.document, globalScope);
    globalScope.document.addEventListener("partial-nav:loaded", () => {
      initResourceNodeDeployPage(globalScope.document, globalScope);
    });
  }
})(typeof window !== "undefined" ? window : globalThis);
