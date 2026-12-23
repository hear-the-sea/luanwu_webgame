(function () {
    "use strict";

    const TRIAL_SCROLL_KEY = "arena:scroll:trial";

    function saveTrialScroll(showFlashToast) {
        if (window.ArenaScrollMemory && typeof window.ArenaScrollMemory.save === "function") {
            window.ArenaScrollMemory.save(TRIAL_SCROLL_KEY, { showFlashToast: Boolean(showFlashToast) });
        }
    }

    function restoreTrialScroll() {
        if (window.ArenaScrollMemory && typeof window.ArenaScrollMemory.restore === "function") {
            window.ArenaScrollMemory.restore(TRIAL_SCROLL_KEY);
        }
    }

    function syncFiveFloorScrollHeight() {
        const splitEl = document.querySelector(".arena-trial .at-split");
        const tableEl = document.querySelector(".arena-trial .at-floors-table");
        if (!splitEl || !tableEl) {
            return;
        }
        const rows = Array.from(tableEl.querySelectorAll("tbody tr")).slice(0, 5);
        if (!rows.length) {
            return;
        }
        const theadEl = tableEl.querySelector("thead");
        const theadHeight = theadEl ? theadEl.getBoundingClientRect().height : 0;
        let totalHeight = theadHeight;
        rows.forEach(function (row) {
            totalHeight += row.getBoundingClientRect().height;
        });
        if (totalHeight > 0) {
            splitEl.style.setProperty("--at-five-rows-height", Math.ceil(totalHeight) + "px");
        }
    }

    syncFiveFloorScrollHeight();
    restoreTrialScroll();
    window.addEventListener("load", syncFiveFloorScrollHeight, { once: true });
    let resizeRaf = 0;
    const handleResize = function () {
        if (resizeRaf) {
            window.cancelAnimationFrame(resizeRaf);
        }
        resizeRaf = window.requestAnimationFrame(function () {
            resizeRaf = 0;
            syncFiveFloorScrollHeight();
        });
    };
    window.addEventListener("resize", handleResize, { passive: true });
    document.addEventListener("partial-nav:started", function () {
        window.removeEventListener("load", syncFiveFloorScrollHeight);
        window.removeEventListener("resize", handleResize);
        if (resizeRaf) {
            window.cancelAnimationFrame(resizeRaf);
            resizeRaf = 0;
        }
    }, { once: true });

    const trialRoot = document.querySelector(".arena-trial");
    if (trialRoot) {
        trialRoot.addEventListener("click", function (event) {
            const target = event.target;
            if (target instanceof HTMLElement && target.closest(".at-report-links a")) {
                saveTrialScroll(false);
            }
        });
    }

    const form = document.getElementById("trial-challenge-form");
    if (!form) {
        return;
    }

    const floorSelect = document.getElementById("trial-floor-select");
    const statusEl = document.getElementById("trial-selection-status");
    const autofillBtn = document.getElementById("trial-autofill-btn");
    const clearBtn = document.getElementById("trial-clear-btn");
    const defaultMaxPerTeam = parseInt(form.getAttribute("data-max-per-team") || "5", 10);
    const checkboxes = Array.from(form.querySelectorAll(".trial-guest-checkbox"));
    const teamBoxes = Array.from(form.querySelectorAll(".trial-team-box"));

    function getActiveRequiredTeams() {
        if (floorSelect && floorSelect.selectedOptions && floorSelect.selectedOptions.length > 0) {
            const opt = floorSelect.selectedOptions[0];
            const req = parseInt(opt.getAttribute("data-required-teams") || "1", 10);
            return Number.isNaN(req) ? 1 : Math.max(1, req);
        }
        return parseInt(form.getAttribute("data-required-teams") || "1", 10);
    }

    function getActiveMaxPerTeam() {
        if (floorSelect && floorSelect.selectedOptions && floorSelect.selectedOptions.length > 0) {
            const opt = floorSelect.selectedOptions[0];
            const cap = parseInt(opt.getAttribute("data-max-per-team") || String(defaultMaxPerTeam), 10);
            return Number.isNaN(cap) ? defaultMaxPerTeam : Math.max(1, cap);
        }
        return defaultMaxPerTeam;
    }

    function refreshTeamState() {
        const requiredTeams = getActiveRequiredTeams();
        const maxPerTeam = getActiveMaxPerTeam();
        teamBoxes.forEach(function (box) {
            const idx = parseInt(box.getAttribute("data-team-index") || "1", 10);
            const active = idx <= requiredTeams;
            box.style.display = active ? "" : "none";
            if (!active) {
                box.querySelectorAll(".trial-guest-checkbox").forEach(function (cb) {
                    cb.checked = false;
                });
            }
        });

        const ownerByGuest = {};
        const countByTeam = {};
        checkboxes.forEach(function (cb) {
            const team = parseInt(cb.getAttribute("data-team") || "1", 10);
            const gid = cb.getAttribute("data-guest-id");
            if (cb.checked && gid) {
                ownerByGuest[gid] = team;
                countByTeam[team] = (countByTeam[team] || 0) + 1;
            }
        });

        teamBoxes.forEach(function (box) {
            const idx = parseInt(box.getAttribute("data-team-index") || "1", 10);
            const cnt = countByTeam[idx] || 0;
            const counter = box.querySelector(".trial-team-count");
            if (counter) {
                counter.textContent = cnt + " / " + maxPerTeam;
            }
        });

        checkboxes.forEach(function (cb) {
            const team = parseInt(cb.getAttribute("data-team") || "1", 10);
            const gid = cb.getAttribute("data-guest-id");
            const ownedByOther = Boolean(gid && ownerByGuest[gid] && ownerByGuest[gid] !== team);
            const teamFull = !cb.checked && (countByTeam[team] || 0) >= maxPerTeam;
            cb.disabled = Boolean(ownedByOther || teamFull);
        });

        if (statusEl) {
            let ready = true;
            for (let t = 1; t <= requiredTeams; t += 1) {
                if (!countByTeam[t]) {
                    ready = false;
                    break;
                }
            }
            statusEl.textContent = ready
                ? "各接力队伍均已编入出战门客，可发起挑战。"
                : "需为全部 " + requiredTeams + " 支接力队伍分别至少勾选 1 名不重复门客。";
            statusEl.classList.toggle("is-incomplete", !ready);
        }
    }

    checkboxes.forEach(function (cb) {
        cb.addEventListener("change", refreshTeamState);
    });
    if (floorSelect) {
        floorSelect.addEventListener("change", function () {
            const opt = floorSelect.selectedOptions && floorSelect.selectedOptions[0];
            const floorUrl = opt ? opt.getAttribute("data-floor-url") : "";
            if (floorUrl) {
                saveTrialScroll(false);
                window.location.assign(floorUrl);
                return;
            }
            refreshTeamState();
        });
    }

    if (clearBtn) {
        clearBtn.addEventListener("click", function () {
            checkboxes.forEach(function (cb) {
                cb.checked = false;
                cb.disabled = false;
            });
            refreshTeamState();
        });
    }

    if (autofillBtn) {
        autofillBtn.addEventListener("click", function () {
            checkboxes.forEach(function (cb) {
                cb.checked = false;
                cb.disabled = false;
            });
            const requiredTeams = getActiveRequiredTeams();
            const maxPerTeam = getActiveMaxPerTeam();
            const uniqueGuests = [];
            const seenGuestIds = {};
            checkboxes.forEach(function (cb) {
                const gid = cb.getAttribute("data-guest-id");
                if (gid && !seenGuestIds[gid]) {
                    seenGuestIds[gid] = true;
                    uniqueGuests.push({
                        id: gid,
                        archetype: (cb.getAttribute("data-archetype") || "").trim(),
                    });
                }
            });

            const activeTeams = [];
            for (let t = 1; t <= requiredTeams; t += 1) {
                const box = form.querySelector('.trial-team-box[data-team-index="' + t + '"]');
                const rawPrio = box ? parseInt(box.getAttribute("data-wave-priority") || String(t), 10) : t;
                const preferred = box ? (box.getAttribute("data-preferred-archetype") || "any").trim() : "any";
                activeTeams.push({
                    teamNo: t,
                    priority: Number.isNaN(rawPrio) ? t : rawPrio,
                    preferred: preferred,
                });
            }
            activeTeams.sort(function (a, b) {
                return a.priority - b.priority || a.teamNo - b.teamNo;
            });

            const usedIds = {};
            const chosenByTeam = {};
            activeTeams.forEach(function (teamMeta) {
                chosenByTeam[teamMeta.teamNo] = [];
            });

            // 阶段 1：先为高物防（需文门客）波次锁定高阶文门客，避免被通用主阵误抢破壁核心
            activeTeams.forEach(function (teamMeta) {
                if (teamMeta.preferred !== "civil") {
                    return;
                }
                const chosen = chosenByTeam[teamMeta.teamNo];
                for (let i = 0; i < uniqueGuests.length && chosen.length < maxPerTeam; i += 1) {
                    const g = uniqueGuests[i];
                    if (!usedIds[g.id] && g.archetype === "civil") {
                        usedIds[g.id] = true;
                        chosen.push(g.id);
                    }
                }
            });

            // 阶段 2：按波次压力优先级从高到低依次分配（高法抗波优先选武门客），再补齐各队余位
            activeTeams.forEach(function (teamMeta) {
                const chosen = chosenByTeam[teamMeta.teamNo];
                if (teamMeta.preferred === "military") {
                    for (let i = 0; i < uniqueGuests.length && chosen.length < maxPerTeam; i += 1) {
                        const g = uniqueGuests[i];
                        if (!usedIds[g.id] && g.archetype === "military") {
                            usedIds[g.id] = true;
                            chosen.push(g.id);
                        }
                    }
                }
                for (let i = 0; i < uniqueGuests.length && chosen.length < maxPerTeam; i += 1) {
                    const g = uniqueGuests[i];
                    if (!usedIds[g.id]) {
                        usedIds[g.id] = true;
                        chosen.push(g.id);
                    }
                }
            });

            activeTeams.forEach(function (teamMeta) {
                const chosenMap = {};
                chosenByTeam[teamMeta.teamNo].forEach(function (id) {
                    chosenMap[id] = true;
                });
                const teamChecks = form.querySelectorAll('.trial-guest-checkbox[data-team="' + teamMeta.teamNo + '"]');
                teamChecks.forEach(function (cb) {
                    const gid = cb.getAttribute("data-guest-id");
                    if (gid && chosenMap[gid]) {
                        cb.checked = true;
                    }
                });
            });
            refreshTeamState();
        });
    }

    form.addEventListener("submit", function (event) {
        const requiredTeams = getActiveRequiredTeams();
        for (let t = 1; t <= requiredTeams; t += 1) {
            const selected = form.querySelectorAll('.trial-guest-checkbox[data-team="' + t + '"]:checked');
            if (!selected.length) {
                event.preventDefault();
                refreshTeamState();
                const message = "第 " + t + " 支接力队伍尚未安排门客，请先勾选后发起挑战。";
                if (statusEl && typeof statusEl.scrollIntoView === "function") {
                    statusEl.scrollIntoView({ behavior: "smooth", block: "center" });
                }
                if (window.gameDialog && typeof window.gameDialog.warning === "function") {
                    window.gameDialog.warning(message, { title: "阵容提示" });
                } else if (typeof window.gameAlert === "function") {
                    window.gameAlert(message, { title: "阵容提示" });
                } else if (typeof window.alert === "function") {
                    window.alert(message);
                }
                return;
            }
        }
        saveTrialScroll(true);
    });

    refreshTeamState();
})();
