const test = require("node:test");
const assert = require("node:assert/strict");

const core = require("../jail_page_core.js");

test("formatDeltaSummary omits zero speaker change and keeps signs", () => {
  assert.equal(
    core.formatDeltaSummary({ heart_delta: -6, affinity_delta: 10, speaker_loyalty_delta: 0 }),
    "心防 -6｜归心 +10"
  );
  assert.equal(
    core.formatDeltaSummary({ heart_delta: 2, affinity_delta: -4, speaker_loyalty_delta: -1 }, "生涩辩士"),
    "心防 +2｜归心 -4｜生涩辩士 忠诚 -1"
  );
});

test("buildInteractionPayload includes speaker only for speaker methods", () => {
  assert.deepEqual(core.buildInteractionPayload("kindness", "12"), { method: "kindness" });
  assert.deepEqual(core.buildInteractionPayload("reason", "12"), { method: "reason", speaker_id: 12 });
  assert.deepEqual(core.buildInteractionPayload("might", ""), { method: "might" });
});

test("formatRecruitmentSummary reports the generated level and loyalty", () => {
  assert.equal(
    core.formatRecruitmentSummary({ recruited: true, initial_loyalty: 75 }),
    "已成为 1 级门客｜初始忠诚 75"
  );
  assert.equal(
    core.formatRecruitmentSummary({ recruited: true, starting_level: 5, initial_loyalty: 65 }),
    "已成为 5 级门客｜初始忠诚 65"
  );
  assert.equal(core.formatRecruitmentSummary({ recruited: false, initial_loyalty: 75 }), "");
  assert.equal(core.formatRecruitmentSummary({ recruited: false, initial_loyalty: null }), "");
  assert.equal(core.formatRecruitmentSummary({}), "");
});

test("formatSpeakerOptionLabel appends archetype, qualitative assessment, and used state", () => {
  assert.equal(
    core.formatSpeakerOptionLabel({
      name: "诸葛亮",
      archetype_label: "文",
      assessment: "气势压制",
      used_today: false,
    }),
    "诸葛亮（文 · 气势压制）"
  );
  assert.equal(
    core.formatSpeakerOptionLabel({
      name: "张飞",
      archetype_label: "武",
      assessment: "势均力敌",
      used_today: true,
    }),
    "张飞（武 · 势均力敌） · 今日已用"
  );
});

test("formatOfferCondition and formatOfferReward format each recruitment mode", () => {
  assert.equal(
    core.formatOfferCondition({ mode: "standard", heart_max: 30, gold_cost: 1 }),
    "心防 ≤ 30 · 1 金条"
  );
  assert.equal(
    core.formatOfferCondition({ mode: "negotiated", heart_max: 45, affinity_min: 60, gold_cost: 1 }),
    "心防 ≤ 45 · 归心 ≥ 60 · 1 金条"
  );
  assert.equal(
    core.formatOfferCondition({ mode: "heartfelt", affinity_min: 100, gold_cost: 2 }),
    "归心 ≥ 100 · 2 金条"
  );
  assert.equal(
    core.formatOfferReward({ starting_level: 8, initial_loyalty: 65, reward_summary: "属性择优 · 运势保底" }),
    "起步 8 级 · 忠诚 65 · 属性择优 · 运势保底"
  );
});

test("formatDialogueDelta and formatHistoryItemText render signed deltas consistently", () => {
  assert.equal(
    core.formatDialogueDelta({ heart_delta: -4, affinity_delta: 12, speaker_loyalty_delta: 0 }),
    "心防 -4 · 归心 +12"
  );
  assert.equal(
    core.formatHistoryItemText({
      text: "对方语气温和了许多。",
      heart_delta: 2,
      affinity_delta: -4,
      speaker_name: "生涩辩士",
      speaker_loyalty_delta: -1,
    }),
    "对方语气温和了许多。｜心防 +2 · 归心 -4 · 生涩辩士忠诚 -1"
  );
});

test("formatHistoryEntries prepares readable text for the shared dialog", () => {
  assert.equal(
    core.formatHistoryEntries(["第一次交涉  心防 -6", "第二次交涉\n归心 +10"]),
    "1. 第一次交涉 心防 -6\n\n2. 第二次交涉 归心 +10"
  );
  assert.equal(core.formatHistoryEntries([]), "尚无招降记录。");
});
