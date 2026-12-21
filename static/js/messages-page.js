(() => {
  const createAndSubmitPostForm = (actionUrl, csrfToken) => {
    if (!actionUrl || !csrfToken) {
      return;
    }
    const form = document.createElement("form");
    form.method = "POST";
    form.action = actionUrl;

    const csrfInput = document.createElement("input");
    csrfInput.type = "hidden";
    csrfInput.name = "csrfmiddlewaretoken";
    csrfInput.value = csrfToken;
    form.appendChild(csrfInput);

    document.body.appendChild(form);
    form.submit();
  };

  const initMessagesPage = () => {
    const dashboard = document.querySelector(".dashboard");
    if (!dashboard || !document.getElementById("message-form")) {
      return;
    }

    const deleteAllForm = document.getElementById("delete-all-form");
    if (deleteAllForm && deleteAllForm.dataset.confirmBound !== "1") {
      deleteAllForm.dataset.confirmBound = "1";
      deleteAllForm.addEventListener("submit", async (event) => {
        event.preventDefault();
        try {
          const dialog = window.gameDialog;
          const confirmed = dialog?.danger
            ? await dialog.danger("确认清空所有消息？此操作无法撤销。", {
                title: "清空消息",
                okText: "确认清空",
                cancelText: "返回",
              })
            : window.confirm("确认清空所有消息？此操作无法撤销。");
          if (confirmed) {
            deleteAllForm.submit();
          }
        } catch (error) {
          console.error("清空消息确认失败:", error);
        }
      });
    }

    const deleteReadForm = document.getElementById("delete-read-form");
    if (deleteReadForm && deleteReadForm.dataset.confirmBound !== "1") {
      deleteReadForm.dataset.confirmBound = "1";
      deleteReadForm.addEventListener("submit", async (event) => {
        event.preventDefault();
        try {
          const dialog = window.gameDialog;
          const confirmed = dialog?.danger
            ? await dialog.danger("确认删除所有已读消息？未领取附件的消息会自动保留。", {
                title: "删除已读消息",
                okText: "确认删除",
                cancelText: "返回",
              })
            : window.confirm("确认删除所有已读消息？未领取附件的消息会自动保留。");
          if (confirmed) {
            deleteReadForm.submit();
          }
        } catch (error) {
          console.error("删除已读消息确认失败:", error);
        }
      });
    }

    const selectAllCheckbox = document.getElementById("msg-select-all");
    const rowCheckboxes = Array.from(document.querySelectorAll(".msg-select-checkbox"));
    const syncSelectAllState = () => {
      if (!selectAllCheckbox) return;
      const total = rowCheckboxes.length;
      if (total === 0) {
        selectAllCheckbox.checked = false;
        selectAllCheckbox.indeterminate = false;
        return;
      }
      const checkedCount = rowCheckboxes.filter((checkbox) => checkbox.checked).length;
      selectAllCheckbox.checked = checkedCount === total;
      selectAllCheckbox.indeterminate = checkedCount > 0 && checkedCount < total;
    };
    if (selectAllCheckbox && selectAllCheckbox.dataset.bound !== "1") {
      selectAllCheckbox.dataset.bound = "1";
      selectAllCheckbox.addEventListener("change", () => {
        const nextChecked = Boolean(selectAllCheckbox.checked);
        rowCheckboxes.forEach((checkbox) => {
          checkbox.checked = nextChecked;
        });
        selectAllCheckbox.indeterminate = false;
      });
    }
    rowCheckboxes.forEach((checkbox) => {
      if (checkbox.dataset.selectAllBound === "1") return;
      checkbox.dataset.selectAllBound = "1";
      checkbox.addEventListener("change", syncSelectAllState);
    });
    syncSelectAllState();

    const unreadCountElement = document.getElementById("unread-count");
    const getCurrentUnreadCount = () => {
      if (!unreadCountElement) {
        return 0;
      }
      const dataValue = unreadCountElement.dataset.unread;
      const textValue = unreadCountElement.textContent.trim();
      const value = dataValue || textValue || "0";
      const parsed = Number.parseInt(value, 10);
      return Number.isNaN(parsed) ? 0 : Math.max(0, parsed);
    };

    const updateUnreadCount = (newCount) => {
      const safeCount = Math.max(0, Number.parseInt(newCount, 10) || 0);
      if (unreadCountElement) {
        unreadCountElement.dataset.unread = String(safeCount);
        unreadCountElement.textContent = String(safeCount);
      }

      const sidebarLink = document.getElementById("nav-messages-link");
      if (sidebarLink) {
        sidebarLink.dataset.unread = String(safeCount);
        sidebarLink.textContent = safeCount > 0 ? `消息 (${safeCount})` : "消息";
      }

      const topLink = document.getElementById("nav-messages-link-top");
      if (topLink) {
        topLink.dataset.unread = String(safeCount);
        let badge = topLink.querySelector?.(".nav-badge") || null;
        if (safeCount > 0) {
          if (!badge && typeof document.createElement === "function" && typeof topLink.appendChild === "function") {
            badge = document.createElement("span");
            badge.className = "nav-badge";
            topLink.appendChild(badge);
          }
          if (badge) {
            badge.textContent = String(safeCount);
            if (badge.style) badge.style.display = "";
          }
        } else if (badge && badge.style) {
          badge.style.display = "none";
        }
      }

      if (typeof document.dispatchEvent === "function" && typeof CustomEvent === "function") {
        document.dispatchEvent(new CustomEvent("messages:unread-count-sync", { detail: { count: safeCount } }));
      }
    };

    const showClaimFeedback = (container, text, isError) => {
      if (!container || typeof document.createElement !== "function") return;
      let feedbackEl = container.querySelector?.(".msg-claim-feedback");
      if (!feedbackEl) {
        feedbackEl = document.createElement("span");
        feedbackEl.className = "msg-claim-feedback";
        if (typeof container.appendChild === "function") {
          container.appendChild(feedbackEl);
        }
      }
      feedbackEl.className = isError ? "msg-claim-feedback is-error" : "msg-claim-feedback";
      feedbackEl.textContent = text;
    };

    const safeBrowserErrorMessage = (raw, fallback) => {
      if (window.PlayerFacingCopy && typeof window.PlayerFacingCopy.browserErrorMessage === "function") {
        return window.PlayerFacingCopy.browserErrorMessage(raw, fallback);
      }
      const text = raw && typeof raw.message === "string" ? raw.message : raw;
      if (typeof text === "string") {
        const trimmed = text.trim();
        if (
          trimmed &&
          /[\u3400-\u9fff]/u.test(trimmed) &&
          !/(?:^|[\s(])(?:TypeError|ReferenceError|SyntaxError|RangeError|URIError|EvalError|ValueError|KeyError|AttributeError|RuntimeError|NameError|ZeroDivisionError|IntegrityError|OperationalError|ValidationError|Traceback)\s*:/i.test(trimmed)
        ) {
          return trimmed;
        }
      }
      return fallback;
    };

    const getCsrfToken = () => (
      window.GameHttp && typeof window.GameHttp.getCSRFToken === "function"
        ? window.GameHttp.getCSRFToken(document)
        : (document.querySelector("input[name='csrfmiddlewaretoken']")?.value || "")
    );
    document.querySelectorAll(".js-claim-attachment").forEach((button) => {
      if (button.dataset.clickBound === "1") {
        return;
      }
      button.dataset.clickBound = "1";
      button.addEventListener("click", async () => {
        const claimUrl = button.dataset.claimUrl || "";
        if (!claimUrl) {
          return;
        }
        const csrfToken = getCsrfToken();
        if (typeof fetch !== "function") {
          createAndSubmitPostForm(claimUrl, csrfToken);
          return;
        }
        if (button.dataset.claiming === "1") {
          return;
        }
        button.dataset.claiming = "1";
        button.disabled = true;
        const originalText = button.textContent;
        button.textContent = "领取中…";
        const restoreButton = () => {
          button.disabled = false;
          button.textContent = originalText;
          delete button.dataset.claiming;
        };
        let response;
        try {
          response = await fetch(claimUrl, {
            method: "POST",
            credentials: "same-origin",
            headers: {
              Accept: "application/json",
              "X-Requested-With": "XMLHttpRequest",
              "X-CSRFToken": csrfToken,
            },
          });
        } catch (error) {
          console.error("AJAX 领取附件失败，回退表单提交:", error);
          restoreButton();
          createAndSubmitPostForm(claimUrl, csrfToken);
          return;
        }
        try {
          if (response.redirected) {
            let safeRedirectUrl = "";
            const currentOrigin =
              window.location?.origin ||
              (window.location?.protocol && window.location?.host
                ? `${window.location.protocol}//${window.location.host}`
                : "");
            if (response.url && currentOrigin) {
              try {
                const parsed = new URL(response.url, currentOrigin);
                if (
                  (parsed.protocol === "http:" || parsed.protocol === "https:") &&
                  parsed.origin === currentOrigin
                ) {
                  safeRedirectUrl = parsed.href;
                }
              } catch (_error) {
                safeRedirectUrl = "";
              }
            }
            if (safeRedirectUrl) {
              if (typeof window.location.assign === "function") {
                window.location.assign(safeRedirectUrl);
              } else {
                window.location.href = safeRedirectUrl;
              }
              return;
            }
            showClaimFeedback(button.parentElement, "登录状态已失效，请刷新页面重试", true);
            restoreButton();
            return;
          }
          const contentType = response.headers?.get?.("content-type") || "";
          if (contentType && !contentType.toLowerCase().includes("json")) {
            showClaimFeedback(button.parentElement, "响应格式异常，请刷新页面重试", true);
            restoreButton();
            return;
          }
          let payload = null;
          if (typeof response.json === "function") {
            payload = await response.json();
          }
          if (!response.ok || !payload || payload.success === false) {
            const errMsg = safeBrowserErrorMessage(
              payload && (payload.error || payload.message),
              "领取失败，请稍后重试"
            );
            showClaimFeedback(button.parentElement, errMsg, true);
            restoreButton();
            return;
          }
          if (typeof payload.unread_count === "number") {
            updateUnreadCount(payload.unread_count);
          }
          const claimedBadge = document.createElement("span");
          claimedBadge.className = "msg-badge msg-badge-claimed";
          claimedBadge.textContent = "已领";
          if (typeof button.replaceWith === "function") {
            button.replaceWith(claimedBadge);
          } else if (button.parentElement && typeof button.parentElement.replaceChild === "function") {
            button.parentElement.replaceChild(claimedBadge, button);
          }
          if (payload.summary) {
            showClaimFeedback(claimedBadge.parentElement, `已领：${payload.summary}`, false);
          }
        } catch (error) {
          console.error("解析领取附件响应失败:", error);
          showClaimFeedback(button.parentElement, "领取响应异常，请刷新页面确认", true);
          restoreButton();
        }
      });
    });

    const messageForm = document.getElementById("message-form");
    const messageLinks = document.querySelectorAll(".js-message-link");
    if (!messageLinks.length) {
      return;
    }

    const markMessageCardAsRead = (link) => {
      link.dataset.isRead = "true";
      const messageRow = link.closest("tr");
      if (messageRow) {
        messageRow.classList.remove("unread");
      }
      const newBadge = link.parentElement?.querySelector(".msg-badge-new");
      if (newBadge) {
        newBadge.remove();
      }
    };

    const shouldBypassInterception = (event) => {
      return event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey;
    };

    const markMessageAsReadAsync = async (messageId, signal) => {
      const markReadUrl = messageForm?.dataset.markReadUrl || "";
      if (!markReadUrl || !messageId) {
        return {};
      }
      const formData = new FormData();
      formData.append("message_ids", messageId);
      const response = await fetch(markReadUrl, {
        method: "POST",
        headers: {
          Accept: "application/json",
          "X-Requested-With": "XMLHttpRequest",
          "X-CSRFToken": getCsrfToken(),
        },
        body: formData,
        credentials: "same-origin",
        keepalive: true,
        signal,
      });
      if (!response.ok) {
        throw new Error(`HTTP ${response.status}`);
      }
      return response.json();
    };

    messageLinks.forEach((link) => {
      // bfcache/back/partial-navigation can restore a DOM node while a previous
      // click is still marked processing.  Always clear the stale flag first.
      delete link.dataset.processing;
      if (link.dataset.clickBound === "1") {
        return;
      }
      link.dataset.clickBound = "1";
      link.addEventListener("click", (event) => {
        if (shouldBypassInterception(event)) {
          return;
        }
        if (link.dataset.processing === "true") {
          event.preventDefault();
          return;
        }
        if (link.dataset.isRead === "true") {
          return;
        }

        event.preventDefault();
        const targetUrl = link.getAttribute("href");
        const messageId = link.dataset.messageId;

        updateUnreadCount(getCurrentUnreadCount() - 1);
        markMessageCardAsRead(link);

        // 发起 keepalive POST 标记已读后立即跳转，不再阻塞整次 RTT 等待响应
        markMessageAsReadAsync(messageId)
          .then((data) => {
            if (data && typeof data.unread_count === "number") {
              updateUnreadCount(data.unread_count);
            }
          })
          .catch((error) => {
            console.warn("Mark message as read failed:", error.message);
          });

        if (targetUrl) {
          window.location.href = targetUrl;
        }
      });
    });
  };

  document.addEventListener("DOMContentLoaded", initMessagesPage);
  document.addEventListener("partial-nav:loaded", initMessagesPage);
  window.addEventListener?.("pageshow", (event) => {
    if (!event?.persisted) {
      return;
    }
    document.querySelectorAll(".js-message-link").forEach((link) => {
      delete link.dataset.processing;
    });
  });
})();
