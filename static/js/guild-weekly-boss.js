(function () {
    "use strict";

    const form = document.getElementById("weekly-boss-attack-form");
    if (!form) {
        return;
    }

    const maxGuests = parseInt(form.getAttribute("data-max-guests") || "5", 10);
    const guestCheckboxes = Array.from(form.querySelectorAll(".boss-guest-checkbox"));
    const troopRows = Array.from(form.querySelectorAll("[data-boss-troop-row]"));
    const troopInputs = Array.from(form.querySelectorAll(".boss-troop-input"));
    const guestSummary = document.getElementById("boss-guest-summary");
    const troopSummary = document.getElementById("boss-troop-summary");
    const errorEl = document.getElementById("boss-form-error");
    const autofillBtn = document.getElementById("boss-autofill-guests");
    const clearTroopsBtn = document.getElementById("boss-clear-troops");

    function getState() {
        let selectedCount = 0;
        let totalCapacity = 0;
        guestCheckboxes.forEach(function (cb) {
            if (cb.checked) {
                selectedCount += 1;
                totalCapacity += parseInt(cb.getAttribute("data-capacity") || "0", 10);
            }
        });
        let totalTroops = 0;
        troopInputs.forEach(function (inp) {
            const maxVal = parseInt(inp.getAttribute("max") || "0", 10) || 0;
            let val = parseInt(inp.value || "0", 10) || 0;
            if (val < 0) {
                val = 0;
                inp.value = "0";
            } else if (maxVal > 0 && val > maxVal) {
                val = maxVal;
                inp.value = String(maxVal);
            }
            totalTroops += val;
        });
        return {
            selectedCount: selectedCount,
            totalCapacity: totalCapacity,
            totalTroops: totalTroops,
        };
    }

    function isUnavailable(cb) {
        return cb.getAttribute("data-locked-today") === "1" || cb.getAttribute("data-unavailable") === "1";
    }

    function updateSummary() {
        const state = getState();

        guestCheckboxes.forEach(function (cb) {
            if (isUnavailable(cb)) {
                cb.disabled = true;
                return;
            }
            cb.disabled = !cb.checked && state.selectedCount >= maxGuests;
        });

        if (guestSummary) {
            guestSummary.textContent =
                "已选 " + state.selectedCount + " / " + maxGuests + " 名 · 带兵上限 " + state.totalCapacity;
        }

        const overCap = state.totalTroops > state.totalCapacity && state.totalTroops > 0;
        if (troopSummary) {
            troopSummary.textContent = overCap
                ? "已配置兵力：" + state.totalTroops + "（超出上限 " + state.totalCapacity + "）"
                : "已配置兵力：" + state.totalTroops + " / " + state.totalCapacity;
            troopSummary.classList.toggle("is-over", overCap);
        }

        if (errorEl) {
            if (overCap) {
                errorEl.textContent = "配置护院总数超出已选门客带兵上限（" + state.totalCapacity + "），请适当下调后再出刀。";
                errorEl.hidden = false;
            } else {
                errorEl.hidden = true;
                errorEl.textContent = "";
            }
        }
    }

    guestCheckboxes.forEach(function (cb) {
        cb.addEventListener("change", updateSummary);
    });
    troopInputs.forEach(function (inp) {
        inp.addEventListener("input", updateSummary);
    });

    troopRows.forEach(function (row) {
        const inp = row.querySelector(".boss-troop-input");
        const rowMax = parseInt(row.getAttribute("data-troop-max") || "0", 10) || 0;
        if (!inp) {
            return;
        }
        row.querySelectorAll("[data-boss-adjust]").forEach(function (btn) {
            btn.addEventListener("click", function () {
                const delta = parseInt(btn.getAttribute("data-boss-adjust") || "0", 10) || 0;
                const current = parseInt(inp.value || "0", 10) || 0;
                const next = Math.max(0, Math.min(rowMax, current + delta));
                inp.value = String(next);
                updateSummary();
            });
        });
        const fillBtn = row.querySelector("[data-boss-fill]");
        if (fillBtn) {
            fillBtn.addEventListener("click", function () {
                const state = getState();
                const current = parseInt(inp.value || "0", 10) || 0;
                const otherTroops = state.totalTroops - current;
                const remainingCap = Math.max(0, state.totalCapacity - otherTroops);
                inp.value = String(Math.min(rowMax, remainingCap));
                updateSummary();
            });
        }
    });

    if (clearTroopsBtn) {
        clearTroopsBtn.addEventListener("click", function () {
            troopInputs.forEach(function (inp) {
                inp.value = "0";
            });
            updateSummary();
        });
    }

    if (autofillBtn) {
        autofillBtn.addEventListener("click", function () {
            let count = 0;
            guestCheckboxes.forEach(function (cb) {
                if (isUnavailable(cb)) {
                    return;
                }
                if (count < maxGuests) {
                    cb.checked = true;
                    count += 1;
                } else {
                    cb.checked = false;
                }
            });
            updateSummary();
        });
    }

    form.addEventListener("submit", function (event) {
        const state = getState();
        if (state.selectedCount === 0) {
            event.preventDefault();
            if (errorEl) {
                errorEl.textContent = "请至少选择 1 名可出战的空闲门客。";
                errorEl.hidden = false;
            }
            return;
        }
        if (state.totalTroops > state.totalCapacity) {
            event.preventDefault();
            updateSummary();
        }
    });

    updateSummary();
})();
