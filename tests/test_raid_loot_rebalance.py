"""踢馆掠夺机制优化回归测试（连续被掠保护、分层物品掠夺、被俘退装、平滑运力/银两保底、冻结金条修复）。"""

from __future__ import annotations

import random
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone

from battle.models import BattleReport
from battle.random_context import CURRENT_BATTLE_ENGINE_VERSION, CURRENT_RNG_VERSION
from gameplay.constants import PVPConstants
from gameplay.models import (
    BotProfile,
    Building,
    BuildingType,
    InventoryItem,
    ItemTemplate,
    JailPrisoner,
    Message,
    RaidRun,
)
from gameplay.services.battle_snapshots import build_guest_battle_snapshots
from gameplay.services.manor.core import ensure_manor
from gameplay.services.raid.combat import battle as combat_battle
from gameplay.services.raid.combat.capture import _try_capture_guest
from gameplay.services.raid.combat.loot import (
    _build_loot_item_queryset,
    _build_tiered_loot_candidates,
    _calculate_item_loot_capacity,
    _calculate_loot,
    _calculate_resource_loot,
    _calculate_resource_loot_cap,
)
from gameplay.services.raid.combat.loot_protection import evaluate_defender_repeat_loot_policy
from gameplay.services.raid.utils import can_attack_target, get_prestige_protection_range
from guests.models import GearItem, GearTemplate, Guest, GuestStatus, GuestTemplate
from trade.models import FrozenGoldBar

pytestmark = pytest.mark.django_db


def _guest_stub():
    return SimpleNamespace(level=50)


def _create_past_looted_raid(
    *,
    attacker,
    defender,
    occurred_at,
    loot_resources=None,
    loot_items=None,
    is_attacker_victory=True,
):
    report = BattleReport.objects.create(
        manor=attacker,
        opponent_name=defender.display_name,
        battle_type="raid",
        winner="attacker" if is_attacker_victory else "defender",
        seed=1,
        starts_at=occurred_at,
        completed_at=occurred_at,
    )
    BattleReport.objects.filter(pk=report.pk).update(created_at=occurred_at)
    return RaidRun.objects.create(
        attacker=attacker,
        defender=defender,
        status=RaidRun.Status.COMPLETED,
        is_attacker_victory=is_attacker_victory,
        battle_report=report,
        loot_resources=loot_resources if loot_resources is not None else {"silver": 1000},
        loot_items=loot_items if loot_items is not None else {},
    )


def test_repeat_loot_policy_enforces_cooldown_and_24h_decay_for_real_defenders_only(django_user_model):
    attacker = ensure_manor(django_user_model.objects.create_user(username="rl_pol_att"))
    defender = ensure_manor(django_user_model.objects.create_user(username="rl_pol_def"))
    bot_defender = ensure_manor(django_user_model.objects.create_user(username="rl_pol_bot"))
    now = timezone.now()
    BotProfile.objects.create(
        manor=bot_defender,
        prestige_band="senior",
        target_prestige_band="senior",
        current_prestige_band="senior",
        growth_seed=1,
        growth_stage=10,
        next_growth_at=now + timedelta(hours=1),
        abandon_at=now + timedelta(days=30),
        retire_at=now + timedelta(days=60),
    )

    # 1. 初始状态：100% 掠夺 + 允许新增俘虏
    p0 = evaluate_defender_repeat_loot_policy(defender, now=now)
    assert (p0.loot_multiplier, p0.allow_new_guest_capture, p0.mode) == (1.0, True, "")

    # 2. 30 分钟前刚被掠夺 1 次：处于 60 分钟免掠冷却
    _create_past_looted_raid(attacker=attacker, defender=defender, occurred_at=now - timedelta(minutes=30))
    p_cd = evaluate_defender_repeat_loot_policy(defender, now=now)
    assert (p_cd.loot_multiplier, p_cd.allow_new_guest_capture, p_cd.mode) == (0.0, False, "cooldown")
    assert p_cd.cooldown_remaining_seconds > 0

    # 3. 70 分钟前被掠夺 1 次（已过冷却）：24h 内第 2 次递减至 50%，允许俘虏
    p_decay = evaluate_defender_repeat_loot_policy(defender, now=now + timedelta(minutes=40))
    assert (p_decay.loot_multiplier, p_decay.allow_new_guest_capture, p_decay.mode) == (0.5, True, "decay")

    # 4. 24h 内已有效被掠夺 2 次且均过冷却：第 3 次起 0% 免掠且不新增抓人
    _create_past_looted_raid(attacker=attacker, defender=defender, occurred_at=now - timedelta(hours=3))
    p_cap = evaluate_defender_repeat_loot_policy(defender, now=now + timedelta(minutes=40))
    assert (p_cap.loot_multiplier, p_cap.allow_new_guest_capture, p_cap.mode) == (0.0, False, "daily_limit")

    # 5. 虚拟玩家（Bot）不受 60 分钟冷却与 24h 递减影响（继续沿用 Bot 自身日预算机制）
    _create_past_looted_raid(attacker=attacker, defender=bot_defender, occurred_at=now - timedelta(minutes=10))
    p_bot = evaluate_defender_repeat_loot_policy(bot_defender, now=now)
    assert (p_bot.loot_multiplier, p_bot.allow_new_guest_capture, p_bot.mode) == (1.0, True, "")


def test_repeat_loot_protection_blocks_new_capture_but_still_allows_prisoner_rescue(
    django_user_model, monkeypatch, settings
):
    settings.RAID_DEFENDER_DEFEAT_CAPTURE_RATE = 1.0
    attacker = ensure_manor(django_user_model.objects.create_user(username="rl_res_att"))
    defender = ensure_manor(django_user_model.objects.create_user(username="rl_res_def"))
    defender.silver = 500_000
    defender.save(update_fields=["silver"])

    jail_type, _ = BuildingType.objects.get_or_create(key="jail", defaults={"name": "监牢"})
    for manor in (attacker, defender):
        Building.objects.update_or_create(manor=manor, building_type=jail_type, defaults={"level": 1})
        manor.invalidate_building_cache()

    guest_tpl = GuestTemplate.objects.create(
        key="rl_res_guest_tpl", name="守城门客", rarity="green", archetype="military"
    )
    att_guest = Guest.objects.create(
        manor=attacker,
        template=guest_tpl,
        level=80,
        force=4000,
        intellect=4000,
        defense_stat=4000,
        agility=4000,
        status=GuestStatus.DEPLOYED,
    )
    def_guest = Guest.objects.create(
        manor=defender,
        template=guest_tpl,
        level=10,
        force=1,
        intellect=1,
        defense_stat=1,
        agility=1,
        status=GuestStatus.IDLE,
    )
    now = timezone.now()
    # 20 分钟前已战败被掠夺过 1 次 -> 处于 60 分钟免掠冷却
    _create_past_looted_raid(attacker=attacker, defender=defender, occurred_at=now - timedelta(minutes=20))

    run = RaidRun.objects.create(
        attacker=attacker,
        defender=defender,
        status=RaidRun.Status.MARCHING,
        guest_snapshots=build_guest_battle_snapshots([att_guest], include_identity=True),
        troop_loadout={},
        base_seed=2026,
        rng_version=CURRENT_RNG_VERSION,
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
        battle_at=now,
        return_at=now + timedelta(minutes=1),
        travel_time=60,
    )
    run.guests.add(att_guest)
    monkeypatch.setattr(combat_battle, "_get_defender_battle_block_reason", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(combat_battle, "_apply_salvage_reward", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(combat_battle, "_dismiss_marching_raids_if_protected", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(combat_battle, "_dispatch_complete_raid_task", lambda *_args, **_kwargs: None)

    combat_battle.process_raid_battle(run, now=now)

    run.refresh_from_db()
    defender.refresh_from_db()
    assert run.is_attacker_victory is True
    assert run.loot_resources == {}
    assert run.loot_items == {}
    assert defender.silver == 500_000
    assert run.battle_rewards["loot_protection"]["mode"] == "cooldown"
    assert "capture" not in run.battle_rewards
    assert Guest.objects.filter(pk=def_guest.pk).exists()
    assert Message.objects.filter(manor=attacker, body__contains="战败免掠冷却中").exists()

    # 若对方监牢中原本关押有我方门客，即使在免掠保护下进攻获胜仍优先 100% 解救归队
    prisoner_tpl = GuestTemplate.objects.create(
        key="rl_res_prisoner_tpl", name="被囚友将", rarity="blue", archetype="military"
    )
    prisoner = JailPrisoner.objects.create(
        captor=defender,
        original_manor=attacker,
        guest_template=prisoner_tpl,
        original_guest_name="被囚友将",
        original_level=40,
        loyalty=50,
        captured_loyalty=50,
        status=JailPrisoner.Status.HELD,
    )
    rescue_run = RaidRun.objects.create(attacker=attacker, defender=defender)
    rescue_report = SimpleNamespace(winner="attacker", defender_team=[{"guest_id": def_guest.pk}], attacker_team=[])
    payload = _try_capture_guest(rescue_run, rescue_report, True, rng=random.Random(1), allow_new_guest_capture=False)
    assert payload is not None and payload["source"] == "rescue_own"
    assert payload["destination"] == "manor"
    prisoner.refresh_from_db()
    assert prisoner.status == JailPrisoner.Status.RETURNED
    assert Guest.objects.filter(manor=attacker, template=prisoner_tpl, level=40).exists()


def test_repeat_loot_policy_counts_zero_loot_unblocked_defeats_and_ignores_blocked_runs(django_user_model):
    attacker = ensure_manor(django_user_model.objects.create_user(username="rl_zero_att"))
    defender = ensure_manor(django_user_model.objects.create_user(username="rl_zero_def"))
    now = timezone.now()

    # 空仓战败（战利品为空，但未被保护拦截）同样计入 60 分钟冷却与 24h 上限，防止刷抓门客
    _create_past_looted_raid(
        attacker=attacker,
        defender=defender,
        occurred_at=now - timedelta(minutes=20),
        loot_resources={},
        loot_items={},
    )
    p_cd = evaluate_defender_repeat_loot_policy(defender, now=now)
    assert (p_cd.loot_multiplier, p_cd.allow_new_guest_capture, p_cd.mode) == (0.0, False, "cooldown")

    # 处于冷却中被拦截的战败不顺延冷却，也不额外增加计数
    blocked = _create_past_looted_raid(
        attacker=attacker,
        defender=defender,
        occurred_at=now - timedelta(minutes=5),
        loot_resources={},
        loot_items={},
    )
    blocked.battle_rewards = {"loot_protection": {"mode": "cooldown", "multiplier": 0.0}}
    blocked.save(update_fields=["battle_rewards"])

    p_after_cd = evaluate_defender_repeat_loot_policy(defender, now=now + timedelta(minutes=45))
    assert (p_after_cd.loot_multiplier, p_after_cd.allow_new_guest_capture, p_after_cd.mode) == (0.5, True, "decay")
    assert p_after_cd.recent_looted_count_24h == 1


def test_tiered_item_loot_blocks_trash_padding_and_caps_premium_items(django_user_model, monkeypatch):
    defender = ensure_manor(django_user_model.objects.create_user(username="rl_tier_def"))
    defender.silver = 0
    defender.save(update_fields=["silver"])

    template_specs = [
        (
            "tong",
            {
                "name": "铜",
                "rarity": "black",
                "category": "material_token",
                "subcategory": "crafting_material",
                "tradeable": True,
                "storage_space": 2,
            },
        ),
        (
            "gold_bar",
            {
                "name": "金条",
                "rarity": "green",
                "category": "material_token",
                "subcategory": "currency_supply",
                "tradeable": True,
                "storage_space": 250,
            },
        ),
        (
            "chunqiu_coin",
            {
                "name": "春秋币",
                "rarity": "blue",
                "category": "material_token",
                "subcategory": "currency_supply",
                "tradeable": True,
                "storage_space": 150,
            },
        ),
        (
            "yijinjing",
            {
                "name": "易筋经",
                "rarity": "purple",
                "category": "guest_growth",
                "subcategory": "guest_cultivation",
                "tradeable": True,
                "storage_space": 1,
            },
        ),
        (
            "sengoku_card_oda_nobunaga",
            {
                "name": "织田信长人物卡",
                "rarity": "orange",
                "category": "guest_growth",
                "subcategory": "guest_summon",
                "tradeable": True,
                "storage_space": 1,
            },
        ),
        (
            "xisuidan",
            {
                "name": "洗髓丹",
                "rarity": "orange",
                "category": "guest_growth",
                "subcategory": "guest_cultivation",
                "tradeable": True,
                "storage_space": 150,
            },
        ),
    ]
    templates = [
        ItemTemplate.objects.update_or_create(key=key, defaults=defaults)[0] for key, defaults in template_specs
    ]
    quantities = {
        "tong": 1_000_000,  # 百万垃圾垫仓
        "gold_bar": 20,
        "chunqiu_coin": 100,
        "yijinjing": 200,
        "sengoku_card_oda_nobunaga": 150,
        "xisuidan": 20,
    }
    for tpl in templates:
        InventoryItem.objects.create(
            manor=defender,
            template=tpl,
            quantity=quantities[tpl.key],
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        )
    for idx in range(5):
        eq = ItemTemplate.objects.create(
            key=f"rl_orange_sword_{idx}",
            name=f"测试橙剑{idx}",
            effect_type="equip_weapon",
            rarity="orange",
            category="equipment",
            subcategory="equip_weapon",
            tradeable=True,
            storage_space=200,
        )
        InventoryItem.objects.create(
            manor=defender,
            template=eq,
            quantity=3,
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        )

    rng = random.Random(42)
    monkeypatch.setattr(rng, "random", lambda: 0.01)
    monkeypatch.setattr(rng, "uniform", lambda _a, b: b)

    _resources, loot_items = _calculate_loot(defender, rng=rng)

    # 1. 百万铜垫仓无法挤掉高价值珍品，且铜自身最多占总运力 25%（30000*0.25/2 = 3750）
    assert loot_items["tong"] == 3750
    # 2. 高价值珍品全部能爆出且严格受单种上限保护
    assert loot_items["gold_bar"] == 1
    assert loot_items["xisuidan"] == 1
    assert loot_items["chunqiu_coin"] == 2
    assert loot_items["yijinjing"] == 3
    assert loot_items["sengoku_card_oda_nobunaga"] == 3
    # 3. 装备/图纸/卷轴孤品单场最多爆 2 件
    unique_dropped = {k: v for k, v in loot_items.items() if k.startswith("rl_orange_sword_")}
    assert sum(unique_dropped.values()) == PVPConstants.LOOT_SINGLE_RAID_UNIQUE_ITEM_MAX_TOTAL
    assert all(v == 1 for v in unique_dropped.values())


def test_frozen_gold_bars_excluded_during_sampling(django_user_model, monkeypatch):
    defender = ensure_manor(django_user_model.objects.create_user(username="rl_gold_def"))
    gold_tpl, _ = ItemTemplate.objects.update_or_create(
        key="gold_bar",
        defaults={
            "name": "金条",
            "rarity": "green",
            "category": "material_token",
            "subcategory": "currency_supply",
            "tradeable": True,
            "storage_space": 250,
        },
    )
    InventoryItem.objects.create(
        manor=defender,
        template=gold_tpl,
        quantity=10,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
    )
    FrozenGoldBar.objects.create(manor=defender, amount=10, is_frozen=True)

    # 全部金条冻结时，候选池中不应包含金条，不浪费抽样与运力
    candidates = _build_tiered_loot_candidates(_build_loot_item_queryset(defender), defender=defender)
    assert all(c["item_key"] != "gold_bar" for c in candidates)

    # 释放 3 根后，候选池中仅包含未冻结的 3 根
    FrozenGoldBar.objects.filter(manor=defender).update(amount=7)
    candidates_partial = _build_tiered_loot_candidates(_build_loot_item_queryset(defender), defender=defender)
    gold_entry = next(c for c in candidates_partial if c["item_key"] == "gold_bar")
    assert gold_entry["remaining_quantity"] == 3


def test_captured_guest_returns_gear_with_affixes_to_warehouse_and_vacation_guest_remains_capturable(
    django_user_model, monkeypatch
):
    attacker = ensure_manor(django_user_model.objects.create_user(username="rl_cap_att"))
    defender = ensure_manor(django_user_model.objects.create_user(username="rl_cap_def"))
    jail_type, _ = BuildingType.objects.get_or_create(key="jail", defaults={"name": "监牢"})
    Building.objects.update_or_create(manor=attacker, building_type=jail_type, defaults={"level": 1})
    attacker.invalidate_building_cache()

    guest_tpl = GuestTemplate.objects.create(
        key="rl_cap_guest_tpl", name="归闲侠客", rarity="purple", archetype="military"
    )
    vacation_guest = Guest.objects.create(
        manor=defender,
        template=guest_tpl,
        level=60,
        status=GuestStatus.VACATION,
    )
    sword_item_tpl = ItemTemplate.objects.create(
        key="rl_cap_orange_sword",
        name="传世名剑",
        effect_type="equip_weapon",
        rarity="orange",
        tradeable=True,
        storage_space=200,
    )
    sword_gear_tpl = GearTemplate.objects.create(
        key="rl_cap_orange_sword",
        name="传世名剑",
        slot="weapon",
        rarity="orange",
        attack_bonus=100,
    )
    gear = GearItem.objects.create(
        manor=defender,
        template=sword_gear_tpl,
        guest=vacation_guest,
        inventory_backed=False,
        is_bound=True,
        level=12,
    )

    run = RaidRun.objects.create(attacker=attacker, defender=defender)
    report = SimpleNamespace(winner="attacker", defender_team=[], attacker_team=[])
    monkeypatch.setattr("gameplay.services.raid.combat.capture._can_attempt_capture", lambda *_a, **_kw: True)

    payload = _try_capture_guest(run, report, True, rng=random.Random(1))

    assert payload is not None
    assert payload["guest_name"] == "归闲侠客"
    assert payload["returned_gear_count"] == 1
    assert not Guest.objects.filter(pk=vacation_guest.pk).exists()
    assert JailPrisoner.objects.filter(captor=attacker, original_manor=defender, guest_template=guest_tpl).exists()

    # 装备实例未被删除，保留等级与绑定状态并退回原主仓库
    gear.refresh_from_db()
    assert gear.guest_id is None
    assert gear.inventory_backed is True
    assert gear.level == 12
    assert gear.is_bound is True
    inv = InventoryItem.objects.get(
        manor=defender,
        template=sword_item_tpl,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
    )
    assert inv.quantity == 1
    assert inv.bound_quantity == 1


def test_weighted_capacity_curve_silver_floor_and_unchanged_prestige_protection():
    # 1. 平滑运力曲线：5 门客 + 500 护院不再跌入旧版 8% 谷底，而是 ~29.17%
    mid_cap = _calculate_resource_loot_cap(
        guests=[_guest_stub() for _ in range(5)],
        troop_loadout={"dao_ke": 500},
        battle_report=SimpleNamespace(losses={}),
    )
    assert mid_cap == int(2_000_000 * (0.4 * (5 / 12) + 0.6 * (500 / 2400)))
    assert (
        _calculate_item_loot_capacity(
            guests=[_guest_stub() for _ in range(12)],
            troop_loadout={"dao_ke": 2400},
            battle_report=SimpleNamespace(losses={}),
        )
        == 30_000
    )
    assert _calculate_item_loot_capacity(
        guests=[_guest_stub() for _ in range(5)],
        troop_loadout={},
        battle_report=SimpleNamespace(losses={}),
    ) == int(30_000 * 0.15)

    # 2. 个人银两安全底仓：max(50_000, silver_capacity * 10%)
    small_defender = SimpleNamespace(silver=80_000, silver_capacity=200_000)
    assert _calculate_resource_loot(small_defender, 0.30) == {"silver": int((80_000 - 50_000) * 0.30)}
    at_floor_defender = SimpleNamespace(silver=50_000, silver_capacity=200_000)
    assert _calculate_resource_loot(at_floor_defender, 0.30) == {}
    rich_defender = SimpleNamespace(silver=6_000_000, silver_capacity=40_000_000)
    # 银库 4000 万 -> 安全底仓 400 万，可掠夺部分 200 万 × 30% = 60 万
    assert _calculate_resource_loot(rich_defender, 0.30) == {"silver": 600_000}

    # 3. 声望保护规则保持原样不变（20,000 以上取消声望差保护）
    assert get_prestige_protection_range(20_000, 100_000) is None
    assert get_prestige_protection_range(4_000, 6_000) == 1_000
    att = SimpleNamespace(id=1, prestige=25_000, is_under_newbie_protection=False, is_under_peace_shield=False)
    dfd = SimpleNamespace(id=2, prestige=90_000, is_under_newbie_protection=False, is_under_peace_shield=False)
    assert can_attack_target(att, dfd, check_stale_bot=False) == (True, "")
