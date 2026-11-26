(function () {
  "use strict";

  function getTabLabel(tab) {
    var labelEl = tab.querySelector(".guide-tab-label");
    return (labelEl ? labelEl.textContent : tab.textContent || "").trim();
  }

  function initGuidePage() {
    var guidePage = document.getElementById("guide-page");
    var guideNav = guidePage && guidePage.querySelector("[data-guide-nav]");
    if (!guideNav || guideNav.dataset.initialized) return;
    guideNav.dataset.initialized = "true";

    var tabs = Array.from(guideNav.querySelectorAll('[role="tab"]'));
    var panels = tabs.map(function (tab) {
      return guidePage.querySelector("#" + tab.getAttribute("aria-controls"));
    });
    var skipLink = guidePage.querySelector(".guide-skip-link");
    var reader = guidePage.querySelector(".guide-reader");
    var prevBtn = guidePage.querySelector("[data-guide-prev]");
    var nextBtn = guidePage.querySelector("[data-guide-next]");
    var searchInput = guidePage.querySelector("[data-guide-search]");
    var searchClear = guidePage.querySelector("[data-guide-search-clear]");
    var searchStatus = guidePage.querySelector("[data-guide-search-status]");
    var emptyState = guidePage.querySelector("[data-guide-empty]");
    var currentIndex = 0;

    function updatePager(index) {
      if (prevBtn) {
        if (index > 0) {
          prevBtn.disabled = false;
          prevBtn.textContent = "← 上一章：" + getTabLabel(tabs[index - 1]);
        } else {
          prevBtn.disabled = true;
          prevBtn.textContent = "← 上一章";
        }
      }
      if (nextBtn) {
        if (index < tabs.length - 1) {
          nextBtn.disabled = false;
          nextBtn.textContent = "下一章：" + getTabLabel(tabs[index + 1]) + " →";
        } else {
          nextBtn.disabled = true;
          nextBtn.textContent = "下一章 →";
        }
      }
    }

    function updateEmptyState(query) {
      if (!emptyState) return;
      if (!query) {
        emptyState.hidden = true;
        return;
      }
      var activePanel = panels[currentIndex];
      var matchCount = Number((activePanel && activePanel.dataset.guideMatchCount) || 0);
      emptyState.hidden = matchCount > 0;
    }

    function selectTab(index, updateUrl) {
      currentIndex = index;
      tabs.forEach(function (tab, i) {
        var selected = i === index;
        tab.classList.toggle("active", selected);
        tab.setAttribute("aria-selected", String(selected));
        tab.tabIndex = selected ? 0 : -1;
        panels[i].hidden = !selected;
      });
      if (skipLink && panels[index]) {
        skipLink.setAttribute("href", "#" + panels[index].id);
      }
      if (reader) reader.scrollTop = 0;
      updatePager(index);
      updateEmptyState(searchInput ? searchInput.value.trim() : "");
      if (updateUrl && panels[index]) {
        window.history.replaceState(window.history.state, "", "#" + panels[index].id);
      }
    }

    function setSearchHidden(el, hidden) {
      if (!el) return;
      if (hidden) el.setAttribute("data-guide-search-hidden", "true");
      else el.removeAttribute("data-guide-search-hidden");
    }

    function resetPanelFilter(panel) {
      delete panel.dataset.guideMatchCount;
      panel.querySelectorAll("[data-guide-search-hidden]").forEach(function (el) {
        el.removeAttribute("data-guide-search-hidden");
      });
      panel.querySelectorAll(".is-search-match").forEach(function (el) {
        el.classList.remove("is-search-match");
      });
    }

    function filterPanel(panel, query) {
      var matchCount = 0;

      // Filter tips cards and hide empty tip groups
      var tipsBox = panel.querySelector(".guide-tips");
      if (tipsBox) {
        var tipsMatches = 0;
        var children = Array.from(tipsBox.children);
        var currentHeading = null;
        children.forEach(function (child) {
          if (child.tagName === "H4") {
            currentHeading = child;
            return;
          }
          if (child.tagName === "UL") {
            var groupMatches = 0;
            Array.from(child.querySelectorAll("li")).forEach(function (item) {
              var hit = item.textContent.toLowerCase().indexOf(query) !== -1;
              setSearchHidden(item, !hit);
              item.classList.toggle("is-search-match", hit);
              if (hit) groupMatches += 1;
            });
            setSearchHidden(child, groupMatches === 0);
            if (currentHeading) setSearchHidden(currentHeading, groupMatches === 0);
            tipsMatches += groupMatches;
          }
        });
        setSearchHidden(tipsBox, tipsMatches === 0);
        matchCount += tipsMatches;
      }

      // Filter definition grid items
      panel.querySelectorAll(".guide-definitions").forEach(function (dl) {
        var defMatches = 0;
        Array.from(dl.children).forEach(function (row) {
          var hit = row.textContent.toLowerCase().indexOf(query) !== -1;
          setSearchHidden(row, !hit);
          row.classList.toggle("is-search-match", hit);
          if (hit) defMatches += 1;
        });
        setSearchHidden(dl, defMatches === 0);
        matchCount += defMatches;
      });

      // Filter prose & callout blocks
      panel.querySelectorAll(".guide-prose, .guide-callout").forEach(function (block) {
        if (block.parentElement && block.parentElement.classList.contains("guide-prose")) {
          return;
        }
        var blockMatches = 0;
        Array.from(block.querySelectorAll("p")).forEach(function (p) {
          var hit = p.textContent.toLowerCase().indexOf(query) !== -1;
          setSearchHidden(p, !hit);
          p.classList.toggle("is-search-match", hit);
          if (hit) blockMatches += 1;
        });
        block.querySelectorAll(".guide-callout").forEach(function (nested) {
          var nestedHasVisible = Array.from(nested.querySelectorAll("p")).some(function (p) {
            return !p.hasAttribute("data-guide-search-hidden");
          });
          setSearchHidden(nested, !nestedHasVisible);
        });
        setSearchHidden(block, blockMatches === 0);
        matchCount += blockMatches;
      });

      panel.dataset.guideMatchCount = String(matchCount);
      return matchCount;
    }

    function applySearch(rawValue) {
      var query = (rawValue || "").trim().toLowerCase();
      if (searchClear) searchClear.hidden = !query;

      if (!query) {
        panels.forEach(resetPanelFilter);
        tabs.forEach(function (tab) {
          tab.classList.remove("is-muted");
          var badge = tab.querySelector("[data-guide-tab-count]");
          if (badge) {
            badge.textContent = "";
            badge.hidden = true;
          }
        });
        if (searchStatus) {
          searchStatus.textContent = "";
          searchStatus.hidden = true;
        }
        updateEmptyState("");
        return;
      }

      var totalMatches = 0;
      var firstMatchIndex = -1;
      panels.forEach(function (panel, i) {
        var count = filterPanel(panel, query);
        totalMatches += count;
        if (count > 0 && firstMatchIndex === -1) firstMatchIndex = i;
        var badge = tabs[i].querySelector("[data-guide-tab-count]");
        if (badge) {
          badge.textContent = count > 0 ? String(count) : "";
          badge.hidden = count === 0;
        }
        tabs[i].classList.toggle("is-muted", count === 0);
      });

      if (searchStatus) {
        searchStatus.hidden = false;
        searchStatus.textContent = totalMatches > 0
          ? "全攻略找到 " + totalMatches + " 处相关内容"
          : "未找到「" + rawValue.trim() + "」相关内容";
      }

      var currentMatches = Number(panels[currentIndex].dataset.guideMatchCount || 0);
      if (currentMatches === 0 && firstMatchIndex >= 0) {
        selectTab(firstMatchIndex, false);
      } else {
        if (reader) reader.scrollTop = 0;
        updateEmptyState(query);
      }
    }

    tabs.forEach(function (tab, index) {
      tab.addEventListener("click", function (event) {
        if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        selectTab(index, true);
      });
      tab.addEventListener("keydown", function (event) {
        var next = index;
        if (event.key === "ArrowRight") next = (index + 1) % tabs.length;
        else if (event.key === "ArrowLeft") next = (index + tabs.length - 1) % tabs.length;
        else if (event.key === "Home") next = 0;
        else if (event.key === "End") next = tabs.length - 1;
        else if (event.key !== " ") return;
        event.preventDefault();
        selectTab(next, true);
        tabs[next].focus();
      });
    });

    if (prevBtn) {
      prevBtn.addEventListener("click", function () {
        if (currentIndex > 0) selectTab(currentIndex - 1, true);
      });
    }
    if (nextBtn) {
      nextBtn.addEventListener("click", function () {
        if (currentIndex < tabs.length - 1) selectTab(currentIndex + 1, true);
      });
    }
    if (searchInput) {
      searchInput.addEventListener("input", function () {
        applySearch(searchInput.value);
      });
      searchInput.addEventListener("keydown", function (event) {
        if (event.key === "Escape" && searchInput.value) {
          searchInput.value = "";
          applySearch("");
        }
      });
    }
    if (searchClear && searchInput) {
      searchClear.addEventListener("click", function () {
        searchInput.value = "";
        applySearch("");
        searchInput.focus();
      });
    }

    var initial = tabs.findIndex(function (tab) {
      return tab.getAttribute("href") === window.location.hash;
    });
    selectTab(initial >= 0 ? initial : 0, false);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initGuidePage, { once: true });
  } else {
    initGuidePage();
  }
  document.addEventListener("partial-nav:loaded", initGuidePage);
})();
