(function () {
  if (window.__xiaoyaoUpgradeHandlerReady) {
    return;
  }
  window.__xiaoyaoUpgradeHandlerReady = true;

  document.addEventListener("submit", async (event) => {
    const form = event.target.closest?.(".js-xiaoyao-card-upgrade-form");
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

    const message = form.dataset.confirmMessage || "确认消耗逍遥卡立即提升逍遥山庄 1 级吗？";
    const options = {
      title: form.dataset.confirmTitle || "逍遥卡升级",
      okText: form.dataset.confirmOkText || "确认升级",
      cancelText: "取消",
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
