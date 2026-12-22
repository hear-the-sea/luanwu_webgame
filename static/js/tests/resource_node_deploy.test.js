const test = require("node:test");
const assert = require("node:assert/strict");

const {
  calculateGatheringMultiplier,
  calculateResourceNodeTravelTime,
  formatEstimatedDepleteSummary,
} = require("../resource-node-deploy-page.js");

test("calculateGatheringMultiplier scales smoothly with guests and troops and caps at 2.5x", () => {
  const cfg = {
    base: 0.6,
    per_guest: 0.045,
    max_guest_bonus: 0.9,
    per_100_troops: 0.025,
    max_troop_bonus: 1.0,
    max_multiplier: 2.5,
  };

  assert.ok(Math.abs(calculateGatheringMultiplier(1, 0, cfg) - 0.645) < 1e-6);
  assert.ok(Math.abs(calculateGatheringMultiplier(9, 1800, cfg) - 1.455) < 1e-6);
  assert.ok(Math.abs(calculateGatheringMultiplier(20, 4000, cfg) - 2.5) < 1e-6);
  assert.ok(Math.abs(calculateGatheringMultiplier(30, 9999, cfg) - 2.5) < 1e-6);
});

test("formatEstimatedDepleteSummary estimates depletion duration for full and partial mineral pools", () => {
  // 9h pool at 2.5x => 3.6h = 3 小时 36 分钟
  assert.equal(
    formatEstimatedDepleteSummary({ pool_base_hours: 9.0, remaining_ratio: 1.0, max_hold_hours: 12.0 }, 2.5),
    "约 3 小时 36 分钟采空",
  );
  // 50% remaining at 1.5x => 3 小时采空
  assert.equal(
    formatEstimatedDepleteSummary({ pool_base_hours: 9.0, remaining_ratio: 0.5, max_hold_hours: 12.0 }, 1.5),
    "约 3 小时采空",
  );
  // Very weak solo squad (0.645x on full 9h pool => 13.95h > 12h cap)
  assert.equal(
    formatEstimatedDepleteSummary({ pool_base_hours: 9.0, remaining_ratio: 1.0, max_hold_hours: 12.0 }, 0.645),
    "驻守 12 小时达上限（采不完）",
  );
});

test("initResourceNodeDeployPage supports standalone modal auto-troops, cancel, and onSuccess callbacks", async () => {
  const { initResourceNodeDeployPage } = require("../resource-node-deploy-page.js");

  function makeEl({ value = "", checked = false, dataset = {}, textContent = "" } = {}) {
    const listeners = new Map();
    return {
      value,
      checked,
      dataset,
      textContent,
      disabled: false,
      addEventListener(type, fn) {
        listeners.set(type, fn);
      },
      dispatch(type, evt = {}) {
        const fn = listeners.get(type);
        if (fn) return fn({ preventDefault() {}, ...evt });
        return undefined;
      },
    };
  }

  const guest1 = makeEl({ value: "101", dataset: { troopCapacity: "150" } });
  const troop1 = makeEl({ value: "0", dataset: { troopKey: "dao_ke", max: "100" } });
  const troop2 = makeEl({ value: "0", dataset: { troopKey: "dao_sheng", max: "200" } });
  const autoTroopsBtn = makeEl({ textContent: "一键配满" });
  const cancelBtn = makeEl({ textContent: "取消" });
  const submitBtn = makeEl({ textContent: "出兵占领" });
  const selectedCount = makeEl();
  const troopCapacityEl = makeEl();
  const capacityStatus = makeEl();
  const summaryGuests = makeEl();
  const summaryTroops = makeEl();
  const summaryMultiplier = makeEl();
  const summaryYield = makeEl();
  const configEl = {
    textContent: JSON.stringify({
      pool_base_hours: 9.0,
      remaining_ratio: 1.0,
      max_hold_hours: 12.0,
      multiplier_config: { base: 0.6, per_guest: 0.045, max_guest_bonus: 0.9, per_100_troops: 0.025, max_troop_bonus: 1.0, max_multiplier: 2.5 },
    }),
  };

  const form = makeEl({
    dataset: {
      deployApiUrl: "/manor/api/map/resource-nodes/deploy/",
      nodeId: "7",
      maxSquadSize: "5",
      mapUrl: "/manor/map/?region=resource_nodes",
    },
  });
  form.querySelectorAll = (sel) => {
    if (sel === "[data-rn-guest]") return [guest1];
    if (sel === "[data-rn-troop]") return [troop1, troop2];
    return [];
  };
  form.querySelector = (sel) => ({
    "[data-rn-selected-count]": selectedCount,
    "[data-rn-troop-capacity]": troopCapacityEl,
    "[data-rn-capacity-status]": capacityStatus,
    "[data-rn-summary-guests]": summaryGuests,
    "[data-rn-summary-troops]": summaryTroops,
    "[data-rn-summary-multiplier]": summaryMultiplier,
    "[data-rn-summary-yield]": summaryYield,
    "[data-rn-submit]": submitBtn,
    "[data-rn-auto-troops]": autoTroopsBtn,
  }[sel] || null);

  const modalContainer = {
    querySelector(sel) {
      if (sel === "[data-resource-node-deploy-page]") return form;
      if (sel === "#resource-node-deploy-config") return configEl;
      return null;
    },
    querySelectorAll(sel) {
      if (sel === "[data-rn-cancel]") return [cancelBtn];
      return [];
    },
  };

  let cancelled = 0;
  let succeededPayload = null;
  let postedBody = null;
  const runtime = {
    showGameToast() {},
    async fetch(_url, opts) {
      postedBody = JSON.parse(opts.body);
      return {
        ok: true,
        async json() {
          return { success: true, message: "部队已出发", occupation_id: 99 };
        },
      };
    },
  };

  initResourceNodeDeployPage(modalContainer, runtime, {
    onCancel() {
      cancelled += 1;
    },
    onSuccess(payload) {
      succeededPayload = payload;
    },
  });

  cancelBtn.dispatch("click");
  assert.equal(cancelled, 1);

  guest1.checked = true;
  guest1.dispatch("change");
  autoTroopsBtn.dispatch("click");
  assert.equal(troop1.value, "100");
  assert.equal(troop2.value, "50");
  assert.equal(submitBtn.disabled, false);

  await form.dispatch("submit");
  assert.deepEqual(postedBody, {
    node_id: 7,
    guest_ids: [101],
    troop_loadout: { dao_ke: 100, dao_sheng: 50 },
  });
  assert.equal(succeededPayload.occupation_id, 99);
  assert.equal(submitBtn.disabled, true);
});

test("initResourceNodeDeployPage previews merged multiplier and ETA in reinforcement mode", () => {
  const { initResourceNodeDeployPage } = require("../resource-node-deploy-page.js");

  function makeEl({ value = "", checked = false, dataset = {}, textContent = "" } = {}) {
    const listeners = new Map();
    return {
      value,
      checked,
      dataset,
      textContent,
      disabled: false,
      addEventListener(type, fn) {
        listeners.set(type, fn);
      },
      dispatch(type, evt = {}) {
        const fn = listeners.get(type);
        if (fn) return fn({ preventDefault() {}, ...evt });
        return undefined;
      },
    };
  }

  const guest1 = makeEl({ value: "201", dataset: { troopCapacity: "200" } });
  const troop1 = makeEl({ value: "0", dataset: { troopKey: "dao_ke", max: "200" } });
  const submitBtn = makeEl({ textContent: "出兵增援" });
  const selectedCount = makeEl();
  const troopCapacityEl = makeEl();
  const capacityStatus = makeEl();
  const summaryMultiplier = makeEl();
  const summaryYield = makeEl();
  const configEl = {
    textContent: JSON.stringify({
      pool_base_hours: 9.0,
      remaining_ratio: 0.5,
      max_hold_hours: 12.0,
      is_reinforcement: true,
      existing_guest_count: 2,
      existing_troop_count: 200,
      multiplier_config: { base: 0.6, per_guest: 0.045, max_guest_bonus: 0.9, per_100_troops: 0.025, max_troop_bonus: 1.0, max_multiplier: 2.5 },
    }),
  };

  const form = makeEl({
    dataset: {
      deployApiUrl: "/manor/api/map/resource-nodes/deploy/",
      nodeId: "9",
      maxSquadSize: "3",
      mapUrl: "/manor/map/?region=resource_nodes",
    },
  });
  form.querySelectorAll = (sel) => {
    if (sel === "[data-rn-guest]") return [guest1];
    if (sel === "[data-rn-troop]") return [troop1];
    return [];
  };
  form.querySelector = (sel) => ({
    "[data-rn-selected-count]": selectedCount,
    "[data-rn-troop-capacity]": troopCapacityEl,
    "[data-rn-capacity-status]": capacityStatus,
    "[data-rn-summary-multiplier]": summaryMultiplier,
    "[data-rn-summary-yield]": summaryYield,
    "[data-rn-submit]": submitBtn,
  }[sel] || null);

  const container = {
    querySelector(sel) {
      if (sel === "[data-resource-node-deploy-page]") return form;
      if (sel === "#resource-node-deploy-config") return configEl;
      return null;
    },
    querySelectorAll() {
      return [];
    },
  };

  initResourceNodeDeployPage(container, { showGameToast() {} });
  guest1.checked = true;
  guest1.dispatch("change");
  troop1.value = "200";
  troop1.dispatch("input");

  // Merged: (2+1)=3 guests => +0.135, (200+200)=400 troops => +0.10 => 0.6 + 0.135 + 0.10 = 0.835 => 83.5%
  assert.equal(summaryMultiplier.textContent, "83.5%");
  assert.match(capacityStatus.textContent, /合流后总计 3 名门客 \/ 400 名护院/);
  assert.equal(submitBtn.disabled, false);
});

test("formatEstimatedDepleteSummary accounts for remaining hold cap, daily 12h overflow, and time_scale", () => {
  // Reinforcement with only 2h remaining hold cap on 40% pool at 1.0x (needs 3.6h > 2h)
  assert.equal(
    formatEstimatedDepleteSummary(
      { pool_base_hours: 9.0, remaining_ratio: 0.4, max_hold_hours: 12.0, remaining_max_hold_hours: 2.0 },
      1.0,
    ),
    "驻守 2 小时达上限（采不完）",
  );
  // Daily 12h quota exhausted (0s left, 0.30x efficiency): 2.5x on full 9h pool => 3.6h / 0.3 = 12h
  assert.equal(
    formatEstimatedDepleteSummary(
      {
        pool_base_hours: 9.0,
        remaining_ratio: 1.0,
        max_hold_hours: 12.0,
        daily_full_remaining_seconds: 0,
        daily_overflow_efficiency: 0.3,
      },
      2.5,
    ),
    "约 12 小时采空",
  );
  // Accelerated server (time_scale_multiplier = 2.0): 3.6h game time => 1h48m real time
  assert.equal(
    formatEstimatedDepleteSummary(
      { pool_base_hours: 9.0, remaining_ratio: 1.0, max_hold_hours: 12.0, time_scale_multiplier: 2.0 },
      2.5,
    ),
    "约 1 小时 48 分钟采空",
  );
});

test("mobile resource node deploy modal and standalone page use single-layer scroll containment", () => {
  const fs = require("node:fs");
  const path = require("node:path");
  const css = fs.readFileSync(path.resolve(__dirname, "../../../src/input.css"), "utf8");
  const mapHtml = fs.readFileSync(
    path.resolve(__dirname, "../../../gameplay/templates/gameplay/map.html"),
    "utf8",
  );

  assert.doesNotMatch(
    mapHtml,
    /id="resource-node-deploy-modal-body"[^>]*aria-live=/,
  );
  assert.match(
    css,
    /\.full-layout:has\(\[data-map-page\]\) > \.content-area\.is-rn-deploy-modal-open\s*\{[\s\S]*?overflow-y:\s*hidden;[\s\S]*?-webkit-overflow-scrolling:\s*auto;/,
  );
  assert.match(
    css,
    /\.tw-modal-overlay\.tw-rn-deploy-overlay\s*\{[\s\S]*?env\(safe-area-inset-top[\s\S]*?overflow-y:\s*auto;[\s\S]*?overscroll-behavior:\s*contain;/,
  );
  assert.match(
    css,
    /\.tw-rn-deploy-modal\s*\{[\s\S]*?min-height:\s*0;[\s\S]*?90dvh/,
  );
  assert.match(
    css,
    /\.tw-rn-deploy-modal-header\s*\{[\s\S]*?flex:\s*0 0 auto;/,
  );
  assert.match(
    css,
    /\.tw-rn-deploy-modal-body\s*\{[\s\S]*?flex:\s*1 1 auto;[\s\S]*?min-height:\s*0;[\s\S]*?overscroll-behavior:\s*contain;[\s\S]*?touch-action:\s*pan-y;[\s\S]*?-webkit-overflow-scrolling:\s*touch;/,
  );
  assert.match(
    css,
    /@media \(max-width:\s*899px\)\s*\{\s*\.tw-rn-deploy-shell \.tw-rn-modal-scroll,\s*\.tw-rn-deploy-shell\.is-modal \.tw-rn-modal-scroll\s*\{\s*max-height:\s*none;\s*overflow-y:\s*visible;\s*scrollbar-gutter:\s*auto;/,
  );
  assert.match(
    css,
    /@media \(max-width:\s*899px\)[\s\S]*?\.tw-rn-deploy-shell \.tw-raid-troop-input\s*\{\s*font-size:\s*16px;/,
  );
  assert.match(
    css,
    /@media \(max-width:\s*480px\)[\s\S]*?\.tw-rn-deploy-shell \.tw-raid-troop-controls\s*\{\s*grid-template-columns:\s*repeat\(4,\s*minmax\(0,\s*1fr\)\);/,
  );
  assert.match(
    css,
    /@media \(min-width:\s*900px\) and \(max-height:\s*520px\)[\s\S]*?\.tw-rn-deploy-shell\.is-modal \.tw-rn-modal-scroll\s*\{\s*max-height:\s*none;/,
  );
});

test("calculateResourceNodeTravelTime matches backend agility, march order, Rudolph, and time_scale rules", () => {
  const baseCfg = { base_travel_time_seconds: 1800, is_under_march_order: false, time_scale_multiplier: 1.0 };
  assert.equal(calculateResourceNodeTravelTime(baseCfg, [0], false).seconds, 1800);
  // Every 12 agility reduces 1%: 360 => -30% => 1260s, 720 => -60% => 720s
  assert.equal(calculateResourceNodeTravelTime(baseCfg, [360], false).seconds, 1260);
  assert.equal(calculateResourceNodeTravelTime(baseCfg, [720], false).seconds, 720);
  // 900 agility still caps at 60% reduction
  assert.equal(calculateResourceNodeTravelTime(baseCfg, [900], false).seconds, 720);
  // Mixed squad average agility (120 + 360) / 2 = 240 => -20% => 1440s
  assert.equal(calculateResourceNodeTravelTime(baseCfg, [120, 360], false).seconds, 1440);
  // Combined with march order (-20%) and Rudolph (-15%): 720 -> 576 -> 489
  const marchCfg = { base_travel_time_seconds: 1800, is_under_march_order: true, time_scale_multiplier: 1.0 };
  assert.equal(calculateResourceNodeTravelTime(marchCfg, [720], true).seconds, 489);
  // With time_scale_multiplier=2.0: 720 / 2 = 360; < 1.0 (0.5): 720 / 0.5 = 1440
  assert.equal(calculateResourceNodeTravelTime({ ...baseCfg, time_scale_multiplier: 2.0 }, [720], false).seconds, 360);
  assert.equal(calculateResourceNodeTravelTime({ ...baseCfg, time_scale_multiplier: 0.5 }, [720], false).seconds, 1440);
});

test("initResourceNodeDeployPage updates travel pill text and tooltip live for agility, march order, and Rudolph", () => {
  const { initResourceNodeDeployPage } = require("../resource-node-deploy-page.js");

  function makeEl({ value = "", checked = false, dataset = {}, textContent = "" } = {}) {
    const listeners = new Map();
    return {
      value,
      checked,
      dataset,
      textContent,
      title: "",
      disabled: false,
      addEventListener(type, fn) {
        listeners.set(type, fn);
      },
      dispatch(type, evt = {}) {
        const fn = listeners.get(type);
        if (fn) return fn({ preventDefault() {}, ...evt });
        return undefined;
      },
    };
  }

  const guest1 = makeEl({ value: "301", dataset: { agility: "150", troopCapacity: "100", rudolphExpress: "1" } });
  const travelPill = makeEl({ textContent: "行军 24.0 分钟" });
  const selectedCount = makeEl();
  const troopCapacityEl = makeEl();
  const capacityStatus = makeEl();
  const submitBtn = makeEl({ textContent: "出兵占领" });
  const configEl = {
    textContent: JSON.stringify({
      pool_base_hours: 9.0,
      remaining_ratio: 1.0,
      max_hold_hours: 12.0,
      base_travel_time_seconds: 1800,
      is_under_march_order: true,
      time_scale_multiplier: 1.0,
      multiplier_config: {},
    }),
  };

  const form = makeEl({ dataset: { deployApiUrl: "/deploy/", nodeId: "1", maxSquadSize: "5" } });
  form.querySelectorAll = (sel) => (sel === "[data-rn-guest]" ? [guest1] : []);
  form.querySelector = (sel) => ({
    "[data-rn-selected-count]": selectedCount,
    "[data-rn-troop-capacity]": troopCapacityEl,
    "[data-rn-capacity-status]": capacityStatus,
    "[data-rn-submit]": submitBtn,
  }[sel] || null);
  const container = {
    querySelector(sel) {
      if (sel === "[data-resource-node-deploy-page]") return form;
      if (sel === "#resource-node-deploy-config") return configEl;
      if (sel === "[data-rn-travel-pill]") return travelPill;
      return null;
    },
    querySelectorAll: () => [],
  };

  initResourceNodeDeployPage(container, { showGameToast() {} });
  assert.equal(travelPill.textContent, "行军 24.0 分钟");
  guest1.checked = true;
  guest1.dispatch("change");
  // 150 agi => -12.5% => 1575s; march order => ceil(1260) = 1260s; Rudolph => 1071s = 17分钟51秒
  assert.equal(travelPill.textContent, "行军 17分钟51秒");
  assert.equal(travelPill.title, "平均敏捷 150，减免 12.5% · 行军令 -20% · 雪夜特急 -15%");

  guest1.checked = false;
  guest1.dispatch("change");
  assert.equal(travelPill.textContent, "行军 24.0 分钟");
  assert.equal(travelPill.title, "");
});
