(function () {
    "use strict";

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
                ? "各阵均已编入出战门客，可发起挑战。"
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
            const uniqueGuestIds = [];
            checkboxes.forEach(function (cb) {
                const gid = cb.getAttribute("data-guest-id");
                if (gid && uniqueGuestIds.indexOf(gid) === -1) {
                    uniqueGuestIds.push(gid);
                }
            });
            let cursor = 0;
            for (let t = 1; t <= requiredTeams; t += 1) {
                const teamChecks = form.querySelectorAll('.trial-guest-checkbox[data-team="' + t + '"]');
                let assigned = 0;
                for (let i = 0; i < teamChecks.length && assigned < maxPerTeam && cursor < uniqueGuestIds.length; i += 1) {
                    if (teamChecks[i].getAttribute("data-guest-id") === uniqueGuestIds[cursor]) {
                        teamChecks[i].checked = true;
                        assigned += 1;
                        cursor += 1;
                    }
                }
            }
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
                return;
            }
        }
    });

    refreshTeamState();
})();
