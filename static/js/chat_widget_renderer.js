(function (root, factory) {
  const api = factory(root.WorldChatWidgetCore);

  if (typeof module === "object" && module.exports) {
    module.exports = api;
  }

  root.WorldChatWidgetRenderer = api;
})(typeof globalThis !== "undefined" ? globalThis : this, function (core) {
  "use strict";

  if (!core) {
    throw new Error("WorldChatWidgetCore is required before loading WorldChatWidgetRenderer");
  }

  function createRenderer(config) {
    const messagesEl = config.messagesEl;
    const userId = config.userId;
    const maxDomMessages = config.maxDomMessages;
    const messageTtlMs = config.messageTtlMs;
    const getIsOpen = config.getIsOpen;
    const setUnreadDot = config.setUnreadDot;
    const messageDeduplicator = core.createMessageDeduplicator();

    function shouldAutoScroll() {
      const threshold = 90;
      const distance = messagesEl.scrollHeight - messagesEl.scrollTop - messagesEl.clientHeight;
      return distance < threshold;
    }

    function trimDomMessages() {
      while (messagesEl.childElementCount > maxDomMessages) {
        messagesEl.removeChild(messagesEl.firstElementChild);
      }
    }

    function pruneOldMessages() {
      const cutoff = Date.now() - messageTtlMs;
      const children = Array.from(messagesEl.children);
      for (const el of children) {
        const ts = parseInt(el.dataset.ts || "0", 10);
        if (ts && ts < cutoff) {
          messagesEl.removeChild(el);
        }
      }
    }

    function formatTime(ts) {
      const date = new Date(typeof ts === "number" ? ts : Date.now());
      try {
        return date.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" });
      } catch (_error) {
        const hh = String(date.getHours()).padStart(2, "0");
        const mm = String(date.getMinutes()).padStart(2, "0");
        return `${hh}:${mm}`;
      }
    }

    function appendSystem(text, opts) {
      const panelOpen = Boolean(getIsOpen());
      const shouldScroll = panelOpen ? shouldAutoScroll() : false;

      const line = document.createElement("div");
      line.className = "chat-line is-system";
      line.dataset.ts = String(Date.now());
      if (opts && opts.kind === "error") {
        line.classList.add("is-error");
      }

      const bubble = document.createElement("div");
      bubble.className = "chat-system";
      bubble.textContent = text || "";

      line.appendChild(bubble);
      messagesEl.appendChild(line);
      trimDomMessages();

      if (shouldScroll) {
        messagesEl.scrollTop = messagesEl.scrollHeight;
      }
    }

    function appendMessage(msg, opts) {
      const normalized = core.normalizeIncomingMessage(msg, userId);
      if (!normalized) {
        return;
      }

      if (!messageDeduplicator.accept(normalized)) return;

      const renderOptions = opts || {};
      const panelOpen = Boolean(getIsOpen());
      const shouldScroll = !renderOptions.deferScroll && panelOpen ? shouldAutoScroll() : false;
      const line = document.createElement("div");
      line.className = "chat-line";
      line.dataset.ts = String(normalized.timestamp);
      if (normalized.isSelf) {
        line.classList.add("is-self");
      }

      const bubbleWrap = document.createElement("div");
      bubbleWrap.className = "chat-bubble-wrap";

      const nameEl = document.createElement("span");
      nameEl.className = "chat-name";
      nameEl.textContent = normalized.senderName;

      const bubbleRow = document.createElement("div");
      bubbleRow.className = "chat-bubble-row";

      const bubble = document.createElement("div");
      bubble.className = "chat-bubble";
      bubble.textContent = normalized.text;

      const timeEl = document.createElement("span");
      timeEl.className = "chat-time";
      timeEl.textContent = formatTime(normalized.timestamp);

      bubbleRow.appendChild(bubble);
      bubbleRow.appendChild(timeEl);
      bubbleWrap.appendChild(nameEl);
      bubbleWrap.appendChild(bubbleRow);
      line.appendChild(bubbleWrap);

      (renderOptions.appendTarget || messagesEl).appendChild(line);
      if (!renderOptions.deferMaintenance) {
        trimDomMessages();
      }

      if (!renderOptions.deferScroll && shouldScroll) {
        messagesEl.scrollTop = messagesEl.scrollHeight;
      }

      const fromHistory = Boolean(renderOptions.fromHistory);
      if (core.shouldMarkUnread({ isOpen: panelOpen, isSelf: normalized.isSelf, fromHistory })) {
        setUnreadDot(true);
      }
    }

    function clearMessages() {
      messagesEl.textContent = "";
      messageDeduplicator.clear();
    }

    function handlePayload(payload, setStatus) {
      if (!payload || typeof payload !== "object") {
        return;
      }

      if (payload.type === "history" && Array.isArray(payload.messages)) {
        clearMessages();
        const appendTarget = typeof document.createDocumentFragment === "function"
          ? document.createDocumentFragment()
          : messagesEl;
        payload.messages.forEach((message) => appendMessage(message, {
          appendTarget,
          deferMaintenance: true,
          deferScroll: true,
          fromHistory: true,
        }));
        if (appendTarget !== messagesEl) {
          messagesEl.appendChild(appendTarget);
        }
        pruneOldMessages();
        trimDomMessages();
        messagesEl.scrollTop = messagesEl.scrollHeight;
        return;
      }

      if (payload.type === "status") {
        if (payload.status === "connected") {
          setStatus("已连接", "connected");
        }
        return;
      }

      if (payload.type === "error") {
        const errorText =
          (typeof globalThis !== "undefined" &&
            globalThis.PlayerFacingCopy &&
            typeof globalThis.PlayerFacingCopy.browserErrorMessage === "function" &&
            globalThis.PlayerFacingCopy.browserErrorMessage(payload.message, "消息发送失败，请稍后重试")) ||
          payload.message ||
          "消息发送失败，请稍后重试";
        appendSystem(errorText, { kind: "error" });
        return;
      }

      if (payload.type === "message") {
        appendMessage(payload);
      }
    }

    return {
      appendSystem,
      clearMessages,
      handlePayload,
      pruneOldMessages,
    };
  }

  return { createRenderer };
});
