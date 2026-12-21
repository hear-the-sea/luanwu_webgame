(function () {
  function initWorkPage() {
    document.querySelectorAll(".recall-form").forEach((form) => {
      if (form.dataset.recallBound === "1") {
        return;
      }
      form.dataset.recallBound = "1";
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        try {
          const message = "确定召回吗？召回将不会获得任何报酬，且不退还已消耗的行动力。";
          const confirmed =
            window.gameDialog && typeof window.gameDialog.danger === "function"
              ? await window.gameDialog.danger(message, {
                  title: "召回确认",
                  okText: "确认召回",
                  cancelText: "暂不召回",
                })
              : window.confirm(message);
          if (confirmed) {
            form.submit();
          }
        } catch (error) {
          console.error("召回确认失败:", error);
        }
      });
    });
  }

  initWorkPage();
  if (typeof document.addEventListener === "function") {
    document.addEventListener("partial-nav:loaded", initWorkPage);
  }
})();
