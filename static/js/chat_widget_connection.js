(function (root, factory) {
  const api = factory(root.WorldChatWidgetCore, root.WebSocketReconnectPolicy);

  if (typeof module === "object" && module.exports) {
    module.exports = api;
  }

  root.WorldChatWidgetConnection = api;
})(typeof globalThis !== "undefined" ? globalThis : this, function (core, sharedReconnectPolicyApi) {
  "use strict";

  if (!core) {
    throw new Error("WorldChatWidgetCore is required before loading WorldChatWidgetConnection");
  }

  const DEFAULT_PING_INTERVAL_MS = 25000;
  const STABLE_CONNECTION_DELAY_MS = 30000;

  function createConnectionController(config) {
    const wsUrl = config.wsUrl;
    const WebSocketCtor = config.WebSocketCtor;
    const renderer = config.renderer;
    const setStatus = config.setStatus;
    const onSendAck = typeof config.onSendAck === "function" ? config.onSendAck : null;
    const onNoTrumpet = typeof config.onNoTrumpet === "function" ? config.onNoTrumpet : null;
    const setTimeoutFn = config.setTimeoutFn || setTimeout;
    const clearTimeoutFn = config.clearTimeoutFn || clearTimeout;
    const setIntervalFn = config.setIntervalFn || setInterval;
    const clearIntervalFn = config.clearIntervalFn || clearInterval;
    const generateOperationId = config.generateOperationId || core.generateOperationId;
    const reconnectPolicyApi = config.reconnectPolicyApi || sharedReconnectPolicyApi;
    if (!reconnectPolicyApi) {
      throw new Error("WebSocketReconnectPolicy is required before creating a chat connection");
    }
    const reconnectPolicy = reconnectPolicyApi.createReconnectPolicy();
    const userIdValue = typeof config.userId === "number" ? config.userId : parseInt(config.userId || "0", 10);
    const userId = Number.isFinite(userIdValue) ? userIdValue : 0;
    const pingIntervalMs = Number.isFinite(config.pingIntervalMs)
      ? config.pingIntervalMs
      : DEFAULT_PING_INTERVAL_MS;
    const connectTimeoutMs = Number.isFinite(config.connectTimeoutMs) && config.connectTimeoutMs > 0
      ? config.connectTimeoutMs
      : 0;
    const pongTimeoutMs = Number.isFinite(config.pongTimeoutMs) && config.pongTimeoutMs > 0
      ? config.pongTimeoutMs
      : 0;
    const minWakeIntervalMs = Number.isFinite(config.minWakeIntervalMs) && config.minWakeIntervalMs > 0
      ? config.minWakeIntervalMs
      : 1500;
    const nowFn = typeof config.nowFn === "function" ? config.nowFn : () => Date.now();

    let socket = null;
    let reconnectTimer = null;
    let stabilityTimer = null;
    let pingTimer = null;
    let connectTimeoutTimer = null;
    let pongTimeoutTimer = null;
    let disposed = false;
    let suspended = false;
    let terminal = false;
    let lastTerminalMessage = "";
    let lastWakeAt = -Infinity;
    const pendingOperations = new Map();

    function resolveTerminalMessage(closeCode) {
      const code = Number(closeCode);
      if (code === 4401 || code === 4403) {
        return "登录状态已失效，世界频道已断开，请刷新页面或重新登录后再试";
      }
      if (code === 4413 || code === 1009) {
        return "消息过长导致连接断开，请刷新页面后重新进入";
      }
      return "世界频道已断开，请刷新页面后重试";
    }

    function sendOperation(operation) {
      socket.send(
        JSON.stringify({
          type: "send",
          text: operation.text,
          operation_id: operation.operationId,
        })
      );
    }

    function clearMatchingPending(payload) {
      if (!payload || typeof payload !== "object") return;
      if (payload.type !== "send_ack" && payload.type !== "message" && payload.type !== "error") {
        return;
      }
      const operationId = payload.operation_id != null ? String(payload.operation_id) : "";
      if (!operationId) return;
      if (payload.type === "message") {
        const sender = payload.sender && typeof payload.sender === "object" ? payload.sender : {};
        const senderIdValue = typeof sender.id === "number" ? sender.id : parseInt(sender.id || "0", 10);
        if (!userId || !Number.isFinite(senderIdValue) || senderIdValue !== userId) return;
      }
      pendingOperations.delete(operationId);
    }

    function clearReconnectTimer() {
      if (reconnectTimer === null) return;
      clearTimeoutFn(reconnectTimer);
      reconnectTimer = null;
    }

    function clearStabilityTimer() {
      if (stabilityTimer === null) return;
      clearTimeoutFn(stabilityTimer);
      stabilityTimer = null;
    }

    function clearPingTimer() {
      if (!pingTimer) return;
      clearIntervalFn(pingTimer);
      pingTimer = null;
    }

    function clearConnectTimeoutTimer() {
      if (connectTimeoutTimer === null) return;
      clearTimeoutFn(connectTimeoutTimer);
      connectTimeoutTimer = null;
    }

    function clearPongTimeoutTimer() {
      if (pongTimeoutTimer === null) return;
      clearTimeoutFn(pongTimeoutTimer);
      pongTimeoutTimer = null;
    }

    function forceCloseStaleSocket(targetSocket) {
      if (disposed || suspended || socket !== targetSocket) return;
      clearPingTimer();
      clearStabilityTimer();
      clearConnectTimeoutTimer();
      clearPongTimeoutTimer();
      socket = null;
      try {
        targetSocket.close();
      } catch (_closeError) {
        // ignore close failures on half-open sockets
      }
      setStatus("已断开", "disconnected");
      scheduleReconnect(1006);
    }

    function sendHeartbeatPing(targetSocket) {
      if (disposed || suspended || socket !== targetSocket || targetSocket.readyState !== WebSocketCtor.OPEN) {
        return;
      }
      try {
        targetSocket.send(JSON.stringify({ type: "ping" }));
      } catch (_error) {
        forceCloseStaleSocket(targetSocket);
        return;
      }
      if (pongTimeoutMs > 0 && pongTimeoutTimer === null) {
        const scheduledTimer = setTimeoutFn(() => {
          if (disposed || suspended || socket !== targetSocket || pongTimeoutTimer !== scheduledTimer) return;
          pongTimeoutTimer = null;
          forceCloseStaleSocket(targetSocket);
        }, pongTimeoutMs);
        pongTimeoutTimer = scheduledTimer;
      }
    }

    function scheduleReconnect(closeCode) {
      if (disposed || suspended || reconnectTimer !== null) return;
      if (!reconnectPolicy.shouldReconnect(closeCode)) {
        terminal = true;
        lastTerminalMessage = resolveTerminalMessage(closeCode);
        if (renderer && typeof renderer.appendSystem === "function") {
          renderer.appendSystem(lastTerminalMessage, { kind: "error" });
        }
        return;
      }
      setStatus("重连中…", "connecting");

      const scheduledTimer = setTimeoutFn(() => {
        if (disposed || suspended || reconnectTimer !== scheduledTimer) return;
        reconnectTimer = null;
        connect();
      }, reconnectPolicy.nextDelay(closeCode));
      reconnectTimer = scheduledTimer;
    }

    function connect() {
      if (disposed || suspended || terminal) return;
      if (reconnectTimer !== null) return;
      if (socket && (socket.readyState === WebSocketCtor.OPEN || socket.readyState === WebSocketCtor.CONNECTING)) {
        return;
      }

      clearReconnectTimer();
      clearStabilityTimer();
      clearPingTimer();
      clearConnectTimeoutTimer();
      clearPongTimeoutTimer();
      setStatus("连接中", "connecting");

      const currentSocket = new WebSocketCtor(wsUrl);
      socket = currentSocket;

      if (connectTimeoutMs > 0) {
        const scheduledConnectTimer = setTimeoutFn(() => {
          if (disposed || suspended || socket !== currentSocket || connectTimeoutTimer !== scheduledConnectTimer) {
            return;
          }
          connectTimeoutTimer = null;
          if (currentSocket.readyState === WebSocketCtor.CONNECTING) {
            forceCloseStaleSocket(currentSocket);
          }
        }, connectTimeoutMs);
        connectTimeoutTimer = scheduledConnectTimer;
      }

      currentSocket.onopen = () => {
        if (disposed || socket !== currentSocket) return;
        clearConnectTimeoutTimer();
        clearPongTimeoutTimer();
        setStatus("已连接", "connected");
        clearPingTimer();
        for (const operation of pendingOperations.values()) {
          try {
            sendOperation(operation);
          } catch (_error) {
            try {
              currentSocket.close();
            } catch (_closeError) {
              socket = null;
              scheduleReconnect(1006);
            }
            return;
          }
        }
        pingTimer = setIntervalFn(() => {
          sendHeartbeatPing(currentSocket);
        }, pingIntervalMs);
        const scheduledTimer = setTimeoutFn(() => {
          if (socket !== currentSocket || stabilityTimer !== scheduledTimer) return;
          stabilityTimer = null;
          reconnectPolicy.markStable();
        }, STABLE_CONNECTION_DELAY_MS);
        stabilityTimer = scheduledTimer;
      };

      currentSocket.onmessage = (event) => {
        if (disposed || socket !== currentSocket) return;
        clearPongTimeoutTimer();
        try {
          const payload = JSON.parse(event.data);
          clearMatchingPending(payload);
          if (payload && payload.type === "send_ack" && onSendAck) {
            onSendAck(payload);
          } else if (payload && payload.type === "error" && payload.code === "no_trumpet" && onNoTrumpet) {
            onNoTrumpet(payload);
          }
          renderer.handlePayload(payload, setStatus);
        } catch (_error) {
          // ignore malformed messages
        }
      };

      currentSocket.onclose = (event) => {
        if (disposed || socket !== currentSocket) return;
        clearPingTimer();
        clearStabilityTimer();
        clearConnectTimeoutTimer();
        clearPongTimeoutTimer();
        setStatus("已断开", "disconnected");
        scheduleReconnect(event && event.code);
      };

      currentSocket.onerror = () => {
        if (disposed || socket !== currentSocket) return;
        try {
          currentSocket.close();
        } catch (_error) {
          // ignore
        }
      };
    }

    function sendText(text) {
      if (!text || disposed || suspended) return false;
      if (terminal) {
        if (renderer && typeof renderer.appendSystem === "function") {
          renderer.appendSystem(lastTerminalMessage || "世界频道已断开，请刷新页面后重试", { kind: "error" });
        }
        return false;
      }

      if (!socket || socket.readyState !== WebSocketCtor.OPEN) {
        renderer.appendSystem("未连接到世界频道，正在重连…", { kind: "error" });
        connect();
        return false;
      }

      try {
        const operationId = String(generateOperationId());
        const operation = { operationId, text };
        pendingOperations.set(operationId, operation);
        try {
          sendOperation(operation);
        } catch (error) {
          pendingOperations.delete(operationId);
          throw error;
        }
        return true;
      } catch (_error) {
        renderer.appendSystem("发送失败，请稍后再试", { kind: "error" });
        return false;
      }
    }

    function suspend() {
      if (suspended) return;
      suspended = true;
      clearReconnectTimer();
      clearStabilityTimer();
      clearPingTimer();
      clearConnectTimeoutTimer();
      clearPongTimeoutTimer();

      const currentSocket = socket;
      socket = null;
      if (
        currentSocket &&
        (currentSocket.readyState === WebSocketCtor.OPEN || currentSocket.readyState === WebSocketCtor.CONNECTING)
      ) {
        try {
          currentSocket.close();
        } catch (_error) {
          // ignore
        }
      }
    }

    function resume() {
      if (disposed || !suspended) return;
      suspended = false;
      connect();
    }

    function wake() {
      if (disposed || suspended || terminal) return false;
      const now = Number(nowFn());
      if (Number.isFinite(now) && now - lastWakeAt < minWakeIntervalMs) {
        return false;
      }
      if (socket && socket.readyState === WebSocketCtor.OPEN) {
        lastWakeAt = Number.isFinite(now) ? now : 0;
        sendHeartbeatPing(socket);
        return true;
      }
      if (socket && socket.readyState === WebSocketCtor.CONNECTING) {
        return false;
      }
      lastWakeAt = Number.isFinite(now) ? now : 0;
      clearReconnectTimer();
      connect();
      return true;
    }

    function teardown() {
      disposed = true;
      suspend();
    }

    return {
      connect,
      suspend,
      resume,
      wake,
      sendText,
      teardown,
    };
  }

  return {
    createConnectionController,
  };
});
