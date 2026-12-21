(() => {
  "use strict";

  const root = document.querySelector('[data-jail-root="1"]');
  const core = window.JailPageCore;
  if (!root || !core || root.dataset.bound === "1") {
    return;
  }
  root.dataset.bound = "1";

  const scrollStorageKey = `jail:scroll:${window.location.pathname}`;
  const readScrollPosition = () => {
    const content = document.querySelector(".content-area");
    return {
      contentTop: content?.scrollTop || 0,
      contentLeft: content?.scrollLeft || 0,
      windowTop: window.scrollY || 0,
      windowLeft: window.scrollX || 0,
    };
  };
  const setScrollRestoration = (mode) => {
    if (window.history && "scrollRestoration" in window.history) {
      window.history.scrollRestoration = mode;
    }
  };
  const saveScrollPosition = (position) => {
    try {
      setScrollRestoration("manual");
      window.sessionStorage.setItem(scrollStorageKey, JSON.stringify(position));
    } catch (error) {
      // 浏览器禁用存储时，仍允许正常提交操作。
    }
  };
  const restoreScrollPosition = () => {
    try {
      const stored = window.sessionStorage.getItem(scrollStorageKey);
      window.sessionStorage.removeItem(scrollStorageKey);
      if (!stored) {
        return;
      }
      const position = JSON.parse(stored);
      setScrollRestoration("manual");
      const applyPosition = () => {
        const content = document.querySelector(".content-area");
        if (content) {
          content.scrollTop = Number(position.contentTop) || 0;
          content.scrollLeft = Number(position.contentLeft) || 0;
        }
        window.scrollTo({
          top: Number(position.windowTop) || 0,
          left: Number(position.windowLeft) || 0,
          behavior: "instant",
        });
      };
      const finishRestoration = () => {
        applyPosition();
        setScrollRestoration("auto");
      };
      applyPosition();
      if (typeof window.requestAnimationFrame === "function") {
        window.requestAnimationFrame(applyPosition);
      }
      if (typeof window.addEventListener === "function" && document.readyState !== "complete") {
        window.addEventListener(
          "load",
          () => {
            applyPosition();
            if (typeof window.requestAnimationFrame === "function") {
              window.requestAnimationFrame(finishRestoration);
            } else {
              finishRestoration();
            }
          },
          { once: true }
        );
      } else {
        setScrollRestoration("auto");
      }
    } catch (error) {
      // 无可用记录时保持浏览器默认的滚动行为。
    }
  };
  restoreScrollPosition();

  const browserErrorMessage = (error, fallback = "操作失败，请稍后重试") => {
    if (window.PlayerFacingCopy && typeof window.PlayerFacingCopy.browserErrorMessage === "function") {
      return window.PlayerFacingCopy.browserErrorMessage(error, fallback);
    }
    const text = error && typeof error.message === "string" ? error.message : error;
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

  const csrfToken = () => {
    const meta = document.querySelector('meta[name="csrf-token"]');
    if (meta?.content) {
      return meta.content;
    }
    return document.querySelector('input[name="csrfmiddlewaretoken"]')?.value || "";
  };

  const showError = (message) => {
    if (window.gameDialog?.error) {
      return window.gameDialog.error(message, { title: "操作未完成" });
    }
    window.alert(message);
    return Promise.resolve();
  };

  const showSuccess = (message, title = "招降结果") => {
    if (window.gameDialog?.success) {
      return window.gameDialog.success(message, { title });
    }
    window.alert(message);
    return Promise.resolve();
  };

  const confirmAction = (message, title, okText = "确认", extraOptions = null) => {
    const options = extraOptions ? { title, okText, ...extraOptions } : { title, okText };
    if (window.gameConfirm) {
      return window.gameConfirm(message, options);
    }
    if (window.gameDialog?.confirm) {
      return window.gameDialog.confirm(message, options);
    }
    return Promise.resolve(window.confirm(message));
  };

  const clearElement = (element) => {
    if (!element) {
      return;
    }
    while (element.firstChild) {
      element.removeChild(element.firstChild);
    }
  };

  const flashElement = (element) => {
    if (!element?.classList) {
      return;
    }
    element.classList.remove("jail-flash-update");
    if (typeof window.requestAnimationFrame === "function") {
      window.requestAnimationFrame(() => {
        element.classList.add("jail-flash-update");
      });
    } else {
      element.classList.add("jail-flash-update");
    }
  };

  const setHidden = (element, isHidden) => {
    if (!element) {
      return;
    }
    element.hidden = Boolean(isHidden);
  };

  const updateMeter = (dossier, prefix, value) => {
    const numeric = Math.max(0, Math.min(100, Number(value) || 0));
    const valueEl = dossier.querySelector(`[data-jail-${prefix}-value]`);
    if (valueEl) {
      valueEl.textContent = String(numeric);
    }
    const trackEl = dossier.querySelector(`[data-jail-${prefix}-track]`);
    if (trackEl) {
      trackEl.setAttribute("aria-valuenow", String(numeric));
    }
    const fillEl = dossier.querySelector(`[data-jail-${prefix}-fill]`);
    if (fillEl) {
      fillEl.style.width = `${numeric}%`;
    }
  };

  const renderDialogueFeed = (dossier, history) => {
    const items = Array.isArray(history) ? history : [];
    const feed = dossier.querySelector("[data-jail-dialogue-feed]");
    const countEl = dossier.querySelector("[data-jail-dialogue-count]");
    const listEl = dossier.querySelector("[data-jail-dialogue-list]");
    if (feed && listEl) {
      clearElement(listEl);
      if (!items.length) {
        setHidden(feed, true);
        if (countEl) {
          countEl.textContent = "";
        }
      } else {
        setHidden(feed, false);
        if (countEl) {
          countEl.textContent = `近 ${items.length} 条记录`;
        }
        items.slice(0, 2).forEach((item, index) => {
          const entry = document.createElement("div");
          entry.className = index === 0 ? "jail-dialogue-entry jail-dialogue-entry--latest" : "jail-dialogue-entry";

          const head = document.createElement("div");
          head.className = "jail-dialogue-head";

          const badge = document.createElement("span");
          badge.className = `jail-dialogue-badge jail-dialogue-badge--${item.outcome || "neutral"}`;
          const methodLabel = String(item.method_label || "").trim();
          const outcomeLabel = String(item.outcome_label || "").trim();
          badge.textContent = [methodLabel, outcomeLabel].filter(Boolean).join(" · ") || "招降记录";

          const delta = document.createElement("span");
          delta.className = "jail-dialogue-delta";
          delta.textContent = core.formatDialogueDelta(item);

          head.appendChild(badge);
          head.appendChild(delta);

          const text = document.createElement("p");
          text.className = "jail-dialogue-text";
          text.textContent = String(item.text || "");

          entry.appendChild(head);
          entry.appendChild(text);
          listEl.appendChild(entry);
        });
        flashElement(feed);
      }
    }

    const historyData = dossier.querySelector("[data-jail-history-data]");
    if (historyData) {
      clearElement(historyData);
      items.forEach((item) => {
        const div = document.createElement("div");
        div.setAttribute("data-jail-history-item", "");
        div.textContent = core.formatHistoryItemText(item);
        historyData.appendChild(div);
      });
    }
  };

  const renderMilestoneSlot = (dossier, prisoner) => {
    const slot = dossier.querySelector("[data-jail-milestone-slot]");
    if (!slot) {
      return;
    }
    clearElement(slot);
    const milestone = prisoner?.pending_milestone;
    if (!milestone) {
      return;
    }

    const section = document.createElement("section");
    section.className = "jail-milestone";
    const headingId = `milestone-${prisoner.id}`;
    section.setAttribute("aria-labelledby", headingId);

    const titleRow = document.createElement("div");
    titleRow.className = "jail-section-title jail-section-title--event";

    const heading = document.createElement("h3");
    heading.id = headingId;
    heading.textContent = String(milestone.title || "");

    const tag = document.createElement("span");
    tag.textContent = `归心 ${milestone.threshold} · 策略抉择`;

    titleRow.appendChild(heading);
    titleRow.appendChild(tag);

    const prompt = document.createElement("p");
    prompt.textContent = String(milestone.prompt || "");

    const row = document.createElement("div");
    row.className = "jail-choice-row";
    const actionUrl = dossier.dataset.milestoneUrl || "";
    (Array.isArray(milestone.choices) ? milestone.choices : []).forEach((choice) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "tw-btn-secondary jail-milestone-choice";
      btn.dataset.jailAction = "milestone";
      btn.dataset.choice = String(choice.key || "");
      btn.dataset.actionUrl = actionUrl;

      const labelEl = document.createElement("strong");
      labelEl.textContent = String(choice.label || "");

      const hintEl = document.createElement("span");
      hintEl.className = "jail-choice-hint";
      hintEl.textContent = String(choice.hint || "");

      btn.appendChild(labelEl);
      btn.appendChild(hintEl);
      row.appendChild(btn);
    });

    section.appendChild(titleRow);
    section.appendChild(prompt);
    section.appendChild(row);
    slot.appendChild(section);
    flashElement(section);
  };

  const renderObservation = (dossier, prisoner) => {
    const clueCount = dossier.querySelector("[data-jail-clue-count]");
    if (clueCount) {
      clueCount.textContent = `线索 ${Number(prisoner?.revealed_level) || 0}/3`;
    }
    const body = dossier.querySelector("[data-jail-observation-body]");
    if (!body) {
      return;
    }
    clearElement(body);
    if (prisoner?.observed) {
      const clues = Array.isArray(prisoner.clues) ? prisoner.clues : [];
      if (clues.length) {
        const list = document.createElement("ol");
        list.className = "jail-clue-list";
        clues.forEach((clue) => {
          const li = document.createElement("li");
          li.textContent = String(clue?.text || "");
          list.appendChild(li);
        });
        body.appendChild(list);
      } else {
        const empty = document.createElement("p");
        empty.className = "jail-muted";
        empty.textContent = "暂未发现新的线索。";
        body.appendChild(empty);
      }
      flashElement(body);
    } else {
      const hint = document.createElement("p");
      hint.className = "jail-muted";
      hint.textContent = "先观察其言行，再决定采用何种手段。";
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "tw-btn-primary jail-observe-btn";
      btn.dataset.jailAction = "observe";
      btn.dataset.actionUrl = dossier.dataset.observeUrl || "";
      btn.textContent = "察言观色";
      body.appendChild(hint);
      body.appendChild(btn);
    }
  };

  const renderSpeakerSelect = (select, speakers, disabled) => {
    if (!select) {
      return;
    }
    const previousValue = select.value;
    clearElement(select);

    const placeholder = document.createElement("option");
    placeholder.value = "";
    placeholder.textContent = "请选择";
    select.appendChild(placeholder);

    let restored = false;
    (Array.isArray(speakers) ? speakers : []).forEach((speaker) => {
      const option = document.createElement("option");
      const value = String(speaker.id);
      option.value = value;
      option.dataset.speakerName = String(speaker.name || "");
      option.dataset.speakerArchetype = String(speaker.archetype_label || "");
      option.dataset.speakerAssessment = String(speaker.assessment || "");
      option.dataset.speakerUsedToday = speaker.used_today ? "1" : "0";
      option.disabled = !speaker.available;
      option.textContent = core.formatSpeakerOptionLabel(speaker);
      if (value === previousValue && speaker.available) {
        option.selected = true;
        restored = true;
      }
      select.appendChild(option);
    });
    if (!restored) {
      select.value = "";
    }
    select.disabled = Boolean(disabled);
  };

  const renderMethods = (dossier, prisoner) => {
    const canInteract = Boolean(prisoner?.can_interact);
    const methods = prisoner?.methods || {};
    const speakerOptions = prisoner?.speaker_options || {};

    ["kindness", "bribe", "reason", "might"].forEach((methodKey) => {
      const card = dossier.querySelector(`[data-method-card="${methodKey}"]`);
      const method = methods[methodKey];
      if (!card || !method) {
        return;
      }
      const noteEl = card.querySelector("[data-method-note]");
      if (noteEl) {
        noteEl.className = `jail-method-note jail-method-note--${method.note_status || "untested"}`;
        noteEl.textContent = String(method.note_label || "尚未试探");
      }
      const costEl = card.querySelector("[data-method-cost]");
      if (costEl) {
        costEl.textContent = String(method.cost_text || "");
      }
      const streakEl = card.querySelector("[data-method-streak]");
      if (streakEl) {
        if (method.diminishing_next) {
          streakEl.textContent = `连用 ${Number(method.streak) || 2} 次 · 再用递减`;
          setHidden(streakEl, false);
        } else {
          streakEl.textContent = "";
          setHidden(streakEl, true);
        }
      }
      const usedTodayEl = card.querySelector("[data-method-used-today]");
      if (usedTodayEl) {
        if (method.used_today) {
          usedTodayEl.textContent = "今日已用";
          setHidden(usedTodayEl, false);
        } else {
          usedTodayEl.textContent = "";
          setHidden(usedTodayEl, true);
        }
      }

      const methodDisabled = !canInteract || Boolean(method.used_today);
      const button = card.querySelector(`button[data-jail-action="interact"][data-method="${methodKey}"]`);
      if (button) {
        button.disabled = methodDisabled;
      }
      if (methodKey === "reason" || methodKey === "might") {
        const select = card.querySelector(`[data-speaker-select="${methodKey}"]`);
        renderSpeakerSelect(select, speakerOptions[methodKey], methodDisabled);
      }
    });
  };

  const renderRecruitment = (dossier, prisoner) => {
    const subtitle = dossier.querySelector("[data-jail-recruitment-subtitle]");
    if (subtitle) {
      subtitle.textContent = prisoner?.recruitment_attempted_today
        ? "按归附方式继承起步等级与属性择优 · 今日已尝试"
        : "按归附方式继承起步等级与属性择优";
    }
    const offers = prisoner?.recruitment_offers || {};
    const blocked = Boolean(prisoner?.pending_milestone) || Boolean(prisoner?.recruitment_attempted_today);
    ["standard", "negotiated", "heartfelt"].forEach((mode) => {
      const offer = offers[mode];
      const button = dossier.querySelector(`button[data-jail-action="recruit"][data-mode="${mode}"]`);
      if (!button || !offer) {
        return;
      }
      button.disabled = !offer.eligible || blocked;
      const confidenceEl = button.querySelector("[data-offer-confidence]");
      if (confidenceEl) {
        confidenceEl.className = `jail-confidence jail-confidence--${offer.confidence_tier || "low"}`;
        confidenceEl.textContent = String(offer.confidence_label || "");
      }
      const conditionEl = button.querySelector("[data-offer-condition]");
      if (conditionEl) {
        conditionEl.textContent = core.formatOfferCondition(offer);
      }
      const rewardEl = button.querySelector("[data-offer-reward]");
      if (rewardEl) {
        rewardEl.textContent = core.formatOfferReward(offer);
      }
    });
  };

  const syncUsedSpeakerAcrossDossiers = (speakerId, sourceDossier) => {
    if (!speakerId || typeof root.querySelectorAll !== "function") {
      return;
    }
    const targetValue = String(speakerId);
    root.querySelectorAll("[data-prisoner-id]").forEach((otherDossier) => {
      if (otherDossier === sourceDossier || typeof otherDossier.querySelectorAll !== "function") {
        return;
      }
      otherDossier.querySelectorAll("select[data-speaker-select]").forEach((select) => {
        Array.from(select.options || []).forEach((option) => {
          if (option.value !== targetValue) {
            return;
          }
          option.disabled = true;
          option.dataset.speakerUsedToday = "1";
          option.textContent = core.formatSpeakerOptionLabel({
            name: option.dataset.speakerName || option.textContent,
            archetype_label: option.dataset.speakerArchetype || "",
            assessment: option.dataset.speakerAssessment || "",
            used_today: true,
          });
          if (select.value === targetValue) {
            select.value = "";
          }
        });
      });
    });
  };

  const reenableHeaderControls = (dossier) => {
    const historyBtn = dossier.querySelector("button[data-jail-history-open]");
    if (historyBtn) {
      historyBtn.disabled = false;
    }
    const releaseBtn = dossier.querySelector('form[data-jail-release-form] button[type="submit"]');
    if (releaseBtn) {
      releaseBtn.disabled = false;
    }
    const executeBtn = dossier.querySelector('form[data-jail-execute-form] button[type="submit"]');
    if (executeBtn) {
      executeBtn.disabled = false;
    }
  };

  const updateDossierInPlace = (dossier, prisoner, payload) => {
    updateMeter(dossier, "heart", prisoner.heart);
    updateMeter(dossier, "affinity", prisoner.affinity);

    const remainingEl = dossier.querySelector("[data-jail-remaining-actions]");
    if (remainingEl) {
      remainingEl.textContent = `${Number(prisoner.remaining_actions) || 0} / ${Number(prisoner.daily_limit) || 0}`;
    }
    const methodsRemainingEl = dossier.querySelector("[data-jail-methods-remaining]");
    if (methodsRemainingEl) {
      methodsRemainingEl.textContent = `剩余 ${Number(prisoner.remaining_actions) || 0} 次`;
    }

    renderDialogueFeed(dossier, prisoner.history);
    renderMilestoneSlot(dossier, prisoner);
    renderObservation(dossier, prisoner);
    renderMethods(dossier, prisoner);
    renderRecruitment(dossier, prisoner);
    reenableHeaderControls(dossier);

    if (payload?.used_speaker_id) {
      syncUsedSpeakerAcrossDossiers(payload.used_speaker_id, dossier);
    }

    dossier.classList.remove("jail-action-pending");
    delete dossier.dataset.jailActionPending;
  };

  const removeRecruitedDossierInPlace = (dossier) => {
    if (typeof dossier.remove === "function") {
      dossier.remove();
    }
    const remainingCards =
      typeof root.querySelectorAll === "function" ? Array.from(root.querySelectorAll("[data-prisoner-id]")) : [];
    remainingCards.forEach((card, index) => {
      const slotEl = card.querySelector("[data-jail-slot-label]");
      if (slotEl) {
        slotEl.textContent = `牢位 ${index + 1}`;
      }
    });
    const countEl = root.querySelector?.("[data-jail-count]");
    if (countEl) {
      const capacity = root.dataset.jailCapacity || "0";
      countEl.textContent = `${remainingCards.length} / ${capacity}`;
    }
    const listEl = root.querySelector?.("[data-jail-prisoner-list]");
    const emptyEl = root.querySelector?.("[data-jail-empty-panel]");
    if (!remainingCards.length) {
      setHidden(listEl, true);
      setHidden(emptyEl, false);
    }
  };

  const canUpdateInPlace = (dossier, action, payload) => {
    if (dossier?.dataset?.jailDynamic !== "1" || typeof document.createElement !== "function") {
      return false;
    }
    if (action === "recruit" && payload?.recruited === true) {
      return true;
    }
    return Boolean(payload?.prisoner && typeof payload.prisoner === "object");
  };

  const confirmPrisonerForm = async (form, config) => {
    const scrollPosition = readScrollPosition();
    const dossier = form.closest("[data-prisoner-id]");
    const submitButton = form.querySelector('button[type="submit"]');
    if (form.dataset[config.pendingKey] === "1" || dossier?.dataset.jailActionPending === "1") {
      return;
    }
    form.dataset[config.pendingKey] = "1";
    if (dossier) {
      dossier.dataset.jailActionPending = "1";
    }

    let submitted = false;
    try {
      const prisonerName = form.dataset[config.nameKey] || "该俘虏";
      const accepted = await confirmAction(
        config.buildMessage(prisonerName),
        config.title,
        config.okText,
        config.extraOptions
      );
      if (!accepted) {
        return;
      }

      saveScrollPosition(scrollPosition);
      form.submit();
      submitted = true;
    } catch (error) {
      await showError(browserErrorMessage(error));
    } finally {
      if (!submitted) {
        delete form.dataset[config.pendingKey];
        if (dossier) {
          delete dossier.dataset.jailActionPending;
        }
        submitButton?.focus({ preventScroll: true });
      }
    }
  };

  const confirmRelease = (form) =>
    confirmPrisonerForm(form, {
      pendingKey: "releaseConfirmPending",
      nameKey: "releasePrisonerName",
      title: "确认释放",
      okText: "确认释放",
      extraOptions: { danger: true, cancelText: "暂不释放" },
      buildMessage: (prisonerName) => `确认释放「${prisonerName}」吗？释放后该门客将归还原属庄园，无法撤回。`,
    });

  const confirmExecute = (form) =>
    confirmPrisonerForm(form, {
      pendingKey: "executeConfirmPending",
      nameKey: "executePrisonerName",
      title: "确认处决",
      okText: "确认处决",
      extraOptions: { danger: true, cancelText: "暂不处决" },
      buildMessage: (prisonerName) => `确认处决「${prisonerName}」吗？处决后该门客将永久除名且不会返回原庄园，无法撤回。`,
    });

  const postJson = async (url, payload) => {
    const response = await fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: {
        "Content-Type": "application/json",
        "X-CSRFToken": csrfToken(),
      },
      body: JSON.stringify(payload || {}),
    });
    const data = await response.json().catch(() => null);
    if (!response.ok || !data?.success) {
      throw new Error(data?.error || "操作失败，请稍后重试");
    }
    return data;
  };

  const buildDialogCopy = (payload, speakerName) => {
    const result = payload?.result;
    const story = result?.text || payload?.text || payload?.message || "操作已完成";
    const summary = result
      ? core.formatDeltaSummary(result, speakerName)
      : core.formatRecruitmentSummary(payload);
    const title = result?.outcome === "event"
      ? "归心事件"
      : payload?.recruited === true
        ? "归附完成"
        : payload?.recruited === false
          ? "归附未成"
          : "招降结果";
    return { title, body: summary ? `${story}\n${summary}` : story };
  };

  const finishAndReload = async (payload, speakerName, scrollPosition) => {
    const { title, body } = buildDialogCopy(payload, speakerName);
    await showSuccess(body, title);
    saveScrollPosition(scrollPosition);
    window.location.reload();
  };

  const selectedSpeaker = (dossier, method) => {
    const select = dossier.querySelector(`[data-speaker-select="${method}"]`);
    const option = select?.selectedOptions?.[0];
    if (!select?.value || !option) {
      return null;
    }
    return {
      id: select.value,
      name: option.dataset.speakerName || option.textContent.trim(),
    };
  };

  const showHistory = async (button) => {
    const dossier = button.closest("[data-prisoner-id]");
    if (!dossier) {
      return;
    }
    const entries = Array.from(dossier.querySelectorAll("[data-jail-history-item]"), (item) => item.textContent || "");
    const message = core.formatHistoryEntries(entries);
    const title = `${button.dataset.prisonerName || "俘虏"} · 招降记录`;
    if (window.gameDialog?.alert) {
      await window.gameDialog.alert(message, { title });
      return;
    }
    window.alert(`${title}\n\n${message}`);
  };

  const setDossierPending = (dossier) => {
    const controls = Array.from(dossier.querySelectorAll("button"));
    const disabledStates = controls.map((control) => [control, control.disabled]);
    dossier.classList.add("jail-action-pending");
    controls.forEach((control) => {
      control.disabled = true;
    });
    return () => {
      dossier.classList.remove("jail-action-pending");
      disabledStates.forEach(([control, disabled]) => {
        control.disabled = disabled;
      });
    };
  };

  const runAction = async (button) => {
    const scrollPosition = readScrollPosition();
    const action = button.dataset.jailAction;
    const dossier = button.closest("[data-prisoner-id]");
    if (!action || !dossier || !button.dataset.actionUrl || dossier.dataset.jailActionPending === "1") {
      return;
    }
    dossier.dataset.jailActionPending = "1";

    let restoreControls = null;
    let completed = false;
    try {
      let payload = {};
      let speakerName = "";
      if (action === "interact") {
        const method = button.dataset.method || "";
        const speaker = method === "reason" || method === "might" ? selectedSpeaker(dossier, method) : null;
        if ((method === "reason" || method === "might") && !speaker) {
          await showError("请选择一名可用说客");
          return;
        }
        payload = core.buildInteractionPayload(method, speaker?.id || "");
        speakerName = speaker?.name || "";
      } else if (action === "milestone") {
        payload = { choice: button.dataset.choice || "" };
      } else if (action === "recruit") {
        payload = { mode: button.dataset.mode || "standard" };
        const accepted = await confirmAction(
          "无论成败都会消耗所示金条，并占用该俘虏今日的归附尝试。",
          "确认归附",
          "确认归附",
          { cancelText: "暂不归附" }
        );
        if (!accepted) {
          return;
        }
      }

      restoreControls = setDossierPending(dossier);
      const result = await postJson(button.dataset.actionUrl, payload);
      if (canUpdateInPlace(dossier, action, result)) {
        if (action === "recruit") {
          if (result.recruited === true) {
            const { title, body } = buildDialogCopy(result, speakerName);
            await showSuccess(body, title);
            removeRecruitedDossierInPlace(dossier);
          } else {
            updateDossierInPlace(dossier, result.prisoner, result);
            const { title, body } = buildDialogCopy(result, speakerName);
            await showSuccess(body, title);
          }
        } else {
          updateDossierInPlace(dossier, result.prisoner, result);
        }
        completed = true;
        return;
      }

      await finishAndReload(result, speakerName, scrollPosition);
      completed = true;
    } catch (error) {
      await showError(browserErrorMessage(error));
    } finally {
      if (!completed) {
        restoreControls?.();
        delete dossier.dataset.jailActionPending;
        button.focus({ preventScroll: true });
      }
    }
  };

  root.addEventListener("click", (event) => {
    const historyButton = event.target.closest("button[data-jail-history-open]");
    if (historyButton) {
      event.preventDefault();
      const dossier = historyButton.closest("[data-prisoner-id]");
      if (dossier?.dataset.jailActionPending === "1") {
        return;
      }
      void showHistory(historyButton);
      return;
    }

    const button = event.target.closest("button[data-jail-action]");
    if (!button || button.disabled) {
      return;
    }
    event.preventDefault();
    void runAction(button);
  });

  root.addEventListener("submit", (event) => {
    const releaseForm = event.target.closest("form[data-jail-release-form]");
    const executeForm = releaseForm ? null : event.target.closest("form[data-jail-execute-form]");
    const form = releaseForm || executeForm;
    if (!form) {
      saveScrollPosition(readScrollPosition());
      return;
    }
    event.preventDefault();
    const dossier = form.closest("[data-prisoner-id]");
    if (dossier?.dataset.jailActionPending === "1") {
      return;
    }
    if (executeForm) {
      void confirmExecute(executeForm);
      return;
    }
    void confirmRelease(releaseForm);
  });
})();
