(function () {
  "use strict";

  const core = window.WorldChatWidgetCore;
  const connectionApi = window.WorldChatWidgetConnection;
  const layoutApi = window.WorldChatWidgetLayout;
  const rendererApi = window.WorldChatWidgetRenderer;
  const widget = document.getElementById("chat-widget");
  if (!widget) return;

  if (!core || !rendererApi || !layoutApi || !connectionApi) {
    return;
  }

  if (!window.WebSocket) {
    return;
  }

  const userId = parseInt(widget.dataset.userId || "0", 10);
  const wsPath = widget.dataset.wsPath || "/ws/chat/world/";
  const wsUrl = core.buildWebSocketUrl(window.location, wsPath);

  const fab = document.getElementById("chat-fab");
  const badge = document.getElementById("chat-fab-badge");
  const panel = document.getElementById("chat-panel");
  const statusEl = document.getElementById("chat-status");
  const messagesEl = document.getElementById("chat-messages");
  const inputEl = document.getElementById("chat-input");
  const sendBtn = document.getElementById("chat-send");
  const closeBtn = document.getElementById("chat-close");
  const clearBtn = document.getElementById("chat-clear");
  const pinBtn = document.getElementById("chat-pin");
  const trumpetBarEl = document.getElementById("chat-trumpet-bar");
  const trumpetCountEl = document.getElementById("chat-trumpet-count");
  const headerEl = panel ? panel.querySelector(".chat-header") : null;

  if (!fab || !panel || !messagesEl || !inputEl || !sendBtn || !closeBtn || !clearBtn || !headerEl) return;

  const STORAGE_OPEN_KEY = "chat:world:open";
  const STORAGE_POS_KEY = "chat:world:pos";
  const STORAGE_UNREAD_KEY = "chat:world:unread";
  const STORAGE_PINNED_KEY = "chat:world:pinned";
  const MAX_DOM_MESSAGES = 260;
  const MESSAGE_TTL_MS = 7 * 24 * 60 * 60 * 1000;
  let pruneTimer = null;

  const RESTORE_DRAFT_ERROR_CODES = new Set(["no_trumpet", "rate_limited", "chat_unavailable"]);
  const SEND_ACK_TIMEOUT_MS = 15000;
  let isOpen = false;
  let isPinned = false;
  let hasUnread = false;
  let awaitingSendAck = false;
  let inFlightDraft = "";
  let sendAckTimer = null;
  let trumpetCount = parseTrumpetCount(widget.dataset.trumpetCount);

  function parseTrumpetCount(rawValue) {
    const parsed = parseInt(String(rawValue ?? "0"), 10);
    return Number.isFinite(parsed) && parsed > 0 ? parsed : 0;
  }

  function renderTrumpetCount(nextCount) {
    trumpetCount = Math.max(0, parseTrumpetCount(nextCount));
    widget.dataset.trumpetCount = String(trumpetCount);
    if (trumpetCountEl) {
      trumpetCountEl.textContent = String(trumpetCount);
    }
    if (trumpetBarEl && trumpetBarEl.classList && typeof trumpetBarEl.classList.toggle === "function") {
      trumpetBarEl.classList.toggle("is-empty", trumpetCount <= 0);
    }
  }

  function setPinned(pinned) {
    isPinned = !!pinned;
    if (panel && panel.classList && typeof panel.classList.toggle === "function") {
      panel.classList.toggle("is-pinned", isPinned);
    }
    if (pinBtn) {
      if (pinBtn.classList && typeof pinBtn.classList.toggle === "function") {
        pinBtn.classList.toggle("is-pinned", isPinned);
      }
      pinBtn.setAttribute("aria-pressed", isPinned ? "true" : "false");
      pinBtn.setAttribute("aria-label", isPinned ? "取消钉住窗口" : "钉住窗口");
      if (typeof pinBtn.title === "string" || pinBtn.title === undefined) {
        pinBtn.title = isPinned ? "已钉住（点击外部不关闭）" : "钉住窗口（点击外部不关闭）";
      }
    }
    try {
      localStorage.setItem(STORAGE_PINNED_KEY, isPinned ? "1" : "0");
    } catch (e) {
      // ignore storage failures
    }
  }

  function loadPinnedState() {
    try {
      setPinned(localStorage.getItem(STORAGE_PINNED_KEY) === "1");
    } catch (e) {
      setPinned(false);
    }
  }
  const baseRenderer = rendererApi.createRenderer({
    getIsOpen: () => isOpen,
    maxDomMessages: MAX_DOM_MESSAGES,
    messageTtlMs: MESSAGE_TTL_MS,
    messagesEl,
    setUnreadDot,
    userId,
  });
  function clearSendAckTimer() {
    if (sendAckTimer === null) return;
    if (typeof clearTimeout === "function") {
      clearTimeout(sendAckTimer);
    }
    sendAckTimer = null;
  }
  function startSendAckTimer() {
    clearSendAckTimer();
    if (typeof setTimeout !== "function") return;
    sendAckTimer = setTimeout(() => {
      sendAckTimer = null;
      if (!awaitingSendAck) return;
      awaitingSendAck = false;
      inFlightDraft = "";
      renderer.appendSystem("发送超时未收到确认，请检查网络后重试", { kind: "error" });
      updateSendState();
    }, SEND_ACK_TIMEOUT_MS);
  }
  function handleSendError(payload) {
    if (!awaitingSendAck) return;
    clearSendAckTimer();
    const code = payload && typeof payload.code === "string" ? payload.code : "";
    const failedDraft = inFlightDraft;
    awaitingSendAck = false;
    inFlightDraft = "";
    if (failedDraft && RESTORE_DRAFT_ERROR_CODES.has(code) && !(inputEl.value || "").trim()) {
      inputEl.value = failedDraft;
    }
    updateSendState();
  }
  const renderer = Object.assign({}, baseRenderer, {
    handlePayload(payload, statusFn) {
      if (payload && payload.type === "error") {
        handleSendError(payload);
      }
      if (typeof baseRenderer.handlePayload === "function") {
        return baseRenderer.handlePayload(payload, statusFn);
      }
      return undefined;
    },
  });
  const layoutController = layoutApi.createLayoutController({
    core,
    fab,
    getIsOpen: () => isOpen,
    panel,
    storagePosKey: STORAGE_POS_KEY,
    widget,
  });
  const connectionController = connectionApi.createConnectionController({
    WebSocketCtor: window.WebSocket,
    connectTimeoutMs: 10000,
    pongTimeoutMs: 8000,
    onNoTrumpet() {
      renderTrumpetCount(0);
      if (awaitingSendAck) {
        handleSendError({ code: "no_trumpet" });
      }
    },
    onSendAck(payload) {
      if (payload && typeof payload.trumpet_count === "number" && Number.isFinite(payload.trumpet_count)) {
        renderTrumpetCount(payload.trumpet_count);
      } else if (payload && payload.created === true) {
        renderTrumpetCount(trumpetCount - 1);
      }
      if (awaitingSendAck) {
        clearSendAckTimer();
        const sentDraft = inFlightDraft;
        awaitingSendAck = false;
        inFlightDraft = "";
        if (sentDraft && core.normalizeOutgoingText(inputEl.value || "") === sentDraft) {
          inputEl.value = "";
        }
        updateSendState();
      }
    },
    renderer,
    setStatus,
    userId,
    wsUrl,
  });

  function setStatus(label, state) {
    if (!statusEl) return;
    statusEl.textContent = label;
    statusEl.classList.remove("is-connected", "is-connecting", "is-disconnected");
    if (state) statusEl.classList.add(`is-${state}`);
  }

  function setUnreadDot(on) {
    hasUnread = !!on;
    if (!badge) return;

    badge.hidden = !hasUnread;

    try {
      localStorage.setItem(STORAGE_UNREAD_KEY, hasUnread ? "1" : "0");
    } catch (e) {
      // ignore storage failures
    }
  }

  function loadUnreadDot() {
    try {
      const raw = localStorage.getItem(STORAGE_UNREAD_KEY);
      if (raw === "1") {
        hasUnread = true;
        badge.hidden = false;
      }
    } catch (e) {
      // ignore
    }
  }

  function setOpen(open, options) {
    const shouldFocusInput = Boolean(options && options.focusInput);
    isOpen = !!open;
    panel.classList.toggle("is-open", isOpen);
    panel.setAttribute("aria-hidden", isOpen ? "false" : "true");
    fab.setAttribute("aria-expanded", isOpen ? "true" : "false");

    try {
      localStorage.setItem(STORAGE_OPEN_KEY, isOpen ? "1" : "0");
    } catch (e) {
      // ignore storage failures
    }

    if (isOpen) {
      setUnreadDot(false);
      if (typeof connectionController.wake === "function") {
        connectionController.wake();
      }
      requestAnimationFrame(() => {
        renderer.pruneOldMessages();
        layoutController.layoutPanel();
        messagesEl.scrollTop = messagesEl.scrollHeight;
        // 仅用户主动点击打开时聚焦输入框，避免切页或整页刷新恢复打开态时弹出移动端软键盘
        if (shouldFocusInput && typeof inputEl.focus === "function") {
          inputEl.focus();
        }
      });
    }
  }

  function sendCurrent() {
    if (awaitingSendAck) return;
    const text = core.normalizeOutgoingText(inputEl.value || "");
    if (!text) return;

    if (trumpetCount <= 0) {
      renderer.appendSystem("小喇叭不足，无法发送世界消息", { kind: "error" });
      updateSendState();
      return;
    }

    inFlightDraft = text;
    awaitingSendAck = true;
    sendBtn.disabled = true;

    if (!connectionController.sendText(text)) {
      clearSendAckTimer();
      inFlightDraft = "";
      awaitingSendAck = false;
      updateSendState();
      return;
    }
    startSendAckTimer();

    if (typeof inputEl.focus === "function") {
      inputEl.focus();
    }
  }

  function updateSendState() {
    sendBtn.disabled = awaitingSendAck || !(inputEl.value || "").trim();
  }

  fab.addEventListener("pointerdown", (e) => {
    if (isOpen) return;
    layoutController.handlePointerDown(e, fab);
  });

  headerEl.addEventListener("pointerdown", (e) => {
    if (e.target && e.target.closest && e.target.closest("button")) return;
    layoutController.handlePointerDown(e, headerEl);
  });

  fab.addEventListener("click", () => {
    if (layoutController.shouldSuppressClick(Date.now())) return;
    setOpen(!isOpen, { focusInput: !isOpen });
  });
  closeBtn.addEventListener("click", () => setOpen(false));
  if (pinBtn) {
    pinBtn.addEventListener("click", () => setPinned(!isPinned));
  }
  clearBtn.addEventListener("click", () => {
    renderer.clearMessages();
    renderer.appendSystem("已清屏");
  });
  sendBtn.addEventListener("click", sendCurrent);

  inputEl.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      sendCurrent();
    }
  });
  inputEl.addEventListener("input", updateSendState);

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && isOpen) {
      setOpen(false);
    }
  });

  document.addEventListener("mousedown", (e) => {
    if (!isOpen || isPinned) return;
    if (e.target && widget.contains(e.target)) return;
    setOpen(false);
  });
  document.addEventListener("chat:trumpet-count-sync", (e) => {
    if (e && e.detail && e.detail.count !== undefined) {
      renderTrumpetCount(e.detail.count);
    }
  });
  layoutController.loadWidgetPos();
  loadUnreadDot();
  loadPinnedState();
  renderTrumpetCount(trumpetCount);

  try {
    const saved = localStorage.getItem(STORAGE_OPEN_KEY);
    if (saved === "1") {
      setOpen(true, { focusInput: false });
    } else {
      setOpen(false, { focusInput: false });
    }
  } catch (e) {
    setOpen(false, { focusInput: false });
  }

  updateSendState();
  connectionController.connect();

  function startPruning() {
    if (pruneTimer === null) {
      pruneTimer = setInterval(() => {
        if (document.visibilityState === "hidden" || !isOpen) {
          return;
        }
        renderer.pruneOldMessages();
      }, 30000);
    }
  }

  startPruning();

  window.addEventListener("pagehide", () => {
    if (pruneTimer !== null) clearInterval(pruneTimer);
    pruneTimer = null;
    connectionController.suspend();
  });
  window.addEventListener("pageshow", () => {
    connectionController.resume();
    startPruning();
  });
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible" && typeof connectionController.wake === "function") {
      connectionController.wake();
    }
  });
  window.addEventListener("online", () => {
    if (typeof connectionController.wake === "function") {
      connectionController.wake();
    }
  });
})();
