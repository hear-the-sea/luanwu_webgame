(() => {
  const warehousePageCore = window.WarehousePageCore;
  const WAREHOUSE_MODAL_CONFIG = {
    rebirth: {
      title: "选择要重生的门客",
      hint: "重生后门客将回到1级，属性将重置为模板基础值（有随机浮动）。装备将自动归还仓库，技能将被清空。",
      confirmText: "确认重生",
      listId: "guest-list-rebirth",
    },
    disguise: {
      title: "选择要易容的门客",
      hint: "使用后可将所选门客的显示形象替换为吕布，并使其生命+800、武力+20、敏捷+20。效果不会重复叠加，且已更换特殊形象的门客不可使用。",
      confirmText: "确认易容",
      listId: "guest-list-disguise",
    },
    avatar_disguise: {
      title: "选择门客与新形象",
      hint: "选择任意门客，将其易容为选择的形象。",
      confirmText: "确认易容",
      listId: "guest-list-avatar-disguise",
      requiresImage: true,
    },
    soul_fusion: {
      title: "选择要融合的门客",
      hint: "融合后门客会永久消失，已穿戴装备将自动归还仓库。生成饰品的属性会参考门客自身属性结构，并保留随机波动。",
      confirmText: "确认融合",
      listId: "guest-list-soul-fusion",
    },
    xisuidan: {
      title: "选择要洗髓的门客",
      hint: "洗髓丹可重塑100级门客的成长点数，总成长保底不低于当前水准（未达上限有机会提升，已达上限仅重新分配四维方向）；普通门客最多可使用 10 次。",
      confirmText: "确认洗髓",
      listId: "guest-list-xisuidan",
    },
    xidianka: {
      title: "选择要洗点的门客",
      hint: "洗点卡可重置门客的属性点分配。已分配的属性点将全部返还，可重新分配。",
      confirmText: "确认洗点",
      listId: "guest-list-xidianka",
    },
    rarity_upgrade: {
      title: "选择要升阶的门客",
      hint: "升阶后门客将重置为1级，自动卸下装备，非专属技能将被清空（专属技能保留或同步进阶），并重置洗髓丹等计数；具体目标稀有度由当前道具决定。",
      confirmText: "确认升阶",
      listId: "guest-list-rarity-upgrade",
    },
  };

  const WAREHOUSE_GUEST_LIST_IDS = Object.values(WAREHOUSE_MODAL_CONFIG).map((config) => config.listId);
  const SOUL_FUSION_RARITY_LABELS = {
    green: "绿色",
    blue: "蓝色",
    purple: "紫色",
  };

  const warehouseModalState = {
    currentActionType: null,
    currentActionUrl: null,
    currentItemId: null,
    currentBindingMode: null,
    selectedGuestId: null,
    selectedImageKey: null,
    lastTriggerElement: null,
  };

  const safeBrowserErrorMessage = (raw, fallback) => {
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
  };

  const showErrorDialog = (message, title = "错误") => {
    if (window.gameDialog?.error) {
      return window.gameDialog.error(message, { title });
    }
    window.alert(message);
    return Promise.resolve();
  };

  const showSuccessDialog = (message, title = "") => {
    if (window.gameDialog?.success) {
      if (title) {
        return window.gameDialog.success(message, { title });
      }
      return window.gameDialog.success(message);
    }
    window.alert(title ? `【${title}】\n${message}` : message);
    return Promise.resolve();
  };

  const showSuccessDialogs = async (data) => {
    if (data.message) {
      await showSuccessDialog(data.message);
    }
    if (!Array.isArray(data.extra_messages)) {
      return;
    }
    for (const item of data.extra_messages) {
      if (typeof item === "string" && item.trim()) {
        await showSuccessDialog(item);
      } else if (item && typeof item === "object" && typeof item.message === "string" && item.message.trim()) {
        await showSuccessDialog(item.message, typeof item.title === "string" ? item.title.trim() : "");
      }
    }
  };

  const confirmWarehouseUseForm = async (form) => {
    if (form.dataset.targetModal === "true") {
      return true;
    }
    const statusSummary = form.dataset.worldUniqueStatusSummary;
    const guestName = form.dataset.worldUniqueGuestName || "该门客";
    const extraNotice = form.dataset.worldUniqueExtraNotice;
    const requiredItemsSummary = form.dataset.requiredItemsSummary;
    const configuredConfirmText = form.dataset.confirmText;
    const headerLines = [];
    if (statusSummary) {
      headerLines.push(`${guestName}当前状态：${statusSummary}`);
    }
    if (extraNotice) {
      headerLines.push(extraNotice);
    }
    if (requiredItemsSummary) {
      headerLines.push(`所需材料：${requiredItemsSummary}`);
    }
    const bodyText = configuredConfirmText || (statusSummary ? `确认使用${guestName}招募卷轴？` : "");
    const confirmText = headerLines.length
      ? `${headerLines.join("\n")}${bodyText ? `\n\n${bodyText}` : ""}`
      : bodyText;
    if (!confirmText) {
      return true;
    }

    if (window.gameConfirm) {
      return window.gameConfirm(confirmText, {
        title: form.dataset.confirmTitle || "使用确认",
        okText: form.dataset.confirmOkText || "确认使用",
      });
    }
    if (window.gameDialog?.confirm) {
      return window.gameDialog.confirm(confirmText, {
        title: form.dataset.confirmTitle || "使用确认",
        okText: form.dataset.confirmOkText || "确认使用",
      });
    }
    return window.confirm(confirmText);
  };

  const confirmResourceOverflow = async (data) => {
    const message = data.confirmation_message || data.error || "部分资源将因容量上限无法获得，是否仍要使用？";
    const options = {
      title: data.confirmation_title || "资源溢出确认",
      okText: data.confirmation_ok_text || "仍然使用",
      cancelText: "先不使用",
      danger: true,
    };
    if (window.gameConfirm) {
      return window.gameConfirm(message, options);
    }
    if (window.gameDialog?.confirm) {
      return window.gameDialog.confirm(message, options);
    }
    return window.confirm(message);
  };

  const saveScrollPosition = () => {
    const contentArea = document.querySelector(".content-area");
    const scrollTop = window.scrollY || document.documentElement.scrollTop;
    const tableWrapper = document.querySelector(".tw-table-wrapper");
    const tableScrollTop = tableWrapper ? tableWrapper.scrollTop : 0;
    sessionStorage.setItem("warehouseContentScrollTop", String(contentArea ? contentArea.scrollTop : scrollTop));
    sessionStorage.setItem("warehouseScrollTop", String(scrollTop));
    sessionStorage.setItem("warehouseTableScrollTop", String(tableScrollTop));
  };

  const restoreScrollPosition = () => {
    const savedContentScrollTop = sessionStorage.getItem("warehouseContentScrollTop");
    const savedScrollTop = sessionStorage.getItem("warehouseScrollTop");
    const savedTableScrollTop = sessionStorage.getItem("warehouseTableScrollTop");
    const contentArea = document.querySelector(".content-area");
    if (savedContentScrollTop !== null && contentArea) {
      contentArea.scrollTop = Number.parseInt(savedContentScrollTop, 10) || 0;
    } else if (savedScrollTop !== null) {
      window.scrollTo(0, Number.parseInt(savedScrollTop, 10) || 0);
    }
    if (savedContentScrollTop !== null) {
      sessionStorage.removeItem("warehouseContentScrollTop");
    }
    if (savedScrollTop !== null) {
      sessionStorage.removeItem("warehouseScrollTop");
    }
    if (savedTableScrollTop !== null) {
      const tableWrapper = document.querySelector(".tw-table-wrapper");
      if (tableWrapper) {
        tableWrapper.scrollTop = Number.parseInt(savedTableScrollTop, 10) || 0;
      }
      sessionStorage.removeItem("warehouseTableScrollTop");
    }
  };

  const formatSoulFusionRequirementHint = (triggerElement) => {
    if (!triggerElement) {
      return "";
    }
    return warehousePageCore.formatSoulFusionRequirementHint(
      warehousePageCore.buildWarehouseFilterState(triggerElement.dataset),
      SOUL_FUSION_RARITY_LABELS
    );
  };

  const resetSoulFusionGuestFilter = () => {
    const list = document.getElementById("guest-list-soul-fusion");
    if (!list) {
      return;
    }
    list.querySelectorAll(".tw-guest-option").forEach((option) => {
      option.style.display = "";
      option.classList.remove("selected");
    });
    const emptyHint = document.getElementById("guest-list-soul-fusion-empty");
    if (emptyHint) {
      emptyHint.style.display = "none";
    }
  };

  const applySoulFusionGuestFilter = (triggerElement) => {
    const list = document.getElementById("guest-list-soul-fusion");
    if (!list) {
      return;
    }

    const filterState = warehousePageCore.buildWarehouseFilterState(triggerElement?.dataset);
    let visibleCount = 0;

    list.querySelectorAll(".tw-guest-option").forEach((option) => {
      const isVisible = warehousePageCore.shouldGuestMatchWarehouseFilter(
        {
          level: option.dataset.guestLevel,
          rarity: option.dataset.guestRarity,
        },
        filterState
      );
      option.style.display = isVisible ? "" : "none";
      option.classList.remove("selected");
      if (isVisible) {
        visibleCount += 1;
      }
    });

    const emptyHint = document.getElementById("guest-list-soul-fusion-empty");
    if (emptyHint) {
      emptyHint.style.display = visibleCount === 0 ? "block" : "none";
    }
  };

  const applyRarityUpgradeGuestFilter = (triggerElement = null) => {
    const list = document.getElementById("guest-list-rarity-upgrade");
    if (!list) {
      return;
    }

    const sourceRarity = triggerElement?.dataset?.rarityUpgradeSourceRarity || "";
    const sourceKeys = String(triggerElement?.dataset?.rarityUpgradeSourceKeys || "")
      .split(",")
      .map((key) => key.trim())
      .filter(Boolean);
    const hasSourceKeys = sourceKeys.length > 0;
    let availableCount = 0;
    list.querySelectorAll(".tw-guest-option").forEach((option) => {
      const guestTemplateKey = option.dataset.guestTemplateKey || "";
      const isVisible = hasSourceKeys
        ? sourceKeys.includes(guestTemplateKey)
        : !sourceRarity || option.dataset.guestRarity === sourceRarity;
      const blockReason = !hasSourceKeys && sourceRarity ? option.dataset.rarityUpgradeBlockReason || "" : "";
      option.style.display = isVisible ? "" : "none";
      option.disabled = Boolean(blockReason);
      option.classList.remove("selected");
      const reasonText = option.querySelector("[data-rarity-upgrade-block-reason-text]");
      if (reasonText) {
        reasonText.style.display = blockReason ? "" : "none";
      }
      if (isVisible && !blockReason) {
        availableCount += 1;
      }
    });

    const emptyHint = document.getElementById("guest-list-rarity-upgrade-empty");
    if (emptyHint) {
      emptyHint.style.display = availableCount === 0 ? "block" : "none";
    }
  };

  const closeGuestSelectModal = () => {
    const modal = document.getElementById("guest-select-modal");
    if (modal) {
      modal.style.display = "none";
      modal.setAttribute("aria-hidden", "true");
    }
    warehouseModalState.currentItemId = null;
    warehouseModalState.currentBindingMode = null;
    warehouseModalState.currentActionType = null;
    warehouseModalState.currentActionUrl = null;
    warehouseModalState.selectedGuestId = null;
    warehouseModalState.selectedImageKey = null;
    const lastTriggerElement = warehouseModalState.lastTriggerElement;
    warehouseModalState.lastTriggerElement = null;
    if (lastTriggerElement && lastTriggerElement.isConnected && typeof lastTriggerElement.focus === "function") {
      lastTriggerElement.focus();
    }
    resetSoulFusionGuestFilter();
  };

  const openGuestSelectModal = (itemId, actionType, triggerElement = null) => {
    const config = WAREHOUSE_MODAL_CONFIG[actionType];
    if (!config) {
      return;
    }

    warehouseModalState.currentItemId = itemId;
    warehouseModalState.currentBindingMode = triggerElement?.dataset?.bindingMode || null;
    warehouseModalState.currentActionType = actionType;
    warehouseModalState.currentActionUrl = triggerElement?.dataset?.actionUrl || null;
    warehouseModalState.selectedGuestId = null;
    warehouseModalState.selectedImageKey = null;
    warehouseModalState.lastTriggerElement = triggerElement;

    const modalTitle = document.getElementById("modal-title");
    const modalHint = document.getElementById("modal-hint");
    const confirmBtn = document.getElementById("modal-confirm-btn");
    if (!modalTitle || !modalHint || !confirmBtn) {
      return;
    }

    modalTitle.textContent = config.title;
    const requirementHint = actionType === "soul_fusion" ? formatSoulFusionRequirementHint(triggerElement) : "";
    modalHint.textContent = requirementHint ? `${config.hint} ${requirementHint}。` : config.hint;
    if (actionType === "rarity_upgrade" && triggerElement?.dataset?.rarityUpgradeSourceRarity) {
      modalHint.textContent += " 仅可招募且非全服唯一的门客可使用升阶丹，每名门客累计只能使用一次绿转蓝或蓝转紫升阶丹。";
    }
    confirmBtn.textContent = config.confirmText;
    confirmBtn.disabled = true;

    resetSoulFusionGuestFilter();
    WAREHOUSE_GUEST_LIST_IDS.forEach((id) => {
      const list = document.getElementById(id);
      if (list) {
        list.style.display = "none";
      }
    });

    const activeList = document.getElementById(config.listId);
    if (activeList) {
      activeList.style.display = "block";
    }
    if (actionType === "soul_fusion") {
      applySoulFusionGuestFilter(triggerElement);
    }
    if (actionType === "rarity_upgrade") {
      applyRarityUpgradeGuestFilter(triggerElement);
    }
    document.querySelectorAll(".tw-guest-option").forEach((option) => option.classList.remove("selected"));
    document.querySelectorAll(".tw-avatar-option").forEach((option) => option.classList.remove("selected"));

    const modal = document.getElementById("guest-select-modal");
    if (modal) {
      modal.style.display = "flex";
      modal.setAttribute("aria-hidden", "false");
      const visibleOption = activeList
        ? [...activeList.querySelectorAll(".tw-guest-option")].find((option) => !option.disabled && option.getClientRects().length > 0)
        : null;
      if (visibleOption) {
        visibleOption.focus();
      } else {
        modal.focus();
      }
    }
  };

  const getVisibleModalFocusables = () => {
    const modal = document.getElementById("guest-select-modal");
    if (!modal) {
      return [];
    }
    return [...modal.querySelectorAll(
      'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
    )].filter((element) => element.getClientRects().length > 0);
  };

  const handleGuestModalKeydown = (event) => {
    if (event.key === "Escape") {
      event.preventDefault();
      closeGuestSelectModal();
      return;
    }
    if (event.key !== "Tab") {
      return;
    }

    const focusable = getVisibleModalFocusables();
    if (focusable.length === 0) {
      return;
    }
    const first = focusable[0];
    const last = focusable[focusable.length - 1];
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  };

  const confirmGuestAction = async () => {
    if (
      !warehouseModalState.selectedGuestId
      || !warehouseModalState.currentItemId
      || !warehouseModalState.currentActionType
      || !warehouseModalState.currentActionUrl
    ) {
      await showErrorDialog("请先选择门客", "提示");
      return;
    }

    const config = WAREHOUSE_MODAL_CONFIG[warehouseModalState.currentActionType];
    const confirmBtn = document.getElementById("modal-confirm-btn");
    if (!config || !confirmBtn) {
      return;
    }
    if (config.requiresImage && !warehouseModalState.selectedImageKey) {
      await showErrorDialog("请选择新的门客形象", "提示");
      return;
    }

    confirmBtn.disabled = true;
    confirmBtn.textContent = "处理中...";

    const formData = new FormData();
    formData.append("guest_id", warehouseModalState.selectedGuestId);
    if (warehouseModalState.currentBindingMode) {
      formData.append("binding_mode", warehouseModalState.currentBindingMode);
    }
    if (config.requiresImage) {
      formData.append("avatar_key", warehouseModalState.selectedImageKey);
    }
    formData.append("csrfmiddlewaretoken", document.querySelector("input[name='csrfmiddlewaretoken']")?.value || "");

    try {
      const response = await fetch(warehouseModalState.currentActionUrl, {
        method: "POST",
        body: formData,
        headers: { "X-Requested-With": "XMLHttpRequest" },
      });
      const data = await response.json();
      if (data.success) {
        saveScrollPosition();
        closeGuestSelectModal();
        await showSuccessDialog(data.message || "操作成功");
        window.location.reload();
        return;
      }

      await showErrorDialog(safeBrowserErrorMessage(data.error, "操作失败，请稍后重试"));
      confirmBtn.disabled = false;
      confirmBtn.textContent = config.confirmText;
    } catch (_error) {
      await showErrorDialog("请求失败，请重试");
      confirmBtn.disabled = false;
      confirmBtn.textContent = config.confirmText;
    }
  };

  const parseJsonResponse = async (response) => {
    try {
      return await response.json();
    } catch (_error) {
      if (response?.status === 429) {
        return { success: false, error: "操作过于频繁，请稍后再试" };
      }
      return { success: false, error: "请求失败，请稍后重试" };
    }
  };

  const updateSidebarResources = (sidebar) => {
    if (!sidebar || typeof sidebar !== "object") {
      return;
    }
    if (typeof sidebar.grain_label === "string") {
      const grainElement = document.querySelector("[data-sidebar-grain]");
      if (grainElement) {
        grainElement.textContent = sidebar.grain_label;
      }
    }
    if (typeof sidebar.silver_label === "string") {
      const silverElement = document.querySelector("[data-sidebar-silver]");
      if (silverElement) {
        silverElement.textContent = sidebar.silver_label;
      }
    }
  };

  const applyInPlaceWarehouseUpdate = (form, data) => {
    updateSidebarResources(data.sidebar);
    const row = typeof form.closest === "function" ? form.closest("tr") : null;
    const rawRemaining = Number(data.remaining_quantity);
    const remaining = Number.isFinite(rawRemaining) ? Math.max(0, rawRemaining) : 0;

    if (!row) {
      return;
    }

    if (remaining <= 0) {
      const tbody = row.parentElement || (typeof row.closest === "function" ? row.closest("tbody") : null);
      if (typeof row.remove === "function") {
        row.remove();
      }
      if (
        tbody
        && typeof tbody.querySelectorAll === "function"
        && tbody.querySelectorAll("tr:not(.tw-empty-row)").length === 0
        && typeof document.createElement === "function"
      ) {
        const emptyRow = document.createElement("tr");
        emptyRow.className = "tw-empty-row";
        const emptyCell = document.createElement("td");
        emptyCell.colSpan = 4;
        emptyCell.className = "tw-empty-hint";
        emptyCell.textContent = "当前页物品已全部使用，切换分类或刷新页面可查看最新物品。";
        emptyRow.appendChild(emptyCell);
        tbody.appendChild(emptyRow);
      }
      return;
    }

    const quantityCell = row.querySelector("[data-warehouse-quantity-cell]");
    if (quantityCell) {
      quantityCell.textContent = String(remaining);
    }

    const rawMaxBatch = Number(data.max_batch_quantity);
    const maxBatch = Number.isFinite(rawMaxBatch) ? Math.max(0, rawMaxBatch) : 1;
    const useQtyInput = form.querySelector(".tw-use-quantity-input");
    const batchMaxBtn = form.querySelector(".js-batch-open-max");
    if (maxBatch >= 1) {
      if (useQtyInput) {
        useQtyInput.max = String(maxBatch);
        const currentVal = Number.parseInt(useQtyInput.value, 10);
        if (!Number.isFinite(currentVal) || currentVal < 1) {
          useQtyInput.value = "1";
        } else if (currentVal > maxBatch) {
          useQtyInput.value = String(maxBatch);
        }
      }
      if (batchMaxBtn) {
        batchMaxBtn.dataset.batchMax = String(maxBatch);
        batchMaxBtn.textContent = `开${maxBatch}个`;
      }
    } else {
      if (useQtyInput && typeof useQtyInput.remove === "function") {
        useQtyInput.remove();
      }
      if (batchMaxBtn && typeof batchMaxBtn.remove === "function") {
        batchMaxBtn.remove();
      }
      form.classList?.remove("tw-use-batch-form");
    }

    const treasuryInput = row.querySelector('.tw-action-treasury input[name="quantity"]');
    if (treasuryInput) {
      treasuryInput.max = String(remaining);
      const currentTransfer = Number.parseInt(treasuryInput.value, 10);
      if (Number.isFinite(currentTransfer) && currentTransfer > remaining) {
        treasuryInput.value = String(remaining);
      }
    }
  };

  const submitWarehouseActionForm = async (form, { overrideQuantity = null } = {}) => {
    if (form.dataset.submitting === "1") {
      return;
    }

    const submitBtn = form.querySelector('button[type="submit"]');
    const batchMaxBtn = form.querySelector(".js-batch-open-max");
    const originalText = submitBtn?.textContent || "";

    const confirmed = await confirmWarehouseUseForm(form);
    if (!confirmed) {
      return;
    }

    const restoreButtons = () => {
      if (submitBtn) {
        submitBtn.disabled = false;
        submitBtn.textContent = originalText;
      }
      const liveBatchBtn = form.querySelector(".js-batch-open-max");
      if (liveBatchBtn) {
        liveBatchBtn.disabled = false;
      }
    };

    form.dataset.submitting = "1";
    if (submitBtn) {
      submitBtn.disabled = true;
      submitBtn.textContent = "处理中...";
    }
    if (batchMaxBtn) {
      batchMaxBtn.disabled = true;
    }

    try {
      const formData = new FormData(form);
      if (overrideQuantity !== null && overrideQuantity !== "") {
        formData.set("quantity", String(overrideQuantity));
      }
      let response = await fetch(form.action, {
        method: "POST",
        body: formData,
        headers: { "X-Requested-With": "XMLHttpRequest" },
      });
      let data = await parseJsonResponse(response);

      while (data.requires_confirmation && data.confirmation_type === "resource_overflow") {
        const confirmationToken = data.confirmation_token;
        if (typeof confirmationToken !== "string" || !confirmationToken) {
          await showErrorDialog("资源确认信息已失效，请重新操作");
          restoreButtons();
          return;
        }

        const overflowConfirmed = await confirmResourceOverflow(data);
        if (!overflowConfirmed) {
          restoreButtons();
          return;
        }

        formData.set("resource_overflow_confirmation", confirmationToken);
        response = await fetch(form.action, {
          method: "POST",
          body: formData,
          headers: { "X-Requested-With": "XMLHttpRequest" },
        });
        data = await parseJsonResponse(response);
      }

      if (data.success) {
        if (data.in_place_update === true) {
          applyInPlaceWarehouseUpdate(form, data);
          restoreButtons();
          await showSuccessDialogs(data);
          return;
        }
        saveScrollPosition();
        await showSuccessDialogs(data);
        window.location.reload();
        return;
      }

      await showErrorDialog(safeBrowserErrorMessage(data.error, "操作失败，请稍后重试"));
      restoreButtons();
    } catch (_error) {
      await showErrorDialog("网络请求失败，请稍后重试");
      restoreButtons();
    } finally {
      delete form.dataset.submitting;
    }
  };

  const bindSingleWarehouseActionForm = (form) => {
    if (form.dataset.ajaxBound === "1") {
      return;
    }
    form.dataset.ajaxBound = "1";
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      await submitWarehouseActionForm(form);
    });
    const batchMaxBtn = form.querySelector(".js-batch-open-max");
    if (batchMaxBtn && batchMaxBtn.dataset.boundBatchClick !== "1") {
      batchMaxBtn.dataset.boundBatchClick = "1";
      batchMaxBtn.addEventListener("click", async () => {
        const batchMax = batchMaxBtn.dataset.batchMax || "";
        if (!batchMax) {
          return;
        }
        await submitWarehouseActionForm(form, { overrideQuantity: batchMax });
      });
    }
  };

  const bindWarehouseActionForms = (root = document) => {
    root.querySelectorAll(".tw-warehouse-actions form, .tw-action-return-form, #target-item-use-form, .js-player-choice-use-form").forEach(bindSingleWarehouseActionForm);
    root.querySelectorAll(".js-item-pool-use-form").forEach(bindSingleWarehouseActionForm);
  };

  const bindGuestModalControls = (root = document) => {
    root.querySelectorAll(".js-open-guest-select-modal").forEach((button) => {
      if (button.dataset.boundClick === "1") {
        return;
      }
      button.dataset.boundClick = "1";
      button.addEventListener("click", () => {
        openGuestSelectModal(button.dataset.itemId, button.dataset.actionType, button);
      });
    });

    root.querySelectorAll(".js-close-guest-select-modal").forEach((button) => {
      if (button.dataset.boundClick === "1") {
        return;
      }
      button.dataset.boundClick = "1";
      button.addEventListener("click", closeGuestSelectModal);
    });

    const confirmBtn = root.getElementById ? root.getElementById("modal-confirm-btn") : document.getElementById("modal-confirm-btn");
    if (confirmBtn && confirmBtn.dataset.boundClick !== "1") {
      confirmBtn.dataset.boundClick = "1";
      confirmBtn.addEventListener("click", () => {
        void confirmGuestAction();
      });
    }

    const bindAutoSubmitControl = (control) => {
      if (!control || control.dataset.boundChange === "1") {
        return;
      }
      control.dataset.boundChange = "1";
      control.addEventListener("change", () => {
        if (typeof control.form?.requestSubmit === "function") {
          control.form.requestSubmit();
          return;
        }
        control.form?.submit();
      });
    };

    const categorySelect = root.getElementById ? root.getElementById("category") : document.getElementById("category");
    bindAutoSubmitControl(categorySelect);
    root.querySelectorAll(".js-warehouse-auto-submit").forEach(bindAutoSubmitControl);
  };

  const bindGuestModalSelection = (root = document) => {
    const modal = root.getElementById ? root.getElementById("guest-select-modal") : document.getElementById("guest-select-modal");
    if (!modal || modal.dataset.boundClick === "1") {
      return;
    }
    modal.dataset.boundClick = "1";
    if (modal.dataset.boundKeyboard !== "1") {
      modal.dataset.boundKeyboard = "1";
      modal.addEventListener("keydown", handleGuestModalKeydown);
    }
    modal.addEventListener("click", (event) => {
      if (event.target === modal) {
        closeGuestSelectModal();
        return;
      }

      const guestOption = event.target.closest(".tw-guest-option");
      const avatarOption = event.target.closest(".tw-avatar-option");
      if (!warehouseModalState.currentActionType) {
        return;
      }

      const activeConfig = WAREHOUSE_MODAL_CONFIG[warehouseModalState.currentActionType];
      const activeList = document.getElementById(activeConfig?.listId);
      if (!activeList) {
        return;
      }

      if (avatarOption && activeConfig?.requiresImage && activeList.contains(avatarOption)) {
        activeList.querySelectorAll(".tw-avatar-option").forEach((option) => option.classList.remove("selected"));
        avatarOption.classList.add("selected");
        warehouseModalState.selectedImageKey = avatarOption.dataset.avatarKey || null;
        const confirmBtn = document.getElementById("modal-confirm-btn");
        if (confirmBtn) {
          confirmBtn.disabled = !warehouseModalState.selectedGuestId || !warehouseModalState.selectedImageKey;
        }
        return;
      }

      if (!guestOption || guestOption.disabled || !activeList.contains(guestOption)) {
        return;
      }

      activeList.querySelectorAll(".tw-guest-option").forEach((option) => option.classList.remove("selected"));
      guestOption.classList.add("selected");
      warehouseModalState.selectedGuestId = guestOption.dataset.guestId || null;

      const confirmBtn = document.getElementById("modal-confirm-btn");
      if (confirmBtn) {
        confirmBtn.disabled = activeConfig?.requiresImage
          ? !warehouseModalState.selectedGuestId || !warehouseModalState.selectedImageKey
          : false;
      }
    });
  };

  const initWarehousePage = () => {
    if (!document.querySelector(".tw-warehouse-card")) {
      return;
    }

    bindWarehouseActionForms();
    window.WarehouseTargetModal?.bindTargetItemModalControls?.();
    window.WarehouseTargetModal?.bindTargetManorSearch?.();
    bindGuestModalControls();
    bindGuestModalSelection();
    restoreScrollPosition();

    if (typeof window.initItemTooltip === "function") {
      window.initItemTooltip({ key: "warehouse", trackPointer: false });
    }
  };

  document.addEventListener("DOMContentLoaded", initWarehousePage);
  document.addEventListener("partial-nav:loaded", initWarehousePage);
})();
