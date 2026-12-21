(function () {
  "use strict";

  var LADDER_SCROLL_KEY = "arena:scroll:ladder";
  var tooltipEl = null;

  function saveLadderScroll(showFlashToast) {
    if (window.ArenaScrollMemory && typeof window.ArenaScrollMemory.save === "function") {
      window.ArenaScrollMemory.save(LADDER_SCROLL_KEY, { showFlashToast: Boolean(showFlashToast) });
    }
  }

  function restoreLadderScroll() {
    if (window.ArenaScrollMemory && typeof window.ArenaScrollMemory.restore === "function") {
      window.ArenaScrollMemory.restore(LADDER_SCROLL_KEY);
    }
  }

  function ensureTooltip() {
    if (tooltipEl && document.body.contains(tooltipEl)) {
      return tooltipEl;
    }
    tooltipEl = document.createElement("div");
    tooltipEl.className = "ladder-hover-tooltip";
    tooltipEl.setAttribute("role", "tooltip");
    document.body.appendChild(tooltipEl);
    return tooltipEl;
  }

  function showTooltipFor(target) {
    var text = target.getAttribute("data-ladder-tip");
    if (!text) {
      return;
    }
    var tip = ensureTooltip();
    tip.textContent = text;
    var rect = target.getBoundingClientRect();
    var centerX = rect.left + rect.width / 2;
    var topY = rect.top - 8;
    tip.style.left = Math.max(12, Math.min(window.innerWidth - 12, centerX)) + "px";
    if (topY < 36) {
      tip.style.top = rect.bottom + 8 + "px";
      tip.style.transform = "translate(-50%, 0)";
    } else {
      tip.style.top = topY + "px";
      tip.style.transform = "translate(-50%, -100%)";
    }
    tip.classList.add("is-visible");
  }

  function hideTooltip() {
    if (tooltipEl) {
      tooltipEl.classList.remove("is-visible");
    }
  }

  function teardownTooltip() {
    if (tooltipEl) {
      tooltipEl.remove();
      tooltipEl = null;
    }
  }
  document.addEventListener("partial-nav:started", teardownTooltip);

  function initHoverTooltips() {
    var root = document.getElementById("arena-ladder-root");
    if (!root || root.dataset.tooltipBound === "1") {
      return;
    }
    root.dataset.tooltipBound = "1";

    root.addEventListener("mouseover", function (event) {
      var target = event.target;
      if (!(target instanceof HTMLElement)) {
        return;
      }
      var holder = target.closest("[data-ladder-tip]");
      if (holder instanceof HTMLElement) {
        showTooltipFor(holder);
      } else {
        hideTooltip();
      }
    });

    root.addEventListener("mouseout", function (event) {
      var related = event.relatedTarget;
      if (!(related instanceof HTMLElement) || !related.closest("[data-ladder-tip]")) {
        hideTooltip();
      }
    });

    root.addEventListener("scroll", hideTooltip, true);
  }

  function generateUuid() {
    if (window.crypto && typeof window.crypto.randomUUID === "function") {
      return window.crypto.randomUUID();
    }
    return "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, function (c) {
      var r = Math.floor(Math.random() * 16);
      var v = c === "x" ? r : (r & 0x3) | 0x8;
      return v.toString(16);
    });
  }

  function showLadderAlert(message, title) {
    var dialog = window.gameDialog;
    if (dialog && typeof dialog.warning === "function") {
      dialog.warning(message, { title: title || "阵容提示" });
      return;
    }
    if (dialog && typeof dialog.alert === "function") {
      dialog.alert(message, { title: title || "阵容提示" });
      return;
    }
    if (typeof window.gameAlert === "function") {
      window.gameAlert(message, { title: title || "阵容提示" });
      return;
    }
    window.alert(message);
  }

  function initBuyChanceForms() {
    document.querySelectorAll(".ladder-buy-chance-form").forEach(function (form) {
      if (form.dataset.ladderBound === "1") {
        return;
      }
      form.dataset.ladderBound = "1";
      form.addEventListener("submit", function (event) {
        if (form.dataset.confirmed === "1") {
          return;
        }
        var cost = String(form.dataset.buyCost || "").trim();
        if (!cost) {
          event.preventDefault();
          return;
        }
        event.preventDefault();
        var message = "确认消耗 " + cost + " 角斗币，购买 1 次今日排位挑战机会吗？";
        var dialog = window.gameDialog;
        var confirmFn =
          typeof window.gameConfirm === "function"
            ? window.gameConfirm
            : dialog && typeof dialog.confirm === "function"
              ? dialog.confirm.bind(dialog)
              : null;
        if (confirmFn) {
          Promise.resolve(
            confirmFn(message, { title: "购买挑战次数", okText: "确认购买", cancelText: "暂不购买" })
          ).then(function (ok) {
            if (!ok) {
              return;
            }
            form.dataset.confirmed = "1";
            saveLadderScroll(true);
            form.submit();
          });
          return;
        }
        if (window.confirm(message)) {
          form.dataset.confirmed = "1";
          saveLadderScroll(true);
          form.submit();
        }
      });
    });
  }

  function initChallengeForms() {
    document.querySelectorAll(".ladder-challenge-form").forEach(function (form) {
      if (form.dataset.ladderBound === "1") {
        return;
      }
      form.dataset.ladderBound = "1";
      form.addEventListener("submit", function () {
        saveLadderScroll(true);
        var tokenInput = form.querySelector("input[name='action_token']");
        if (tokenInput && !tokenInput.value) {
          tokenInput.value = generateUuid();
        }
        var submitBtn = form.querySelector("button[type='submit']");
        if (submitBtn) {
          submitBtn.disabled = true;
        }
      });
    });
  }

  function initLineupEditor(editor) {
    if (!editor || editor.dataset.ladderBound === "1") {
      return;
    }
    editor.dataset.ladderBound = "1";

    var globalMaxTotal = Number.parseInt(editor.dataset.maxTotal || "20", 10) || 20;
    var tierName = String(editor.dataset.tierName || "").trim();
    var tierMaxGuests = Number.parseInt(editor.dataset.tierMaxGuests || String(globalMaxTotal), 10) || globalMaxTotal;
    var maxTotal = Math.min(globalMaxTotal, Math.max(1, tierMaxGuests));
    var globalMaxPerTeam = Number.parseInt(editor.dataset.maxPerTeam || String(maxTotal), 10) || maxTotal;
    var tierMaxPerTeam = Number.parseInt(editor.dataset.tierMaxPerTeam || String(globalMaxPerTeam), 10) || globalMaxPerTeam;
    var maxPerTeam = Math.min(maxTotal, Math.max(1, Math.min(globalMaxPerTeam, tierMaxPerTeam)));
    var tierPrefix = tierName ? "当前「" + tierName + "」段位" : "";
    var form = editor.querySelector(".ladder-lineup-form");
    var hiddenContainer = editor.querySelector(".ladder-hidden-inputs");
    var count1El = editor.querySelector(".ladder-team1-count");
    var count2El = editor.querySelector(".ladder-team2-count");
    var countTotalEl = editor.querySelector(".ladder-total-count");
    var team1 = [];
    var team2 = [];

    function parseInitial(attr) {
      return (attr || "")
        .split(",")
        .map(function (v) {
          return v.trim();
        })
        .filter(Boolean);
    }

    team1 = parseInitial(editor.dataset.initialTeam1);
    team2 = parseInitial(editor.dataset.initialTeam2);

    function syncDom() {
      var t1Set = new Set(team1);
      var t2Set = new Set(team2);
      var team1Full = team1.length >= maxPerTeam;
      var team2Full = team2.length >= maxPerTeam;
      var totalFull = team1.length + team2.length >= maxTotal;

      editor.querySelectorAll(".ladder-guest-row").forEach(function (row) {
        var gid = String(row.dataset.guestId || "");
        var btn1 = row.querySelector(".ladder-pick-team1");
        var btn2 = row.querySelector(".ladder-pick-team2");
        var badge = row.querySelector(".ladder-pick-order");
        row.classList.remove("is-team-1", "is-team-2");
        if (t1Set.has(gid)) {
          row.classList.add("is-team-1");
          if (btn1) {
            btn1.textContent = "撤一";
            btn1.classList.remove("is-full");
            btn1.removeAttribute("aria-disabled");
          }
          if (btn2) {
            btn2.textContent = "二队";
            btn2.classList.toggle("is-full", team2Full);
            if (team2Full) {
              btn2.setAttribute("aria-disabled", "true");
            } else {
              btn2.removeAttribute("aria-disabled");
            }
          }
          if (badge) {
            badge.textContent = "一" + (team1.indexOf(gid) + 1);
            badge.classList.remove("hidden");
          }
        } else if (t2Set.has(gid)) {
          row.classList.add("is-team-2");
          if (btn1) {
            btn1.textContent = "一队";
            btn1.classList.toggle("is-full", team1Full);
            if (team1Full) {
              btn1.setAttribute("aria-disabled", "true");
            } else {
              btn1.removeAttribute("aria-disabled");
            }
          }
          if (btn2) {
            btn2.textContent = "撤二";
            btn2.classList.remove("is-full");
            btn2.removeAttribute("aria-disabled");
          }
          if (badge) {
            badge.textContent = "二" + (team2.indexOf(gid) + 1);
            badge.classList.remove("hidden");
          }
        } else {
          if (btn1) {
            btn1.textContent = "一队";
            btn1.classList.toggle("is-full", team1Full || totalFull);
            if (team1Full || totalFull) {
              btn1.setAttribute("aria-disabled", "true");
            } else {
              btn1.removeAttribute("aria-disabled");
            }
          }
          if (btn2) {
            btn2.textContent = "二队";
            btn2.classList.toggle("is-full", team2Full || totalFull);
            if (team2Full || totalFull) {
              btn2.setAttribute("aria-disabled", "true");
            } else {
              btn2.removeAttribute("aria-disabled");
            }
          }
          if (badge) {
            badge.textContent = "";
            badge.classList.add("hidden");
          }
        }
      });

      if (count1El) count1El.textContent = String(team1.length);
      if (count2El) count2El.textContent = String(team2.length);
      if (countTotalEl) countTotalEl.textContent = String(team1.length + team2.length);

      if (hiddenContainer) {
        hiddenContainer.innerHTML = "";
        team1.forEach(function (gid) {
          var input = document.createElement("input");
          input.type = "hidden";
          input.name = "team1_guest_ids";
          input.value = gid;
          hiddenContainer.appendChild(input);
        });
        team2.forEach(function (gid) {
          var input = document.createElement("input");
          input.type = "hidden";
          input.name = "team2_guest_ids";
          input.value = gid;
          hiddenContainer.appendChild(input);
        });
      }
    }

    function toggleTeam(gid, targetTeam) {
      var in1 = team1.indexOf(gid);
      var in2 = team2.indexOf(gid);

      if (targetTeam === 1) {
        if (in1 >= 0) {
          team1.splice(in1, 1);
        } else {
          if (team1.length >= maxPerTeam) {
            showLadderAlert(tierPrefix + "单队最多选择 " + maxPerTeam + " 名门客", "单队人数限制");
            return;
          }
          if (in2 < 0 && team1.length + team2.length >= maxTotal) {
            showLadderAlert(tierPrefix + "最多可选择 " + maxTotal + " 名门客", "选择限制");
            return;
          }
          if (in2 >= 0) {
            team2.splice(in2, 1);
          }
          team1.push(gid);
        }
      } else {
        if (in2 >= 0) {
          team2.splice(in2, 1);
        } else {
          if (team2.length >= maxPerTeam) {
            showLadderAlert(tierPrefix + "单队最多选择 " + maxPerTeam + " 名门客", "单队人数限制");
            return;
          }
          if (in1 < 0 && team1.length + team2.length >= maxTotal) {
            showLadderAlert(tierPrefix + "最多可选择 " + maxTotal + " 名门客", "选择限制");
            return;
          }
          if (in1 >= 0) {
            team1.splice(in1, 1);
          }
          team2.push(gid);
        }
      }
      syncDom();
    }

    function autoFillRecommended() {
      var rows = Array.prototype.slice.call(editor.querySelectorAll(".ladder-guest-row"));
      var allIds = rows
        .map(function (r) {
          return String(r.dataset.guestId || "");
        })
        .filter(Boolean)
        .slice(0, maxTotal);
      if (allIds.length === 0) {
        return;
      }
      team1 = [];
      team2 = [];
      if (allIds.length === 1) {
        team1 = [allIds[0]];
      } else {
        var desiredT1 = Math.min(maxPerTeam, Math.max(1, Math.ceil(allIds.length / 2)));
        var desiredT2 = Math.min(maxPerTeam, allIds.length - desiredT1);
        allIds.forEach(function (gid, idx) {
          var preferTeam1 = idx % 4 === 0 || idx % 4 === 3;
          if (preferTeam1 && team1.length < desiredT1) {
            team1.push(gid);
          } else if (!preferTeam1 && team2.length < desiredT2) {
            team2.push(gid);
          } else if (team1.length < desiredT1) {
            team1.push(gid);
          } else if (team2.length < desiredT2) {
            team2.push(gid);
          }
        });
        if (team2.length === 0 && team1.length >= 2) {
          team2.push(team1.pop());
        }
      }
      syncDom();
    }

    function copyFromAttackEditor() {
      var attackEditor = document.querySelector(".ladder-lineup-editor[data-side='attack']");
      if (!attackEditor) {
        return;
      }
      var atkT1 = Array.prototype.slice
        .call(attackEditor.querySelectorAll("input[name='team1_guest_ids']"))
        .map(function (el) {
          return String(el.value || "").trim();
        })
        .filter(Boolean);
      var atkT2 = Array.prototype.slice
        .call(attackEditor.querySelectorAll("input[name='team2_guest_ids']"))
        .map(function (el) {
          return String(el.value || "").trim();
        })
        .filter(Boolean);
      if (atkT1.length + atkT2.length === 0) {
        showLadderAlert("进攻阵容尚未选择任何门客", "阵容提示");
        return;
      }
      var clampedT1 = atkT1.slice(0, maxPerTeam);
      var clampedT2 = atkT2.slice(0, Math.min(maxPerTeam, Math.max(0, maxTotal - clampedT1.length)));
      if (clampedT1.length + clampedT2.length < atkT1.length + atkT2.length) {
        showLadderAlert(
          tierPrefix + "最多上阵 " + maxTotal + " 人（单队最多 " + maxPerTeam + " 人），已按上限保留前列门客",
          "阵容截断提示"
        );
      }
      team1 = clampedT1;
      team2 = clampedT2;
      syncDom();
    }

    editor.addEventListener("click", function (event) {
      var target = event.target;
      if (!(target instanceof HTMLElement)) {
        return;
      }
      if (target.classList.contains("ladder-pick-team1")) {
        var row1 = target.closest(".ladder-guest-row");
        if (row1 && row1.dataset.guestId) {
          toggleTeam(String(row1.dataset.guestId), 1);
        }
      } else if (target.classList.contains("ladder-pick-team2")) {
        var row2 = target.closest(".ladder-guest-row");
        if (row2 && row2.dataset.guestId) {
          toggleTeam(String(row2.dataset.guestId), 2);
        }
      } else if (target.classList.contains("ladder-auto-fill")) {
        autoFillRecommended();
      } else if (target.classList.contains("ladder-copy-attack")) {
        copyFromAttackEditor();
      } else if (target.classList.contains("ladder-clear-pick")) {
        team1 = [];
        team2 = [];
        syncDom();
      }
    });

    if (form) {
      form.addEventListener("submit", function (event) {
        syncDom();
        var total = team1.length + team2.length;
        if (total < 1) {
          event.preventDefault();
          showLadderAlert("请至少选择 1 名门客上阵", "阵容提示");
          return;
        }
        if (total > maxTotal) {
          event.preventDefault();
          showLadderAlert(tierPrefix + "最多可选择 " + maxTotal + " 名门客", "总人数限制");
          return;
        }
        if (team1.length > maxPerTeam || team2.length > maxPerTeam) {
          event.preventDefault();
          showLadderAlert(tierPrefix + "单队最多选择 " + maxPerTeam + " 名门客", "单队人数限制");
          return;
        }
        if (total >= 2 && (team1.length === 0 || team2.length === 0)) {
          event.preventDefault();
          showLadderAlert("上阵 2 名及以上门客时，一队与二队均需至少安排 1 名门客", "阵容提示");
        }
      });
    }

    syncDom();
  }

  function initSideTabs() {
    var root = document.getElementById("arena-ladder-lineup-section");
    if (!root || root.dataset.tabsBound === "1") {
      return;
    }
    root.dataset.tabsBound = "1";
    var tabs = root.querySelectorAll(".ladder-team-tab");
    var panes = root.querySelectorAll(".ladder-side-pane");
    tabs.forEach(function (tab) {
      tab.addEventListener("click", function () {
        var side = tab.dataset.side;
        tabs.forEach(function (btn) {
          btn.classList.toggle("is-active", btn.dataset.side === side);
        });
        panes.forEach(function (pane) {
          pane.classList.toggle("hidden", pane.dataset.side !== side);
        });
      });
    });
  }

  function initScrollPersistence() {
    var root = document.getElementById("arena-ladder-root");
    if (!root || root.dataset.scrollBound === "1") {
      return;
    }
    root.dataset.scrollBound = "1";

    root.addEventListener("submit", function (event) {
      if (event.defaultPrevented) {
        return;
      }
      saveLadderScroll(true);
    });

    root.addEventListener("click", function (event) {
      var target = event.target;
      if (target instanceof HTMLElement && target.closest(".ladder-report-link")) {
        saveLadderScroll(false);
      }
    });
  }

  function initArenaLadder() {
    if (!document.getElementById("arena-ladder-root")) {
      return;
    }
    initHoverTooltips();
    initBuyChanceForms();
    initChallengeForms();
    initSideTabs();
    initScrollPersistence();
    document.querySelectorAll(".ladder-lineup-editor").forEach(initLineupEditor);
    restoreLadderScroll();
  }

  document.addEventListener("DOMContentLoaded", initArenaLadder);
  document.addEventListener("partial-nav:loaded", initArenaLadder);
})();
