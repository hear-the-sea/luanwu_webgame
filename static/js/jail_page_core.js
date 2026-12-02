(function initJailPageCore(root, factory) {
  const api = factory();
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  if (root) {
    root.JailPageCore = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function createJailPageCore() {
  "use strict";

  const signed = (value) => {
    const normalized = Number(value) || 0;
    return normalized > 0 ? `+${normalized}` : String(normalized);
  };

  const formatDeltaSummary = (result, speakerName = "") => {
    const parts = [
      `心防 ${signed(result?.heart_delta)}`,
      `归心 ${signed(result?.affinity_delta)}`,
    ];
    const speakerDelta = Number(result?.speaker_loyalty_delta) || 0;
    if (speakerDelta !== 0) {
      parts.push(`${speakerName || "说客"} 忠诚 ${signed(speakerDelta)}`);
    }
    return parts.join("｜");
  };

  const formatDialogueDelta = (item) => {
    const parts = [
      `心防 ${signed(item?.heart_delta)}`,
      `归心 ${signed(item?.affinity_delta)}`,
    ];
    const speakerDelta = Number(item?.speaker_loyalty_delta) || 0;
    if (speakerDelta !== 0) {
      parts.push(`${item?.speaker_name || "说客"}忠诚 ${signed(speakerDelta)}`);
    }
    return parts.join(" · ");
  };

  const formatHistoryItemText = (item) => {
    const text = String(item?.text || "").trim();
    const delta = formatDialogueDelta(item);
    return text ? `${text}｜${delta}` : delta;
  };

  const formatRecruitmentSummary = (payload) => {
    if (payload?.recruited !== true) {
      return "";
    }
    const loyalty = Number(payload?.initial_loyalty);
    if (!Number.isFinite(loyalty)) {
      return "";
    }
    const rawLevel = Number(payload?.starting_level);
    const level = Number.isFinite(rawLevel) && rawLevel >= 1 ? Math.trunc(rawLevel) : 1;
    return `已成为 ${level} 级门客｜初始忠诚 ${loyalty}`;
  };

  const formatSpeakerOptionLabel = (speaker) => {
    const name = String(speaker?.name || "");
    const archetype = String(speaker?.archetype_label || "");
    const assessment = String(speaker?.assessment || "");
    const meta = [archetype, assessment].filter(Boolean).join(" · ");
    const base = meta ? `${name}（${meta}）` : name;
    return speaker?.used_today ? `${base} · 今日已用` : base;
  };

  const formatOfferCondition = (offer) => {
    const mode = String(offer?.mode || "");
    const goldCost = Number(offer?.gold_cost) || 0;
    if (mode === "standard") {
      return `心防 ≤ ${offer?.heart_max ?? 30} · ${goldCost} 金条`;
    }
    if (mode === "negotiated") {
      return `心防 ≤ ${offer?.heart_max ?? 45} · 归心 ≥ ${offer?.affinity_min ?? 60} · ${goldCost} 金条`;
    }
    return `归心 ≥ ${offer?.affinity_min ?? 100} · ${goldCost} 金条`;
  };

  const formatOfferReward = (offer) => {
    const level = Number(offer?.starting_level) || 1;
    const loyalty = Number(offer?.initial_loyalty) || 0;
    const summary = String(offer?.reward_summary || "标准随机");
    return `起步 ${level} 级 · 忠诚 ${loyalty} · ${summary}`;
  };

  const buildInteractionPayload = (method, rawSpeakerId) => {
    const payload = { method: String(method || "") };
    if (method === "reason" || method === "might") {
      const speakerId = Number.parseInt(String(rawSpeakerId || ""), 10);
      if (Number.isInteger(speakerId) && speakerId > 0) {
        payload.speaker_id = speakerId;
      }
    }
    return payload;
  };

  const formatHistoryEntries = (entries) => {
    const normalized = (Array.isArray(entries) ? entries : [])
      .map((entry) => String(entry || "").replace(/\s+/g, " ").trim())
      .filter(Boolean);
    if (!normalized.length) {
      return "尚无招降记录。";
    }
    return normalized.map((entry, index) => `${index + 1}. ${entry}`).join("\n\n");
  };

  return {
    formatDeltaSummary,
    formatDialogueDelta,
    formatHistoryItemText,
    formatRecruitmentSummary,
    formatSpeakerOptionLabel,
    formatOfferCondition,
    formatOfferReward,
    buildInteractionPayload,
    formatHistoryEntries,
  };
});
