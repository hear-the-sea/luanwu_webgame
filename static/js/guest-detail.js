const initGuestDetailPage = () => {
  const detailRoot = document.querySelector(".guest-detail");
  if (!detailRoot) {
    return;
  }
  if (detailRoot.dataset.pageInitialized === "1") {
    return;
  }
  detailRoot.dataset.pageInitialized = "1";

  const browserErrorMessage = (error, fallback) => {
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

  const showGuestDialogError = (message, title = "操作失败") => {
    if (window.gameDialog?.error) {
      window.gameDialog.error(message, { title });
    } else if (typeof window.gameAlert === "function") {
      window.gameAlert(message, { title });
    } else {
      alert(message);
    }
  };

  const attributeResponseFieldMap = {
    force: "force",
    intellect: "intellect",
    defense: "defense",
    agility: "agility",
    luck: "luck",
  };

  const parseNonNegativeInt = (value, fallback = null) => {
    const parsed = Number.parseInt(value, 10);
    if (!Number.isFinite(parsed) || parsed < 0) {
      return fallback;
    }
    return parsed;
  };

  const renderAttributeIconsHtml = (value) => {
    const numeric = parseNonNegativeInt(value, 0);
    if (!numeric) {
      return "";
    }
    const tiers = [["crown", 64], ["sun", 16], ["moon", 4], ["star", 1]];
    let remaining = numeric;
    const icons = [];
    tiers.forEach(([icon, divisor]) => {
      const count = Math.floor(remaining / divisor);
      remaining %= divisor;
      for (let i = 0; i < count; i += 1) {
        icons.push(`<span class="attr-icon attr-${icon}" aria-hidden="true"></span>`);
      }
    });
    return `<span class="attr-pack">${icons.join("")}</span>`;
  };

  const setAllocateButtonsBusy = (busy) => {
    const panel = document.getElementById("guest-attribute-panel");
    if (!panel) return;
    panel.dataset.busy = busy ? "1" : "0";
    const remaining = parseNonNegativeInt(panel.querySelector(".js-attribute-points")?.textContent, 0) || 0;
    panel.querySelectorAll(".js-allocate-points-form .add-btn").forEach((button) => {
      button.disabled = Boolean(busy) || remaining <= 0;
    });
  };

  const bindDismissForms = (root = document) => {
    root.querySelectorAll(".dismiss-form").forEach((form) => {
      if (form.dataset.confirmBound === "1") {
        return;
      }
      form.dataset.confirmBound = "1";
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        const name = form.getAttribute("data-guest-name") || "该门客";
        const confirmed = await window.gameDialog.danger(
          `${name} 将被永久辞退，已穿戴装备会自动归还仓库。确认继续吗？`,
          { title: "辞退门客", okText: "确认辞退", cancelText: "暂不辞退" }
        );
        if (confirmed) {
          form.submit();
        }
      });
    });
  };

  const bindRetreatForms = (root = document) => {
    root.querySelectorAll(".retreat-form").forEach((form) => {
      if (form.dataset.confirmBound === "1") return;
      form.dataset.confirmBound = "1";
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        const name =
          form.getAttribute("data-guest-name") ||
          form.closest("div")?.querySelector(".dismiss-form")?.getAttribute("data-guest-name") ||
          "该门客";
        const message = `确认将「${name}」移至逍遥山庄归闲吗？归闲期间工资照常结算，防守战败时仍有较低概率被俘。`;
        const confirmed = window.gameDialog?.confirm
          ? await window.gameDialog.confirm(message, { title: "门客归闲", okText: "确认归闲", cancelText: "暂不归闲" })
          : window.confirm(message);
        if (confirmed) form.submit();
      });
    });
  };

  const bindForgetSkillForms = (root = document) => {
    root.querySelectorAll(".forget-skill-form").forEach((form) => {
      if (form.dataset.confirmBound === "1") return;
      form.dataset.confirmBound = "1";
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        const skillName = form.getAttribute("data-skill-name") || "该技能";
        const message = `确定遗忘「${skillName}」吗？将永久遗忘该技能且不返还技能书。`;
        const confirmed = window.gameDialog?.danger
          ? await window.gameDialog.danger(message, { title: "遗忘技能", okText: "确认遗忘" })
          : window.confirm(message);
        if (confirmed) form.submit();
      });
    });
  };

  const replaceAttributePanel = (html) => {
    const currentPanel = document.getElementById("guest-attribute-panel");
    if (!currentPanel || !html) return;
    const wrapper = document.createElement("div");
    wrapper.innerHTML = html.trim();
    const nextPanel = wrapper.firstElementChild;
    if (!nextPanel) return;
    currentPanel.replaceWith(nextPanel);
    bindAllocateForms();
    bindDismissForms();
    bindRetreatForms();
    setAllocateButtonsBusy(false);
  };

  const updateAttributePanelFast = (data, form) => {
    const panel = document.getElementById("guest-attribute-panel");
    if (!panel || !data || typeof data !== "object") {
      return false;
    }
    const nextPoints = parseNonNegativeInt(data.attribute_points, null);
    if (nextPoints === null) {
      return false;
    }

    const pointsElem = panel.querySelector(".js-attribute-points");
    if (pointsElem) {
      pointsElem.textContent = String(nextPoints);
    }

    const attribute = form?.dataset?.attribute || form?.querySelector("input[name='attribute']")?.value || "";
    const payloadField = attributeResponseFieldMap[attribute];
    const nextAttrValue = parseNonNegativeInt(payloadField ? data[payloadField] : null, null);
    if (payloadField && nextAttrValue !== null) {
      const attrElem = panel.querySelector(`.js-attribute-icons[data-attribute="${attribute}"]`);
      if (attrElem) {
        attrElem.innerHTML = renderAttributeIconsHtml(nextAttrValue);
      }
      const tooltipTrigger = attrElem?.closest?.(".guest-attribute-tooltip-trigger");
      if (tooltipTrigger) {
        const label = tooltipTrigger.getAttribute("aria-label")?.split(" ")[0] || "";
        tooltipTrigger.setAttribute("aria-label", `${label} ${nextAttrValue}`.trim());
        tooltipTrigger.setAttribute("data-tooltip-text", `${label}：${nextAttrValue}`);
      }
    }

    setAllocateButtonsBusy(false);
    return true;
  };

  const bindAllocateForms = (root = document) => {
    root.querySelectorAll(".js-allocate-points-form").forEach((form) => {
      if (form.dataset.ajaxBound === "1") {
        return;
      }
      form.dataset.ajaxBound = "1";
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        if (form.dataset.submitting === "1") {
          return;
        }
        const panel = document.getElementById("guest-attribute-panel");
        if (panel?.dataset.busy === "1") {
          return;
        }
        form.dataset.submitting = "1";
        setAllocateButtonsBusy(true);
        const controller = new AbortController();
        const timeoutId = window.setTimeout(() => controller.abort(), 12000);
        try {
          const response = await fetch(form.action, {
            method: "POST",
            body: new FormData(form),
            credentials: "same-origin",
            signal: controller.signal,
            headers: {
              "X-Requested-With": "XMLHttpRequest",
              "Accept": "application/json"
            }
          });
          const data = await response.json().catch(() => ({}));
          if (!response.ok || !data.success) {
            throw new Error(data.message || data.error || "属性加点失败");
          }
          const updated = updateAttributePanelFast(data, form);
          if (!updated) {
            replaceAttributePanel(data.attribute_panel_html || "");
          }
          if (data.skill_book_modal_html) {
            const wrapper = document.createElement("div");
            wrapper.innerHTML = data.skill_book_modal_html;
            const nextBody = wrapper.querySelector("#skill-book-modal .tw-modal-body");
            const currentBody = document.querySelector("#skill-book-modal .tw-modal-body");
            if (nextBody && currentBody) {
              currentBody.replaceWith(nextBody);
            }
          }
        } catch (error) {
          const message =
            error?.name === "AbortError"
              ? "请求超时，请检查网络后重试"
              : browserErrorMessage(error, "请求失败，请重试");
          showGuestDialogError(message, "加点失败");
        } finally {
          window.clearTimeout(timeoutId);
          form.dataset.submitting = "0";
          setAllocateButtonsBusy(false);
        }
      });
    });
  };

  bindAllocateForms();
  bindDismissForms();
  bindRetreatForms();
  bindForgetSkillForms();

  if (typeof window.initItemTooltip === "function") {
    window.initItemTooltip({
      key: "guest_detail_attributes",
      cellSelector: ".guest-attribute-tooltip-trigger",
      tooltipSelector: ".guest-attribute-tooltip-bubble",
      ignoreSelector: ".js-allocate-points-form, .add-btn",
      contentAttribute: "data-tooltip-text",
      trackPointer: false,
    });

    window.initItemTooltip({
      key: "guest_detail_equipment",
      cellSelector: ".guest-equip-tooltip-trigger",
      tooltipSelector: ".guest-equip-tooltip-bubble",
      trackPointer: false,
    });
  }

  const skillModal = document.getElementById("skill-book-modal");
  const openSkillButtons = document.querySelectorAll(".open-skill-modal");
  const closeSkillButtons = document.querySelectorAll(".close-skill-modal");
  const toggleSkillModal = (show) => {
    if (!skillModal) return;
    skillModal.style.display = show ? "flex" : "none";
  };
  openSkillButtons.forEach((btn) => btn.addEventListener("click", () => toggleSkillModal(true)));
  closeSkillButtons.forEach((btn) => btn.addEventListener("click", () => toggleSkillModal(false)));
  skillModal?.addEventListener("click", (event) => {
    if (event.target === skillModal) {
      toggleSkillModal(false);
    }
  });

  const equipModal = document.getElementById("equip-modal");
  const equipSelect = equipModal?.querySelector("select[name='gear']");
  const equipSlotLabel = equipModal?.querySelector("[data-slot-label]");
  const equipForm = equipModal?.querySelector("form");
  const openEquipButtons = document.querySelectorAll(".equip-open");
  const equipSubmit = equipForm?.querySelector("button[type='submit']");
  const gearOptionsUrl = equipModal?.getAttribute("data-options-url");
  const guestId = equipModal?.getAttribute("data-guest-id");

  const loadEquipOptions = async (slot) => {
    if (!gearOptionsUrl) return { options: [], slot_label: "" };
    const url = new URL(gearOptionsUrl, window.location.origin);
    url.searchParams.set("slot", slot);
    if (guestId) {
      url.searchParams.set("guest", guestId);
    }
    const response = await fetch(url.toString(), { credentials: "same-origin" });
    if (!response.ok) {
      throw new Error("load_failed");
    }
    return response.json();
  };

  const renderEquipOptions = (payload) => {
    if (!equipSelect) return;
    const options = payload?.options || [];
    equipSelect.innerHTML = "";
    if (!options.length) {
      equipSelect.innerHTML = '<option value="">暂无可用装备</option>';
    } else {
      options.forEach((entry) => {
        const option = document.createElement("option");
        option.value = entry.id;
        const levelText = `LV${entry.required_level || 1}`;
        const missingText = entry.missing_levels ? `，还差${entry.missing_levels}级` : "";
        option.textContent = `[${entry.rarity_label}] ${entry.name}（×${entry.count}，${levelText}${missingText}）`;
        option.disabled = entry.can_equip === false;
        option.className = `rarity-text ${entry.rarity_class || ""}`.trim();
        if (entry.title) {
          option.title = entry.title;
        }
        equipSelect.appendChild(option);
      });
    }
    const hasOptions = options.some((entry) => entry.can_equip !== false);
    equipSelect.disabled = !hasOptions;
    if (equipSubmit) {
      equipSubmit.disabled = !hasOptions;
    }
    if (equipSlotLabel) {
      equipSlotLabel.textContent = payload?.slot_label || "";
    }
  };

  const openEquipModal = async (slot) => {
    if (!equipModal || !equipSelect || !equipForm) return;
    equipSelect.innerHTML = '<option value="">加载中...</option>';
    equipSelect.disabled = true;
    if (equipSubmit) {
      equipSubmit.disabled = true;
    }
    equipForm.querySelector("input[name='slot']").value = slot || "";
    equipModal.style.display = "flex";
    if (equipSlotLabel) {
      equipSlotLabel.textContent = slot || "";
    }
    try {
      const payload = await loadEquipOptions(slot);
      renderEquipOptions(payload);
    } catch (_error) {
      equipSelect.innerHTML = '<option value="">加载失败</option>';
      equipSelect.disabled = true;
      if (equipSubmit) {
        equipSubmit.disabled = true;
      }
    }
  };

  const closeEquipModal = () => {
    if (!equipModal) return;
    equipModal.style.display = "none";
  };

  openEquipButtons.forEach((btn) =>
    btn.addEventListener("click", () => {
      const slot = btn.getAttribute("data-slot");
      openEquipModal(slot);
    })
  );

  if (equipForm) {
    equipForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      const formData = new FormData(equipForm);
      const submitBtn = equipForm.querySelector("button[type='submit']");
      if (submitBtn) {
        submitBtn.disabled = true;
      }

      try {
        const response = await fetch(equipForm.action, {
          method: "POST",
          body: formData,
          headers: { "X-Requested-With": "XMLHttpRequest" }
        });
        const data = await response.json();
        if (data.success) {
          closeEquipModal();
          location.reload();
        } else {
          showGuestDialogError(browserErrorMessage(data?.message || data?.error, "装备失败，请稍后重试"), "装备失败");
        }
      } catch (_error) {
        showGuestDialogError("请求失败，请重试", "装备失败");
      } finally {
        if (submitBtn) {
          submitBtn.disabled = false;
        }
      }
    });
  }

  equipModal?.addEventListener("click", (event) => {
    if (event.target === equipModal) {
      closeEquipModal();
    }
  });
  equipModal?.querySelector(".close-equip-modal")?.addEventListener("click", closeEquipModal);
};

document.addEventListener("DOMContentLoaded", initGuestDetailPage);
document.addEventListener("partial-nav:loaded", initGuestDetailPage);
