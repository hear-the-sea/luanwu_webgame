(function (root, factory) {
  const api = factory();

  if (typeof module === "object" && module.exports) {
    module.exports = api;
  }

  root.WebSocketReconnectPolicy = api;
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";

  const CLOSE_CODES = Object.freeze({
    AUTHENTICATION_REQUIRED: 4401,
    INVALID_SESSION: 4403,
    CAPACITY_LIMIT_REACHED: 4429,
    SERVICE_UNAVAILABLE: 4503,
    // Browser-observed only; servers must never send reserved code 1006.
    ABNORMAL_CLOSURE: 1006,
  });
  // Keep CLOSE_CODES keys stable for existing callers/tests; treat oversized-frame closes as terminal.
  const PAYLOAD_TOO_LARGE_CLOSE_CODE = 4413;
  const MESSAGE_TOO_BIG_CLOSE_CODE = 1009;
  const TERMINAL_CLOSE_CODES = new Set([
    CLOSE_CODES.AUTHENTICATION_REQUIRED,
    CLOSE_CODES.INVALID_SESSION,
    PAYLOAD_TOO_LARGE_CLOSE_CODE,
    MESSAGE_TOO_BIG_CLOSE_CODE,
  ]);
  const FAST_RETRY_LIMIT = 5;
  const DEFAULT_TRANSIENT_BASE_MS = 2000;
  const DEFAULT_TRANSIENT_MAX_MS = 15000;
  const DEFAULT_PERSISTENT_MAX_MS = 60000;
  const DEFAULT_STABLE_CONNECTION_DELAY_MS = 30000;

  function normalizePositiveNumber(value, fallback) {
    return Number.isFinite(value) && value > 0 ? value : fallback;
  }

  function createReconnectPolicy(options = {}) {
    const randomFn = typeof options.randomFn === "function" ? options.randomFn : Math.random;
    const transientBaseMs = normalizePositiveNumber(
      options.transientBaseMs,
      DEFAULT_TRANSIENT_BASE_MS,
    );
    const transientMaxMs = Math.max(
      transientBaseMs,
      normalizePositiveNumber(options.transientMaxMs, DEFAULT_TRANSIENT_MAX_MS),
    );
    let transientDelayMs = transientBaseMs;
    let persistentDelayMs = transientBaseMs;
    const persistentMaxMs = Math.max(transientBaseMs, DEFAULT_PERSISTENT_MAX_MS);
    let fastRetryCount = 0;

    function randomUnit() {
      return Math.min(1, Math.max(0, Number(randomFn()) || 0));
    }

    function shouldReconnect(closeCode) {
      return !TERMINAL_CLOSE_CODES.has(Number(closeCode));
    }

    function nextDelay(closeCode) {
      const persistentFailure = [
        CLOSE_CODES.CAPACITY_LIMIT_REACHED,
        CLOSE_CODES.ABNORMAL_CLOSURE,
      ].includes(Number(closeCode));
      if (
        persistentFailure &&
        fastRetryCount < FAST_RETRY_LIMIT
      ) {
        fastRetryCount += 1;
        return Math.round(1000 + randomUnit() * 1000);
      }

      const maxMs = persistentFailure ? persistentMaxMs : transientMaxMs;
      const nextDelayMs = persistentFailure ? persistentDelayMs : transientDelayMs;
      const delay = Math.min(maxMs, Math.round(nextDelayMs * (0.9 + randomUnit() * 0.2)));
      if (persistentFailure) {
        persistentDelayMs = Math.min(persistentDelayMs * 2, maxMs);
      } else {
        transientDelayMs = Math.min(transientDelayMs * 2, maxMs);
      }
      return delay;
    }

    function markStable() {
      transientDelayMs = transientBaseMs;
      persistentDelayMs = transientBaseMs;
      fastRetryCount = 0;
    }

    return {
      markStable,
      nextDelay,
      shouldReconnect,
    };
  }

  function createManagedWebSocket(options = {}) {
    const wsUrl = options.wsUrl;
    const WebSocketCtor = options.WebSocketCtor || (typeof WebSocket !== "undefined" ? WebSocket : null);
    const setTimeoutFn = options.setTimeoutFn || setTimeout;
    const clearTimeoutFn = options.clearTimeoutFn || clearTimeout;
    const reconnectPolicy = options.reconnectPolicy || createReconnectPolicy(options.policyOptions);
    const stableDelayMs = normalizePositiveNumber(
      options.stableDelayMs,
      DEFAULT_STABLE_CONNECTION_DELAY_MS,
    );
    const closeOnError = Boolean(options.closeOnError);
    const nowFn = typeof options.nowFn === "function" ? options.nowFn : () => Date.now();
    const minWakeIntervalMs = normalizePositiveNumber(options.minWakeIntervalMs, 1500);

    let socket = null;
    let reconnectTimer = null;
    let stabilityTimer = null;
    let suspended = false;
    let terminal = false;
    let lastWakeAt = -Infinity;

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

    function connect() {
      if (suspended || terminal || !WebSocketCtor) return;
      if (socket && (socket.readyState === WebSocketCtor.OPEN || socket.readyState === WebSocketCtor.CONNECTING)) {
        return;
      }
      clearReconnectTimer();

      let currentSocket;
      try {
        currentSocket = new WebSocketCtor(wsUrl);
      } catch (error) {
        if (typeof options.onCreateError === "function") {
          options.onCreateError(error);
        }
        return;
      }
      socket = currentSocket;

      currentSocket.onopen = (event) => {
        if (socket !== currentSocket || suspended) return;
        if (typeof options.onOpen === "function") {
          options.onOpen(event, currentSocket);
        }
        clearStabilityTimer();
        const scheduledTimer = setTimeoutFn(() => {
          if (socket !== currentSocket || stabilityTimer !== scheduledTimer) return;
          stabilityTimer = null;
          reconnectPolicy.markStable();
          if (typeof options.onStable === "function") {
            options.onStable(currentSocket);
          }
        }, stableDelayMs);
        stabilityTimer = scheduledTimer;
      };

      currentSocket.onmessage = (event) => {
        if (socket !== currentSocket || suspended) return;
        if (typeof options.onMessage === "function") {
          options.onMessage(event, currentSocket);
        }
      };

      currentSocket.onerror = (error) => {
        if (socket !== currentSocket || suspended) return;
        if (typeof options.onError === "function") {
          options.onError(error, currentSocket);
        }
        if (closeOnError) {
          try {
            currentSocket.close();
          } catch (_closeError) {
            // ignore
          }
        }
      };

      currentSocket.onclose = (event) => {
        if (socket !== currentSocket || suspended) return;
        socket = null;
        clearStabilityTimer();
        const closeCode = event && event.code;
        if (typeof options.onClose === "function") {
          options.onClose(event, currentSocket);
        }
        if (suspended) return;
        if (!reconnectPolicy.shouldReconnect(closeCode)) {
          terminal = true;
          clearReconnectTimer();
          return;
        }
        if (reconnectTimer !== null) return;
        const scheduledTimer = setTimeoutFn(() => {
          if (suspended || terminal || socket !== null || reconnectTimer !== scheduledTimer) return;
          reconnectTimer = null;
          connect();
        }, reconnectPolicy.nextDelay(closeCode));
        reconnectTimer = scheduledTimer;
      };
    }

    function suspend() {
      if (suspended) return;
      suspended = true;
      clearReconnectTimer();
      clearStabilityTimer();
      const currentSocket = socket;
      socket = null;
      if (
        currentSocket &&
        WebSocketCtor &&
        (currentSocket.readyState === WebSocketCtor.OPEN || currentSocket.readyState === WebSocketCtor.CONNECTING)
      ) {
        try {
          currentSocket.close();
        } catch (_error) {
          // The page has already released its reference and timers.
        }
      }
    }

    function resume() {
      if (!suspended) return;
      suspended = false;
      if (typeof options.onResume === "function") {
        options.onResume();
      }
      connect();
    }

    function wake() {
      if (suspended || terminal || !WebSocketCtor) return false;
      if (socket && (socket.readyState === WebSocketCtor.OPEN || socket.readyState === WebSocketCtor.CONNECTING)) {
        return false;
      }
      const now = Number(nowFn());
      if (Number.isFinite(now) && now - lastWakeAt < minWakeIntervalMs) {
        return false;
      }
      lastWakeAt = Number.isFinite(now) ? now : 0;
      if (typeof options.onResume === "function") {
        options.onResume();
      }
      connect();
      return true;
    }

    return {
      connect,
      suspend,
      resume,
      wake,
    };
  }

  return {
    CLOSE_CODES,
    createReconnectPolicy,
    createManagedWebSocket,
  };
});
