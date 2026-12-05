(() => {
  const MAX_PREVIEW_SKILL_NAMES = 3;

  const extractSkillName = (element) => {
    const strong = element.querySelector(".event-passive-skill > strong");
    const raw = (strong?.textContent || "").trim();
    if (raw) {
      return raw;
    }
    const tag = element.querySelector(".tech-tag");
    return (tag?.textContent || "").replace(/^被动技能：/, "").trim();
  };

  const buildPreviewNames = (elements) => {
    const names = [];
    const seen = new Set();
    elements.forEach((element) => {
      const name = extractSkillName(element);
      if (name && !seen.has(name)) {
        seen.add(name);
        names.push(name);
      }
    });
    if (names.length === 0) {
      return "";
    }
    if (names.length <= MAX_PREVIEW_SKILL_NAMES) {
      return names.join("、");
    }
    return `${names.slice(0, MAX_PREVIEW_SKILL_NAMES).join("、")} 等`;
  };

  const collectContiguousRuns = (container, predicate) => {
    const runs = [];
    let current = [];
    const children = [...(container.children || [])];
    for (const child of children) {
      if (predicate(child)) {
        current.push(child);
      } else if (current.length > 0) {
        runs.push(current);
        current = [];
      }
    }
    if (current.length > 0) {
      runs.push(current);
    }
    return runs;
  };

  const createGroupToggleButton = (doc, { count, previewNames, isInline }) => {
    const button = doc.createElement("button");
    button.type = "button";
    button.className = isInline ? "battle-passive-toggle is-inline" : "battle-passive-toggle";
    button.setAttribute("aria-expanded", "false");

    const arrow = doc.createElement("span");
    arrow.className = "battle-passive-toggle-arrow";
    arrow.setAttribute("aria-hidden", "true");
    arrow.textContent = "▸";

    const label = doc.createElement("span");
    label.className = "battle-passive-toggle-label";
    label.textContent = previewNames
      ? `被动技能 ×${count}（${previewNames}）`
      : `被动技能 ×${count}`;

    const action = doc.createElement("span");
    action.className = "battle-passive-toggle-action";
    action.textContent = "展开";

    button.appendChild(arrow);
    button.appendChild(label);
    button.appendChild(action);
    return { button, arrow, action };
  };

  const initBattleReportPassives = (rootDoc = document) => {
    const pages = [...rootDoc.querySelectorAll(".battle-report-page")];
    pages.forEach((page) => {
      if (page.dataset.passiveFoldBound === "1") {
        return;
      }
      page.dataset.passiveFoldBound = "1";

      const groups = [];
      let totalPassiveCount = 0;

      const registerGroup = (items, { isInline }) => {
        if (items.length === 0) {
          return;
        }
        const previewNames = buildPreviewNames(items);
        const { button, arrow, action } = createGroupToggleButton(rootDoc, {
          count: items.length,
          previewNames,
          isInline,
        });

        const wrapper = rootDoc.createElement(isInline ? "div" : "li");
        wrapper.className = isInline
          ? "event-passive-group-toggle-inline"
          : "event-passive-group-toggle-row";
        wrapper.appendChild(button);

        const firstItem = items[0];
        if (firstItem.parentNode) {
          firstItem.parentNode.insertBefore(wrapper, firstItem);
        }

        const groupState = {
          expanded: false,
          items,
          button,
          arrow,
          action,
          setExpanded(nextExpanded) {
            groupState.expanded = Boolean(nextExpanded);
            button.setAttribute("aria-expanded", groupState.expanded ? "true" : "false");
            arrow.textContent = groupState.expanded ? "▾" : "▸";
            action.textContent = groupState.expanded ? "收起" : "展开";
            items.forEach((el) => {
              el.hidden = !groupState.expanded;
              el.dataset.passiveCollapsed = groupState.expanded ? "false" : "true";
            });
          },
        };

        groupState.setExpanded(false);
        groups.push(groupState);
        totalPassiveCount += items.length;
      };

      // 1. 折叠每个阵营行动列表内连续的独立被动行（li.event-passive-row）
      page.querySelectorAll("ul.round-action-list").forEach((list) => {
        const runs = collectContiguousRuns(
          list,
          (el) => el.classList && el.classList.contains("event-passive-row"),
        );
        runs.forEach((run) => registerGroup(run, { isInline: false }));
      });

      // 2. 折叠单次攻击明细内连续的内联被动条目（.event-passive-entry）
      page.querySelectorAll(".round-action-list > li > .tw-muted").forEach((detailBox) => {
        const runs = collectContiguousRuns(
          detailBox,
          (el) => el.classList && el.classList.contains("event-passive-entry"),
        );
        runs.forEach((run) => registerGroup(run, { isInline: true }));
      });

      const toggleAllButton = page.querySelector("[data-passive-toggle-all]");
      const syncToggleAllButton = () => {
        if (!toggleAllButton) {
          return;
        }
        if (totalPassiveCount === 0) {
          toggleAllButton.hidden = true;
          return;
        }
        toggleAllButton.hidden = false;
        const allExpanded = groups.every((group) => group.expanded);
        toggleAllButton.setAttribute("aria-expanded", allExpanded ? "true" : "false");
        toggleAllButton.textContent = allExpanded
          ? `收起全部被动（共 ${totalPassiveCount} 条）`
          : `展开全部被动（共 ${totalPassiveCount} 条）`;
      };

      groups.forEach((group) => {
        group.button.addEventListener("click", () => {
          group.setExpanded(!group.expanded);
          syncToggleAllButton();
        });
      });

      if (toggleAllButton) {
        toggleAllButton.addEventListener("click", () => {
          const shouldExpandAll = !groups.every((group) => group.expanded);
          groups.forEach((group) => group.setExpanded(shouldExpandAll));
          syncToggleAllButton();
        });
      }

      syncToggleAllButton();
    });
  };

  if (typeof document !== "undefined") {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", () => initBattleReportPassives(document));
    } else {
      initBattleReportPassives(document);
    }
    document.addEventListener("partial-nav:loaded", () => initBattleReportPassives(document));
  }

  if (typeof module !== "undefined" && module.exports) {
    module.exports = { initBattleReportPassives };
  }
})();
