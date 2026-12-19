(function () {
  function formatHoursMinutes(seconds) {
    const totalMinutes = Math.ceil(Math.max(0, seconds) / 60);
    const hours = Math.floor(totalMinutes / 60);
    const minutes = totalMinutes % 60;
    return `${hours}小时${minutes}分钟`;
  }

  function updateTotalCost(input) {
    const targetId = input.dataset.totalTarget || "";
    const totalSpan = targetId ? document.getElementById(targetId) : null;
    const unitCost = Number.parseInt(input.dataset.unitCost || "", 10);
    const quantity = Math.max(1, Number.parseInt(input.value || "", 10) || 1);
    const unitLabel = input.dataset.unitLabel || "";
    if (totalSpan) {
      const baseTotal = (Number.isFinite(unitCost) ? unitCost : 0) * quantity;
      const discountPercent = Number.parseInt(input.dataset.costDiscountPercent || "", 10) || 0;
      const remainingPercent = Math.max(0, 100 - discountPercent);
      const totalCost = baseTotal > 0 && discountPercent > 0
        ? Math.max(1, Math.floor((baseTotal * remainingPercent + 99) / 100))
        : baseTotal;
      totalSpan.textContent = `总计：${totalCost.toLocaleString()} ${unitLabel}`.trim();
    }

    const durationTargetId = input.dataset.durationTarget || "";
    const durationSpan = durationTargetId ? document.getElementById(durationTargetId) : null;
    const unitDuration = Number.parseInt(input.dataset.unitDuration || "", 10);
    if (durationSpan && Number.isFinite(unitDuration)) {
      const totalSeconds = unitDuration * quantity;
      durationSpan.textContent = input.dataset.durationFormat === "hm"
        ? formatHoursMinutes(totalSeconds)
        : `${totalSeconds.toLocaleString()} 秒`;
    }
  }

  function initProductionCostPreview() {
    document.querySelectorAll(".tw-quantity-input[data-total-target], .tw-quantity-input[data-duration-target]").forEach((input) => {
      if (input.dataset.previewBound === "1") return;
      input.dataset.previewBound = "1";
      input.addEventListener("input", () => updateTotalCost(input));
      input.addEventListener("change", () => updateTotalCost(input));
    });

    document.querySelectorAll("[data-quantity-max-target]").forEach((button) => {
      if (button.dataset.maxBound === "1") return;
      button.dataset.maxBound = "1";
      button.addEventListener("click", () => {
        const targetId = button.dataset.quantityMaxTarget || "";
        const input = targetId ? document.getElementById(targetId) : null;
        if (!input) return;
        const maxQty = Number.parseInt(button.dataset.maxQuantity || input.max || "0", 10);
        if (!Number.isFinite(maxQty) || maxQty <= 0) return;
        input.value = String(maxQty);
        updateTotalCost(input);
      });
    });
  }

  initProductionCostPreview();
  if (typeof document.addEventListener === "function") {
    document.addEventListener("partial-nav:loaded", initProductionCostPreview);
  }
})();
