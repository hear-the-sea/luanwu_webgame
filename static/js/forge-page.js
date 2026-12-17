(function () {
  const init = () => {
    if (typeof window.initItemTooltip === "function") {
      window.initItemTooltip({
        key: "forge-production-product-details",
        cellSelector: ".forge-product-cell",
        tooltipSelector: ".forge-item-tooltip",
        trackPointer: false,
        enableHover: true,
        enableTouch: true,
      });
    }

    document.querySelectorAll(".js-decompose-form").forEach((form) => {
      if (form.dataset.decomposeBound === "1") return;
      form.dataset.decomposeBound = "1";
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        if (form.dataset.confirming === "true" || form.dataset.submitting === "1") return;
        form.dataset.confirming = "true";
        const submitBtn = form.querySelector('button[type="submit"]');
        let submitted = false;
        try {
          const confirmed =
            window.gameDialog && typeof window.gameDialog.danger === "function"
              ? await window.gameDialog.danger("确认要分解该装备吗？分解后无法恢复。", {
                  title: "分解确认",
                  okText: "确认分解",
                  cancelText: "取消",
                })
              : window.confirm("确认要分解该装备吗？分解后无法恢复。");

          if (confirmed) {
            form.dataset.submitting = "1";
            form.dataset.actionPending = "1";
            if (submitBtn) {
              submitBtn.disabled = true;
              submitBtn.textContent = "分解中...";
            }
            submitted = true;
            form.submit();
          }
        } finally {
          delete form.dataset.confirming;
          if (!submitted) {
            delete form.dataset.submitting;
            delete form.dataset.actionPending;
          }
        }
      });
    });

    document.querySelectorAll(".js-reforge-form").forEach((form) => {
      if (form.dataset.reforgeBound === "1") return;
      form.dataset.reforgeBound = "1";
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        if (form.dataset.confirming === "true" || form.dataset.submitting === "1") return;
        form.dataset.confirming = "true";
        const submitBtn = form.querySelector('button[type="submit"]');
        let submitted = false;
        try {
          const itemName = form.dataset.itemName || "该装备";
          const costSummary = form.dataset.costSummary || "1根金条及指定材料";
          const bindingInput = form.querySelector('[name="binding_mode"]');
          const bindingLabel = bindingInput?.value === "bound" ? "绑定" : "非绑定";
          const message = `确认消耗 ${costSummary} 重铸「${itemName}」（${bindingLabel}）的前缀吗？\n重铸后将按 70% 概率获得随机前缀、30% 概率恢复无前缀基础装备，产物继承原装备绑定状态，消耗材料不予返还。`;
          const options = {
            title: "前缀重铸确认",
            okText: "确认重铸",
            cancelText: "取消",
          };
          let confirmed;
          if (window.gameDialog && typeof window.gameDialog.confirm === "function") {
            confirmed = await window.gameDialog.confirm(message, options);
          } else if (typeof window.gameConfirm === "function") {
            confirmed = await window.gameConfirm(message, options);
          } else {
            confirmed = window.confirm(message);
          }

          if (confirmed) {
            form.dataset.submitting = "1";
            form.dataset.actionPending = "1";
            if (submitBtn) {
              submitBtn.disabled = true;
              submitBtn.textContent = "重铸中...";
            }
            submitted = true;
            form.submit();
          }
        } finally {
          delete form.dataset.confirming;
          if (!submitted) {
            delete form.dataset.submitting;
            delete form.dataset.actionPending;
          }
        }
      });
    });
  };
  init();
  document.addEventListener("partial-nav:loaded", init);
})();
