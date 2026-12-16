(function (root, factory) {
  const api = factory();

  if (typeof module === "object" && module.exports) {
    module.exports = api;
  }

  root.LoginPage = api;

  if (typeof document !== "undefined" && typeof window !== "undefined") {
    const start = () => api.initLoginPage({ documentObj: document, windowObj: window });
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", start, { once: true });
    } else {
      start();
    }
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";

  const DEFAULT_SUBMITTING_TEXT = "登录中…";
  const DEFAULT_RESET_DELAY_MS = 15000;
  // 与 Django CsrfViewMiddleware 一致：仅同步 32 位 secret 或 64 位 masked token（字母数字）。
  const VALID_CSRF_TOKEN_RE = /^(?:[A-Za-z0-9]{32}|[A-Za-z0-9]{64})$/;

  function readCsrfCookie(cookieString) {
    if (typeof cookieString !== "string" || !cookieString) {
      return "";
    }
    const parts = cookieString.split(";");
    for (let index = 0; index < parts.length; index += 1) {
      const part = parts[index].trim();
      if (part.startsWith("csrftoken=")) {
        const rawValue = part.slice("csrftoken=".length);
        try {
          return decodeURIComponent(rawValue);
        } catch (_error) {
          return rawValue;
        }
      }
    }
    return "";
  }

  function isValidCsrfToken(token) {
    return typeof token === "string" && VALID_CSRF_TOKEN_RE.test(token);
  }

  function initLoginPage(options) {
    const opts = options || {};
    const documentObj = opts.documentObj || (typeof document !== "undefined" ? document : null);
    const windowObj = opts.windowObj || (typeof window !== "undefined" ? window : null);
    if (!documentObj) {
      return null;
    }

    let forms = [];
    if (typeof documentObj.querySelectorAll === "function") {
      forms = Array.from(documentObj.querySelectorAll("form[data-login-form]"));
    } else if (typeof documentObj.querySelector === "function") {
      const single = documentObj.querySelector("form[data-login-form]");
      if (single) {
        forms = [single];
      }
    }
    if (!forms.length) {
      return null;
    }

    const setTimeoutFn = opts.setTimeoutFn || (windowObj && windowObj.setTimeout ? windowObj.setTimeout.bind(windowObj) : setTimeout);
    const clearTimeoutFn = opts.clearTimeoutFn || (windowObj && windowObj.clearTimeout ? windowObj.clearTimeout.bind(windowObj) : clearTimeout);
    const resetDelayMs = typeof opts.resetDelayMs === "number" && opts.resetDelayMs > 0
      ? opts.resetDelayMs
      : DEFAULT_RESET_DELAY_MS;

    const boundForms = [];

    forms.forEach((form) => {
      if (!form) {
        return;
      }
      if (!form.dataset) {
        form.dataset = {};
      }
      if (form.dataset.loginBound === "1") {
        return;
      }
      form.dataset.loginBound = "1";

      const submitButton = typeof form.querySelector === "function"
        ? form.querySelector('button[data-login-submit], button[type="submit"]')
        : null;
      if (submitButton) {
        if (!submitButton.dataset) {
          submitButton.dataset = {};
        }
        if (!submitButton.dataset.originalText) {
          submitButton.dataset.originalText = submitButton.textContent || "登录";
        }
      }

      let resetTimerId = null;

      function clearResetTimer() {
        if (resetTimerId !== null && typeof clearTimeoutFn === "function") {
          clearTimeoutFn(resetTimerId);
        }
        resetTimerId = null;
      }

      function resetSubmittingState() {
        clearResetTimer();
        delete form.dataset.submitting;
        if (submitButton) {
          submitButton.disabled = false;
          if (submitButton.dataset && submitButton.dataset.originalText) {
            submitButton.textContent = submitButton.dataset.originalText;
          }
          if (typeof submitButton.removeAttribute === "function") {
            submitButton.removeAttribute("aria-busy");
          }
        }
      }

      function syncCsrfToken() {
        const currentCookie = readCsrfCookie(documentObj.cookie);
        if (!isValidCsrfToken(currentCookie)) {
          return false;
        }
        const csrfInput = typeof form.querySelector === "function"
          ? form.querySelector('input[name="csrfmiddlewaretoken"]')
          : null;
        if (csrfInput) {
          csrfInput.value = currentCookie;
        }
        const csrfMeta = typeof documentObj.querySelector === "function"
          ? documentObj.querySelector('meta[name="csrf-token"]')
          : null;
        if (csrfMeta && typeof csrfMeta.setAttribute === "function") {
          csrfMeta.setAttribute("content", currentCookie);
        }
        return true;
      }

      function handleSubmit(event) {
        if (form.dataset.submitting === "1") {
          if (event && typeof event.preventDefault === "function") {
            event.preventDefault();
          }
          return;
        }
        if (event && event.defaultPrevented) {
          return;
        }
        if (typeof form.checkValidity === "function" && !form.checkValidity()) {
          return;
        }

        // 提交瞬间将表单隐藏字段与浏览器当前 csrftoken Cookie 对齐，
        // 同时覆盖多标签页登录轮换与无 Cookie 首次并发开多页签的竞态。
        syncCsrfToken();
        form.dataset.submitting = "1";

        if (submitButton) {
          submitButton.disabled = true;
          submitButton.textContent = (submitButton.dataset && submitButton.dataset.submittingText) || DEFAULT_SUBMITTING_TEXT;
          if (typeof submitButton.setAttribute === "function") {
            submitButton.setAttribute("aria-busy", "true");
          }
        }

        clearResetTimer();
        if (typeof setTimeoutFn === "function") {
          resetTimerId = setTimeoutFn(() => {
            resetTimerId = null;
            resetSubmittingState();
          }, resetDelayMs);
        }
      }

      if (typeof form.addEventListener === "function") {
        form.addEventListener("submit", handleSubmit);
      }

      boundForms.push({
        form,
        handleSubmit,
        clearResetTimer,
        resetSubmittingState,
        syncCsrfToken,
      });
    });

    if (!boundForms.length) {
      return null;
    }

    function resetSubmittingState() {
      boundForms.forEach((entry) => entry.resetSubmittingState());
    }

    function syncCsrfToken() {
      return boundForms.some((entry) => entry.syncCsrfToken());
    }

    function handlePageShow(event) {
      resetSubmittingState();
      if (event && event.persisted) {
        if (windowObj && windowObj.location && typeof windowObj.location.reload === "function") {
          windowObj.location.reload();
        }
        return;
      }
      syncCsrfToken();
    }

    function handlePageHide() {
      boundForms.forEach((entry) => entry.clearResetTimer());
    }

    if (windowObj && typeof windowObj.addEventListener === "function") {
      windowObj.addEventListener("pageshow", handlePageShow);
      windowObj.addEventListener("pagehide", handlePageHide);
    }

    return {
      resetSubmittingState,
      syncCsrfToken,
      destroy() {
        boundForms.forEach((entry) => {
          entry.clearResetTimer();
          if (typeof entry.form.removeEventListener === "function") {
            entry.form.removeEventListener("submit", entry.handleSubmit);
          }
          delete entry.form.dataset.loginBound;
        });
        if (windowObj && typeof windowObj.removeEventListener === "function") {
          windowObj.removeEventListener("pageshow", handlePageShow);
          windowObj.removeEventListener("pagehide", handlePageHide);
        }
      },
    };
  }

  return {
    readCsrfCookie,
    isValidCsrfToken,
    initLoginPage,
  };
});
