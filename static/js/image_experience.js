(function () {
  "use strict";

  const SKELETON_FRAME_SELECTOR = [
    ".tw-building-corner-frame",
    ".ring-stage-art",
    ".guest-avatar",
    ".avatar-bubble",
    ".tw-item-icon",
    ".research-icon-frame",
    ".tw-tech-node-icon-wrap",
    ".season-map-stage",
  ].join(", ");

  const SKIP_CONTAINER_SELECTOR = ".season-building";
  const FALLBACK_REVEAL_MS = 10000;
  const activeFallbackTimers = new Set();

  function clearPendingFallbackTimers() {
    activeFallbackTimers.forEach((timerId) => clearTimeout(timerId));
    activeFallbackTimers.clear();
  }

  function clearSkeletonIfIdle(frame) {
    if (!frame || !frame.querySelector) {
      return;
    }
    if (!frame.querySelector('img[data-img-state="loading"]')) {
      frame.removeAttribute("data-img-skeleton");
    }
  }

  function revealImage(img, frame) {
    if (!img) {
      return;
    }
    if (img.getAttribute("data-img-state") === "loading") {
      img.setAttribute("data-img-state", "ready");
    }
    clearSkeletonIfIdle(frame);
  }

  function enhanceSingleImage(img) {
    if (!img || img.getAttribute("data-img-enhanced") === "1") {
      return;
    }
    if (!img.getAttribute("src")) {
      return;
    }
    if (typeof img.closest === "function" && img.closest(SKIP_CONTAINER_SELECTOR)) {
      return;
    }

    img.setAttribute("data-img-enhanced", "1");

    // 已经命中浏览器缓存或已开始渐进解码呈现出图像像素时，直接立显避免闪白
    if (img.complete || (typeof img.naturalWidth === "number" && img.naturalWidth > 0)) {
      return;
    }

    // 跳过隐藏面板、默认折叠的 details 或视口外的懒加载图片，避免批量挂起无意义的 shimmer 动画与 10 秒定时器
    if (typeof img.closest === "function") {
      const hiddenAncestor = img.closest("[hidden]");
      if (hiddenAncestor && (hiddenAncestor.hidden === true || (typeof hiddenAncestor.hasAttribute === "function" && hiddenAncestor.hasAttribute("hidden")))) {
        return;
      }
      const closedDetails = img.closest("details:not([open])");
      if (closedDetails && closedDetails.tagName === "DETAILS" && closedDetails.open === false) {
        return;
      }
    }
    if (img.getAttribute("loading") === "lazy" && typeof img.getBoundingClientRect === "function") {
      const rect = img.getBoundingClientRect();
      const viewportHeight = window.innerHeight || 0;
      if (viewportHeight > 0 && (rect.bottom < -120 || rect.top > viewportHeight + 240)) {
        return;
      }
    }

    const frame = typeof img.closest === "function" ? img.closest(SKELETON_FRAME_SELECTOR) : null;
    img.setAttribute("data-img-state", "loading");
    if (frame) {
      frame.setAttribute("data-img-skeleton", "1");
    }

    let settled = false;
    let fallbackTimer = null;
    const finish = () => {
      if (settled) {
        return;
      }
      settled = true;
      if (fallbackTimer !== null) {
        clearTimeout(fallbackTimer);
        activeFallbackTimers.delete(fallbackTimer);
        fallbackTimer = null;
      }
      revealImage(img, frame);
    };

    img.addEventListener("load", finish, { once: true });
    img.addEventListener("error", finish, { once: true });

    // 兜底保护：防止极端情况下图片永久停留在透明态
    fallbackTimer = setTimeout(finish, FALLBACK_REVEAL_MS);
    activeFallbackTimers.add(fallbackTimer);

    if (img.complete) {
      finish();
    }
  }

  function enhanceImages(root) {
    const scope = root || document;
    if (!scope || typeof scope.querySelectorAll !== "function") {
      return;
    }
    const images = scope.querySelectorAll("img");
    for (let i = 0; i < images.length; i += 1) {
      enhanceSingleImage(images[i]);
    }
  }

  function registerImageServiceWorker() {
    if (typeof navigator === "undefined" || !navigator.serviceWorker) {
      return;
    }
    const loc = window.location;
    if (!loc) {
      return;
    }
    const isSecureContextLike =
      loc.protocol === "https:" ||
      loc.hostname === "localhost" ||
      loc.hostname === "127.0.0.1";
    if (!isSecureContextLike) {
      return;
    }
    navigator.serviceWorker.register("/sw.js", { scope: "/" }).catch(() => {
      // 浏览器隐私模式或环境禁用 SW 时静默降级
    });
  }

  function init() {
    enhanceImages(document);
    document.addEventListener("partial-nav:started", clearPendingFallbackTimers);
    document.addEventListener("partial-nav:loaded", () => {
      enhanceImages(document.getElementById("page-shell") || document);
    });
    if (document.readyState === "complete") {
      registerImageServiceWorker();
    } else {
      window.addEventListener("load", registerImageServiceWorker, { once: true });
    }
  }

  window.GameImageExperience = {
    enhanceImages,
    enhanceSingleImage,
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init, { once: true });
  } else {
    init();
  }
})();
