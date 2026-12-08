(function (root, factory) {
  const api = factory();

  if (typeof module === "object" && module.exports) {
    module.exports = api;
  }

  root.GameHttp = api;
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";

  function getCSRFToken(doc) {
    const targetDoc = doc || (typeof document !== "undefined" ? document : null);
    if (!targetDoc) {
      return "";
    }

    if (typeof targetDoc.querySelector === "function") {
      const meta = targetDoc.querySelector('meta[name="csrf-token"]');
      const metaToken = meta && typeof meta.getAttribute === "function" ? meta.getAttribute("content") : "";
      if (metaToken && metaToken !== "NOTPROVIDED") {
        return metaToken;
      }

      const input = targetDoc.querySelector('input[name="csrfmiddlewaretoken"]');
      if (input && input.value) {
        return input.value;
      }
    }

    const cookieString = typeof targetDoc.cookie === "string" ? targetDoc.cookie : "";
    const cookie = cookieString
      .split("; ")
      .find((row) => row.startsWith("csrftoken="));
    if (!cookie) {
      return "";
    }
    const rawValue = cookie.slice("csrftoken=".length);
    try {
      return decodeURIComponent(rawValue);
    } catch (_error) {
      return rawValue;
    }
  }

  return {
    getCSRFToken,
  };
});
