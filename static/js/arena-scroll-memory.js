(function (globalScope) {
  "use strict";

  var DEFAULT_TTL_MS = 5 * 60 * 1000;

  function getScrollContainer() {
    return document.querySelector("main.content-area");
  }

  function mirrorFlashMessagesToToast() {
    var flashes = document.querySelectorAll(".flash-messages .flash:not(.global-announcement-banner)");
    if (!flashes.length) {
      return;
    }
    var titles = {
      success: "操作成功",
      error: "操作失败",
      warning: "提示",
      info: "提示",
    };
    flashes.forEach(function (flashEl) {
      var text = (flashEl.textContent || "").trim();
      if (!text) {
        return;
      }
      var type = "info";
      if (flashEl.classList.contains("error")) {
        type = "error";
      } else if (flashEl.classList.contains("warning")) {
        type = "warning";
      } else if (flashEl.classList.contains("success")) {
        type = "success";
      }
      if (typeof window.showGameToast === "function") {
        window.showGameToast({ title: titles[type] || "提示", body: text, kind: type, duration: 4800 });
        return;
      }
      var toastContainer = document.getElementById("toast-container");
      if (!toastContainer) {
        return;
      }
      var toast = document.createElement("div");
      toast.className = "toast toast-" + type;
      if (typeof toast.setAttribute === "function") {
        toast.setAttribute("role", "status");
        toast.setAttribute("aria-live", "polite");
      }

      var contentEl = document.createElement("div");
      contentEl.className = "toast-content";
      var titleEl = document.createElement("div");
      titleEl.className = "toast-title";
      titleEl.textContent = titles[type] || "提示";
      var bodyEl = document.createElement("div");
      bodyEl.className = "toast-body";
      bodyEl.textContent = text;
      contentEl.appendChild(titleEl);
      contentEl.appendChild(bodyEl);

      var dismiss = function () {
        toast.classList.add("toast-leaving");
        window.setTimeout(function () {
          toast.remove();
        }, 300);
      };

      var closeBtn = document.createElement("button");
      closeBtn.type = "button";
      closeBtn.className = "toast-close";
      if (typeof closeBtn.setAttribute === "function") {
        closeBtn.setAttribute("aria-label", "关闭通知");
      }
      closeBtn.textContent = "×";
      if (typeof closeBtn.addEventListener === "function") {
        closeBtn.addEventListener("click", dismiss);
      }

      toast.appendChild(contentEl);
      toast.appendChild(closeBtn);
      toastContainer.appendChild(toast);
      window.setTimeout(dismiss, 4800);
    });
  }

  function save(storageKey, options) {
    if (!storageKey || typeof window.sessionStorage === "undefined") {
      return;
    }
    try {
      var container = getScrollContainer();
      var payload = {
        pathname: window.location.pathname,
        contentTop: container ? Math.max(0, Math.round(container.scrollTop)) : 0,
        windowY: Math.max(0, Math.round(window.scrollY || window.pageYOffset || 0)),
        showFlashToast: Boolean(options && options.showFlashToast),
        ts: Date.now(),
      };
      window.sessionStorage.setItem(storageKey, JSON.stringify(payload));
    } catch (_err) {
      // 忽略隐私模式等 sessionStorage 写入限制
    }
  }

  function applyScroll(contentTop, windowY) {
    var container = getScrollContainer();
    if (container && contentTop > 0) {
      container.scrollTop = contentTop;
    }
    if (windowY > 0) {
      window.scrollTo(0, windowY);
    }
  }

  function restore(storageKey, options) {
    if (!storageKey || typeof window.sessionStorage === "undefined") {
      return false;
    }
    var raw;
    try {
      raw = window.sessionStorage.getItem(storageKey);
      if (raw !== null) {
        window.sessionStorage.removeItem(storageKey);
      }
    } catch (_err) {
      return false;
    }
    if (!raw) {
      return false;
    }
    var payload;
    try {
      payload = JSON.parse(raw);
    } catch (_err) {
      return false;
    }
    if (!payload || payload.pathname !== window.location.pathname) {
      return false;
    }
    var ttlMs = (options && options.ttlMs) || DEFAULT_TTL_MS;
    if (typeof payload.ts !== "number" || Date.now() - payload.ts > ttlMs) {
      return false;
    }
    var contentTop = Number(payload.contentTop) || 0;
    var windowY = Number(payload.windowY) || 0;
    if (contentTop <= 0 && windowY <= 0) {
      return false;
    }

    applyScroll(contentTop, windowY);
    if (typeof window.requestAnimationFrame === "function") {
      window.requestAnimationFrame(function () {
        applyScroll(contentTop, windowY);
      });
    }
    if (payload.showFlashToast && (contentTop > 80 || windowY > 80)) {
      mirrorFlashMessagesToToast();
    }
    return true;
  }

  globalScope.ArenaScrollMemory = {
    save: save,
    restore: restore,
  };
})(window);
