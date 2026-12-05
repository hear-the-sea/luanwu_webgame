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
  const wsPath = "/ws/notifications/";
  const STABLE_CONNECTION_DELAY = 30000;
  const TOP_LEVEL_NOTIFICATION_FIELDS = new Set(["type", "kind", "title", "body", "timestamp", "message"]);
  const scheme = window.location.protocol === "https:" ? "wss" : "ws";
  const wsUrl = `${scheme}://${window.location.host}${wsPath}`;
  const reconnectPolicy = window.WebSocketReconnectPolicy.createReconnectPolicy();

  let socket;
  let reconnectTimer = null;
  let stabilityTimer = null;
  let suspended = false;
  let terminal = false;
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

  function dismissToast(toast) {
    toast.classList.add("toast-leaving");
    setTimeout(() => toast.remove(), 300);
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

  function showToast({ title, body, kind }) {
    const container = document.getElementById(toastContainerId);
    if (!container) return;
    const toastKind = kind || "system";
    const toast = document.createElement("div");
    toast.className = `toast toast-${toastKind}`;
    toast.setAttribute("role", "status");
    toast.setAttribute("aria-live", "polite");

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
    closeBtn.addEventListener("click", () => dismissToast(toast));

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

    if (kind === "system" && field("building_key")) {
      updateUnreadCount(1);
      showToast({
        title: field("title") || "建筑升级完成",
        body: `当前等级 ${field("level") ?? "?"}`,
        kind: "system",
      });
      return;
    }
    if (kind === "system" && field("tech_key")) {
      updateUnreadCount(1);
      showToast({
        title: field("title") || "技术研究完成",
        body: `当前等级 ${field("level") ?? "?"}`,
        kind: "system",
      });
      return;
    }
    if (kind === "battle" || kind === "mission") {
      updateUnreadCount(1);
      const missionLabel = field("mission_name") || field("title") || field("mission_key") || "";
      showToast({
        title: field("title") || "战报更新",
        body: missionLabel ? `${missionLabel} 已完成` : "战斗结果已生成",
        kind: "battle",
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
        auctionBody = `${itemName}${price != null ? `，当前最低中标价 ${price} 金条` : ""}`;
      }
      showToast({
        title: field("title") || "拍卖动态",
        body: auctionBody,
        kind: "trade",
      });
      return;
    }
    updateUnreadCount(1);
    showToast({
      title: field("title") || "新消息",
      body: field("body") || field("message") || "",
      kind,
    });
  }

  function clearStabilityTimer() {
    if (stabilityTimer === null) return;
    clearTimeout(stabilityTimer);
    stabilityTimer = null;
  }

  function connect() {
    if (suspended || terminal) return;
    if (socket && (socket.readyState === WebSocket.OPEN || socket.readyState === WebSocket.CONNECTING)) return;
    const currentSocket = new WebSocket(wsUrl);
    socket = currentSocket;

    currentSocket.onopen = () => {
      if (socket !== currentSocket) return;
      clearStabilityTimer();
      const scheduledStabilityTimer = setTimeout(() => {
        if (socket !== currentSocket || stabilityTimer !== scheduledStabilityTimer) return;
        stabilityTimer = null;
        reconnectPolicy.markStable();
      }, STABLE_CONNECTION_DELAY);
      stabilityTimer = scheduledStabilityTimer;
    };

    currentSocket.onmessage = (event) => {
      if (socket !== currentSocket) return;
      let payload;
      try {
        payload = JSON.parse(event.data);
      } catch (e) {
        return;
      }
      handlePayload(payload);
    };

    currentSocket.onclose = (event) => {
      if (socket !== currentSocket) return;
      socket = null;
      clearStabilityTimer();
      const closeCode = event && event.code;
      if (!reconnectPolicy.shouldReconnect(closeCode)) {
        terminal = true;
        if (reconnectTimer !== null) {
          clearTimeout(reconnectTimer);
          reconnectTimer = null;
        }
        return;
      }
      if (reconnectTimer !== null) return;
      const scheduledReconnectTimer = setTimeout(() => {
        if (suspended || terminal || socket !== null || reconnectTimer !== scheduledReconnectTimer) return;
        reconnectTimer = null;
        connect();
      }, reconnectPolicy.nextDelay(closeCode));
      reconnectTimer = scheduledReconnectTimer;
    };

    currentSocket.onerror = () => {
      if (socket !== currentSocket) return;
      currentSocket.close();
    };
  }

  function suspendConnection() {
    if (suspended) return;
    suspended = true;
    if (reconnectTimer !== null) {
      clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
    clearStabilityTimer();
    const currentSocket = socket;
    socket = null;
    if (currentSocket && (currentSocket.readyState === WebSocket.OPEN || currentSocket.readyState === WebSocket.CONNECTING)) {
      try {
        currentSocket.close();
      } catch (_error) {
        // The page has already released its reference and timers.
      }
    }
  }

  function restoreConnection() {
    if (!suspended) return;
    suspended = false;
    connect();
  }

  document.addEventListener("DOMContentLoaded", () => {
    // 连接 WebSocket
    connect();
  });
  document.addEventListener("partial-nav:loaded", renderUnreadCount);
  window.addEventListener("pagehide", suspendConnection);
  window.addEventListener("pageshow", restoreConnection);
})();
