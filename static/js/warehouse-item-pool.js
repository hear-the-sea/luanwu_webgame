(() => {
  let activeModal = null;
  let lastTrigger = null;
  let previousOverflow = "";

  const parseSafeNonNegativeInt = (rawValue) => {
    const parsed = Number.parseInt(String(rawValue ?? "0"), 10);
    if (!Number.isFinite(parsed) || parsed < 0) {
      return 0;
    }
    return parsed;
  };

  const close = () => {
    if (!activeModal) return;
    activeModal.style.display = "none";
    activeModal.setAttribute("aria-hidden", "true");
    document.body.style.overflow = previousOverflow;
    activeModal = null;
    lastTrigger?.focus();
    lastTrigger = null;
  };

  const getInputs = (modal) => [...modal.querySelectorAll(".js-item-pool-input")];

  const updateSummary = (modal) => {
    const form = modal.querySelector("form");
    const targetTotal = parseSafeNonNegativeInt(form?.dataset.targetTotal);
    const hasEnough = form?.dataset.hasEnough === "true";
    let selectedTotal = 0;

    getInputs(modal).forEach((input) => {
      const owned = parseSafeNonNegativeInt(input.dataset.owned);
      let val = parseSafeNonNegativeInt(input.value);
      if (val > owned) {
        val = owned;
        input.value = String(val);
      }
      selectedTotal += val;
    });

    const selectedEl = modal.querySelector("[data-item-pool-selected]");
    if (selectedEl) {
      selectedEl.textContent = String(selectedTotal);
    }

    const submitBtn = modal.querySelector(".js-item-pool-submit");
    if (submitBtn) {
      submitBtn.disabled = !hasEnough || targetTotal <= 0 || selectedTotal !== targetTotal;
    }
  };

  const clearSelection = (modal) => {
    getInputs(modal).forEach((input) => {
      input.value = "0";
    });
    updateSummary(modal);
  };

  const autoFillSelection = (modal) => {
    const form = modal.querySelector("form");
    let remaining = parseSafeNonNegativeInt(form?.dataset.targetTotal);
    const inputs = getInputs(modal);
    inputs.forEach((input) => {
      input.value = "0";
    });

    const prioritized = inputs
      .filter((input) => !input.disabled && parseSafeNonNegativeInt(input.dataset.owned) > 0)
      .map((input, index) => ({
        input,
        index,
        priority: parseSafeNonNegativeInt(input.dataset.autoPriority || "2"),
        owned: parseSafeNonNegativeInt(input.dataset.owned),
      }))
      .sort((a, b) => a.priority - b.priority || b.owned - a.owned || a.index - b.index);

    for (const entry of prioritized) {
      if (remaining <= 0) break;
      const take = Math.min(entry.owned, remaining);
      entry.input.value = String(take);
      remaining -= take;
    }
    updateSummary(modal);
  };

  const open = (trigger) => {
    const modal = document.getElementById(trigger.dataset.itemPoolModal);
    if (!modal) return;
    if (activeModal) close();
    const form = modal.querySelector("form");
    form?.reset();
    if (form?.dataset.hasEnough === "true") {
      autoFillSelection(modal);
    } else {
      clearSelection(modal);
    }
    lastTrigger = trigger;
    previousOverflow = document.body.style.overflow;
    activeModal = modal;
    modal.style.display = "flex";
    modal.setAttribute("aria-hidden", "false");
    document.body.style.overflow = "hidden";
    modal.querySelector(".js-close-item-pool-modal")?.focus();
  };

  const onKeydown = (event) => {
    if (event.key === "Escape") {
      event.preventDefault();
      close();
      return;
    }
    if (event.key !== "Tab" || !activeModal) return;
    const focusable = [...activeModal.querySelectorAll("button:not(:disabled), input:not(:disabled)")]
      .filter((element) => element.getClientRects().length > 0);
    if (focusable.length === 0) return;
    const first = focusable[0];
    const last = focusable.at(-1);
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  };

  const init = () => {
    if (activeModal && !activeModal.isConnected) close();
    document.querySelectorAll(".js-open-item-pool-modal").forEach((trigger) => {
      if (trigger.dataset.poolBound === "1") return;
      trigger.dataset.poolBound = "1";
      trigger.addEventListener("click", () => open(trigger));
    });
    document.querySelectorAll(".js-item-pool-modal").forEach((modal) => {
      if (modal.dataset.poolBound === "1") return;
      modal.dataset.poolBound = "1";
      modal.addEventListener("input", (event) => {
        if (event.target.closest(".js-item-pool-input")) {
          updateSummary(modal);
        }
      });
      modal.addEventListener("change", (event) => {
        if (event.target.closest(".js-item-pool-input")) {
          updateSummary(modal);
        }
      });
      modal.addEventListener("keydown", onKeydown);
      modal.addEventListener("click", (event) => {
        if (event.target === modal || event.target.closest(".js-close-item-pool-modal")) {
          close();
          return;
        }
        if (event.target.closest(".js-item-pool-autofill")) {
          autoFillSelection(modal);
          return;
        }
        if (event.target.closest(".js-item-pool-clear")) {
          clearSelection(modal);
        }
      });
    });
  };

  document.addEventListener("DOMContentLoaded", init);
  document.addEventListener("partial-nav:loaded", init);
})();
