(function () {
  if (window.__upgradeSpeedupHandlerReady) {
    return;
  }
  window.__upgradeSpeedupHandlerReady = true;

  const SECONDS_PER_CARD = 3600;
  let dialogEl = null;
  let submitting = false;

  function getCSRFToken() {
    if (window.GameHttp && typeof window.GameHttp.getCSRFToken === "function") {
      return window.GameHttp.getCSRFToken(document);
    }
    const meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.getAttribute("content") || "" : "";
  }

  function parseNonNegativeInt(value, fallback = 0) {
    const parsed = Number.parseInt(String(value ?? ""), 10);
    if (!Number.isFinite(parsed) || parsed < 0) return fallback;
    return parsed;
  }

  function formatDurationText(totalSeconds) {
    const sec = Math.max(0, Math.ceil(totalSeconds));
    if (sec <= 0) return "已到完成时间";
    const hours = Math.floor(sec / 3600);
    const minutes = Math.floor((sec % 3600) / 60);
    const seconds = sec % 60;
    const parts = [];
    if (hours > 0) parts.push(`${hours}小时`);
    if (minutes > 0 || (hours > 0 && seconds > 0)) parts.push(`${minutes}分钟`);
    if (hours === 0 && minutes === 0) parts.push(`${seconds}秒`);
    return parts.join("");
  }

  function formatOverflowText(overflowSeconds) {
    if (overflowSeconds <= 0) return "";
    const minutes = Math.floor(overflowSeconds / 60);
    if (minutes <= 0) return "不足 1 分钟";
    const hours = Math.floor(minutes / 60);
    const remainMinutes = minutes % 60;
    if (hours > 0 && remainMinutes > 0) return `约 ${hours} 小时 ${remainMinutes} 分钟`;
    if (hours > 0) return `约 ${hours} 小时`;
    return `约 ${remainMinutes} 分钟`;
  }

  function ensureDialog() {
    if (dialogEl && document.body.contains(dialogEl)) {
      return dialogEl;
    }
    const dialog = document.createElement("dialog");
    dialog.className = "upgrade-speedup-dialog";
    dialog.setAttribute("aria-labelledby", "upgrade-speedup-dialog-title");
    dialog.addEventListener("close", () => {
      delete dialog.dataset.confirming;
      submitting = false;
    });
    dialog.addEventListener("click", (event) => {
      if (event.target !== dialog) return;
      const bounds = dialog.getBoundingClientRect();
      if (
        event.clientX < bounds.left ||
        event.clientX > bounds.right ||
        event.clientY < bounds.top ||
        event.clientY > bounds.bottom
      ) {
        dialog.close();
      }
    });
    document.body.appendChild(dialog);
    dialogEl = dialog;
    return dialog;
  }

  function submitSpeedupForm(meta, quantity, options = {}) {
    if (submitting) return;
    submitting = true;

    const form = document.createElement("form");
    form.method = "post";
    form.action = meta.speedupUrl;
    form.hidden = true;

    const fields = {
      csrfmiddlewaretoken: getCSRFToken(),
      quantity: String(quantity),
      next: meta.nextUrl || `${window.location.pathname}${window.location.search}`,
    };
    if (options.freeOnly) fields.free_only = "1";
    if (meta.tab) fields.tab = meta.tab;
    if (meta.troop) fields.troop = meta.troop;

    Object.entries(fields).forEach(([name, value]) => {
      const input = document.createElement("input");
      input.type = "hidden";
      input.name = name;
      input.value = value;
      form.appendChild(input);
    });

    document.body.appendChild(form);
    form.submit();
  }

  function createEl(tag, className, text) {
    const el = document.createElement(tag);
    if (className) el.className = className;
    if (text !== undefined) el.textContent = text;
    return el;
  }

  function readTriggerMeta(trigger) {
    const completeIso = trigger.dataset.completeAt || "";
    const completeMs = completeIso ? Date.parse(completeIso) : Number.NaN;
    const remainingSec = Number.isFinite(completeMs)
      ? Math.max(0, Math.ceil((completeMs - Date.now()) / 1000))
      : 0;

    return {
      speedupUrl: trigger.dataset.speedupUrl || "",
      nextUrl: trigger.dataset.nextUrl || "",
      shopUrl: trigger.dataset.shopUrl || "/trade/?tab=shop&view=buy",
      targetName: trigger.dataset.targetName || "升级项目",
      currentLevel: trigger.dataset.currentLevel || "",
      nextLevel: trigger.dataset.nextLevel || "",
      remainingSec,
      cardCount: parseNonNegativeInt(trigger.dataset.cardCount, 0),
      dailyUsed: parseNonNegativeInt(trigger.dataset.dailyUsed, 0),
      dailyRemaining: parseNonNegativeInt(trigger.dataset.dailyRemaining, 0),
      dailyLimit: parseNonNegativeInt(trigger.dataset.dailyLimit, 8),
      shopPrice: parseNonNegativeInt(trigger.dataset.shopPrice, 150000),
      tab: trigger.dataset.tab || "",
      troop: trigger.dataset.troop || "",
    };
  }

  function renderDialog(dialog, meta) {
    submitting = false;
    dialog.textContent = "";

    const header = createEl("header", "upgrade-speedup-header");
    const title = createEl("h3", "upgrade-speedup-title", `加速升级 · ${meta.targetName}`);
    title.id = "upgrade-speedup-dialog-title";
    const closeBtn = createEl("button", "upgrade-speedup-close", "×");
    closeBtn.type = "button";
    closeBtn.setAttribute("aria-label", "关闭弹窗");
    closeBtn.addEventListener("click", () => dialog.close());
    header.appendChild(title);
    header.appendChild(closeBtn);

    const body = createEl("div", "upgrade-speedup-body");

    // 摘要信息
    const metaList = createEl("dl", "upgrade-speedup-meta");
    const addMetaRow = (label, value, extraClass) => {
      const row = createEl("div");
      const dt = createEl("dt", "", label);
      const dd = createEl("dd", extraClass || "", value);
      row.appendChild(dt);
      row.appendChild(dd);
      metaList.appendChild(row);
    };

    if (meta.currentLevel !== "" && meta.nextLevel !== "") {
      addMetaRow("升级目标", `等级 ${meta.currentLevel} → ${meta.nextLevel}`);
    }
    addMetaRow("当前剩余", formatDurationText(meta.remainingSec));
    addMetaRow("持有加速卡", `${meta.cardCount} 张`);
    addMetaRow("今日剩余可用", `${meta.dailyRemaining} / ${meta.dailyLimit} 张`);
    body.appendChild(metaList);

    const footer = createEl("footer", "upgrade-speedup-footer");
    const cancelBtn = createEl("button", "game-dialog-btn game-dialog-btn-secondary", "取消");
    cancelBtn.type = "button";
    cancelBtn.addEventListener("click", () => dialog.close());

    // 分支 1：已到达完成时间，直接免费结算
    if (meta.remainingSec <= 0) {
      const tip = createEl(
        "p",
        "upgrade-speedup-notice",
        "该升级已到达完成时间，点击下方按钮可直接免费结算完成（不会消耗建筑科技加速卡）。"
      );
      body.appendChild(tip);
      const finishBtn = createEl("button", "game-dialog-btn game-dialog-btn-primary", "免费结算完成");
      finishBtn.type = "button";
      finishBtn.addEventListener("click", () => submitSpeedupForm(meta, 0, { freeOnly: true }));
      footer.appendChild(cancelBtn);
      footer.appendChild(finishBtn);
    } else if (meta.dailyRemaining <= 0) {
      // 分支 2：今日限额已用完
      const warn = createEl(
        "p",
        "upgrade-speedup-warning",
        `今日建筑/科技加速次数已达上限（每日全庄园共用限用 ${meta.dailyLimit} 张），请明日 00:00 后再试。`
      );
      body.appendChild(warn);
      const okBtn = createEl("button", "game-dialog-btn game-dialog-btn-primary", "知道了");
      okBtn.type = "button";
      okBtn.addEventListener("click", () => dialog.close());
      footer.appendChild(okBtn);
    } else if (meta.cardCount <= 0) {
      // 分支 3：背包无加速卡，引导前往商铺
      const tip = createEl(
        "p",
        "upgrade-speedup-notice",
        `仓库暂无建筑科技加速卡。每张可减少 1 小时升级时间，可在商铺以 ${meta.shopPrice.toLocaleString()} 银两 / 张购买（购入后绑定，不可交易）。`
      );
      body.appendChild(tip);
      const shopLink = createEl("a", "game-dialog-btn game-dialog-btn-primary upgrade-speedup-link-btn", "前往商铺购买");
      shopLink.href = meta.shopUrl;
      footer.appendChild(cancelBtn);
      footer.appendChild(shopLink);
    } else {
      // 分支 4：正常选择张数并预览效果
      const maxNeeded = Math.max(1, Math.ceil(meta.remainingSec / SECONDS_PER_CARD));
      const maxUsable = Math.max(1, Math.min(meta.cardCount, meta.dailyRemaining, maxNeeded));

      const qtyBox = createEl("div", "upgrade-speedup-qty-box");
      const qtyLabel = createEl("label", "upgrade-speedup-qty-label", "使用数量（每张减少 1 小时）");
      qtyLabel.htmlFor = "upgrade-speedup-qty-input";
      qtyBox.appendChild(qtyLabel);

      const controls = createEl("div", "upgrade-speedup-qty-controls");
      const minusBtn = createEl("button", "upgrade-speedup-step-btn", "−");
      minusBtn.type = "button";
      minusBtn.setAttribute("aria-label", "减少 1 张");

      const qtyInput = document.createElement("input");
      qtyInput.id = "upgrade-speedup-qty-input";
      qtyInput.type = "number";
      qtyInput.className = "upgrade-speedup-qty-input";
      qtyInput.min = "1";
      qtyInput.max = String(maxUsable);
      qtyInput.step = "1";
      qtyInput.value = "1";

      const plusBtn = createEl("button", "upgrade-speedup-step-btn", "+");
      plusBtn.type = "button";
      plusBtn.setAttribute("aria-label", "增加 1 张");

      controls.appendChild(minusBtn);
      controls.appendChild(qtyInput);
      controls.appendChild(plusBtn);
      qtyBox.appendChild(controls);

      if (maxUsable > 1) {
        const quickRow = createEl("div", "upgrade-speedup-quick-row");
        const btnOne = createEl("button", "upgrade-speedup-quick-btn", "1 张");
        btnOne.type = "button";
        const maxLabel = maxUsable >= maxNeeded ? `直接完成 (${maxNeeded} 张)` : `最大可用 (${maxUsable} 张)`;
        const btnMax = createEl("button", "upgrade-speedup-quick-btn", maxLabel);
        btnMax.type = "button";
        btnOne.addEventListener("click", () => setQuantity(1));
        btnMax.addEventListener("click", () => setQuantity(maxUsable));
        quickRow.appendChild(btnOne);
        quickRow.appendChild(btnMax);
        qtyBox.appendChild(quickRow);
      }

      body.appendChild(qtyBox);

      const previewEl = createEl("div", "upgrade-speedup-preview");
      const overflowWarningEl = createEl("p", "upgrade-speedup-warning");
      overflowWarningEl.hidden = true;
      body.appendChild(previewEl);
      body.appendChild(overflowWarningEl);

      const confirmBtn = createEl("button", "game-dialog-btn game-dialog-btn-primary", "确认加速");
      confirmBtn.type = "button";

      const clampQty = (raw) => {
        const parsed = Number.parseInt(String(raw), 10);
        if (!Number.isFinite(parsed) || parsed < 1) return 1;
        return Math.min(maxUsable, parsed);
      };

      const updatePreview = (qty) => {
        minusBtn.disabled = qty <= 1;
        plusBtn.disabled = qty >= maxUsable;
        const reducedSeconds = qty * SECONDS_PER_CARD;
        const afterRemaining = Math.max(0, meta.remainingSec - reducedSeconds);

        if (afterRemaining <= 0) {
          previewEl.textContent = `将消耗 ${qty} 张建筑科技加速卡（缩短 ${qty} 小时），加速后立即完成升级！`;
        } else {
          previewEl.textContent = `将消耗 ${qty} 张建筑科技加速卡（缩短 ${qty} 小时），预计剩余 ${formatDurationText(afterRemaining)}。`;
        }

        const overflowSeconds = reducedSeconds - meta.remainingSec;
        if (overflowSeconds > 0) {
          overflowWarningEl.hidden = false;
          if (meta.remainingSec < SECONDS_PER_CARD) {
            overflowWarningEl.textContent = `提示：当前剩余时间不足 1 小时（仅剩 ${formatDurationText(meta.remainingSec)}），使用 1 张加速卡将直接完成升级，超出部分不会返还。`;
          } else {
            overflowWarningEl.textContent = `提示：所选 ${qty} 张加速卡超出当前剩余时间 ${formatOverflowText(overflowSeconds)}，超出部分不会返还。`;
          }
        } else {
          overflowWarningEl.hidden = true;
          overflowWarningEl.textContent = "";
        }
      };

      const setQuantity = (nextVal) => {
        const clamped = clampQty(nextVal);
        qtyInput.value = String(clamped);
        updatePreview(clamped);
      };

      minusBtn.addEventListener("click", () => setQuantity(clampQty(qtyInput.value) - 1));
      plusBtn.addEventListener("click", () => setQuantity(clampQty(qtyInput.value) + 1));
      qtyInput.addEventListener("input", () => {
        const raw = Number.parseInt(qtyInput.value, 10);
        if (!Number.isFinite(raw)) return;
        updatePreview(clampQty(raw));
      });
      qtyInput.addEventListener("change", () => setQuantity(qtyInput.value));

      confirmBtn.addEventListener("click", () => {
        const finalQty = clampQty(qtyInput.value);
        qtyInput.value = String(finalQty);
        confirmBtn.disabled = true;
        confirmBtn.textContent = "加速中...";
        submitSpeedupForm(meta, finalQty);
      });

      updatePreview(1);
      footer.appendChild(cancelBtn);
      footer.appendChild(confirmBtn);
    }

    dialog.appendChild(header);
    dialog.appendChild(body);
    dialog.appendChild(footer);
  }

  document.addEventListener("click", (event) => {
    const trigger = event.target.closest?.("[data-upgrade-speedup-trigger]");
    if (!trigger) return;
    event.preventDefault();

    const meta = readTriggerMeta(trigger);
    if (!meta.speedupUrl) return;

    const dialog = ensureDialog();
    renderDialog(dialog, meta);
    dialog.dataset.confirming = "true";

    if (typeof dialog.showModal === "function") {
      if (!dialog.open) {
        dialog.showModal();
      }
    } else {
      dialog.setAttribute("open", "open");
    }
  });

  document.addEventListener("partial-nav:started", () => {
    if (dialogEl && dialogEl.open) {
      dialogEl.close();
    }
  });

  window.addEventListener("pageshow", () => {
    submitting = false;
  });
})();
