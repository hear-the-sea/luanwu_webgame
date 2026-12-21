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
  const resourceNodesApiUrl = page.dataset.resourceNodesApiUrl || "";
  const resourceNodeDeployUrlPrefix = page.dataset.resourceNodeDeployUrlPrefix || "";
  const resourceNodeOccupationUrlPrefix = page.dataset.resourceNodeOccupationUrlPrefix || "";
  const resourceNodeRefreshUrl = page.dataset.resourceNodeRefreshUrl || "";
  const currentManorId = Number(page.dataset.currentManorId || "");
  const RESOURCE_NODES_REGION = "resource_nodes";

  const regionSelect = document.getElementById("region-select");
  const manorSearch = document.getElementById("manor-search");
  const manorSearchGroup = document.getElementById("manor-search-group");
  const resourceTierGroup = document.getElementById("resource-tier-group");
  const resourceStatusGroup = document.getElementById("resource-status-group");
  const resourceTierSelect = document.getElementById("resource-tier-select");
  const resourceStatusSelect = document.getElementById("resource-status-select");
  const resourceSummarySection = document.getElementById("resource-node-summary-section");
  const resourceSlotBadge = document.getElementById("resource-node-slot-badge");
  const resourceDailyBadge = document.getElementById("resource-node-daily-badge");
  const resourceRobberyBadge = document.getElementById("resource-node-robbery-badge");
  const resourceSummaryBody = document.getElementById("resource-node-summary-body");
  const deployModal = document.getElementById("resource-node-deploy-modal");
  const deployModalTitle = document.getElementById("resource-node-deploy-modal-title");
  const deployModalBody = document.getElementById("resource-node-deploy-modal-body");
  const deployModalClose = document.getElementById("resource-node-deploy-modal-close");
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
  let deployModalRequestId = 0;
  let deployModalController = null;
  let rnCountdownTimerId = null;
  let rnAutoRefreshInFlight = false;
  let isDisposed = false;
  let lastFocusedBeforeModal = null;
  let lockedScrollContainer = null;
  let savedContainerScrollTop = 0;
  const rnAutoRefreshBackoff = new Map();
  let isListLoading = false;
  const SEARCH_TIMEOUT_MS = 10000;
  const RN_AUTO_REFRESH_GRACE_MS = 1000;
  const RN_AUTO_REFRESH_BASE_DELAY_MS = 2000;
  const RN_AUTO_REFRESH_MAX_DELAY_MS = 30000;

  function isPageDisposed() {
    if (isDisposed) return true;
    if (typeof page.isConnected === "boolean") {
      return !page.isConnected;
    }
    return false;
  }

  function handleAuthRedirect(response) {
    if (response && response.redirected && response.url) {
      if (typeof window.location.assign === "function") {
        window.location.assign(response.url);
      } else {
        window.location.href = response.url;
      }
      return true;
    }
    return false;
  }

  function setPaginationBusy(busy) {
    isListLoading = Boolean(busy);
    if (busy) {
      prevPageBtn.disabled = true;
      nextPageBtn.disabled = true;
      if (pageJumpBtn) pageJumpBtn.disabled = true;
    } else if (pageJumpBtn) {
      pageJumpBtn.disabled = false;
    }
  }

  function syncRegionQueryParam(regionVal) {
    if (!window.history || typeof window.history.replaceState !== "function" || !window.location) {
      return;
    }
    try {
      const nextUrl = new URL(window.location.href);
      if (regionVal) {
        nextUrl.searchParams.set("region", regionVal);
      } else {
        nextUrl.searchParams.delete("region");
      }
      window.history.replaceState(null, "", `${nextUrl.pathname}${nextUrl.search}${nextUrl.hash}`);
    } catch (_err) {
      // Ignore non-standard location environments in tests
    }
  }

  function getCSRFToken() {
    return window.GameHttp ? window.GameHttp.getCSRFToken(document) : "";
  }

  function setListHint(text, className) {
    manorList.replaceChildren();
    const hint = document.createElement("p");
    hint.className = className;
    hint.textContent = text;
    manorList.appendChild(hint);
  }

  function safeErrorMessage(raw, fallback) {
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

      showToast(`侦察失败：${safeErrorMessage(data?.error, "请稍后重试")}`, "error");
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
        locationText += ` | 距离：${Number(manor.distance).toFixed(1)}`;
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
    setPaginationBusy(true);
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
        if (handleAuthRedirect(response)) return null;
        if (!response.ok) throw new Error(`Map search failed: ${response.status}`);
        return response.json();
      })();
      const data = await Promise.race([result, timeout]);
      if (isPageDisposed() || requestId !== searchRequestId || data === null) return;
      if (!data.success) {
        setListHint("加载失败，请稍后重试", "tw-empty-state");
        return;
      }

      if (!requestedSearchQuery) {
        const computedPages = Math.max(1, Math.ceil((Number(data.total) || 0) / Math.max(1, Number(data.page_size) || 1)));
        if (pageNumber > computedPages && Array.isArray(data.results) && data.results.length === 0) {
          totalPages = computedPages;
          void loadManors(computedPages);
          return;
        }
      }

      if (!requestedSearchQuery && pageNumber === 1) {
        void requestRegionBackfill(requestedRegion);
      }

      renderManorList(data.results);

      if (requestedSearchQuery) {
        pagination.style.display = "none";
        return;
      }

      totalPages = Math.max(1, Math.ceil((Number(data.total) || 0) / Math.max(1, Number(data.page_size) || 1)));
      if (data.has_more || pageNumber > 1) {
        pagination.style.display = "flex";
        prevPageBtn.disabled = pageNumber <= 1;
        nextPageBtn.disabled = !data.has_more || pageNumber >= totalPages;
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
      if (requestId === searchRequestId) {
        searchController = null;
        setPaginationBusy(false);
        prevPageBtn.disabled = currentPage <= 1;
        nextPageBtn.disabled = currentPage >= totalPages;
      }
    }
  }

  function isResourceNodeMode() {
    return currentRegion === RESOURCE_NODES_REGION;
  }

  function syncModeControls() {
    const resourceMode = isResourceNodeMode();
    if (manorSearchGroup) manorSearchGroup.hidden = resourceMode;
    if (resourceTierGroup) resourceTierGroup.hidden = !resourceMode;
    if (resourceStatusGroup) resourceStatusGroup.hidden = !resourceMode;
    if (resourceSummarySection) resourceSummarySection.hidden = !resourceMode;
    if (manorList && manorList.style) {
      manorList.style.gap = resourceMode ? "0.75rem" : "";
    }
  }

  function isDeployModalOpen() {
    return Boolean(
      deployModal
      && typeof deployModal.getAttribute === "function"
      && deployModal.getAttribute("aria-hidden") === "false"
    );
  }

  function lockBackgroundScroll() {
    if (lockedScrollContainer || typeof page.closest !== "function") {
      return;
    }
    const contentArea = page.closest(".content-area");
    if (!contentArea || !contentArea.classList || typeof contentArea.classList.add !== "function") {
      return;
    }
    savedContainerScrollTop = Number(contentArea.scrollTop) || 0;
    contentArea.classList.add("is-rn-deploy-modal-open");
    lockedScrollContainer = contentArea;
  }

  function unlockBackgroundScroll() {
    if (!lockedScrollContainer) {
      return;
    }
    const container = lockedScrollContainer;
    const prevScrollTop = savedContainerScrollTop;
    lockedScrollContainer = null;
    savedContainerScrollTop = 0;
    if (container.classList && typeof container.classList.remove === "function") {
      container.classList.remove("is-rn-deploy-modal-open");
    }
    if (typeof container.scrollTop === "number" && container.scrollTop !== prevScrollTop) {
      container.scrollTop = prevScrollTop;
    }
  }

  function closeDeployModal() {
    const wasOpen = isDeployModalOpen();
    deployModalRequestId += 1;
    if (deployModalController) {
      deployModalController.abort();
      deployModalController = null;
    }
    unlockBackgroundScroll();
    if (!deployModal) return;
    deployModal.style.display = "none";
    deployModal.setAttribute("aria-hidden", "true");
    if (deployModalBody) {
      deployModalBody.replaceChildren();
    }
    if (!isPageDisposed()) {
      if (wasOpen && isResourceNodeMode()) {
        updateResourceNodeCountdowns();
        startResourceNodeCountdownTicker();
      }
      if (
        wasOpen
        && lastFocusedBeforeModal
        && lastFocusedBeforeModal.isConnected !== false
        && typeof lastFocusedBeforeModal.focus === "function"
      ) {
        lastFocusedBeforeModal.focus();
      }
    }
    lastFocusedBeforeModal = null;
  }

  async function openDeployModal(node) {
    if (!deployModal || !deployModalBody || !resourceNodeDeployUrlPrefix) {
      window.location.href = `${resourceNodeDeployUrlPrefix}${node.id}/deploy/`;
      return;
    }
    const requestId = ++deployModalRequestId;
    if (deployModalController) deployModalController.abort();
    const controller = new AbortController();
    deployModalController = controller;

    if (!isDeployModalOpen() && document && document.activeElement) {
      lastFocusedBeforeModal = document.activeElement;
    }
    lockBackgroundScroll();
    stopResourceNodeCountdownTicker();

    if (deployModalTitle) {
      const actionVerb = node.is_reinforcement ? "增援资源点" : node.owner ? "抢夺资源点" : "占领资源点";
      deployModalTitle.textContent = `${actionVerb} · ${node.tier}级 ${node.name}`;
    }
    deployModalBody.replaceChildren();
    if (typeof deployModalBody.scrollTop === "number") {
      deployModalBody.scrollTop = 0;
    }
    const loadingHint = document.createElement("p");
    loadingHint.className = "tw-loading-hint";
    loadingHint.textContent = "正在加载出征阵容与目标情报...";
    deployModalBody.appendChild(loadingHint);
    deployModal.style.display = "flex";
    deployModal.setAttribute("aria-hidden", "false");

    const modalUrl = `${resourceNodeDeployUrlPrefix}${node.id}/deploy/?modal=1`;
    try {
      const response = await fetch(modalUrl, {
        signal: controller.signal,
        headers: { "X-Requested-With": "XMLHttpRequest" },
      });
      if (requestId !== deployModalRequestId) return;
      if (handleAuthRedirect(response)) {
        closeDeployModal();
        return;
      }
      const contentType = response.headers ? (response.headers.get("Content-Type") || "") : "";
      if (!response.ok) {
        if (contentType.includes("application/json")) {
          const payload = await response.json().catch(() => ({}));
          if (requestId !== deployModalRequestId || isPageDisposed()) return;
          closeDeployModal();
          showToast(safeErrorMessage(payload?.error, "当前无法出征该资源点"), "error");
          loadActiveView(currentPage);
          return;
        }
        throw new Error(`Deploy modal failed: ${response.status}`);
      }
      if (contentType && !contentType.includes("text/html")) {
        throw new Error(`Unexpected deploy modal content type: ${contentType}`);
      }
      const html = await response.text();
      if (requestId !== deployModalRequestId) return;
      const probe = document.createElement("div");
      probe.innerHTML = html;
      if (!probe.querySelector("[data-rn-deploy-root]")) {
        throw new Error("Invalid deploy modal HTML fragment");
      }
      deployModalBody.replaceChildren(...Array.from(probe.childNodes));
      if (typeof deployModalBody.scrollTop === "number") {
        deployModalBody.scrollTop = 0;
      }
      if (window.ResourceNodeDeploy && typeof window.ResourceNodeDeploy.initResourceNodeDeployPage === "function") {
        window.ResourceNodeDeploy.initResourceNodeDeployPage(deployModalBody, window, {
          onCancel: () => {
            if (requestId === deployModalRequestId) {
              closeDeployModal();
            }
          },
          onSuccess: () => {
            if (requestId === deployModalRequestId) {
              closeDeployModal();
            }
            loadActiveView(currentPage);
          },
        });
      }
    } catch (error) {
      if (requestId !== deployModalRequestId) return;
      console.error("Open resource node deploy modal failed:", error);
      closeDeployModal();
      showToast("加载出征弹窗失败，请稍后重试", "error");
    } finally {
      if (requestId === deployModalRequestId) {
        deployModalController = null;
      }
    }
  }

  function handleModalKeydown(event) {
    if (event.key === "Escape" && deployModal && deployModal.style.display !== "none") {
      closeDeployModal();
    }
  }

  if (deployModalClose) {
    deployModalClose.addEventListener("click", closeDeployModal);
  }
  if (deployModal) {
    deployModal.addEventListener("click", (event) => {
      if (event.target === deployModal) {
        closeDeployModal();
      }
    });
  }
  if (typeof document.addEventListener === "function") {
    document.addEventListener("keydown", handleModalKeydown);
  }

  function createAssetChip(label, amount, modifierClass) {
    const chip = document.createElement("span");
    chip.className = modifierClass ? `tw-rn-asset-chip ${modifierClass}` : "tw-rn-asset-chip";
    chip.appendChild(document.createTextNode(label));
    if (amount !== null && amount !== undefined && amount !== "") {
      const strong = document.createElement("strong");
      strong.textContent = typeof amount === "number" ? `×${amount.toLocaleString("zh-CN")}` : String(amount);
      chip.appendChild(strong);
    }
    return chip;
  }

  function createPoolMeter(percentValue) {
    const pct = Math.max(0, Math.min(100, Number(percentValue ?? 100)));
    const meter = document.createElement("div");
    meter.className = "tw-rn-pool-meter";
    const bar = document.createElement("span");
    bar.className = "tw-rn-pool-bar";
    const fill = document.createElement("span");
    fill.className = "tw-rn-pool-fill";
    fill.style.width = `${pct}%`;
    bar.appendChild(fill);
    const label = document.createElement("span");
    label.className = "tw-rn-pool-pct";
    label.textContent = `矿池 ${pct.toFixed(1)}%`;
    meter.appendChild(bar);
    meter.appendChild(label);
    return meter;
  }

  async function confirmDialog(message, title, extraOptions = {}) {
    if (typeof window.gameConfirm === "function") {
      return window.gameConfirm(message, { title: title || "确认操作", ...extraOptions });
    }
    return window.confirm(message);
  }

  function formatDurationShort(totalSeconds) {
    const sec = Math.max(0, Math.floor(Number(totalSeconds) || 0));
    const hours = Math.floor(sec / 3600);
    const mins = Math.floor((sec % 3600) / 60);
    const remSec = sec % 60;
    if (hours > 0) return `${hours}小时${mins}分`;
    if (mins > 0) return `${mins}分${remSec}秒`;
    return `${remSec}秒`;
  }

  function formatRemainingUntil(isoString) {
    if (!isoString) return "";
    const targetMs = Date.parse(isoString);
    if (!Number.isFinite(targetMs)) return "";
    return formatDurationShort((targetMs - Date.now()) / 1000);
  }

  function stopResourceNodeCountdownTicker() {
    if (rnCountdownTimerId !== null) {
      window.clearInterval(rnCountdownTimerId);
      rnCountdownTimerId = null;
    }
  }

  async function triggerSilentResourceNodeRefresh(dueKey) {
    if (isPageDisposed() || rnAutoRefreshInFlight || !isResourceNodeMode()) return;
    if (isDeployModalOpen()) return;
    const nowMs = Date.now();
    if (dueKey) {
      const existing = rnAutoRefreshBackoff.get(dueKey);
      if (existing && nowMs < existing.nextAllowedAt) return;
      const attempts = (existing ? existing.attempts : 0) + 1;
      const delayMs = Math.min(
        RN_AUTO_REFRESH_BASE_DELAY_MS * (2 ** (attempts - 1)),
        RN_AUTO_REFRESH_MAX_DELAY_MS,
      );
      rnAutoRefreshBackoff.set(dueKey, { attempts, nextAllowedAt: nowMs + delayMs });
    }
    rnAutoRefreshInFlight = true;
    try {
      if (resourceNodeRefreshUrl) {
        const resp = await fetch(resourceNodeRefreshUrl, {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-CSRFToken": getCSRFToken(),
          },
          body: "{}",
        });
        if (isPageDisposed()) return;
        if (handleAuthRedirect(resp)) return;
      }
      if (isPageDisposed() || !isResourceNodeMode()) return;
      await loadActiveView(currentPage);
    } catch (_err) {
      // Quietly retry after exponential backoff or next explicit action
    } finally {
      rnAutoRefreshInFlight = false;
    }
  }

  function updateResourceNodeCountdowns() {
    if (isPageDisposed() || !isResourceNodeMode() || isDeployModalOpen() || typeof page.querySelectorAll !== "function") {
      stopResourceNodeCountdownTicker();
      return;
    }
    const els = Array.from(page.querySelectorAll("[data-rn-countdown-iso]"));
    if (els.length === 0) {
      rnAutoRefreshBackoff.clear();
      stopResourceNodeCountdownTicker();
      return;
    }
    const nowMs = Date.now();
    const activeKeys = new Set();
    let expiredKey = "";
    els.forEach((el) => {
      const iso = el.dataset.rnCountdownIso || "";
      const targetMs = Date.parse(iso);
      if (!Number.isFinite(targetMs)) return;
      activeKeys.add(iso);
      const prefix = el.dataset.rnCountdownPrefix || "";
      const suffix = el.dataset.rnCountdownSuffix || "";
      const diffMs = targetMs - nowMs;
      const remSec = Math.max(0, Math.ceil(diffMs / 1000));
      el.textContent = `${prefix}${formatDurationShort(remSec)}${suffix}`;
      if (
        diffMs <= -RN_AUTO_REFRESH_GRACE_MS &&
        el.dataset.rnCountdownAutorefresh === "1" &&
        !expiredKey
      ) {
        const backoff = rnAutoRefreshBackoff.get(iso);
        if (!backoff || nowMs >= backoff.nextAllowedAt) {
          expiredKey = iso;
        }
      }
    });
    for (const key of rnAutoRefreshBackoff.keys()) {
      if (!activeKeys.has(key)) {
        rnAutoRefreshBackoff.delete(key);
      }
    }
    if (expiredKey) {
      void triggerSilentResourceNodeRefresh(expiredKey);
    }
  }

  function startResourceNodeCountdownTicker() {
    if (isPageDisposed() || isDeployModalOpen() || typeof page.querySelectorAll !== "function") {
      stopResourceNodeCountdownTicker();
      return;
    }
    const hasCountdowns = page.querySelectorAll("[data-rn-countdown-iso]").length > 0;
    if (!hasCountdowns) {
      stopResourceNodeCountdownTicker();
      return;
    }
    if (rnCountdownTimerId === null) {
      rnCountdownTimerId = window.setInterval(updateResourceNodeCountdowns, 1000);
    }
  }

  async function postOccupationAction(url, bodyPayload, triggerBtn) {
    if (isPageDisposed()) return;
    if (triggerBtn) {
      if (triggerBtn.disabled) return;
      triggerBtn.disabled = true;
    }
    try {
      const response = await fetch(url, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-CSRFToken": getCSRFToken(),
        },
        body: JSON.stringify(bodyPayload || {}),
      });
      if (isPageDisposed()) return;
      if (handleAuthRedirect(response)) return;
      const data = await response.json().catch(() => ({}));
      if (isPageDisposed()) return;
      if (response.ok && data.success) {
        showToast(data.message || "操作成功", "success");
        loadActiveView(currentPage);
        return;
      }
      showToast(safeErrorMessage(data?.error, "操作失败，请稍后重试"), "error");
      if (response.status === 400 || response.status === 409) {
        loadActiveView(currentPage);
      }
    } catch (error) {
      if (isPageDisposed()) return;
      console.error("Resource node action failed:", error);
      showToast("请求失败，请稍后重试", "error");
    } finally {
      if (triggerBtn && triggerBtn.isConnected) {
        triggerBtn.disabled = false;
      }
    }
  }

  function renderResourceNodeSummary(summary) {
    if (!resourceSummarySection || !resourceSummaryBody) {
      return;
    }
    const safeSummary = summary || {};
    const usedHours = ((Number(safeSummary.daily_occupied_seconds) || 0) / 3600).toFixed(1);
    const limitHours = ((Number(safeSummary.daily_full_rate_seconds) || 43200) / 3600).toFixed(0);
    if (resourceSlotBadge) {
      resourceSlotBadge.textContent = `占用 ${safeSummary.slot_used || 0} / ${safeSummary.slot_limit || 1}`;
    }
    if (resourceDailyBadge) {
      resourceDailyBadge.textContent = `全额 ${usedHours} / ${limitHours}小时`;
    }
    if (resourceRobberyBadge) {
      resourceRobberyBadge.textContent = `掠夺 ${safeSummary.daily_robbery_count ?? 0} / ${safeSummary.daily_robbery_limit ?? 3} 次`;
    }
    if (
      typeof safeSummary.active_expedition_count === "number"
      && typeof safeSummary.max_expeditions === "number"
      && safeSummary.max_expeditions > 0
      && typeof page.querySelector === "function"
    ) {
      const usageEl = page.querySelector("[data-personal-expedition-usage]");
      if (usageEl) {
        usageEl.textContent = `${safeSummary.active_expedition_count} / ${safeSummary.max_expeditions}`;
      }
      const limitAlertEl = page.querySelector("[data-expedition-limit-alert]");
      if (limitAlertEl) {
        limitAlertEl.hidden = !safeSummary.expedition_limit_reached;
        const alertTitleEl =
          typeof limitAlertEl.querySelector === "function"
            ? limitAlertEl.querySelector("[data-expedition-limit-alert-title]")
            : null;
        if (alertTitleEl) {
          alertTitleEl.textContent = `出征部队已达上限（${safeSummary.active_expedition_count} / ${safeSummary.max_expeditions}）`;
        }
      }
    }

    resourceSummaryBody.replaceChildren();
    const occupations = Array.isArray(safeSummary.occupations) ? safeSummary.occupations : [];
    if (occupations.length === 0) {
      const empty = document.createElement("p");
      empty.className = "tw-rn-empty-summary";
      empty.textContent = "当前尚未占领野外资源点，点击下方任意资源点的「占领」或「抢夺」即可弹窗派兵出征。";
      resourceSummaryBody.appendChild(empty);
      return;
    }

    occupations.forEach((occ) => {
      const card = document.createElement("div");
      card.className = `tw-rn-occ-card is-tier-${occ.node_tier || 1}`;

      const main = document.createElement("div");
      main.className = "tw-rn-node-main";

      const header = document.createElement("div");
      header.className = "tw-rn-node-header";

      const titleWrap = document.createElement("div");
      titleWrap.className = "tw-rn-node-title-wrap";

      const tierBadge = document.createElement("span");
      tierBadge.className = `tw-rn-tier-badge tw-rn-tier-${occ.node_tier || 1}`;
      tierBadge.textContent = `${occ.node_tier}级`;
      titleWrap.appendChild(tierBadge);

      const title = document.createElement("strong");
      title.className = "tw-rn-node-title";
      title.textContent = occ.node_name;
      titleWrap.appendChild(title);

      const statusBadge = document.createElement("span");
      statusBadge.className = "tw-rn-status-badge is-self";
      statusBadge.textContent = occ.status_display;
      titleWrap.appendChild(statusBadge);

      if (occ.has_hermit) {
        const badge = document.createElement("span");
        badge.className = "tw-rn-hermit-badge";
        badge.textContent = "隐士现踪";
        titleWrap.appendChild(badge);
      }
      if (occ.incoming_count > 0) {
        const atkRem = formatRemainingUntil(occ.earliest_incoming_at);
        const alertBadge = document.createElement("span");
        alertBadge.className = "tw-rn-alert-badge";
        if (occ.earliest_incoming_at && atkRem) {
          alertBadge.dataset.rnCountdownIso = occ.earliest_incoming_at;
          alertBadge.dataset.rnCountdownPrefix = `${occ.incoming_count}支敌军来袭 · `;
          alertBadge.dataset.rnCountdownAutorefresh = "1";
          alertBadge.textContent = `${occ.incoming_count}支敌军来袭 · ${atkRem}`;
        } else {
          alertBadge.textContent = `${occ.incoming_count}支敌军来袭`;
        }
        titleWrap.appendChild(alertBadge);
      }

      header.appendChild(titleWrap);
      main.appendChild(header);

      const poolRow = document.createElement("div");
      poolRow.className = "tw-rn-pool-row";
      if (occ.status === "occupying" || occ.status === "marching") {
        poolRow.appendChild(createPoolMeter(occ.node_remaining_percent));
      }
      const metaList = document.createElement("div");
      metaList.className = "tw-rn-asset-list";
      if (!occ.is_reinforcement) {
        metaList.appendChild(createAssetChip(`效率 ${occ.multiplier_percent}%`, ""));
      }
      metaList.appendChild(createAssetChip(`${occ.guest_count} 名门客 / ${occ.troop_count} 名护院`, ""));
      if (occ.status === "occupying" && occ.in_flight_guest_count > 0) {
        metaList.appendChild(createAssetChip(`在途增援 +${occ.in_flight_guest_count} 名门客`, "", "is-bonus"));
      }
      if (occ.next_state_at) {
        const rem = formatRemainingUntil(occ.next_state_at);
        if (rem) {
          const label = occ.status === "occupying" ? "预计采空" : occ.status === "marching" ? "预计抵达" : "预计归队";
          const etaChip = createAssetChip(`${label} ${rem}`, "", "is-bonus");
          etaChip.dataset.rnCountdownIso = occ.next_state_at;
          etaChip.dataset.rnCountdownPrefix = `${label} `;
          etaChip.dataset.rnCountdownAutorefresh = "1";
          metaList.appendChild(etaChip);
        }
      }
      poolRow.appendChild(metaList);
      main.appendChild(poolRow);

      if (Array.isArray(occ.estimated_yield) && occ.estimated_yield.length > 0) {
        const yieldRow = document.createElement("div");
        yieldRow.className = "tw-rn-asset-list";
        const yieldLabel = document.createElement("span");
        yieldLabel.className = "tw-rn-node-coords";
        yieldLabel.textContent = "当前累计：";
        yieldRow.appendChild(yieldLabel);
        occ.estimated_yield.forEach((item) => {
          yieldRow.appendChild(createAssetChip(item.label, item.amount));
        });
        main.appendChild(yieldRow);
      }

      const actions = document.createElement("div");
      actions.className = "tw-rn-occ-actions";

      if (occ.can_reinforce && resourceNodeDeployUrlPrefix) {
        const reinforceBtn = document.createElement("button");
        reinforceBtn.type = "button";
        reinforceBtn.className = "tw-btn-primary";
        reinforceBtn.textContent = occ.remaining_squad_slots > 0 ? `增援 (+${occ.remaining_squad_slots})` : "增援";
        reinforceBtn.addEventListener("click", () => {
          void openDeployModal({
            id: occ.node_id,
            tier: occ.node_tier,
            name: occ.node_name,
            owner: { is_self: true },
            is_reinforcement: true,
          });
        });
        actions.appendChild(reinforceBtn);
      } else if (
        occ.status === "occupying"
        && Number(occ.remaining_squad_slots) > 0
        && safeSummary.expedition_limit_reached
      ) {
        const fullBtn = document.createElement("button");
        fullBtn.type = "button";
        fullBtn.className = "tw-btn-secondary";
        fullBtn.disabled = true;
        fullBtn.textContent = "出征已满";
        fullBtn.title = `同时最多进行 ${safeSummary.max_expeditions || 5} 次出征，请等待现有部队归队后再增援`;
        actions.appendChild(fullBtn);
      }

      if (occ.can_retreat && resourceNodeOccupationUrlPrefix) {
        const retreatBtn = document.createElement("button");
        retreatBtn.type = "button";
        retreatBtn.className = "tw-btn-secondary";
        retreatBtn.textContent = "撤退";
        retreatBtn.addEventListener("click", async () => {
          const ok = await confirmDialog(
            "确定要中途撤退吗？部队将按已行军时间折返。",
            "确认撤退",
            { okText: "确认撤退", cancelText: "暂不撤退" },
          );
          if (!ok) return;
          const url = `${resourceNodeOccupationUrlPrefix}${occ.id}/retreat/`;
          void postOccupationAction(url, {}, retreatBtn);
        });
        actions.appendChild(retreatBtn);
      }

      if (occ.can_recall && resourceNodeOccupationUrlPrefix) {
        const recallBtn = document.createElement("button");
        recallBtn.type = "button";
        recallBtn.className = occ.requires_flee_confirm ? "tw-btn-attack" : "tw-btn-secondary";
        recallBtn.textContent = occ.requires_flee_confirm ? "弃点撤军" : "召回部队";
        recallBtn.addEventListener("click", async () => {
          const parsedKeepPct = Number(occ.early_recall_keep_percent);
          const keepPct = Number.isFinite(parsedKeepPct) ? parsedKeepPct : 80;
          const lossPct = 100 - keepPct;
          const parsedRobberyPct = Number(occ.robbery_percent);
          const robberyPct = Number.isFinite(parsedRobberyPct) ? parsedRobberyPct : 70;
          const reinfNote = Number(occ.in_flight_guest_count) > 0 ? "\n（同时在途的增援部队也将自动零损折返）" : "";
          const promptText = occ.requires_flee_confirm
            ? `当前有敌军正在赶来抢夺！弃点撤军将遗落 ${robberyPct}% 未归队收益在点位上，确定弃点吗？${reinfNote}`
            : `确定要提前召回驻守部队吗？无敌情主动召回将带回 ${keepPct}% 当前已采收益（损耗 ${lossPct}%），且不触发采空隐士终极判定。${reinfNote}`;
          const ok = await confirmDialog(
            promptText,
            occ.requires_flee_confirm ? "确认弃点撤军" : "确认提前召回",
            {
              okText: occ.requires_flee_confirm ? "确认弃点" : "确认召回",
              cancelText: "暂不",
              danger: Boolean(occ.requires_flee_confirm),
            },
          );
          if (!ok) return;
          const url = `${resourceNodeOccupationUrlPrefix}${occ.id}/recall/`;
          void postOccupationAction(url, { confirm_flee: Boolean(occ.requires_flee_confirm) }, recallBtn);
        });
        actions.appendChild(recallBtn);
      } else if (occ.is_recall_locked) {
        const lockBadge = document.createElement("span");
        lockBadge.className = "tw-protection-badge";
        lockBadge.textContent = "立足锁定中";
        actions.appendChild(lockBadge);
      }

      if (resourceNodeRefreshUrl) {
        const refreshBtn = document.createElement("button");
        refreshBtn.type = "button";
        refreshBtn.className = "tw-btn-scout";
        refreshBtn.textContent = "刷新结算";
        refreshBtn.addEventListener("click", () => {
          void postOccupationAction(resourceNodeRefreshUrl, {}, refreshBtn);
        });
        actions.appendChild(refreshBtn);
      }

      card.appendChild(main);
      card.appendChild(actions);
      resourceSummaryBody.appendChild(card);
    });
  }

  function renderResourceNodeList(nodes) {
    if (!Array.isArray(nodes) || nodes.length === 0) {
      setListHint("当前暂无符合条件的野外资源点", "tw-empty-state");
      return;
    }

    manorList.replaceChildren();
    const fragment = document.createDocumentFragment();

    nodes.forEach((node) => {
      const isSelf = Boolean(node.owner && node.owner.is_self);
      const card = document.createElement("div");
      const cardClasses = ["tw-rn-node-card", `is-tier-${node.tier || 1}`];
      if (node.has_hermit) cardClasses.push("is-hermit");
      if (isSelf) cardClasses.push("is-self");
      card.className = cardClasses.join(" ");
      card.dataset.resourceNodeId = String(node.id);

      const main = document.createElement("div");
      main.className = "tw-rn-node-main";

      // 顶行：品阶徽章 + 点位名 + 状态标签 + 隐士/保护徽章 + 右侧坐标
      const header = document.createElement("div");
      header.className = "tw-rn-node-header";

      const titleWrap = document.createElement("div");
      titleWrap.className = "tw-rn-node-title-wrap";

      const tierBadge = document.createElement("span");
      tierBadge.className = `tw-rn-tier-badge tw-rn-tier-${node.tier || 1}`;
      tierBadge.textContent = `${node.tier}级`;
      titleWrap.appendChild(tierBadge);

      const title = document.createElement("strong");
      title.className = "tw-rn-node-title";
      title.textContent = node.name;
      titleWrap.appendChild(title);

      const statusBadge = document.createElement("span");
      if (isSelf) {
        statusBadge.className = "tw-rn-status-badge is-self";
        statusBadge.textContent = "己方驻守";
      } else if (node.owner) {
        statusBadge.className = "tw-rn-status-badge is-occupied";
        statusBadge.textContent = "已被占领";
      } else {
        statusBadge.className = "tw-rn-status-badge is-open";
        statusBadge.textContent = "无主之地";
      }
      titleWrap.appendChild(statusBadge);

      if (node.has_hermit) {
        const hermitBadge = document.createElement("span");
        hermitBadge.className = "tw-rn-hermit-badge";
        hermitBadge.textContent = "隐士现踪";
        titleWrap.appendChild(hermitBadge);
      }
      if (node.is_protected) {
        const protBadge = document.createElement("span");
        protBadge.className = "tw-protection-badge";
        protBadge.textContent = "易主保护";
        titleWrap.appendChild(protBadge);
      }

      const coords = document.createElement("span");
      coords.className = "tw-rn-node-coords";
      coords.textContent = `${node.region_display} (${node.coordinate_x}, ${node.coordinate_y})`;

      header.appendChild(titleWrap);
      header.appendChild(coords);
      main.appendChild(header);

      // 中行：可视化矿池进度条 + 产出类型胶囊 + 首破/遗留状态（隐藏具体数量，留待探索）
      const poolRow = document.createElement("div");
      poolRow.className = "tw-rn-pool-row";
      poolRow.appendChild(createPoolMeter(node.remaining_percent));

      const assetList = document.createElement("div");
      assetList.className = "tw-rn-asset-list";
      if (Array.isArray(node.remaining_pool) && node.remaining_pool.length > 0) {
        node.remaining_pool.forEach((item) => {
          assetList.appendChild(createAssetChip(item.label, ""));
        });
      } else {
        assetList.appendChild(createAssetChip("已近枯竭", "", "is-muted"));
      }
      if (!node.owner && node.has_first_clear_reward) {
        assetList.appendChild(createAssetChip("含首破赏金", "", "is-bonus"));
      }
      if (Array.isArray(node.dropped_loot) && node.dropped_loot.length > 0) {
        node.dropped_loot.forEach((item) => {
          assetList.appendChild(createAssetChip(`遗留 ${item.label}`, "", "is-loot"));
        });
      }
      poolRow.appendChild(assetList);
      main.appendChild(poolRow);

      // 底行：占领者战情或无主驻军信息
      const footer = document.createElement("div");
      footer.className = "tw-rn-node-footer";
      if (node.owner) {
        const ownerSpan = document.createElement("span");
        ownerSpan.appendChild(document.createTextNode("占领者："));
        if (node.owner.guild_name) {
          const guildTag = document.createElement("span");
          guildTag.className = "tw-rn-guild-tag";
          guildTag.textContent = `[${node.owner.guild_name}] `;
          ownerSpan.appendChild(guildTag);
        }
        const ownerStrong = document.createElement("strong");
        ownerStrong.textContent = node.owner.manor_name;
        ownerSpan.appendChild(ownerStrong);
        const holdRem = formatRemainingUntil(node.owner.max_hold_until);
        const selfForcePart =
          isSelf && node.owner.guest_count !== undefined && node.owner.troop_count !== undefined
            ? ` · ${node.owner.guest_count} 名门客 / ${node.owner.troop_count} 名护院`
            : "";
        ownerSpan.appendChild(
          document.createTextNode(`${selfForcePart} · 效率 ${node.owner.multiplier_percent}%`)
        );
        if (node.owner.max_hold_until && holdRem) {
          const holdCountdown = document.createElement("span");
          holdCountdown.dataset.rnCountdownIso = node.owner.max_hold_until;
          holdCountdown.dataset.rnCountdownPrefix = " · 约 ";
          holdCountdown.dataset.rnCountdownSuffix = " 采空";
          holdCountdown.textContent = ` · 约 ${holdRem} 采空`;
          ownerSpan.appendChild(holdCountdown);
        }
        footer.appendChild(ownerSpan);

        if (Array.isArray(node.owner.robbable_yield) && node.owner.robbable_yield.length > 0) {
          const robList = document.createElement("div");
          robList.className = "tw-rn-asset-list";
          node.owner.robbable_yield.forEach((item) => {
            robList.appendChild(createAssetChip(`已采 ${item.label}`, "", "is-rob"));
          });
          footer.appendChild(robList);
        }
      } else {
        const garrisonSpan = document.createElement("span");
        garrisonSpan.textContent = `无主驻军：${node.garrison_label}`;
        footer.appendChild(garrisonSpan);
      }
      main.appendChild(footer);

      // 右侧操作区：点击直接打开独立占领/抢夺派兵弹窗（保留 href 供新标签页访问兜底）
      const actions = document.createElement("div");
      actions.className = "tw-rn-node-actions";

      const deployLink = document.createElement("a");
      const btnVariant = !node.can_deploy ? "is-disabled" : isSelf ? "is-occupy" : node.owner ? "is-rob" : "is-occupy";
      deployLink.className = `tw-rn-action-btn ${btnVariant}`;
      deployLink.textContent =
        node.action_label || (isSelf ? (node.can_deploy ? "增援" : "已满编") : node.owner ? "抢夺" : "占领");
      deployLink.href = `${resourceNodeDeployUrlPrefix}${node.id}/deploy/`;
      if (!node.can_deploy) {
        deployLink.setAttribute("aria-disabled", "true");
        deployLink.title = node.deploy_reason || "当前无法出征该资源点";
      }
      deployLink.addEventListener("click", (event) => {
        if (!node.can_deploy) {
          event.preventDefault();
          showToast(node.deploy_reason || "当前无法出征该资源点", "error");
          return;
        }
        if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button === 1) {
          return;
        }
        event.preventDefault();
        void openDeployModal(node);
      });
      actions.appendChild(deployLink);

      if (isSelf && node.can_deploy && Number(node.remaining_squad_slots) > 0) {
        const slotHint = document.createElement("span");
        slotHint.className = "tw-rn-action-hint";
        const inflightText = Number(node.in_flight_guest_count) > 0 ? ` · 在途${node.in_flight_guest_count}人` : "";
        slotHint.textContent = `可增援 ${node.remaining_squad_slots} 人${inflightText}`;
        actions.appendChild(slotHint);
      } else if (!node.can_deploy && node.deploy_reason) {
        const reasonHint = document.createElement("span");
        reasonHint.className = "tw-rn-action-hint";
        reasonHint.textContent = node.deploy_reason;
        actions.appendChild(reasonHint);
      }

      card.appendChild(main);
      card.appendChild(actions);
      fragment.appendChild(card);
    });

    manorList.appendChild(fragment);
  }

  async function loadResourceNodes(pageNumber = 1) {
    const requestId = ++searchRequestId;
    if (searchController) searchController.abort();
    const controller = new AbortController();
    searchController = controller;
    let timedOut = false;
    let timeoutId;
    currentPage = pageNumber;
    setPaginationBusy(true);
    setListHint("正在加载野外资源点...", "tw-loading-hint");

    const tierVal = resourceTierSelect ? resourceTierSelect.value : "";
    const statusVal = resourceStatusSelect ? resourceStatusSelect.value : "all";
    const params = new URLSearchParams();
    params.set("page", String(pageNumber));
    if (tierVal) params.set("tier", tierVal);
    if (statusVal) params.set("status", statusVal);
    const url = `${resourceNodesApiUrl}?${params.toString()}`;

    try {
      const timeout = new Promise((_, reject) => {
        timeoutId = window.setTimeout(() => {
          timedOut = true;
          controller.abort();
          reject(new Error("Resource nodes request timed out"));
        }, SEARCH_TIMEOUT_MS);
      });
      const result = (async () => {
        const response = await fetch(url, { signal: controller.signal });
        if (handleAuthRedirect(response)) return null;
        if (!response.ok) throw new Error(`Resource nodes failed: ${response.status}`);
        return response.json();
      })();
      const data = await Promise.race([result, timeout]);
      if (isPageDisposed() || requestId !== searchRequestId || data === null) return;
      if (!data.success) {
        setListHint("加载资源点失败，请稍后重试", "tw-empty-state");
        return;
      }

      const computedPages = Math.max(1, Math.ceil((Number(data.total) || 0) / Math.max(1, Number(data.page_size) || 1)));
      if (pageNumber > computedPages && Array.isArray(data.results) && data.results.length === 0) {
        totalPages = computedPages;
        void loadResourceNodes(computedPages);
        return;
      }

      renderResourceNodeSummary(data.summary);
      renderResourceNodeList(data.results);
      startResourceNodeCountdownTicker();

      totalPages = computedPages;
      if (data.has_more || pageNumber > 1) {
        pagination.style.display = "flex";
        prevPageBtn.disabled = pageNumber <= 1;
        nextPageBtn.disabled = !data.has_more || pageNumber >= totalPages;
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
      console.error("Load resource nodes error:", error);
      setListHint(timedOut ? "加载超时，请重试" : "加载资源点失败，请稍后重试", "tw-empty-state");
    } finally {
      window.clearTimeout(timeoutId);
      if (requestId === searchRequestId) {
        searchController = null;
        setPaginationBusy(false);
        prevPageBtn.disabled = currentPage <= 1;
        nextPageBtn.disabled = currentPage >= totalPages;
      }
    }
  }

  function loadActiveView(pageNumber = 1) {
    syncModeControls();
    if (isResourceNodeMode() && resourceNodesApiUrl) {
      return loadResourceNodes(pageNumber);
    }
    return loadManors(pageNumber);
  }

  regionSelect.addEventListener("change", () => {
    currentRegion = regionSelect.value;
    currentSearchQuery = "";
    manorSearch.value = "";
    syncRegionQueryParam(currentRegion);
    if (!isResourceNodeMode()) {
      stopResourceNodeCountdownTicker();
    }
    loadActiveView(1);
  });

  if (resourceTierSelect) {
    resourceTierSelect.addEventListener("change", () => {
      if (isResourceNodeMode()) loadActiveView(1);
    });
  }
  if (resourceStatusSelect) {
    resourceStatusSelect.addEventListener("change", () => {
      if (isResourceNodeMode()) loadActiveView(1);
    });
  }

  searchBtn.addEventListener("click", () => {
    currentSearchQuery = manorSearch.value.trim();
    loadActiveView(1);
  });

  manorSearch.addEventListener("keypress", (event) => {
    if (event.key !== "Enter") {
      return;
    }
    currentSearchQuery = manorSearch.value.trim();
    loadActiveView(1);
  });

  prevPageBtn.addEventListener("click", () => {
    if (!isListLoading && currentPage > 1) {
      loadActiveView(currentPage - 1);
    }
  });
  nextPageBtn.addEventListener("click", () => {
    if (!isListLoading && currentPage < totalPages) {
      loadActiveView(currentPage + 1);
    }
  });
  if (pageNumberInput && pageJumpBtn) {
    pageJumpBtn.addEventListener("click", () => {
      const requestedPage = Number(pageNumberInput.value);
      if (!Number.isInteger(requestedPage) || requestedPage < 1 || requestedPage > totalPages) {
        pageNumberInput.setCustomValidity(`请输入 1 到 ${totalPages} 之间的整数`);
        pageNumberInput.reportValidity();
        return;
      }

      pageNumberInput.setCustomValidity("");
      loadActiveView(requestedPage);
    });
    pageNumberInput.addEventListener("input", () => pageNumberInput.setCustomValidity(""));
    pageNumberInput.addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        pageJumpBtn.click();
      }
    });
  }

  activeCleanup = () => {
    isDisposed = true;
    searchRequestId += 1;
    rnAutoRefreshBackoff.clear();
    stopResourceNodeCountdownTicker();
    if (searchController) {
      searchController.abort();
      searchController = null;
    }
    closeDeployModal();
    if (typeof document.removeEventListener === "function") {
      document.removeEventListener("keydown", handleModalKeydown);
    }
  };

  loadActiveView(1);
  }

  initMapPage();
  if (typeof document.addEventListener === "function") {
    document.addEventListener("partial-nav:started", cleanupMapPage);
    document.addEventListener("partial-nav:loaded", initMapPage);
  }
})();
