(function (root, factory) {
  const api = factory(root.WorldChatWidgetCore);

  if (typeof module === "object" && module.exports) {
    module.exports = api;
  }

  root.WorldChatWidgetLayout = api;
})(typeof globalThis !== "undefined" ? globalThis : this, function (core) {
  "use strict";

  if (!core) {
    throw new Error("WorldChatWidgetCore is required before loading WorldChatWidgetLayout");
  }

  const DEFAULT_EDGE_MARGIN_PX = 8;
  const DEFAULT_DRAG_THRESHOLD_PX = 6;
  const DEFAULT_RESIZE_DELAY_MS = 100;

  function throttle(fn, delay, options) {
    let lastCall = 0;
    let timeoutId = null;
    const setTimeoutFn = options && options.setTimeoutFn ? options.setTimeoutFn : setTimeout;
    const clearTimeoutFn = options && options.clearTimeoutFn ? options.clearTimeoutFn : clearTimeout;

    return function throttled(...args) {
      const now = Date.now();
      const remaining = delay - (now - lastCall);
      if (remaining <= 0) {
        if (timeoutId) {
          clearTimeoutFn(timeoutId);
          timeoutId = null;
        }
        lastCall = now;
        fn.apply(this, args);
        return;
      }

      if (timeoutId) {
        return;
      }

      timeoutId = setTimeoutFn(() => {
        lastCall = Date.now();
        timeoutId = null;
        fn.apply(this, args);
      }, remaining);
    };
  }

  function clampWidgetPosition(rectLike, viewportWidth, viewportHeight, edgeMarginPx) {
    const margin = Number.isFinite(edgeMarginPx) ? edgeMarginPx : DEFAULT_EDGE_MARGIN_PX;
    const width = rectLike && Number.isFinite(rectLike.width) ? rectLike.width : 0;
    const height = rectLike && Number.isFinite(rectLike.height) ? rectLike.height : 0;
    const left = rectLike && Number.isFinite(rectLike.left) ? rectLike.left : 0;
    const top = rectLike && Number.isFinite(rectLike.top) ? rectLike.top : 0;

    return {
      left: core.clamp(left, margin, viewportWidth - width - margin),
      top: core.clamp(top, margin, viewportHeight - height - margin),
    };
  }

  function createLayoutController(config) {
    const widget = config.widget;
    const fab = config.fab;
    const panel = config.panel;
    const windowObj = config.windowObj || window;
    const localStorageLike = config.localStorageLike || localStorage;
    const storagePosKey = config.storagePosKey;
    const getIsOpen = config.getIsOpen;
    const edgeMarginPx = Number.isFinite(config.edgeMarginPx) ? config.edgeMarginPx : DEFAULT_EDGE_MARGIN_PX;
    const dragThresholdPx = Number.isFinite(config.dragThresholdPx)
      ? config.dragThresholdPx
      : DEFAULT_DRAG_THRESHOLD_PX;
    const resizeDelayMs = Number.isFinite(config.resizeDelayMs) ? config.resizeDelayMs : DEFAULT_RESIZE_DELAY_MS;
    const setTimeoutFn = config.setTimeoutFn || setTimeout;
    const clearTimeoutFn = config.clearTimeoutFn || clearTimeout;

    let dragState = null;
    let dragRafId = null;
    let pendingDragPos = null;
    let suppressClickUntil = 0;

    function applyWidgetPos(left, top) {
      widget.style.left = `${Math.round(left)}px`;
      widget.style.top = `${Math.round(top)}px`;
      widget.style.right = "auto";
      widget.style.bottom = "auto";
    }

    function ensureWidgetInViewport() {
      if (!widget.style.left || !widget.style.top) return;
      const rect = widget.getBoundingClientRect();
      const nextPos = clampWidgetPosition(rect, windowObj.innerWidth, windowObj.innerHeight, edgeMarginPx);
      applyWidgetPos(nextPos.left, nextPos.top);
    }

    function saveWidgetPos() {
      try {
        const rect = widget.getBoundingClientRect();
        const payload = core.serializeStoredPosition(rect);
        if (!payload) return;
        localStorageLike.setItem(storagePosKey, payload);
      } catch (_error) {
        // ignore storage failures
      }
    }

    function loadWidgetPos() {
      try {
        const pos = core.parseStoredPosition(localStorageLike.getItem(storagePosKey));
        if (!pos) return;
        applyWidgetPos(pos.left, pos.top);
        ensureWidgetInViewport();
      } catch (_error) {
        // ignore storage failures
      }
    }

    function layoutPanel() {
      if (!getIsOpen()) return;

      const margin = edgeMarginPx;
      const vw = windowObj.innerWidth;
      const vh = windowObj.innerHeight;
      const fabRect = fab.getBoundingClientRect();
      const panelRect = panel.getBoundingClientRect();
      const panelWidth = panelRect.width;
      const panelHeight = panelRect.height;

      const availableAbove = fabRect.top - margin;
      const availableBelow = vh - fabRect.bottom - margin;
      const placeBelow = fabRect.bottom - 66 - panelHeight < margin && availableBelow > availableAbove;

      // 默认右对齐（right: 0），若左侧溢出视口且左对齐不超出右边界则切左对齐
      let alignLeft = false;
      if (fabRect.right - panelWidth < margin && fabRect.left + panelWidth <= vw - margin) {
        alignLeft = true;
      }

      panel.style.left = alignLeft ? "0" : "auto";
      panel.style.right = alignLeft ? "auto" : "0";
      panel.style.top = placeBelow ? "66px" : "auto";
      panel.style.bottom = placeBelow ? "auto" : "66px";
    }

    function cancelPendingDragFrame() {
      if (dragRafId !== null && typeof windowObj.cancelAnimationFrame === "function") {
        windowObj.cancelAnimationFrame(dragRafId);
      }
      dragRafId = null;
      pendingDragPos = null;
    }

    function flushDragPosition() {
      dragRafId = null;
      if (!pendingDragPos) return;
      const { left, top } = pendingDragPos;
      pendingDragPos = null;
      applyWidgetPos(left, top);
      layoutPanel();
    }

    function removeDragListeners() {
      windowObj.removeEventListener("pointermove", onDragMove);
      windowObj.removeEventListener("pointerup", onDragEnd);
      windowObj.removeEventListener("pointercancel", onDragEnd);
    }

    function onDragMove(event) {
      if (!dragState || event.pointerId !== dragState.pointerId) return;

      const dx = event.clientX - dragState.startX;
      const dy = event.clientY - dragState.startY;

      if (!dragState.moved) {
        if (Math.abs(dx) < dragThresholdPx && Math.abs(dy) < dragThresholdPx) return;
        dragState.moved = true;
        suppressClickUntil = Date.now() + 400;
      }

      event.preventDefault();

      const width = dragState.originRect.width;
      const height = dragState.originRect.height;
      const nextLeft = core.clamp(
        dragState.originRect.left + dx,
        edgeMarginPx,
        windowObj.innerWidth - width - edgeMarginPx
      );
      const nextTop = core.clamp(
        dragState.originRect.top + dy,
        edgeMarginPx,
        windowObj.innerHeight - height - edgeMarginPx
      );

      pendingDragPos = { left: nextLeft, top: nextTop };
      if (typeof windowObj.requestAnimationFrame === "function") {
        if (dragRafId === null) {
          dragRafId = windowObj.requestAnimationFrame(flushDragPosition);
        }
      } else {
        flushDragPosition();
      }
    }

    function onDragEnd(event) {
      if (!dragState || event.pointerId !== dragState.pointerId) return;

      try {
        dragState.handle.releasePointerCapture(event.pointerId);
      } catch (_error) {
        // ignore
      }

      if (pendingDragPos) {
        flushDragPosition();
      } else {
        cancelPendingDragFrame();
      }

      const moved = !!dragState.moved;
      dragState = null;

      widget.classList.remove("is-dragging");
      removeDragListeners();

      if (moved) {
        saveWidgetPos();
        ensureWidgetInViewport();
        layoutPanel();
      }
    }

    function handlePointerDown(event, handle) {
      if (event.pointerType === "mouse" && event.button !== 0) return;
      if (dragState) return;

      dragState = {
        pointerId: event.pointerId,
        handle,
        startX: event.clientX,
        startY: event.clientY,
        originRect: widget.getBoundingClientRect(),
        moved: false,
      };

      widget.classList.add("is-dragging");
      try {
        handle.setPointerCapture(event.pointerId);
      } catch (_error) {
        // ignore
      }

      windowObj.addEventListener("pointermove", onDragMove, { passive: false });
      windowObj.addEventListener("pointerup", onDragEnd);
      windowObj.addEventListener("pointercancel", onDragEnd);
    }

    function shouldSuppressClick(now) {
      const currentTime = Number.isFinite(now) ? now : Date.now();
      return currentTime < suppressClickUntil;
    }

    const onResize = throttle(
      function handleResize() {
        ensureWidgetInViewport();
        layoutPanel();
      },
      resizeDelayMs,
      { setTimeoutFn, clearTimeoutFn }
    );
    windowObj.addEventListener("resize", onResize);

    function teardown() {
      cancelPendingDragFrame();
      removeDragListeners();
      windowObj.removeEventListener("resize", onResize);
      widget.classList.remove("is-dragging");
      dragState = null;
    }

    return {
      handlePointerDown,
      layoutPanel,
      loadWidgetPos,
      shouldSuppressClick,
      teardown,
    };
  }

  return {
    DEFAULT_DRAG_THRESHOLD_PX,
    DEFAULT_EDGE_MARGIN_PX,
    clampWidgetPosition,
    createLayoutController,
    throttle,
  };
});
