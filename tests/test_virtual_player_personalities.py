"""虚拟玩家踢馆人格化分化（确定性分配、分布均衡、决策联动与配置校验）单元测试。"""

from __future__ import annotations

import copy
import logging
import random
from collections import Counter
from datetime import timedelta
from pathlib import Path

import pytest
from django.conf import settings
from django.utils import timezone

from battle.models import TroopTemplate
from core.utils.yaml_loader import load_yaml_data
from core.utils.yaml_validators import validate_virtual_player_raids
from gameplay.constants import BuildingKeys, PVPConstants
from gameplay.models import BotProfile, Building, BuildingType, Manor, PlayerTroop, RaidRun
from gameplay.services.manor.core import ensure_manor
from gameplay.services.virtual_player_raids import (
    DEFAULT_PERSONALITIES,
    PERSONALITY_KEYS,
    VirtualPlayerRaidConfig,
    VirtualPlayerRaidMatchmakingConfig,
    evaluate_virtual_player_retaliation_for_raid,
)
from gameplay.services.virtual_player_raids import executor as raid_executor
from gameplay.services.virtual_player_raids import load_virtual_player_raid_config
from gameplay.services.virtual_player_raids import matchmaking as raid_matchmaking
from gameplay.services.virtual_player_raids import select_bot_raid_match
from gameplay.services.virtual_player_raids.personalities import (
    NEUTRAL_PERSONALITY,
    effective_behavior_weights,
    effective_target_win_rate,
    effective_trigger_probability,
    effective_troop_ratio_steps,
    personality_matchmaking_distance_adjustment,
    resolve_bot_personality,
    scaled_cooldown_bounds,
    scaled_delay_bounds,
)
from guests.guest_combat_stats import resolve_guest_combat_stats
from guests.models import Guest, GuestStatus, GuestTemplate


def _by_key(config: VirtualPlayerRaidConfig) -> dict[str, object]:
    return {item.key: item for item in config.personalities}


def test_personalities_yaml_loads_and_validates_strictly():
    yaml_path = Path(settings.BASE_DIR) / "data" / "virtual_player_raids.yaml"
    raw = load_yaml_data(
        yaml_path,
        logger=logging.getLogger(__name__),
        context="test_virtual_player_personalities",
        default=None,
    )
    assert isinstance(raw, dict)
    assert validate_virtual_player_raids(raw).is_valid

    cfg = load_virtual_player_raid_config()
    assert tuple(item.key for item in cfg.personalities) == PERSONALITY_KEYS
    by_key = _by_key(cfg)
    assert by_key["dojo"].trigger_probability_multiplier > by_key["guard"].trigger_probability_multiplier
    assert by_key["guard"].trigger_probability_multiplier > by_key["rich"].trigger_probability_multiplier

    # 缺失人格
    missing = copy.deepcopy(raw)
    del missing["personalities"]["guard"]
    assert not validate_virtual_player_raids(missing).is_valid

    # 未知人格
    unknown = copy.deepcopy(raw)
    unknown["personalities"]["berserker"] = copy.deepcopy(unknown["personalities"]["dojo"])
    assert not validate_virtual_player_raids(unknown).is_valid

    # 总权重为 0
    zero_weight = copy.deepcopy(raw)
    for key in PERSONALITY_KEYS:
        zero_weight["personalities"][key]["weight"] = 0
    assert not validate_virtual_player_raids(zero_weight).is_valid

    # 布尔值/NaN/越界数值
    bad_bool = copy.deepcopy(raw)
    bad_bool["personalities"]["dojo"]["weight"] = True
    assert not validate_virtual_player_raids(bad_bool).is_valid

    bad_nan = copy.deepcopy(raw)
    bad_nan["personalities"]["rich"]["delay_multiplier"] = float("nan")
    assert not validate_virtual_player_raids(bad_nan).is_valid

    bad_troop_ratio = copy.deepcopy(raw)
    bad_troop_ratio["personalities"]["guard"]["max_troop_ratio"] = 1.2
    assert not validate_virtual_player_raids(bad_troop_ratio).is_valid

    bad_mode = copy.deepcopy(raw)
    bad_mode["personalities"]["dojo"]["scout_behavior_multipliers"]["unknown"] = 1.0
    assert not validate_virtual_player_raids(bad_mode).is_valid

    zero_modes = copy.deepcopy(raw)
    for mode in ("scout_then_raid", "direct_raid", "scout_only"):
        zero_modes["personalities"]["rich"]["scout_behavior_multipliers"][mode] = 0.0
    assert not validate_virtual_player_raids(zero_modes).is_valid


def test_personality_hash_is_deterministic_and_balanced():
    assert resolve_bot_personality(None, DEFAULT_PERSONALITIES) == NEUTRAL_PERSONALITY

    sample_ids = list(range(1, 3001))
    first_pass = [resolve_bot_personality(mid, DEFAULT_PERSONALITIES).key for mid in sample_ids]
    second_pass = [resolve_bot_personality(mid, DEFAULT_PERSONALITIES).key for mid in sample_ids]
    assert first_pass == second_pass

    counts = Counter(first_pass)
    assert set(counts) == set(PERSONALITY_KEYS)
    for key in PERSONALITY_KEYS:
        ratio = counts[key] / len(sample_ids)
        assert 0.28 <= ratio <= 0.39, f"Unbalanced personality {key}: {ratio:.4f}"


def test_personality_decision_formulas_differentiate_clearly():
    cfg = load_virtual_player_raid_config()
    by_key = _by_key(cfg)
    dojo = by_key["dojo"]
    rich = by_key["rich"]
    guard = by_key["guard"]

    # 触发概率：基础为 0 时绝不破线；正值按 dojo > guard > rich 缩放
    assert effective_trigger_probability(0.0, dojo) == 0.0
    p_dojo = effective_trigger_probability(0.50, dojo)
    p_guard = effective_trigger_probability(0.50, guard)
    p_rich = effective_trigger_probability(0.50, rich)
    assert p_dojo > p_guard > p_rich > 0.0
    assert effective_trigger_probability(0.95, dojo) == 1.0

    # 三态自然行为权重比例
    def _share(personality, target_mode: str) -> float:
        weights = dict(effective_behavior_weights(cfg.scout_behavior_weights, personality))
        return weights[target_mode] / sum(weights.values())

    assert _share(dojo, "direct_raid") > _share(guard, "direct_raid")
    assert _share(dojo, "direct_raid") > _share(rich, "direct_raid")
    assert _share(rich, "scout_only") > _share(dojo, "scout_only")
    assert _share(guard, "scout_then_raid") > _share(dojo, "scout_then_raid")

    # 反应延迟始终落在全局安全区间 [40, 480] 内，且均值顺序 dojo < guard < rich
    def _mid(bounds: tuple[int, int]) -> float:
        return (bounds[0] + bounds[1]) / 2.0

    d_dojo = scaled_delay_bounds(40, 480, dojo)
    d_guard = scaled_delay_bounds(40, 480, guard)
    d_rich = scaled_delay_bounds(40, 480, rich)
    for lo, hi in (d_dojo, d_guard, d_rich):
        assert 40 <= lo <= hi <= 480
    assert _mid(d_dojo) < _mid(d_guard) < _mid(d_rich)

    # 冷却区间顺序 dojo < guard < rich，且至少 1 小时
    c_dojo = scaled_cooldown_bounds(30, 60, dojo)
    c_guard = scaled_cooldown_bounds(30, 60, guard)
    c_rich = scaled_cooldown_bounds(30, 60, rich)
    assert _mid(c_dojo) < _mid(c_guard) < _mid(c_rich)
    assert c_dojo[0] >= 1

    # 甜点胜率偏好始终落在 [0.45, 0.65] 内，且 dojo < rich < guard
    wr_dojo = effective_target_win_rate(0.45, 0.65, dojo)
    wr_rich = effective_target_win_rate(0.45, 0.65, rich)
    wr_guard = effective_target_win_rate(0.45, 0.65, guard)
    assert 0.45 <= wr_dojo < wr_rich < wr_guard <= 0.65

    # 出兵档位与留兵兜底
    base_steps = (1.0, 0.85, 0.70, 0.55, 0.40, 0.25)
    dojo_primary, dojo_fb = effective_troop_ratio_steps(base_steps, dojo.max_troop_ratio)
    guard_primary, guard_fb = effective_troop_ratio_steps(base_steps, guard.max_troop_ratio)
    rich_primary, rich_fb = effective_troop_ratio_steps(base_steps, rich.max_troop_ratio)
    assert dojo_primary[0] == pytest.approx(1.0) and dojo_fb == ()
    assert guard_primary[0] == pytest.approx(0.80) and guard_fb == (1.0, 0.85)
    assert rich_primary[0] == pytest.approx(0.75) and rich_fb == (1.0, 0.85)

    # 目标肥沃度与自身银粮留存偏好
    rich_fat = personality_matchmaking_distance_adjustment(rich, target_fill_ratio=0.90, bot_fill_ratio=0.80)
    rich_poor = personality_matchmaking_distance_adjustment(rich, target_fill_ratio=0.05, bot_fill_ratio=0.80)
    assert rich_fat < rich_poor
    dojo_fat = personality_matchmaking_distance_adjustment(dojo, target_fill_ratio=0.90, bot_fill_ratio=0.80)
    dojo_poor = personality_matchmaking_distance_adjustment(dojo, target_fill_ratio=0.05, bot_fill_ratio=0.80)
    assert dojo_fat == pytest.approx(dojo_poor)
    rich_low_reserve = personality_matchmaking_distance_adjustment(rich, target_fill_ratio=0.40, bot_fill_ratio=0.10)
    dojo_low_reserve = personality_matchmaking_distance_adjustment(dojo, target_fill_ratio=0.40, bot_fill_ratio=0.10)
    assert rich_low_reserve > dojo_low_reserve


@pytest.mark.django_db
def test_provocation_and_cooldown_apply_personality(django_user_model):
    now = timezone.now()
    cfg = load_virtual_player_raid_config()
    real_manor = ensure_manor(django_user_model.objects.create_user(username="vp_pers_real"))
    real_manor.prestige = 3000
    real_manor.newbie_protection_until = now - timedelta(days=1)
    real_manor.save(update_fields=["prestige", "newbie_protection_until"])

    # 生成并按 manor_id 识别两类不同人格的虚拟玩家受害者
    bots_by_personality: dict[str, Manor] = {}
    for idx in range(40):
        user = django_user_model.objects.create_user(username=f"vp_pers_bot_{idx}")
        manor = ensure_manor(user)
        manor.prestige = 3000
        manor.newbie_protection_until = now - timedelta(days=1)
        manor.save(update_fields=["prestige", "newbie_protection_until"])
        BotProfile.objects.create(
            manor=manor,
            archetype=BotProfile.Archetype.BALANCED,
            state=BotProfile.State.ACTIVE,
            prestige_band="middle",
            target_prestige_band="middle",
            current_prestige_band="middle",
            growth_seed=idx + 1,
            growth_stage=3,
            next_growth_at=now + timedelta(hours=2),
            abandon_at=now + timedelta(days=30),
            retire_at=now + timedelta(days=60),
        )
        key = resolve_bot_personality(manor.pk, cfg.personalities).key
        bots_by_personality.setdefault(key, manor)
        if len(bots_by_personality) == 3:
            break
    assert set(bots_by_personality) == set(PERSONALITY_KEYS)

    dojo_bot = bots_by_personality["dojo"]
    rich_bot = bots_by_personality["rich"]

    rich_real_manor = ensure_manor(django_user_model.objects.create_user(username="vp_pers_real_rich"))
    rich_real_manor.prestige = 3000
    rich_real_manor.newbie_protection_until = now - timedelta(days=1)
    rich_real_manor.save(update_fields=["prestige", "newbie_protection_until"])

    # 分别为两名真实玩家制造 3 场胜场挑衅度（score 均为 3.0，基础概率 0.15：dojo=0.1875，rich=0.09）
    last_dojo_run = None
    last_rich_run = None
    for _ in range(3):
        last_dojo_run = RaidRun.objects.create(
            attacker=real_manor, defender=dojo_bot, is_attacker_victory=True, status=RaidRun.Status.COMPLETED
        )
        last_rich_run = RaidRun.objects.create(
            attacker=rich_real_manor, defender=rich_bot, is_attacker_victory=True, status=RaidRun.Status.COMPLETED
        )

    # 固定随机数 0.12：dojo (0.1875) 触发，rich (0.09) 不触发
    class _FixedRng(random.Random):
        def __init__(self, roll: float) -> None:
            super().__init__(0)
            self._roll = roll

        def random(self) -> float:
            return self._roll

        def randint(self, a: int, b: int) -> int:
            return b

    dojo_plan = evaluate_virtual_player_retaliation_for_raid(last_dojo_run.pk, now=now, config=cfg, rng=_FixedRng(0.12))
    assert dojo_plan is not None
    # dojo 延迟上限受 0.65 压缩至 312 分钟
    assert dojo_plan.scheduled_action_at == now + timedelta(minutes=312)

    assert (
        evaluate_virtual_player_retaliation_for_raid(last_rich_run.pk, now=now, config=cfg, rng=_FixedRng(0.12)) is None
    )

    # 战后冷却缩放：dojo (42h) < rich (87h)
    dojo_cd = raid_executor._roll_full_cooldown(now, cfg, _FixedRng(0.5), attacker_manor_id=dojo_bot.pk)
    rich_cd = raid_executor._roll_full_cooldown(now, cfg, _FixedRng(0.5), attacker_manor_id=rich_bot.pk)
    assert dojo_cd < rich_cd


@pytest.mark.django_db
def test_matchmaking_respects_personality_troop_reserve_and_empty_garrison_cap(django_user_model, monkeypatch):
    now = timezone.now()
    cfg = VirtualPlayerRaidConfig(
        matchmaking=VirtualPlayerRaidMatchmakingConfig(
            target_win_rate_min=0.45,
            target_win_rate_max=0.65,
            min_acceptable_win_rate=0.35,
            max_acceptable_win_rate=0.75,
            simulation_trials=3,
            troop_ratio_steps=(1.0, 0.85, 0.70, 0.55, 0.40, 0.25),
            empty_garrison_troop_ratio=0.50,
            empty_garrison_max_power_ratio=2.0,
        )
    )
    TroopTemplate.objects.get_or_create(
        key=PVPConstants.SCOUT_TROOP_KEY,
        defaults={"name": "探子", "base_attack": 1, "base_defense": 1, "base_hp": 10},
    )
    combat_tpl, _ = TroopTemplate.objects.get_or_create(
        key="dao_ke",
        defaults={"name": "刀客", "base_attack": 22, "base_defense": 18, "base_hp": 120},
    )
    tpl = GuestTemplate.objects.create(
        key="pers_mm_tpl",
        name="人格测算武士",
        rarity="blue",
        archetype="military",
        base_attack=100,
        base_defense=80,
        base_hp=1800,
        base_agility=70,
    )

    target = ensure_manor(django_user_model.objects.create_user(username="pers_mm_target"))
    target.prestige = 2500
    target.region = "central"
    target.newbie_protection_until = now - timedelta(days=1)
    target.save(update_fields=["prestige", "region", "newbie_protection_until"])
    wall_bt, _ = BuildingType.objects.get_or_create(key=BuildingKeys.WALL, defaults={"name": "城墙"})
    tower_bt, _ = BuildingType.objects.get_or_create(key=BuildingKeys.ARROW_TOWER, defaults={"name": "箭塔"})
    Building.objects.update_or_create(manor=target, building_type=wall_bt, defaults={"level": 0})
    Building.objects.update_or_create(manor=target, building_type=tower_bt, defaults={"level": 0})
    target.invalidate_building_cache()
    Guest.objects.create(
        manor=target,
        template=tpl,
        level=20,
        force=100,
        intellect=40,
        defense_stat=80,
        agility=60,
        luck=20,
        current_hp=1800,
        status=GuestStatus.IDLE,
    )

    guard_bot = None
    for idx in range(40):
        user = django_user_model.objects.create_user(username=f"pers_mm_bot_{idx}")
        manor = ensure_manor(user)
        if resolve_bot_personality(manor.pk, cfg.personalities).key != "guard":
            continue
        guard_bot = manor
        break
    assert guard_bot is not None
    guard_bot.prestige = 2500
    guard_bot.region = "central"
    guard_bot.newbie_protection_until = now - timedelta(days=1)
    guard_bot.save(update_fields=["prestige", "region", "newbie_protection_until"])
    BotProfile.objects.create(
        manor=guard_bot,
        archetype=BotProfile.Archetype.GUARD,
        state=BotProfile.State.ACTIVE,
        prestige_band="middle",
        target_prestige_band="middle",
        current_prestige_band="middle",
        growth_seed=77,
        growth_stage=3,
        next_growth_at=now + timedelta(hours=2),
        abandon_at=now + timedelta(days=30),
        retire_at=now + timedelta(days=60),
    )
    bot_guest = Guest.objects.create(
        manor=guard_bot,
        template=tpl,
        level=20,
        force=100,
        intellect=40,
        defense_stat=80,
        agility=60,
        luck=20,
        current_hp=1800,
        status=GuestStatus.IDLE,
    )
    PlayerTroop.objects.create(manor=guard_bot, troop_template=combat_tpl, count=500)

    # 任意档位胜率恒为 0.60（处于 guard 偏好区间内）：guard 必须留守至少 20% 兵力（<= 0.80）
    monkeypatch.setattr(raid_matchmaking, "simulate_matchup_win_rate", lambda **_kwargs: 0.60)
    match = select_bot_raid_match(target, now=now, config=cfg, rng=random.Random(5))
    assert match is not None
    assert match.personality == "guard"
    effective_max = min(int(resolve_guest_combat_stats(bot_guest).troop_capacity), 500)
    assert sum(match.troop_loadout.values()) <= int(round(effective_max * 0.80))

    # 空城无城防回退：依然严格受 empty_garrison_troop_ratio=0.50 封顶
    target.guests.update(status=GuestStatus.DEPLOYED)
    empty_match = select_bot_raid_match(target, now=now, config=cfg, rng=random.Random(5))
    assert empty_match is not None
    assert empty_match.is_empty_garrison_fallback is True
    assert sum(empty_match.troop_loadout.values()) <= int(round(effective_max * 0.50))
