(function () {
  let activeCleanup = null;

  function cleanupMapPage() {
    if (typeof activeCleanup === "function") {
      activeCleanup();
      activeCleanup = null;
    }
  }

  function initMapPage() {
    const page = document.getElementById("map-page");
    if (!page || page.dataset.mapPageBound === "1") {
      return;
    }
    page.dataset.mapPageBound = "1";

  const mapApiBase = page.dataset.mapApiBase || "";
  const mapBackfillApiUrl = page.dataset.mapBackfillApiUrl || "";
  const scoutApiUrl = page.dataset.scoutApiUrl || "";
  const raidConfigUrlPrefix = page.dataset.raidConfigUrlPrefix || "";
  const currentManorId = Number(page.dataset.currentManorId || "");

  const regionSelect = document.getElementById("region-select");
  const manorSearch = document.getElementById("manor-search");
  const searchBtn = document.getElementById("search-btn");
  const manorList = document.getElementById("manor-list");
  const pagination = document.getElementById("pagination");
  const prevPageBtn = document.getElementById("prev-page");
  const nextPageBtn = document.getElementById("next-page");
  const pageInfo = document.getElementById("page-info");
  const pageNumberInput = document.getElementById("page-number");
  const pageJumpBtn = document.getElementById("page-jump");

  if (
    !regionSelect ||
    !manorSearch ||
    !searchBtn ||
    !manorList ||
    !pagination ||
    !prevPageBtn ||
    !nextPageBtn ||
    !pageInfo ||
    !mapApiBase ||
    !scoutApiUrl
  ) {
    return;
  }

  let currentPage = 1;
  let currentRegion = regionSelect.value;
  let currentSearchQuery = manorSearch.value.trim();
  let totalPages = 1;
  let searchRequestId = 0;
  let searchController = null;
  const SEARCH_TIMEOUT_MS = 10000;

  function getCSRFToken() {
    const meta = document.querySelector('meta[name="csrf-token"]');
    const metaToken = meta ? meta.getAttribute("content") : "";
    if (metaToken && metaToken !== "NOTPROVIDED") {
      return metaToken;
    }

    const input = document.querySelector('input[name="csrfmiddlewaretoken"]');
    if (input && input.value) {
      return input.value;
    }

    const cookie = document.cookie
      .split("; ")
      .find((row) => row.startsWith("csrftoken="));
    return cookie ? decodeURIComponent(cookie.split("=")[1]) : "";
  }

  function setListHint(text, className) {
    manorList.replaceChildren();
    const hint = document.createElement("p");
    hint.className = className;
    hint.textContent = text;
    manorList.appendChild(hint);
  }

  function showToast(message, type) {
    const kind = type || "info";
    if (typeof window.showGameToast === "function") {
      window.showGameToast({ body: message, kind, duration: 4000 });
      return;
    }
    const container = document.getElementById("toast-container");
    if (!container) {
      if (window.gameDialog && typeof window.gameDialog.alert === "function") {
        window.gameDialog.alert(message, { title: kind === "error" ? "提示" : "操作提示" });
        return;
      }
      if (typeof window.gameAlert === "function") {
        window.gameAlert(message, { title: kind === "error" ? "提示" : "操作提示" });
        return;
      }
      window.alert(message);
      return;
    }

    const titles = {
      success: "操作成功",
      error: "操作失败",
      warning: "提示",
      info: "提示",
    };
    const toast = document.createElement("div");
    toast.className = `toast toast-${kind}`;
    toast.setAttribute("role", "status");
    toast.setAttribute("aria-live", "polite");

    const contentEl = document.createElement("div");
    contentEl.className = "toast-content";
    const titleEl = document.createElement("div");
    titleEl.className = "toast-title";
    titleEl.textContent = titles[kind] || "提示";
    const bodyEl = document.createElement("div");
    bodyEl.className = "toast-body";
    bodyEl.textContent = message;
    contentEl.appendChild(titleEl);
    contentEl.appendChild(bodyEl);

    const dismiss = () => {
      if (!toast.parentNode) return;
      toast.classList.add("toast-leaving");
      window.setTimeout(() => toast.remove(), 300);
    };

    const closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "toast-close";
    closeBtn.setAttribute("aria-label", "关闭通知");
    closeBtn.textContent = "×";
    closeBtn.addEventListener("click", dismiss);

    toast.appendChild(contentEl);
    toast.appendChild(closeBtn);
    container.appendChild(toast);

    window.setTimeout(dismiss, 4000);
  }

  async function confirmScoutStart() {
    if (typeof window.gameConfirm === "function") {
      return window.gameConfirm("确定要派出探子侦察该庄园吗？", { title: "派出侦察" });
    }
    return window.confirm("确定要派出探子侦察该庄园吗？");
  }

  async function startScout(targetId) {
    const confirmed = await confirmScoutStart();
    if (!confirmed) {
      return;
    }

    try {
      const response = await fetch(scoutApiUrl, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-CSRFToken": getCSRFToken(),
        },
        body: JSON.stringify({ target_id: Number.parseInt(targetId, 10) }),
      });
      const data = await response.json();
      if (data.success) {
        showToast(data.message, "success");
        window.setTimeout(() => window.location.reload(), 1500);
        return;
      }

      showToast(`侦察失败: ${data.error}`, "error");
    } catch (error) {
      console.error("Scout request failed:", error);
      showToast("请求失败，请稍后重试", "error");
    }
  }

  async function requestRegionBackfill(region) {
    if (!mapBackfillApiUrl || !region) {
      return;
    }

    try {
      const response = await fetch(mapBackfillApiUrl, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-CSRFToken": getCSRFToken(),
        },
        body: JSON.stringify({ region }),
      });
      if (!response.ok) {
        console.warn("Map backfill request was rejected:", response.status);
      }
    } catch (error) {
      console.error("Map backfill request failed:", error);
    }
  }

  function renderManorList(manors) {
    if (!Array.isArray(manors) || manors.length === 0) {
      setListHint("暂无庄园数据", "tw-empty-state");
      return;
    }

    manorList.replaceChildren();
    const fragment = document.createDocumentFragment();

    manors.forEach((manor) => {
      const manorId = Number(manor && manor.id);
      if (!Number.isFinite(manorId)) {
        return;
      }

      if (fragment.childNodes.length > 0) {
        const divider = document.createElement("div");
        divider.className = "tw-list-divider-line";
        divider.setAttribute("aria-hidden", "true");
        fragment.appendChild(divider);
      }

      const isSelf = manorId === currentManorId;
      const card = document.createElement("div");
      card.className = `tw-manor-card${isSelf ? " self" : ""}`;
      card.dataset.manorId = String(manorId);

      const info = document.createElement("div");
      info.className = "tw-manor-card-info";

      const nameRow = document.createElement("div");
      let prestigeClass = "";
      if (!isSelf && manor.prestige_color === "red") {
        prestigeClass = " map-target-prestige-higher";
      } else if (!isSelf && manor.prestige_color === "green") {
        prestigeClass = " map-target-prestige-lower";
      }
      nameRow.className = `tw-manor-name${prestigeClass}`;
      nameRow.appendChild(document.createTextNode(String(manor.name || "")));

      if (isSelf) {
        const selfBadge = document.createElement("span");
        selfBadge.className = "tw-self-badge";
        selfBadge.textContent = "我";
        nameRow.appendChild(selfBadge);
      }
      if (manor.is_protected) {
        const protectionBadge = document.createElement("span");
        protectionBadge.className = "tw-protection-badge";
        protectionBadge.textContent = "保护中";
        nameRow.appendChild(protectionBadge);
      }

      const locationRow = document.createElement("div");
      locationRow.className = "tw-manor-location";
      const regionDisplay = String(manor.region_display || "");
      const x = Number(manor.coordinate_x);
      const y = Number(manor.coordinate_y);
      let locationText = `${regionDisplay} (${Number.isFinite(x) ? x : "-"}, ${Number.isFinite(y) ? y : "-"})`;
      if (manor.distance !== undefined && manor.distance !== null && Number.isFinite(Number(manor.distance))) {
        locationText += ` | 距离: ${Number(manor.distance).toFixed(1)}`;
      }
      locationRow.textContent = locationText;

      info.appendChild(nameRow);
      info.appendChild(locationRow);

      const stats = document.createElement("div");
      stats.className = "tw-manor-card-stats";

      if (!isSelf) {
        const actions = document.createElement("div");
        actions.className = "tw-manor-card-actions";

        const scoutBtn = document.createElement("button");
        scoutBtn.type = "button";
        scoutBtn.className = "tw-btn-scout";
        scoutBtn.textContent = "侦察";
        scoutBtn.addEventListener("click", (event) => {
          event.stopPropagation();
          startScout(String(manorId));
        });

        const attackLink = document.createElement("a");
        attackLink.className = "tw-btn-attack";
        attackLink.textContent = "进攻";
        attackLink.href = `${raidConfigUrlPrefix}${manorId}/`;
        attackLink.addEventListener("click", (event) => {
          if (manor.can_attack !== false) {
            return;
          }

          event.preventDefault();
          showToast(manor.attack_reason || "当前无法发起攻击", "error");
        });

        actions.appendChild(scoutBtn);
        actions.appendChild(attackLink);
        stats.appendChild(actions);
      }

      card.appendChild(info);
      card.appendChild(stats);
      fragment.appendChild(card);
    });

    manorList.appendChild(fragment);
  }

  async function loadManors(pageNumber = 1) {
    const requestId = ++searchRequestId;
    if (searchController) searchController.abort();
    const controller = new AbortController();
    searchController = controller;
    let timedOut = false;
    let timeoutId;
    currentPage = pageNumber;
    setListHint("正在加载...", "tw-loading-hint");

    const requestedRegion = currentRegion;
    const requestedSearchQuery = currentSearchQuery;
    let url = `${mapApiBase}?type=region&region=${encodeURIComponent(requestedRegion)}&page=${pageNumber}`;
    if (requestedSearchQuery) {
      url = `${mapApiBase}?type=name&q=${encodeURIComponent(requestedSearchQuery)}`;
    }

    try {
      const timeout = new Promise((_, reject) => {
        timeoutId = window.setTimeout(() => {
          timedOut = true;
          controller.abort();
          reject(new Error("Map search timed out"));
        }, SEARCH_TIMEOUT_MS);
      });
      const result = (async () => {
        const response = await fetch(url, { signal: controller.signal });
        if (!response.ok) throw new Error(`Map search failed: ${response.status}`);
        return response.json();
      })();
      const data = await Promise.race([result, timeout]);
      if (requestId !== searchRequestId) return;
      if (!data.success) {
        setListHint("加载失败，请稍后重试", "tw-empty-state");
        return;
      }

      if (!requestedSearchQuery && pageNumber === 1) {
        void requestRegionBackfill(requestedRegion);
      }

      renderManorList(data.results);

      if (requestedSearchQuery) {
        pagination.style.display = "none";
        return;
      }

      if (data.has_more || pageNumber > 1) {
        pagination.style.display = "flex";
        totalPages = Math.ceil(data.total / data.page_size);
        prevPageBtn.disabled = pageNumber <= 1;
        nextPageBtn.disabled = !data.has_more;
        pageInfo.textContent = `第 ${pageNumber} / ${totalPages} 页`;
        if (pageNumberInput) {
          pageNumberInput.min = "1";
          pageNumberInput.max = String(totalPages);
          pageNumberInput.value = String(pageNumber);
        }
        return;
      }

      pagination.style.display = "none";
    } catch (error) {
      if (requestId !== searchRequestId) return;
      console.error("Load error:", error);
      setListHint(timedOut ? "搜索超时，请重试" : "加载失败，请稍后重试", "tw-empty-state");
    } finally {
      window.clearTimeout(timeoutId);
      if (requestId === searchRequestId) searchController = null;
    }
  }

  regionSelect.addEventListener("change", () => {
    currentRegion = regionSelect.value;
    currentSearchQuery = "";
    manorSearch.value = "";
    loadManors(1);
  });

  searchBtn.addEventListener("click", () => {
    currentSearchQuery = manorSearch.value.trim();
    loadManors(1);
  });

  manorSearch.addEventListener("keypress", (event) => {
    if (event.key !== "Enter") {
      return;
    }
    currentSearchQuery = manorSearch.value.trim();
    loadManors(1);
  });

  prevPageBtn.addEventListener("click", () => {
    if (currentPage > 1) {
      loadManors(currentPage - 1);
    }
  });
  nextPageBtn.addEventListener("click", () => loadManors(currentPage + 1));
  if (pageNumberInput && pageJumpBtn) {
    pageJumpBtn.addEventListener("click", () => {
      const requestedPage = Number(pageNumberInput.value);
      if (!Number.isInteger(requestedPage) || requestedPage < 1 || requestedPage > totalPages) {
        pageNumberInput.setCustomValidity(`请输入 1 到 ${totalPages} 之间的整数`);
        pageNumberInput.reportValidity();
        return;
      }

      pageNumberInput.setCustomValidity("");
      loadManors(requestedPage);
    });
    pageNumberInput.addEventListener("input", () => pageNumberInput.setCustomValidity(""));
    pageNumberInput.addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        pageJumpBtn.click();
      }
    });
  }

  activeCleanup = () => {
    searchRequestId += 1;
    if (searchController) {
      searchController.abort();
      searchController = null;
    }
  };

  loadManors(1);
  }

  initMapPage();
  if (typeof document.addEventListener === "function") {
    document.addEventListener("partial-nav:started", cleanupMapPage);
    document.addEventListener("partial-nav:loaded", initMapPage);
  }
})();
