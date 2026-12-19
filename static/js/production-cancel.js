(function () {
  if (window.__productionCancelHandlerReady) {
    return;
  }
  window.__productionCancelHandlerReady = true;

  const disabledByCancel = new Set();

  function getSubmitControls(form, submitter) {
    const controls = new Set();
    if (submitter && typeof submitter === "object") {
      controls.add(submitter);
    }
    if (typeof form.querySelectorAll === "function") {
      form.querySelectorAll('button[type="submit"], button:not([type]), input[type="submit"]').forEach((el) => {
        controls.add(el);
      });
    }
    return Array.from(controls);
  }

  document.addEventListener("submit", async (event) => {
    const form = event.target.closest?.(".js-production-cancel-form");
    if (!form) {
      return;
    }
    if (form.dataset.actionPending === "1" || form.dataset.confirmed === "true") {
      event.preventDefault();
      return;
    }

    event.preventDefault();
    if (form.dataset.confirming === "true") {
      return;
    }
    form.dataset.confirming = "true";
    form.dataset.actionPending = "1";
    const submitControls = getSubmitControls(form, event.submitter).map((el) => ({
      el,
      wasDisabled: Boolean(el.disabled),
    }));
    submitControls.forEach(({ el, wasDisabled }) => {
      if (!wasDisabled) {
        disabledByCancel.add(el);
      }
      el.disabled = true;
    });
    let actionSubmitted = false;

    const message = form.dataset.confirmMessage || "取消后将退还 80% 已消耗的材料（不产生声望）。确定取消吗？";
    const options = {
      title: form.dataset.confirmTitle || "取消生产",
      okText: form.dataset.confirmOkText || "确认取消",
      cancelText: "返回",
    };

    try {
      const confirmed =
        window.gameDialog && typeof window.gameDialog.danger === "function"
          ? await window.gameDialog.danger(message, options)
          : window.confirm(message);
      if (confirmed) {
        form.dataset.confirmed = "true";
        submitControls.forEach(({ el }) => {
          el.disabled = true;
        });
        form.submit();
        actionSubmitted = true;
      }
    } finally {
      delete form.dataset.confirming;
      if (!actionSubmitted) {
        delete form.dataset.actionPending;
        submitControls.forEach(({ el, wasDisabled }) => {
          if (!wasDisabled) {
            disabledByCancel.delete(el);
          }
          el.disabled = wasDisabled;
        });
      }
    }
  });

  window.addEventListener?.("pageshow", (event) => {
    if (!event?.persisted || typeof document.querySelectorAll !== "function") {
      return;
    }
    document.querySelectorAll(".js-production-cancel-form").forEach((form) => {
      delete form.dataset.actionPending;
      delete form.dataset.confirmed;
      delete form.dataset.confirming;
      getSubmitControls(form, null).forEach((el) => {
        if (disabledByCancel.has(el)) {
          disabledByCancel.delete(el);
          el.disabled = false;
        }
      });
    });
  });
})();
