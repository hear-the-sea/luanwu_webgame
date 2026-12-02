(() => {
  let activeDetailRequestController = null;

  document.addEventListener("partial-nav:started", () => {
    activeDetailRequestController?.abort();
    activeDetailRequestController = null;
  });

  const initGuildHeroPool = () => {
    const page = document.querySelector('[data-ghp-page="hero-pool"]');
    if (!page) {
      return;
    }

    const chips = Array.from(page.querySelectorAll(".ghp-chip"));
    const rows = Array.from(page.querySelectorAll(".ghp-roster-row"));
    const searchInput = page.querySelector(".ghp-search-input");
    const filterEmptyState = page.querySelector(".ghp-filter-empty");
    const slotTabs = Array.from(page.querySelectorAll("[data-ghp-slot-target]"));
    const slotCards = Array.from(page.querySelectorAll("[data-ghp-slot-card]"));
    const detailModal = document.querySelector("[data-ghp-guest-detail-modal]");
    const detailBody = document.getElementById("ghp-guest-detail-body");
    const detailTriggers = Array.from(page.querySelectorAll("[data-ghp-guest-detail-url]"));
    let detailRequestController = null;
    let detailRequestSerial = 0;

    if (!rows.length && !detailTriggers.length) {
      return;
    }

    const setDetailState = (message, { error = false } = {}) => {
      if (!detailBody) {
        return;
      }
      detailBody.innerHTML = `<div class="ghp-guest-detail-state${error ? " ghp-guest-detail-state--error" : ""}" role="${error ? "alert" : "status"}">${message}</div>`;
    };

    const initGuestDetailTooltips = () => {
      if (typeof window.initItemTooltip !== "function") {
        return;
      }
      window.initItemTooltip({
        key: "guild_hero_pool_guest_attributes",
        cellSelector: ".ghp-guest-detail .guest-attribute-tooltip-trigger",
        tooltipSelector: ".guest-attribute-tooltip-bubble",
        contentAttribute: "data-tooltip-text",
        trackPointer: false,
      });
      window.initItemTooltip({
        key: "guild_hero_pool_guest_equipment",
        cellSelector: ".ghp-guest-detail .guest-equip-tooltip-trigger",
        tooltipSelector: ".guest-equip-tooltip-bubble",
        trackPointer: false,
      });
    };

    const openGuestDetail = async (trigger) => {
      const detailUrl = trigger.dataset.ghpGuestDetailUrl || "";
      if (!detailModal || !detailBody || !detailUrl) {
        return;
      }

      detailRequestSerial += 1;
      const requestSerial = detailRequestSerial;
      detailRequestController?.abort();
      const requestController = new AbortController();
      detailRequestController = requestController;
      activeDetailRequestController = requestController;
      setDetailState("门客情报加载中…");

      const opened = typeof window.GuildModal?.open === "function"
        ? window.GuildModal.open(detailModal, trigger)
        : false;
      if (!opened) {
        detailModal.style.display = "flex";
        detailModal.setAttribute("aria-hidden", "false");
      }

      try {
        const response = await fetch(detailUrl, {
          credentials: "same-origin",
          headers: {
            Accept: "text/html",
            "X-Requested-With": "XMLHttpRequest",
          },
          signal: detailRequestController.signal,
        });
        if (requestSerial !== detailRequestSerial) {
          return;
        }
        if (response.redirected) {
          window.location.assign(response.url || detailUrl);
          return;
        }
        if (!response.ok) {
          throw new Error(`guest detail request failed: ${response.status}`);
        }
        const html = await response.text();
        if (requestSerial !== detailRequestSerial) {
          return;
        }
        if (/<!doctype|<html[\s>]/i.test(html)) {
          window.location.assign(response.url || detailUrl);
          return;
        }
        detailBody.innerHTML = html;
        initGuestDetailTooltips();
      } catch (error) {
        if (error?.name === "AbortError" || requestSerial !== detailRequestSerial) {
          return;
        }
        setDetailState("门客情报加载失败，请关闭弹窗后刷新门客池再试。", { error: true });
      } finally {
        if (activeDetailRequestController === requestController) {
          activeDetailRequestController = null;
        }
      }
    };

    const setActiveFilter = (nextFilter) => {
      chips.forEach((chip) => {
        chip.classList.toggle("is-active", chip.dataset.statusFilter === nextFilter);
      });
    };

    const applyFilters = () => {
      const activeFilter = page.querySelector(".ghp-chip.is-active")?.dataset.statusFilter || "all";
      const keyword = (searchInput?.value || "").trim().toLowerCase();
      let visibleCount = 0;

      rows.forEach((row) => {
        const statusKey = row.dataset.statusKey || "";
        const searchText = (row.dataset.searchText || "").toLowerCase();
        const matchesFilter = activeFilter === "all" || statusKey === activeFilter;
        const matchesKeyword = keyword === "" || searchText.includes(keyword);
        const isVisible = matchesFilter && matchesKeyword;

        row.hidden = !isVisible;
        if (isVisible) {
          visibleCount += 1;
        }
      });

      if (filterEmptyState) {
        filterEmptyState.hidden = visibleCount > 0;
      }
    };

    const setActiveSlot = (slotIndex) => {
      slotTabs.forEach((tab) => {
        const isActive = tab.dataset.ghpSlotTarget === slotIndex;
        tab.classList.toggle("is-active", isActive);
        tab.setAttribute("aria-pressed", isActive ? "true" : "false");
      });

      slotCards.forEach((card) => {
        card.hidden = card.dataset.ghpSlotCard !== slotIndex;
      });
    };

    chips.forEach((chip) => {
      if (chip.dataset.ghpBound === "1") {
        return;
      }
      chip.dataset.ghpBound = "1";
      chip.addEventListener("click", () => {
        setActiveFilter(chip.dataset.statusFilter || "all");
        applyFilters();
      });
    });

    if (searchInput && searchInput.dataset.ghpBound !== "1") {
      searchInput.dataset.ghpBound = "1";
      searchInput.addEventListener("input", applyFilters);
    }

    slotTabs.forEach((tab) => {
      if (tab.dataset.ghpBound === "1") {
        return;
      }
      tab.dataset.ghpBound = "1";
      tab.addEventListener("click", () => {
        setActiveSlot(tab.dataset.ghpSlotTarget || "1");
      });
    });

    detailTriggers.forEach((trigger) => {
      if (trigger.dataset.ghpBound === "1") {
        return;
      }
      trigger.dataset.ghpBound = "1";
      trigger.addEventListener("click", () => {
        void openGuestDetail(trigger);
      });
    });

    const joinableCount = Number.parseInt(page.dataset.filterCountJoinable || "", 10);
    if (Number.isFinite(joinableCount) && joinableCount <= 0) {
      setActiveFilter("all");
    }

    setActiveSlot(page.querySelector('[data-ghp-slot-target][aria-pressed="true"]')?.dataset.ghpSlotTarget || "1");
    applyFilters();
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initGuildHeroPool, { once: true });
  } else {
    initGuildHeroPool();
  }
  document.addEventListener("partial-nav:loaded", initGuildHeroPool);
})();
