(function (root, factory) {
  const api = factory();

  if (typeof module === "object" && module.exports) {
    module.exports = api;
  }

  root.AntiAltTelemetry = api;

  if (typeof document !== "undefined" && typeof window !== "undefined") {
    const start = () => api.initAntiAltTelemetry({ documentObj: document, windowObj: window });
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", start, { once: true });
    } else {
      start();
    }
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";

  const LOCAL_TOKEN_STORAGE_KEY = "wg_ls_did_v1";
  const SESSION_SENT_STORAGE_KEY = "wg_fp_sent_v1";
  const TELEMETRY_ENDPOINT = "/accounts/telemetry/client/";
  const FOCUS_THROTTLE_MS = 30000;
  const MAX_FOCUS_BEACONS_PER_SESSION = 15;
  const PROBE_FONTS = [
    "Microsoft YaHei",
    "PingFang SC",
    "Hiragino Sans GB",
    "SimSun",
    "SimHei",
    "Noto Sans CJK SC",
    "Source Han Sans SC",
    "Segoe UI",
    "SF Pro Text",
    "Roboto",
    "Ubuntu",
    "Consolas",
    "Menlo",
    "Courier New",
  ];

  function fnv1a32(input, seed) {
    let hash = (seed >>> 0) || 0x811c9dc5;
    const str = String(input || "");
    for (let i = 0; i < str.length; i += 1) {
      hash ^= str.charCodeAt(i);
      hash = Math.imul(hash, 0x01000193) >>> 0;
    }
    return hash >>> 0;
  }

  function hash128Hex(input) {
    const text = String(input || "");
    const h1 = fnv1a32(text, 0x811c9dc5);
    const h2 = fnv1a32(`s2:${text}`, 0x9e3779b1);
    const h3 = fnv1a32(`s3:${text}:${text.length}`, 0x85ebca6b);
    const h4 = fnv1a32(`s4:${text.length}:${text}`, 0xc2b2ae35);
    return [h1, h2, h3, h4].map((part) => part.toString(16).padStart(8, "0")).join("");
  }

  function generateRandomHex(length, windowObj) {
    const bytesLen = Math.ceil(length / 2);
    const cryptoObj = windowObj && windowObj.crypto ? windowObj.crypto : null;
    if (cryptoObj && typeof cryptoObj.getRandomValues === "function") {
      const bytes = new Uint8Array(bytesLen);
      cryptoObj.getRandomValues(bytes);
      let out = "";
      for (let i = 0; i < bytes.length; i += 1) {
        out += bytes[i].toString(16).padStart(2, "0");
      }
      return out.slice(0, length);
    }
    let fallback = "";
    while (fallback.length < length) {
      fallback += Math.floor(Math.random() * 16).toString(16);
    }
    return fallback.slice(0, length);
  }

  function getOrCreateLocalToken(windowObj) {
    try {
      const storage = windowObj && windowObj.localStorage ? windowObj.localStorage : null;
      if (!storage) {
        return "";
      }
      const existing = storage.getItem(LOCAL_TOKEN_STORAGE_KEY);
      if (existing && /^[A-Za-z0-9_-]{16,64}$/.test(existing)) {
        return existing;
      }
      const fresh = generateRandomHex(32, windowObj);
      storage.setItem(LOCAL_TOKEN_STORAGE_KEY, fresh);
      return fresh;
    } catch (_err) {
      return "";
    }
  }

  function collectWebGLSignals(documentObj) {
    const empty = { vendor: "", renderer: "", exactExtra: "" };
    try {
      if (!documentObj || typeof documentObj.createElement !== "function") {
        return empty;
      }
      const canvas = documentObj.createElement("canvas");
      if (!canvas || typeof canvas.getContext !== "function") {
        return empty;
      }
      const gl = canvas.getContext("webgl") || canvas.getContext("experimental-webgl");
      if (!gl) {
        return empty;
      }
      let vendor = "";
      let renderer = "";
      const debugExt = gl.getExtension ? gl.getExtension("WEBGL_debug_renderer_info") : null;
      if (debugExt && typeof gl.getParameter === "function") {
        vendor = String(gl.getParameter(debugExt.UNMASKED_VENDOR_WEBGL) || "");
        renderer = String(gl.getParameter(debugExt.UNMASKED_RENDERER_WEBGL) || "");
      }
      const params = [];
      if (typeof gl.getParameter === "function") {
        const keys = [gl.MAX_TEXTURE_SIZE, gl.MAX_VERTEX_ATTRIBS, gl.MAX_RENDERBUFFER_SIZE, gl.VERSION];
        for (let i = 0; i < keys.length; i += 1) {
          if (keys[i] !== undefined) {
            params.push(String(gl.getParameter(keys[i]) || ""));
          }
        }
      }
      const extensions = typeof gl.getSupportedExtensions === "function" ? gl.getSupportedExtensions() || [] : [];
      return {
        vendor,
        renderer,
        exactExtra: `${params.join("|")}|ext:${extensions.length}:${extensions.slice(0, 12).join(",")}`,
      };
    } catch (_err) {
      return empty;
    }
  }

  function collectCanvasSignals(documentObj) {
    const empty = { renderHash: "", fontMask: "" };
    try {
      if (!documentObj || typeof documentObj.createElement !== "function") {
        return empty;
      }
      const canvas = documentObj.createElement("canvas");
      if (!canvas || typeof canvas.getContext !== "function") {
        return empty;
      }
      canvas.width = 240;
      canvas.height = 60;
      const ctx = canvas.getContext("2d");
      if (!ctx) {
        return empty;
      }
      ctx.textBaseline = "top";
      ctx.font = "14px Arial, sans-serif";
      ctx.fillStyle = "#f60";
      ctx.fillRect(10, 4, 90, 22);
      ctx.fillStyle = "#069";
      ctx.fillText("春秋乱世庄园主-FP123", 4, 8);
      ctx.fillStyle = "rgba(102, 204, 0, 0.7)";
      ctx.beginPath();
      ctx.arc(180, 30, 18, 0, Math.PI * 2, true);
      ctx.fill();

      const dataUrl = typeof canvas.toDataURL === "function" ? canvas.toDataURL() : "";
      const renderHash = dataUrl ? hash128Hex(dataUrl) : "";

      let fontMask = "";
      if (typeof ctx.measureText === "function") {
        const sample = "春秋WWmm0123";
        ctx.font = "16px monospace";
        const baseMono = ctx.measureText(sample).width;
        ctx.font = "16px sans-serif";
        const baseSans = ctx.measureText(sample).width;
        const bits = [];
        for (let i = 0; i < PROBE_FONTS.length; i += 1) {
          ctx.font = `16px "${PROBE_FONTS[i]}", monospace`;
          const wMono = ctx.measureText(sample).width;
          ctx.font = `16px "${PROBE_FONTS[i]}", sans-serif`;
          const wSans = ctx.measureText(sample).width;
          bits.push(Math.abs(wMono - baseMono) > 0.2 || Math.abs(wSans - baseSans) > 0.2 ? "1" : "0");
        }
        fontMask = bits.join("");
      }
      return { renderHash, fontMask };
    } catch (_err) {
      return empty;
    }
  }

  function detectIsMobile(windowObj) {
    const nav = (windowObj && windowObj.navigator) || {};
    const ua = String(nav.userAgent || "").toLowerCase();
    if (/mobile|android|iphone|ipad|ipod|harmonyos/.test(ua)) {
      return true;
    }
    const maxTouchPoints = Number(nav.maxTouchPoints || 0);
    const scr = (windowObj && windowObj.screen) || {};
    const minDim = Math.min(Number(scr.width || 0), Number(scr.height || 0));
    return maxTouchPoints > 1 && minDim > 0 && minDim <= 900;
  }

  function collectFingerprint(options) {
    const opts = options || {};
    const documentObj = opts.documentObj || (typeof document !== "undefined" ? document : null);
    const windowObj = opts.windowObj || (typeof window !== "undefined" ? window : null);
    const nav = (windowObj && windowObj.navigator) || {};
    const scr = (windowObj && windowObj.screen) || {};

    let tz = "";
    try {
      if (typeof Intl !== "undefined" && Intl.DateTimeFormat) {
        tz = String(Intl.DateTimeFormat().resolvedOptions().timeZone || "");
      }
    } catch (_err) {
      tz = "";
    }

    const webgl = collectWebGLSignals(documentObj);
    const canvas = collectCanvasSignals(documentObj);
    const sw = Number(scr.width || 0);
    const sh = Number(scr.height || 0);
    const availW = Number(scr.availWidth || sw);
    const availH = Number(scr.availHeight || sh);
    const dpr = Number((windowObj && windowObj.devicePixelRatio) || 1);

    const stableParts = [
      `v:${webgl.vendor}`,
      `r:${webgl.renderer}`,
      `scr:${sw}x${sh}:${sw - availW}x${sh - availH}:${Number(scr.colorDepth || 0)}:${dpr.toFixed(2)}`,
      `hw:${Number(nav.hardwareConcurrency || 0)}:${Number(nav.deviceMemory || 0)}:${Number(nav.maxTouchPoints || 0)}`,
      `tz:${tz}`,
      `lang:${String(nav.language || "")}`,
      `plat:${String(nav.platform || "")}`,
      `fonts:${canvas.fontMask}`,
    ];
    const stableHash = hash128Hex(stableParts.join("|"));

    const langs = Array.isArray(nav.languages) ? nav.languages.join(",") : String(nav.language || "");
    const exactParts = [
      stableHash,
      `c2d:${canvas.renderHash}`,
      `gl:${webgl.exactExtra}`,
      `langs:${langs}`,
      `ua:${String(nav.userAgent || "")}`,
    ];
    const exactHash = hash128Hex(exactParts.join("|"));

    return {
      exact_hash: exactHash,
      stable_hash: stableHash,
      ls_did: getOrCreateLocalToken(windowObj),
      is_mobile: detectIsMobile(windowObj),
    };
  }

  function readCsrfToken(documentObj) {
    if (!documentObj) {
      return "";
    }
    if (typeof documentObj.querySelector === "function") {
      const meta = documentObj.querySelector('meta[name="csrf-token"]');
      if (meta && typeof meta.getAttribute === "function") {
        const content = meta.getAttribute("content");
        if (content) {
          return content;
        }
      }
    }
    const cookieStr = String(documentObj.cookie || "");
    const parts = cookieStr.split(";");
    for (let i = 0; i < parts.length; i += 1) {
      const part = parts[i].trim();
      if (part.startsWith("csrftoken=")) {
        return decodeURIComponent(part.slice("csrftoken=".length));
      }
    }
    return "";
  }

  function populateFormHiddenInputs(documentObj, payload) {
    if (!documentObj || typeof documentObj.querySelectorAll !== "function") {
      return 0;
    }
    const serialized = JSON.stringify(payload);
    const forms = Array.from(documentObj.querySelectorAll("form[data-login-form], form[data-register-form]"));
    forms.forEach((form) => {
      if (!form || typeof form.querySelector !== "function") {
        return;
      }
      let input = form.querySelector('input[name="_client_fp"]');
      if (!input && typeof documentObj.createElement === "function") {
        input = documentObj.createElement("input");
        input.type = "hidden";
        input.name = "_client_fp";
        form.appendChild(input);
      }
      if (input) {
        input.value = serialized;
      }
      if (!form.dataset) {
        form.dataset = {};
      }
      if (form.dataset.antiAltBound !== "1" && typeof form.addEventListener === "function") {
        form.dataset.antiAltBound = "1";
        form.addEventListener("submit", () => {
          const targetInput = form.querySelector('input[name="_client_fp"]');
          if (targetInput && !targetInput.value) {
            targetInput.value = serialized;
          }
        });
      }
    });
    return forms.length;
  }

  function postTelemetry(windowObj, documentObj, payload, fetchFn) {
    const activeFetch = fetchFn || (windowObj && typeof windowObj.fetch === "function" ? windowObj.fetch.bind(windowObj) : null);
    if (!activeFetch) {
      return null;
    }
    const csrfToken = readCsrfToken(documentObj);
    const headers = {
      "Content-Type": "application/json",
      "X-Requested-With": "XMLHttpRequest",
    };
    if (csrfToken) {
      headers["X-CSRFToken"] = csrfToken;
    }
    try {
      const result = activeFetch(TELEMETRY_ENDPOINT, {
        method: "POST",
        credentials: "same-origin",
        headers,
        body: JSON.stringify(payload),
        keepalive: Boolean(payload.focus_event),
      });
      if (result && typeof result.catch === "function") {
        result.catch(() => {});
      }
      return result;
    } catch (_err) {
      return null;
    }
  }

  function initAntiAltTelemetry(options) {
    const opts = options || {};
    const documentObj = opts.documentObj || (typeof document !== "undefined" ? document : null);
    const windowObj = opts.windowObj || (typeof window !== "undefined" ? window : null);
    if (!documentObj || !windowObj) {
      return null;
    }

    const payload = collectFingerprint({ documentObj, windowObj });
    populateFormHiddenInputs(documentObj, payload);

    const pageShell =
      typeof documentObj.getElementById === "function" ? documentObj.getElementById("page-shell") : null;
    const isAuthenticated = Boolean(pageShell && pageShell.dataset && pageShell.dataset.authenticated === "1");
    if (!isAuthenticated) {
      return { payload, reported: false };
    }

    const activeUserId = (pageShell && pageShell.dataset && pageShell.dataset.userId) || "";
    const signature = `${activeUserId}:${payload.exact_hash}:${payload.stable_hash}:${payload.ls_did}`;
    let alreadySent = false;
    try {
      if (windowObj.sessionStorage && windowObj.sessionStorage.getItem(SESSION_SENT_STORAGE_KEY) === signature) {
        alreadySent = true;
      }
    } catch (_err) {
      alreadySent = false;
    }

    let reported = false;
    if (!alreadySent) {
      postTelemetry(windowObj, documentObj, payload, opts.fetchFn);
      reported = true;
      try {
        if (windowObj.sessionStorage) {
          windowObj.sessionStorage.setItem(SESSION_SENT_STORAGE_KEY, signature);
        }
      } catch (_err) {
        // Ignore storage restrictions in strict privacy modes.
      }
    }

    let lastFocusSentAt = 0;
    let focusSentCount = 0;
    const nowFn = opts.nowFn || (() => Date.now());
    function handleVisibilityChange() {
      if (documentObj.visibilityState !== "visible") {
        return;
      }
      if (focusSentCount >= MAX_FOCUS_BEACONS_PER_SESSION) {
        return;
      }
      const nowMs = nowFn();
      if (nowMs - lastFocusSentAt < FOCUS_THROTTLE_MS) {
        return;
      }
      lastFocusSentAt = nowMs;
      focusSentCount += 1;
      postTelemetry(
        windowObj,
        documentObj,
        {
          exact_hash: payload.exact_hash,
          stable_hash: payload.stable_hash,
          ls_did: payload.ls_did,
          is_mobile: payload.is_mobile,
          focus_event: true,
        },
        opts.fetchFn
      );
    }

    if (typeof documentObj.addEventListener === "function") {
      documentObj.addEventListener("visibilitychange", handleVisibilityChange);
    }

    return {
      payload,
      reported,
      handleVisibilityChange,
      destroy() {
        if (typeof documentObj.removeEventListener === "function") {
          documentObj.removeEventListener("visibilitychange", handleVisibilityChange);
        }
      },
    };
  }

  return {
    hash128Hex,
    collectFingerprint,
    populateFormHiddenInputs,
    initAntiAltTelemetry,
  };
});
