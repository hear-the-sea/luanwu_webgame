(function () {
  if (window.__oathGroveHandlerReady) {
    return;
  }
  window.__oathGroveHandlerReady = true;

  document.addEventListener("submit", async (event) => {
    const form = event.target.closest?.(".js-oath-remove-form");
    if (!form || form.dataset.confirmed === "true") {
      return;
    }

    event.preventDefault();
    if (form.dataset.confirming === "true") {
      return;
    }
    form.dataset.confirming = "true";
    form.dataset.actionPending = "1";
    let actionSubmitted = false;

    const message = form.dataset.confirmMessage || "确定解除与该门客的结义吗？解除后将不再受免俘保护。";
    const options = {
      title: form.dataset.confirmTitle || "解除结义",
      okText: form.dataset.confirmOkText || "确认解除",
      cancelText: "取消",
      danger: true,
    };

    try {
      let confirmed = false;
      if (typeof window.gameConfirm === "function") {
        confirmed = await window.gameConfirm(message, options);
      } else if (window.gameDialog && typeof window.gameDialog.confirm === "function") {
        confirmed = await window.gameDialog.confirm(message, options);
      } else {
        confirmed = window.confirm(message);
      }
      if (confirmed) {
        form.dataset.confirmed = "true";
        form.submit();
        actionSubmitted = true;
      }
    } finally {
      delete form.dataset.confirming;
      if (!actionSubmitted) {
        delete form.dataset.actionPending;
      }
    }
  });
})();
