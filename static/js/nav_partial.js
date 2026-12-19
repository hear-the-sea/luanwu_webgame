(function () {
  "use strict";

  if (
    !window.fetch
    || !window.DOMParser
    || !window.AbortController
    || !window.history
    || !window.history.pushState
  ) {
    return;
  }

  const NAV_LINK_SELECTOR = '.game-nav a.nav-tab[data-partial-nav="1"]';
  const EXTRA_SCRIPTS_ID = "page-extra-scripts";
  const PAGE_SHELL_ID = "page-shell";
  const AUTHENTICATED_SHELL_ATTRIBUTE = "data-authenticated";
  const SECTION_IDS = ["main-nav", "info-bar", PAGE_SHELL_ID];
  const DEFAULT_PAGE_TITLE = "春秋乱世庄园主";
  const EXTRA_HEAD_START_MARKER = "PAGE_EXTRA_HEAD_START";
  const EXTRA_HEAD_END_MARKER = "PAGE_EXTRA_HEAD_END";
  const STYLESHEET_LOAD_TIMEOUT_MS = 400;
  const PREFETCH_DELAY_MS = 150;
  const PREFETCH_TTL_MS = 6000;
  const PREFETCH_MAX_ENTRIES = 2;
  const PREWARM_IMAGE_LIMIT = 6;
  const partialNavCore = window.PartialNavCore;
  let currentRenderedHref = window.location.href;
  const allowedPaths = new Set();
  const allowedRedirectPrefixes = new Set();
  Array.from(document.querySelectorAll(NAV_LINK_SELECTOR)).forEach((link) => {
    try {
      const pathname = new URL(link.href, window.location.href).pathname;
      if (pathname) {
        allowedPaths.add(pathname);
      }
      const rawRedirectPrefix =
        typeof link.getAttribute === "function" ? (link.getAttribute("data-partial-redirect-prefix") || "").trim() : "";
      if (rawRedirectPrefix) {
        const prefixPath = new URL(rawRedirectPrefix, window.location.href).pathname;
        if (prefixPath) {
          allowedRedirectPrefixes.add(prefixPath);
        }
      }
    } catch (error) {
      // ignore invalid nav link href
    }
  });

  let requestSeq = 0;
  let activeNavigationController = null;
  const prefetchCache = new Map();
  let activePrefetchController = null;
  let activePrefetchHref = "";
  let activePrefetchPromise = null;
  let prefetchHoverTimer = null;
  let prefetchHoverHref = "";
  const preloadedStylesheetHrefs = new Set();
  let progressBarEl = null;
  let progressHideTimer = null;
  const loadedScriptUrls = new Set(
    Array.from(document.querySelectorAll("script[src]"))
      .map((scriptEl) => {
        try {
          return new URL(scriptEl.getAttribute("src"), window.location.href).href;
        } catch (error) {
          return "";
        }
      })
      .filter(Boolean)
  );

  function isSameOrigin(url) {
    try {
      return new URL(url, window.location.href).origin === window.location.origin;
    } catch (error) {
      return false;
    }
  }

  function shouldHandleClick(event, link) {
    if (!link || event.defaultPrevented) return false;
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return false;
    if (link.target && link.target.toLowerCase() !== "_self") return false;
    if (link.hasAttribute("download")) return false;

    const rawHref = link.getAttribute("href");
    if (!rawHref || rawHref.startsWith("#")) return false;
    if (!isSameOrigin(link.href)) return false;

    const currentUrl = new URL(window.location.href);
    const targetUrl = new URL(link.href, window.location.href);
    if (targetUrl.pathname === currentUrl.pathname && targetUrl.search === currentUrl.search) {
      return false;
    }
    return true;
  }

  function isAllowedPartialUrl(url) {
    try {
      const parsed = new URL(url, window.location.href);
      if (allowedPaths.has(parsed.pathname)) {
        return true;
      }
      for (const prefix of allowedRedirectPrefixes) {
        if (parsed.pathname.startsWith(prefix)) {
          return true;
        }
      }
      return false;
    } catch (error) {
      return false;
    }
  }

  function isWhitelistedRedirect(targetUrl, finalUrl) {
    if (!targetUrl || !finalUrl || targetUrl.origin !== finalUrl.origin) {
      return false;
    }
    for (const prefix of allowedRedirectPrefixes) {
      if (targetUrl.pathname === prefix && finalUrl.pathname.startsWith(prefix)) {
        return true;
      }
    }
    return false;
  }

  async function fetchDocument(url, signal, options) {
    const isPrefetch = Boolean(options && options.prefetch);
    const headers = {
      "X-Requested-With": "XMLHttpRequest",
      "X-Partial-Navigation": "1",
    };
    if (isPrefetch) {
      headers["X-Nav-Prefetch"] = "1";
    }
    const response = await fetch(url, {
      method: "GET",
      credentials: "same-origin",
      headers,
      signal,
    });
    if (!response.ok) {
      const error = new Error("failed to fetch page");
      error.status = response.status;
      throw error;
    }
    const contentType = response.headers.get("content-type") || "";
    if (contentType && !contentType.includes("text/html")) {
      throw new Error("response is not html");
    }

    const html = await response.text();
    return {
      document: new DOMParser().parseFromString(html, "text/html"),
      redirected: response.redirected === true,
      finalUrl: typeof response.url === "string" ? response.url.trim() : "",
    };
  }

  function replaceSectionById(id, nextDocument) {
    const currentEl = document.getElementById(id);
    const nextEl = nextDocument.getElementById(id);
    if (!currentEl || !nextEl) {
      return false;
    }
    currentEl.replaceWith(nextEl);
    return true;
  }

  function replaceCoreSections(nextDocument) {
    for (const id of SECTION_IDS) {
      if (!document.getElementById(id) || !nextDocument.getElementById(id)) {
        return false;
      }
    }

    SECTION_IDS.forEach((id) => {
      replaceSectionById(id, nextDocument);
    });
    return true;
  }

  function isAuthenticatedDocument(nextDocument) {
    const nextShell = nextDocument.getElementById(PAGE_SHELL_ID);
    return Boolean(
      nextShell
      && typeof nextShell.getAttribute === "function"
      && nextShell.getAttribute(AUTHENTICATED_SHELL_ATTRIBUTE) === "1"
    );
  }

  function sameRequestLocation(leftUrl, rightUrl) {
    return leftUrl.origin === rightUrl.origin
      && leftUrl.pathname === rightUrl.pathname
      && leftUrl.search === rightUrl.search;
  }

  function responseHardNavigationUrl(targetUrl, fetchResult) {
    if (!fetchResult.finalUrl) {
      return fetchResult.redirected ? targetUrl.href : "";
    }

    let finalUrl;
    try {
      finalUrl = new URL(fetchResult.finalUrl, targetUrl.href);
    } catch (error) {
      return targetUrl.href;
    }
    if (fetchResult.redirected || !sameRequestLocation(finalUrl, targetUrl)) {
      if (isWhitelistedRedirect(targetUrl, finalUrl)) {
        return "";
      }
      return finalUrl.href;
    }
    return "";
  }

  function resolveCommittedUrl(targetUrl, fetchResult) {
    if (fetchResult && fetchResult.finalUrl) {
      try {
        const finalUrl = new URL(fetchResult.finalUrl, targetUrl.href);
        if (isWhitelistedRedirect(targetUrl, finalUrl)) {
          return finalUrl;
        }
      } catch (_err) {
        // fallback to targetUrl
      }
    }
    return targetUrl;
  }

  function ensureProgressBar() {
    if (progressBarEl && progressBarEl.isConnected !== false) {
      return progressBarEl;
    }
    if (!document.body || typeof document.createElement !== "function" || typeof document.body.appendChild !== "function") {
      return null;
    }
    const bar = document.createElement("div");
    if (!bar || !bar.classList || typeof bar.setAttribute !== "function") {
      return null;
    }
    bar.id = "partial-nav-progress";
    bar.className = "partial-nav-progress";
    bar.setAttribute("aria-hidden", "true");
    document.body.appendChild(bar);
    progressBarEl = bar;
    return bar;
  }

  function setNavigationLoadingState(targetPathname) {
    if (document.documentElement && document.documentElement.dataset) {
      document.documentElement.dataset.partialNavLoading = "1";
    }
    if (typeof document.querySelectorAll === "function") {
      Array.from(document.querySelectorAll(NAV_LINK_SELECTOR)).forEach((tab) => {
        if (!tab || !tab.classList || typeof tab.classList.toggle !== "function") {
          return;
        }
        let tabPath = "";
        try {
          tabPath = new URL(tab.href, window.location.href).pathname;
        } catch (_err) {
          // keep empty tabPath on malformed href
        }
        tab.classList.toggle("nav-tab--loading", Boolean(targetPathname) && tabPath === targetPathname);
      });
    }
    if (progressHideTimer !== null && typeof clearTimeout === "function") {
      clearTimeout(progressHideTimer);
      progressHideTimer = null;
    }
    const bar = ensureProgressBar();
    if (bar && bar.classList) {
      bar.classList.remove("is-done");
      bar.classList.add("is-active");
    }
  }

  function clearNavigationLoadingState(completed) {
    if (document.documentElement && document.documentElement.dataset) {
      delete document.documentElement.dataset.partialNavLoading;
    }
    if (typeof document.querySelectorAll === "function") {
      Array.from(document.querySelectorAll(NAV_LINK_SELECTOR)).forEach((tab) => {
        if (tab && tab.classList && typeof tab.classList.remove === "function") {
          tab.classList.remove("nav-tab--loading");
        }
      });
    }
    if (progressHideTimer !== null && typeof clearTimeout === "function") {
      clearTimeout(progressHideTimer);
      progressHideTimer = null;
    }
    if (progressBarEl && progressBarEl.classList) {
      if (completed) {
        progressBarEl.classList.add("is-done");
        if (typeof setTimeout === "function") {
          progressHideTimer = setTimeout(() => {
            progressHideTimer = null;
            if (progressBarEl && progressBarEl.classList) {
              progressBarEl.classList.remove("is-active", "is-done");
            }
          }, 180);
        } else {
          progressBarEl.classList.remove("is-active", "is-done");
        }
      } else {
        progressBarEl.classList.remove("is-active", "is-done");
      }
    }
  }

  function findHeadMarkers(doc) {
    if (!doc || !doc.head) {
      return { start: null, end: null };
    }
    let start = null;
    let end = null;
    Array.from(doc.head.childNodes).forEach((node) => {
      if (node.nodeType !== Node.COMMENT_NODE) return;
      const marker = (node.nodeValue || "").trim();
      if (marker === EXTRA_HEAD_START_MARKER) start = node;
      if (marker === EXTRA_HEAD_END_MARKER) end = node;
    });
    return { start, end };
  }

  function isStylesheetLink(node) {
    if (!node || node.nodeType !== Node.ELEMENT_NODE || node.tagName !== "LINK") {
      return false;
    }
    const rel = typeof node.getAttribute === "function" ? (node.getAttribute("rel") || "").toLowerCase() : "";
    return rel.split(/\s+/).includes("stylesheet");
  }

  function resolveStylesheetHref(node) {
    const rawHref = typeof node.getAttribute === "function" ? node.getAttribute("href") : "";
    if (!rawHref) {
      return "";
    }
    try {
      return new URL(rawHref, window.location.href).href;
    } catch (_err) {
      return rawHref;
    }
  }

  function waitForStylesheet(linkEl, signal) {
    if (!linkEl || typeof linkEl.addEventListener !== "function") {
      return Promise.resolve();
    }
    if (linkEl.sheet) {
      return Promise.resolve();
    }
    return new Promise((resolve) => {
      let settled = false;
      let timerId = null;
      const cleanup = () => {
        if (timerId !== null && typeof clearTimeout === "function") {
          clearTimeout(timerId);
          timerId = null;
        }
        if (typeof linkEl.removeEventListener === "function") {
          linkEl.removeEventListener("load", done);
          linkEl.removeEventListener("error", done);
        }
        if (signal && typeof signal.removeEventListener === "function") {
          signal.removeEventListener("abort", done);
        }
      };
      const done = () => {
        if (settled) return;
        settled = true;
        cleanup();
        resolve();
      };
      linkEl.addEventListener("load", done, { once: true });
      linkEl.addEventListener("error", done, { once: true });
      if (signal && typeof signal.addEventListener === "function") {
        if (signal.aborted) {
          done();
          return;
        }
        signal.addEventListener("abort", done, { once: true });
      }
      if (typeof setTimeout === "function") {
        timerId = setTimeout(done, STYLESHEET_LOAD_TIMEOUT_MS);
      }
    });
  }

  function prepareExtraHeadSync(nextDocument, signal) {
    const currentMarkers = findHeadMarkers(document);
    const nextMarkers = findHeadMarkers(nextDocument);
    if (!currentMarkers.start || !currentMarkers.end || !nextMarkers.start || !nextMarkers.end) {
      return null;
    }

    const existingNodes = [];
    const existingStylesheetsByHref = new Map();
    let currentNode = currentMarkers.start.nextSibling;
    while (currentNode && currentNode !== currentMarkers.end) {
      existingNodes.push(currentNode);
      if (isStylesheetLink(currentNode)) {
        const href = resolveStylesheetHref(currentNode);
        if (href) {
          existingStylesheetsByHref.set(href, currentNode);
        }
      }
      currentNode = currentNode.nextSibling;
    }

    const retainedStylesheetHrefs = new Set();
    const insertedStylesheets = [];
    const pendingStylesheetWaits = [];
    const nonStylesheetNextNodes = [];

    let nextNode = nextMarkers.start.nextSibling;
    while (nextNode && nextNode !== nextMarkers.end) {
      if (!(nextNode.nodeType === Node.ELEMENT_NODE && nextNode.tagName === "SCRIPT")) {
        if (isStylesheetLink(nextNode)) {
          const href = resolveStylesheetHref(nextNode);
          if (href && existingStylesheetsByHref.has(href)) {
            retainedStylesheetHrefs.add(href);
          } else {
            const clonedLink = nextNode.cloneNode(true);
            document.head.insertBefore(clonedLink, currentMarkers.end);
            insertedStylesheets.push(clonedLink);
            pendingStylesheetWaits.push(waitForStylesheet(clonedLink, signal));
          }
        } else {
          nonStylesheetNextNodes.push(nextNode);
        }
      }
      nextNode = nextNode.nextSibling;
    }

    return {
      waitReady: pendingStylesheetWaits.length > 0 ? Promise.all(pendingStylesheetWaits) : null,
      rollback() {
        insertedStylesheets.forEach((node) => {
          if (typeof node.remove === "function") {
            node.remove();
          }
        });
      },
      commit() {
        existingNodes.forEach((node) => {
          if (isStylesheetLink(node)) {
            const href = resolveStylesheetHref(node);
            if (href && retainedStylesheetHrefs.has(href)) {
              return;
            }
          }
          if (typeof node.remove === "function") {
            node.remove();
          }
        });
        nonStylesheetNextNodes.forEach((node) => {
          document.head.insertBefore(node.cloneNode(true), currentMarkers.end);
        });
      },
    };
  }

  function executeInlineScript(code) {
    const originalAddEventListener = document.addEventListener;
    document.addEventListener = function patchedAddEventListener(type, listener, options) {
      if (type === "DOMContentLoaded") {
        try {
          if (typeof listener === "function") {
            listener.call(document, new Event("DOMContentLoaded"));
          } else if (listener && typeof listener.handleEvent === "function") {
            listener.handleEvent(new Event("DOMContentLoaded"));
          }
        } catch (error) {
          console.error("[partial-nav] dom content loaded callback failed", error);
        }
        return;
      }
      return originalAddEventListener.call(document, type, listener, options);
    };

    try {
      const script = document.createElement("script");
      script.textContent = code;
      document.body.appendChild(script);
      script.remove();
    } finally {
      document.addEventListener = originalAddEventListener;
    }
  }

  async function executePageScripts(nextDocument, signal) {
    const scriptContainer = nextDocument.getElementById(EXTRA_SCRIPTS_ID);
    if (!scriptContainer || !partialNavCore || typeof partialNavCore.runPageScripts !== "function") {
      return;
    }
    await partialNavCore.runPageScripts({
      scriptContainer,
      documentObj: document,
      currentUrl: window.location.href,
      loadedScriptUrls,
      executeInlineScript,
      signal,
    });
  }

  function updatePageMeta(nextDocument) {
    const nextTitleEl = nextDocument && typeof nextDocument.querySelector === "function"
      ? nextDocument.querySelector("title")
      : null;
    const rawTitle = (
      (nextTitleEl && typeof nextTitleEl.textContent === "string" && nextTitleEl.textContent.trim())
      || (nextDocument && typeof nextDocument.title === "string" && nextDocument.title.trim())
      || ""
    );
    document.title = rawTitle || DEFAULT_PAGE_TITLE;

    const nextCsrfMeta = nextDocument.querySelector('meta[name="csrf-token"]');
    const currentCsrfMeta = document.querySelector('meta[name="csrf-token"]');
    if (nextCsrfMeta && currentCsrfMeta) {
      currentCsrfMeta.setAttribute("content", nextCsrfMeta.getAttribute("content") || "");
    }

    const nextChatWidget = nextDocument.getElementById("chat-widget");
    if (nextChatWidget && typeof nextChatWidget.getAttribute === "function") {
      const rawTrumpet = nextChatWidget.getAttribute("data-trumpet-count");
      if (rawTrumpet !== null && rawTrumpet !== "" && typeof CustomEvent === "function") {
        document.dispatchEvent(new CustomEvent("chat:trumpet-count-sync", { detail: { count: rawTrumpet } }));
      }
    }
  }

  function restoreScroll(targetUrl) {
    if (targetUrl.hash) {
      const targetId = decodeURIComponent(targetUrl.hash.slice(1));
      const anchorEl = document.getElementById(targetId);
      if (anchorEl) {
        anchorEl.scrollIntoView({ behavior: "auto", block: "start" });
        return;
      }
    }
    window.scrollTo({ top: 0, left: 0, behavior: "auto" });
  }

  function shouldAllowPrefetch() {
    if (typeof navigator !== "undefined" && navigator && navigator.connection) {
      const conn = navigator.connection;
      if (conn.saveData || conn.effectiveType === "slow-2g" || conn.effectiveType === "2g") {
        return false;
      }
    }
    return true;
  }

  function clearPrefetchHoverTimer() {
    if (prefetchHoverTimer !== null && typeof clearTimeout === "function") {
      clearTimeout(prefetchHoverTimer);
    }
    prefetchHoverTimer = null;
    prefetchHoverHref = "";
  }

  function abortActivePrefetch() {
    if (activePrefetchController) {
      activePrefetchController.abort();
    }
    activePrefetchController = null;
    activePrefetchHref = "";
    activePrefetchPromise = null;
  }

  function consumePrefetch(href) {
    const entry = prefetchCache.get(href);
    if (!entry) {
      return null;
    }
    prefetchCache.delete(href);
    if (entry.expiresAt <= Date.now()) {
      return null;
    }
    return entry.fetchResult;
  }

  function storePrefetch(href, fetchResult) {
    if (prefetchCache.size >= PREFETCH_MAX_ENTRIES && !prefetchCache.has(href)) {
      const oldestKey = prefetchCache.keys().next().value;
      if (oldestKey !== undefined) {
        prefetchCache.delete(oldestKey);
      }
    }
    prefetchCache.set(href, {
      fetchResult,
      expiresAt: Date.now() + PREFETCH_TTL_MS,
    });
  }

  function prewarmDocumentImages(nextDocument) {
    if (typeof Image !== "function" || !nextDocument) {
      return;
    }
    const shell = nextDocument.getElementById(PAGE_SHELL_ID);
    if (!shell || typeof shell.querySelectorAll !== "function") {
      return;
    }
    const imgs = Array.from(shell.querySelectorAll("img[src]"));
    const eager = imgs.filter((img) => img.getAttribute("loading") !== "lazy");
    const chosen = (eager.length > 0 ? eager : imgs).slice(0, PREWARM_IMAGE_LIMIT);
    const seen = new Set();
    chosen.forEach((img) => {
      const rawSrc = img.getAttribute("src");
      if (!rawSrc) return;
      let resolved;
      try {
        resolved = new URL(rawSrc, window.location.href);
      } catch (_err) {
        return;
      }
      if (resolved.origin !== window.location.origin || seen.has(resolved.href)) {
        return;
      }
      seen.add(resolved.href);
      const loader = new Image();
      loader.decoding = "async";
      loader.src = resolved.href;
    });
  }

  function isEligiblePrefetchTarget(link) {
    if (!link) return false;
    if (link.hasAttribute && link.hasAttribute("data-no-prefetch")) return false;
    if (link.target && link.target.toLowerCase() !== "_self") return false;
    if (link.hasAttribute("download")) return false;
    const rawHref = link.getAttribute("href");
    if (!rawHref || rawHref.startsWith("#")) return false;
    if (!isSameOrigin(link.href) || !isAllowedPartialUrl(link.href)) return false;

    const currentUrl = new URL(window.location.href);
    const targetUrl = new URL(link.href, window.location.href);
    if (sameRequestLocation(targetUrl, currentUrl)) return false;
    return true;
  }

  function prewarmDocumentStylesheets(nextDocument) {
    if (!nextDocument || !document.head || typeof document.createElement !== "function" || typeof document.head.appendChild !== "function") {
      return;
    }
    const nextMarkers = findHeadMarkers(nextDocument);
    if (!nextMarkers.start || !nextMarkers.end) {
      return;
    }
    let nextNode = nextMarkers.start.nextSibling;
    while (nextNode && nextNode !== nextMarkers.end) {
      if (isStylesheetLink(nextNode)) {
        const href = resolveStylesheetHref(nextNode);
        if (href && !preloadedStylesheetHrefs.has(href)) {
          preloadedStylesheetHrefs.add(href);
          const preloadEl = document.createElement("link");
          if (preloadEl && typeof preloadEl.setAttribute === "function") {
            preloadEl.setAttribute("rel", "preload");
            preloadEl.setAttribute("as", "style");
            preloadEl.setAttribute("href", href);
            const cleanup = () => {
              if (typeof preloadEl.remove === "function") {
                preloadEl.remove();
              }
            };
            if (typeof preloadEl.addEventListener === "function") {
              preloadEl.addEventListener("load", cleanup, { once: true });
              preloadEl.addEventListener("error", cleanup, { once: true });
            }
            document.head.appendChild(preloadEl);
          }
        }
      }
      nextNode = nextNode.nextSibling;
    }
  }

  function startPrefetch(href) {
    if (!shouldAllowPrefetch() || activeNavigationController) {
      return;
    }
    let targetUrl;
    try {
      targetUrl = new URL(href, window.location.href);
    } catch (_err) {
      return;
    }
    const canonicalHref = targetUrl.href;
    const existing = prefetchCache.get(canonicalHref);
    if (existing && existing.expiresAt > Date.now()) {
      return;
    }
    if (activePrefetchHref === canonicalHref && activePrefetchPromise) {
      return;
    }

    abortActivePrefetch();
    const controller = new window.AbortController();
    activePrefetchController = controller;
    activePrefetchHref = canonicalHref;

    const promise = fetchDocument(canonicalHref, controller.signal, { prefetch: true })
      .then((fetchResult) => {
        if (controller.signal.aborted) {
          return null;
        }
        if (responseHardNavigationUrl(targetUrl, fetchResult)) {
          return null;
        }
        if (!isAuthenticatedDocument(fetchResult.document)) {
          return null;
        }
        storePrefetch(canonicalHref, fetchResult);
        prewarmDocumentStylesheets(fetchResult.document);
        prewarmDocumentImages(fetchResult.document);
        return fetchResult;
      })
      .catch(() => null)
      .finally(() => {
        if (activePrefetchController === controller) {
          activePrefetchController = null;
          activePrefetchHref = "";
          activePrefetchPromise = null;
        }
      });

    activePrefetchPromise = promise;
  }

  async function navigate(url, options) {
    const targetUrl = new URL(url, window.location.href);
    if (targetUrl.origin !== window.location.origin) {
      window.location.href = targetUrl.href;
      return;
    }
    if (!isAllowedPartialUrl(targetUrl.href)) {
      window.location.href = targetUrl.href;
      return;
    }

    clearPrefetchHoverTimer();
    const reusablePrefetchPromise =
      activePrefetchHref === targetUrl.href && activePrefetchPromise ? activePrefetchPromise : null;
    if (!reusablePrefetchPromise) {
      abortActivePrefetch();
    }

    if (activeNavigationController) {
      activeNavigationController.abort();
    }
    const navigationController = new window.AbortController();
    activeNavigationController = navigationController;
    const { signal } = navigationController;
    const currentRequestSeq = ++requestSeq;
    let completed = false;
    setNavigationLoadingState(targetUrl.pathname);
    const setNavPendingFlag = (pending) => {
      if (!document.documentElement || !document.documentElement.dataset) {
        return;
      }
      if (pending) {
        document.documentElement.dataset.partialNavPending = "1";
      } else {
        delete document.documentElement.dataset.partialNavPending;
      }
    };
    try {
      let fetchResult = consumePrefetch(targetUrl.href);
      if (!fetchResult && reusablePrefetchPromise) {
        const prefetched = await reusablePrefetchPromise;
        if (currentRequestSeq !== requestSeq || signal.aborted) {
          return;
        }
        fetchResult = consumePrefetch(targetUrl.href) || prefetched;
      }
      if (!fetchResult) {
        fetchResult = await fetchDocument(targetUrl.href, signal);
      }
      if (currentRequestSeq !== requestSeq) {
        return;
      }

      const hardNavigationUrl = responseHardNavigationUrl(targetUrl, fetchResult);
      if (hardNavigationUrl) {
        window.location.href = hardNavigationUrl;
        return;
      }

      const committedUrl = resolveCommittedUrl(targetUrl, fetchResult);
      const nextDocument = fetchResult.document;
      if (!isAuthenticatedDocument(nextDocument)) {
        window.location.href = fetchResult.finalUrl || targetUrl.href;
        return;
      }

      const extraHeadPlan = prepareExtraHeadSync(nextDocument, signal);
      if (extraHeadPlan && extraHeadPlan.waitReady) {
        await extraHeadPlan.waitReady;
        if (currentRequestSeq !== requestSeq || signal.aborted) {
          extraHeadPlan.rollback();
          return;
        }
      }

      // 仅在确认要替换 DOM 时再通知当前页面清理，避免 429 原地留页或中途取消时误毁当前页状态。
      document.dispatchEvent(new CustomEvent("partial-nav:started", { detail: { url: committedUrl.href } }));

      const replaced = replaceCoreSections(nextDocument);
      if (!replaced) {
        if (extraHeadPlan) {
          extraHeadPlan.rollback();
        }
        window.location.href = committedUrl.href;
        return;
      }

      if (extraHeadPlan) {
        extraHeadPlan.commit();
      }
      updatePageMeta(nextDocument);
      setNavPendingFlag(true);
      try {
        await executePageScripts(nextDocument, signal);
      } finally {
        setNavPendingFlag(false);
      }
      if (currentRequestSeq !== requestSeq) {
        return;
      }

      if (!options || options.pushState !== false) {
        window.history.pushState({ partialNav: true }, "", committedUrl.href);
      }
      currentRenderedHref = committedUrl.href;
      completed = true;

      restoreScroll(committedUrl);
      document.dispatchEvent(new CustomEvent("partial-nav:loaded", { detail: { url: committedUrl.href } }));
    } catch (error) {
      if (signal.aborted || currentRequestSeq !== requestSeq || (error && error.name === "AbortError")) {
        return;
      }
      if (error && error.status === 429) {
        if (options && options.pushState === false && currentRenderedHref && currentRenderedHref !== window.location.href) {
          window.history.pushState({ partialNav: true }, "", currentRenderedHref);
        }
        if (window.gameDialog && typeof window.gameDialog.alert === "function") {
          window.gameDialog.alert("操作过于频繁，请稍后再试。", { title: "请求限流" });
        } else if (typeof window.alert === "function") {
          window.alert("操作过于频繁，请稍后再试。");
        }
        return;
      }
      console.error("[partial-nav] navigation failed", error);
      if (currentRequestSeq === requestSeq) {
        window.location.href = targetUrl.href;
      }
    } finally {
      if (activeNavigationController === navigationController) {
        activeNavigationController = null;
      }
      if (currentRequestSeq === requestSeq) {
        clearNavigationLoadingState(completed);
      }
    }
  }

  document.addEventListener("submit", () => {
    prefetchCache.clear();
    clearPrefetchHoverTimer();
    abortActivePrefetch();
  });

  document.addEventListener("click", (event) => {
    const link = event.target.closest(NAV_LINK_SELECTOR);
    if (!shouldHandleClick(event, link)) {
      return;
    }

    event.preventDefault();
    navigate(link.href, { pushState: true });
  });

  function triggerPressPrefetch(event) {
    if (!event || !event.target || typeof event.target.closest !== "function") {
      return;
    }
    if (event.isPrimary === false) {
      return;
    }
    if (typeof event.button === "number" && event.button !== 0) {
      return;
    }
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) {
      return;
    }
    const link = event.target.closest(NAV_LINK_SELECTOR);
    if (!isEligiblePrefetchTarget(link)) {
      return;
    }
    clearPrefetchHoverTimer();
    startPrefetch(link.href);
  }

  document.addEventListener("pointerdown", triggerPressPrefetch, { passive: true });
  if (typeof window.PointerEvent !== "function") {
    document.addEventListener("touchstart", triggerPressPrefetch, { passive: true });
  }

  document.addEventListener("pointerover", (event) => {
    if (!event || event.pointerType === "touch" || typeof setTimeout !== "function") {
      return;
    }
    if (!event.target || typeof event.target.closest !== "function") {
      return;
    }
    const link = event.target.closest(NAV_LINK_SELECTOR);
    if (!isEligiblePrefetchTarget(link)) {
      return;
    }
    const targetHref = new URL(link.href, window.location.href).href;
    if (prefetchHoverHref === targetHref) {
      return;
    }
    clearPrefetchHoverTimer();
    prefetchHoverHref = targetHref;
    prefetchHoverTimer = setTimeout(() => {
      prefetchHoverTimer = null;
      startPrefetch(targetHref);
    }, PREFETCH_DELAY_MS);
  });

  document.addEventListener("pointerout", (event) => {
    if (!prefetchHoverHref || !event || !event.target || typeof event.target.closest !== "function") {
      return;
    }
    const link = event.target.closest(NAV_LINK_SELECTOR);
    if (!link) {
      return;
    }
    const related = event.relatedTarget;
    if (related && typeof link.contains === "function" && link.contains(related)) {
      return;
    }
    clearPrefetchHoverTimer();
  });

  window.addEventListener("popstate", () => {
    navigate(window.location.href, { pushState: false });
  });
})();
