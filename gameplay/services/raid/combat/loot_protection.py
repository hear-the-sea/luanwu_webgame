"""真人防守方连续战败被掠夺与防连抓的冷却与 24 小时收益递减策略。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from django.utils import timezone

from gameplay.constants import PVPConstants
from gameplay.models import BotProfile, Manor, RaidRun
from gameplay.services.pvp_runtime.loot import normalize_positive_int_mapping

_PROTECTED_BLOCK_MODES = frozenset({"cooldown", "daily_limit"})


@dataclass(frozen=True)
class RepeatLootPolicy:
    loot_multiplier: float = 1.0
    allow_new_guest_capture: bool = True
    mode: str = ""
    recent_looted_count_24h: int = 0
    cooldown_remaining_seconds: int = 0


def format_repeat_loot_protection_notice(mode: str, *, cooldown_remaining_seconds: int = 0) -> str:
    """格式化重复被掠保护与冷却的清晰中文提示（供战报统一复用）。"""
    normalized_mode = str(mode or "").strip()
    if normalized_mode == "cooldown":
        if cooldown_remaining_seconds > 0:
            minutes = max(1, (int(cooldown_remaining_seconds) + 59) // 60)
            return (
                f"\n\n掠夺保护：目标处于战败免掠冷却中（约剩{minutes}分钟），"
                "本场未掠夺资源与物品、不计声望与战斗回收，也未新增俘获庄园门客。"
            )
        return "\n\n掠夺保护：目标处于战败免掠冷却中，本场未掠夺资源与物品、不计声望与战斗回收，也未新增俘获庄园门客。"
    if normalized_mode == "daily_limit":
        return (
            "\n\n掠夺保护：目标24小时内已达被掠上限，本场未掠夺资源与物品、不计声望与战斗回收，也未新增俘获庄园门客。"
        )
    if normalized_mode == "decay":
        return "\n\n连续被掠递减：目标24小时内再次战败，本场资源与物品掠夺收益减半。"
    return ""


def _run_had_effective_loot(run: RaidRun) -> bool:
    return bool(normalize_positive_int_mapping(run.loot_resources)) or bool(
        normalize_positive_int_mapping(run.loot_items)
    )


def _run_was_blocked_by_repeat_protection(run: RaidRun) -> bool:
    rewards = run.battle_rewards if isinstance(run.battle_rewards, dict) else {}
    protection = rewards.get("loot_protection")
    if not isinstance(protection, dict):
        return False
    return str(protection.get("mode") or "").strip() in _PROTECTED_BLOCK_MODES


def _run_was_blocked_by_anti_farm_loot(run: RaidRun) -> bool:
    rewards = run.battle_rewards if isinstance(run.battle_rewards, dict) else {}
    anti_farm = rewards.get("anti_farm")
    return isinstance(anti_farm, dict) and anti_farm.get("allow_loot") is False


def _run_counts_toward_repeat_protection(run: RaidRun) -> bool:
    """统计所有未被冷却/日上限或反互刷免掠拦截的真人防守战败场次。

    即使防守方当时空仓（无有效资源/物品被掠），只要该场未被保护或反互刷免掠拦截，也计入冷却与 24h 次数，
    防止进攻方针对空仓真人玩家无限连打刷抓门客；已受冷却/上限/反互刷免掠拦截的场次不再顺延冷却或充数激活保护盾。
    """
    if _run_was_blocked_by_repeat_protection(run) or _run_was_blocked_by_anti_farm_loot(run):
        return False
    return True


def evaluate_defender_repeat_loot_policy(
    defender: Manor,
    *,
    exclude_run_id: int | None = None,
    now: datetime | None = None,
    enforce_upper_bound: bool = True,
) -> RepeatLootPolicy:
    """评估真人防守方当前的被掠夺倍率与新增俘虏许可。

    - 虚拟玩家（Bot）沿用既有的每日资源预算与退役机制，不受此规则约束。
    - 真人防守方：
      1) 若距上次未被保护拦截的防守战败不足 60 分钟：本场免掠且不新增抓人，真人对真人场景同步阻断声望/回收/奇遇（仍可开战、解救自家门客与按规则夺取第三方俘虏）。
      2) 过去 24 小时内未被保护拦截的防守战败第 1 次 100%、第 2 次 50%、第 3 次起 0%（免掠且不新增抓人）。
    """
    if defender is None or not getattr(defender, "pk", None):
        return RepeatLootPolicy()

    if BotProfile.objects.filter(manor_id=defender.pk).exists():
        return RepeatLootPolicy()

    current_time = now or timezone.now()
    window_start = current_time - timedelta(seconds=PVPConstants.RAID_REPEAT_LOOT_DECAY_WINDOW_SECONDS)
    cooldown_seconds = max(0, int(PVPConstants.RAID_REPEAT_LOOT_COOLDOWN_SECONDS))

    filters: dict[str, object] = {
        "defender_id": defender.pk,
        "is_attacker_victory": True,
        "battle_report__created_at__gte": window_start,
    }
    if enforce_upper_bound:
        filters["battle_report__created_at__lte"] = current_time

    qs = (
        RaidRun.objects.select_related("battle_report")
        .filter(**filters)
        .only("id", "loot_resources", "loot_items", "battle_rewards", "battle_report__created_at")
        .order_by("-battle_report__created_at", "-id")
    )
    if exclude_run_id is not None:
        qs = qs.exclude(pk=exclude_run_id)

    defeat_timestamps: list[datetime] = []
    for past_run in qs:
        if not _run_counts_toward_repeat_protection(past_run):
            continue
        report = getattr(past_run, "battle_report", None)
        ts = getattr(report, "created_at", None)
        if ts is not None:
            defeat_timestamps.append(ts)

    defeat_count = len(defeat_timestamps)
    if defeat_count <= 0:
        return RepeatLootPolicy()

    latest_defeat_at = max(defeat_timestamps)
    elapsed_seconds = max(0.0, (current_time - latest_defeat_at).total_seconds())
    if cooldown_seconds > 0 and elapsed_seconds < cooldown_seconds:
        remaining = max(1, int(cooldown_seconds - elapsed_seconds))
        return RepeatLootPolicy(
            loot_multiplier=0.0,
            allow_new_guest_capture=False,
            mode="cooldown",
            recent_looted_count_24h=defeat_count,
            cooldown_remaining_seconds=remaining,
        )

    multipliers = PVPConstants.RAID_REPEAT_LOOT_MULTIPLIERS or (1.0,)
    multiplier = float(multipliers[min(defeat_count, len(multipliers) - 1)])
    if multiplier <= 0.0:
        return RepeatLootPolicy(
            loot_multiplier=0.0,
            allow_new_guest_capture=False,
            mode="daily_limit",
            recent_looted_count_24h=defeat_count,
        )
    if multiplier < 1.0:
        return RepeatLootPolicy(
            loot_multiplier=multiplier,
            allow_new_guest_capture=True,
            mode="decay",
            recent_looted_count_24h=defeat_count,
        )
    return RepeatLootPolicy(
        loot_multiplier=1.0,
        allow_new_guest_capture=True,
        mode="",
        recent_looted_count_24h=defeat_count,
    )
