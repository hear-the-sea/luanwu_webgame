(function () {
  const getSidebarLink = () => document.getElementById("nav-messages-link");
  const getTopLink = () => document.getElementById("nav-messages-link-top");

  function readCurrentUnreadCount() {
    const link = getSidebarLink() || getTopLink();
    if (!link) return null;
    const unread = link.dataset.unread ?? "0";
    const count = parseInt(unread, 10);
    return Number.isNaN(count) ? 0 : count;
  }

  const toastContainerId = "toast-container";
  const MAX_VISIBLE_TOASTS = 3;
  const wsPath = "/ws/notifications/";
  const STABLE_CONNECTION_DELAY = 30000;
  const TOP_LEVEL_NOTIFICATION_FIELDS = new Set(["type", "kind", "title", "body", "timestamp", "message", "url", "href"]);
  const scheme = window.location.protocol === "https:" ? "wss" : "ws";
  const wsUrl = `${scheme}://${window.location.host}${wsPath}`;
  const reconnectPolicy = window.WebSocketReconnectPolicy.createReconnectPolicy();
  const activeToasts = [];

  let currentUnreadCount = readCurrentUnreadCount();

  function renderUnreadCount() {
    const sidebarLink = getSidebarLink();
    const topLink = getTopLink();
    if (!sidebarLink && !topLink) return;
    if (currentUnreadCount === null) {
      currentUnreadCount = readCurrentUnreadCount() ?? 0;
    }

    // 更新侧边栏消息链接文本
    if (sidebarLink) {
      if (currentUnreadCount > 0) {
        sidebarLink.textContent = `消息 (${currentUnreadCount})`;
      } else {
        sidebarLink.textContent = '消息';
      }
    }

    // 更新顶部导航角标
    if (topLink) {
      // 查找现有的角标元素
      let badge = topLink.querySelector(".nav-badge");

      if (currentUnreadCount > 0) {
        if (!badge) {
          // 创建新的角标
          badge = document.createElement("span");
          badge.className = "nav-badge";
          topLink.appendChild(badge);
        }
        badge.textContent = String(currentUnreadCount);
        badge.style.display = "";
      } else if (badge) {
        // 隐藏角标
        badge.style.display = "none";
      }
    }

    // 更新 data-unread 属性
    if (sidebarLink) sidebarLink.dataset.unread = String(currentUnreadCount);
    if (topLink) topLink.dataset.unread = String(currentUnreadCount);
  }

  function updateUnreadCount(increment = 1) {
    if (currentUnreadCount === null) {
      currentUnreadCount = readCurrentUnreadCount();
      if (currentUnreadCount === null) return;
    }
    currentUnreadCount += increment;
    renderUnreadCount();
  }

  function removeActiveToast(toast) {
    const idx = activeToasts.indexOf(toast);
    if (idx >= 0) {
      activeToasts.splice(idx, 1);
    }
  }

  function dismissToast(toast) {
    removeActiveToast(toast);
    toast.classList.add("toast-leaving");
    setTimeout(() => toast.remove(), 300);
  }

  function sanitizeToastUrl(rawUrl) {
    if (typeof rawUrl !== "string") return "";
    const trimmed = rawUrl.trim();
    if (!trimmed) return "";
    for (let i = 0; i < trimmed.length; i += 1) {
      const code = trimmed.charCodeAt(i);
      if (code <= 0x1f || code === 0x7f) return "";
    }
    if (trimmed.startsWith("//") || trimmed.startsWith("/\\") || trimmed.startsWith("\\")) {
      return "";
    }
    try {
      const origin = `${window.location.protocol}//${window.location.host}`;
      const parsed = new URL(trimmed, origin);
      if ((parsed.protocol === "http:" || parsed.protocol === "https:") && parsed.origin === origin) {
        return `${parsed.pathname}${parsed.search}${parsed.hash}`;
      }
    } catch (_error) {
      return "";
    }
    return "";
  }

  function resolveToastTargetUrl({ url, href, kind, buildingKey, techKey, battleReportId }) {
    const explicitUrl = sanitizeToastUrl(url || href || "");
    if (explicitUrl) return explicitUrl;
    if (battleReportId != null && /^\d+$/.test(String(battleReportId))) {
      return `/battle/report/${String(battleReportId)}/`;
    }
    if (buildingKey) return "/manor/";
    if (techKey) return "/manor/technology/";
    if (kind === "battle" || kind === "mission") return "/manor/messages/?category=battle";
    if (kind === "auction_won" || kind === "auction_outbid" || kind === "trade") return "/trade/";
    if (kind === "guild") return "/guilds/";
    return "";
  }

  function navigateFromToast(targetUrl) {
    const safeUrl = sanitizeToastUrl(targetUrl);
    if (!safeUrl) return;
    if (typeof window.location.assign === "function") {
      window.location.assign(safeUrl);
    } else {
      window.location.href = safeUrl;
    }
  }

  function enforceToastLimit(container) {
    while (activeToasts.length >= MAX_VISIBLE_TOASTS) {
      const oldest = activeToasts.shift();
      if (!oldest) break;
      oldest.classList.add("toast-leaving");
      if (container && Array.isArray(container.children)) {
        const childIdx = container.children.indexOf(oldest);
        if (childIdx >= 0) {
          container.children.splice(childIdx, 1);
        }
      }
      if (typeof oldest.remove === "function") {
        oldest.remove();
      }
    }
  }

  function getToastIcon(kind) {
    const icons = {
      battle: "战",
      trade: "市",
      guild: "帮",
      reward: "赏",
    };
    return icons[kind] || null;
  }

  function showToast({ title, body, kind, url }) {
    const container = document.getElementById(toastContainerId);
    if (!container) return;
    enforceToastLimit(container);
    const toastKind = kind || "system";
    const toast = document.createElement("div");
    const safeUrl = sanitizeToastUrl(url || "");
    toast.className = safeUrl ? `toast toast-${toastKind} is-clickable` : `toast toast-${toastKind}`;
    toast.setAttribute("role", "status");
    toast.setAttribute("aria-live", "polite");

    if (safeUrl) {
      toast.setAttribute("data-toast-url", safeUrl);
      toast.setAttribute("tabindex", "0");
      toast.addEventListener("click", (event) => {
        if (event && event.target && typeof event.target.closest === "function" && event.target.closest(".toast-close")) {
          return;
        }
        dismissToast(toast);
        navigateFromToast(safeUrl);
      });
      toast.addEventListener("keydown", (event) => {
        if (event && (event.key === "Enter" || event.key === " ")) {
          if (typeof event.preventDefault === "function") event.preventDefault();
          dismissToast(toast);
          navigateFromToast(safeUrl);
        }
      });
    }

    const toastIcon = getToastIcon(toastKind);

    const contentEl = document.createElement("div");
    contentEl.className = "toast-content";

    const titleEl = document.createElement("div");
    titleEl.className = "toast-title";
    titleEl.textContent = title || "新通知";

    const bodyEl = document.createElement("div");
    bodyEl.className = "toast-body";
    bodyEl.textContent = body || "";

    const closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "toast-close";
    closeBtn.setAttribute("aria-label", "关闭通知");
    closeBtn.textContent = "×";
    closeBtn.addEventListener("click", (event) => {
      if (event && typeof event.stopPropagation === "function") {
        event.stopPropagation();
      }
      dismissToast(toast);
    });

    contentEl.appendChild(titleEl);
    if (bodyEl.textContent) {
      contentEl.appendChild(bodyEl);
    }
    if (toastIcon) {
      const iconEl = document.createElement("div");
      iconEl.className = "toast-icon";
      iconEl.setAttribute("aria-hidden", "true");
      iconEl.textContent = toastIcon;
      toast.appendChild(iconEl);
    }
    toast.appendChild(contentEl);
    toast.appendChild(closeBtn);
    activeToasts.push(toast);
    container.appendChild(toast);
    setTimeout(() => dismissToast(toast), 5000);
  }

  function handlePayload(payload) {
    if (!payload) return;
    const detail = (typeof payload.data === "object" && payload.data) || {};
    const field = (name) => (
      TOP_LEVEL_NOTIFICATION_FIELDS.has(name) ? payload[name] : detail[name] ?? payload[name]
    );
    const kind = field("kind") || "";

    if (kind === "announcement") {
      window.GlobalAnnouncement?.render({
        announcement_id: field("announcement_id"),
        title: field("title") || "全服公告",
        body: field("body") || "",
        expires_at: field("expires_at"),
      });
      return;
    }

    const targetUrl = resolveToastTargetUrl({
      url: field("url"),
      href: field("href"),
      kind,
      buildingKey: field("building_key"),
      techKey: field("tech_key"),
      battleReportId: field("battle_report_id") ?? field("report_id"),
    });

    if (kind === "system" && field("building_key")) {
      updateUnreadCount(1);
      const level = field("level");
      showToast({
        title: field("title") || "建筑升级完成",
        body: level != null && String(level).trim() !== "" ? `当前等级 ${level}` : "点击前往查看详情",
        kind: "system",
        url: targetUrl,
      });
      return;
    }
    if (kind === "system" && field("tech_key")) {
      updateUnreadCount(1);
      const level = field("level");
      showToast({
        title: field("title") || "科技研究完成",
        body: level != null && String(level).trim() !== "" ? `当前等级 ${level}` : "点击前往查看详情",
        kind: "system",
        url: targetUrl,
      });
      return;
    }
    if (kind === "battle" || kind === "mission") {
      updateUnreadCount(1);
      const missionName = String(field("mission_name") || "").trim();
      const rawTitle = String(field("title") || "").trim();
      const rawBody = String(field("body") || "").trim();
      let toastTitle;
      let toastBody;
      if (kind === "mission") {
        toastTitle = rawTitle || "任务战报";
        toastBody = missionName
          ? `${missionName} 已完成`
          : rawBody || "个人任务已完成，点击查看详情";
      } else {
        toastTitle = rawTitle || "战报更新";
        toastBody = rawBody || (missionName ? `${missionName} 战报已生成` : "新战报已生成，点击查看详情");
      }
      showToast({
        title: toastTitle,
        body: toastBody,
        kind: "battle",
        url: targetUrl,
      });
      return;
    }
    if (kind === "auction_won" || kind === "auction_outbid") {
      updateUnreadCount(1);
      const itemName = field("item_name") || "拍卖物品";
      let auctionBody = field("body") || itemName;
      if (!field("body") && kind === "auction_won") {
        const quantity = field("quantity");
        const price = field("price");
        const quantityText = quantity ? ` ×${quantity}` : "";
        const priceText = price != null ? `，成交价 ${price} 金条` : "";
        auctionBody = `${itemName}${quantityText}${priceText}`;
      } else if (!field("body")) {
        const price = field("new_price");
        auctionBody = `${itemName} 的出价已被超过${price != null ? `，当前最低中标价 ${price} 金条` : ""}`;
      }
      showToast({
        title: field("title") || "拍卖动态",
        body: auctionBody,
        kind: "trade",
        url: targetUrl,
      });
      return;
    }
    updateUnreadCount(1);
    showToast({
      title: field("title") || "新消息",
      body: field("body") || field("message") || "",
      kind,
      url: targetUrl,
    });
  }

  const connection = window.WebSocketReconnectPolicy.createManagedWebSocket({
    wsUrl,
    WebSocketCtor: window.WebSocket,
    setTimeoutFn: setTimeout,
    clearTimeoutFn: clearTimeout,
    reconnectPolicy,
    stableDelayMs: STABLE_CONNECTION_DELAY,
    closeOnError: true,
    onMessage(event) {
      let payload;
      try {
        payload = JSON.parse(event.data);
      } catch (_error) {
        return;
      }
      handlePayload(payload);
    },
  });

  document.addEventListener("DOMContentLoaded", () => {
    // 连接 WebSocket
    connection.connect();
  });
  document.addEventListener("partial-nav:loaded", renderUnreadCount);
  document.addEventListener("messages:unread-count-sync", (event) => {
    const nextCount = Number.parseInt(event?.detail?.count, 10);
    if (Number.isNaN(nextCount)) return;
    currentUnreadCount = Math.max(0, nextCount);
    renderUnreadCount();
  });
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible" && typeof connection.wake === "function") {
      connection.wake();
    }
  });
  window.addEventListener("online", () => {
    if (typeof connection.wake === "function") {
      connection.wake();
    }
  });
  window.addEventListener("pagehide", connection.suspend);
  window.addEventListener("pageshow", connection.resume);
})();
