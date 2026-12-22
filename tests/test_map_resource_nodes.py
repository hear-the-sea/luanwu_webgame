"""大地图野外资源点系统全链路测试（固定总储量矿池、80%主动召回、70%抢夺接力采空、每10分钟+采空隐士判定、零兵损满血野战与视图接口）。"""

from __future__ import annotations

import json
import random
from datetime import timedelta
from pathlib import Path

import pytest
import yaml
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db.models.deletion import ProtectedError
from django.urls import reverse
from django.utils import timezone

from battle.deployment import find_orphaned_deployed_guest_ids
from battle.models import BattleReport, TroopTemplate
from core.exceptions import GameError
from gameplay.constants import REGION_CHOICES
from gameplay.models import (
    BotProfile,
    InventoryItem,
    ItemTemplate,
    Manor,
    ManorResourceNodeState,
    MapResourceNode,
    Message,
    PlayerTroop,
    ResourceNodeOccupation,
    ResourceNodeSpawnState,
)
from gameplay.models.resource_nodes import POOL_PROGRESS_SCALE
from gameplay.services.resource_nodes import (
    build_initial_pool_from_hourly_yield,
    calculate_gathering_multiplier_bp,
    complete_resource_node_occupation,
    compute_estimated_deplete_seconds,
    compute_resource_node_travel_seconds,
    compute_target_tier_counts,
    deploy_to_resource_node,
    finalize_resource_node_return,
    get_manor_resource_node_summary,
    get_resource_node_config,
    list_resource_nodes,
    process_hermit_node_ticks,
    process_resource_node_arrival,
    recall_resource_node_occupation,
    refresh_resource_node_activities,
    retreat_resource_node_march,
    settle_pool_extraction,
    split_robbery_yield,
    sync_map_resource_nodes,
)
from gameplay.services.resource_nodes.combat import build_full_hp_snapshots_for_occupation
from gameplay.services.utils.messages import claim_all_message_attachments, claim_message_attachments
from guests.models import Guest, GuestRarity, GuestStatus, GuestTemplate
from guests.services.status import collect_injury_recovery_occupied_guest_ids

User = get_user_model()
pytestmark = pytest.mark.django_db


def _make_user_and_manor(username: str, *, region: str = "east", silver: int = 50_000) -> tuple[object, Manor]:
    user = User.objects.create_user(username=username, password="password123")
    manor = user.manor
    manor.name = f"{username}庄园"
    manor.region = region
    manor.coordinate_x = 100 + (user.pk * 7) % 800
    manor.coordinate_y = 100 + (user.pk * 11) % 800
    manor.silver = silver
    manor.grain = 50_000
    manor.silver_capacity = 10_000_000
    manor.grain_capacity = 10_000_000
    manor.action_points = 1000
    manor.newbie_protection_until = None
    manor.peace_shield_until = None
    manor.last_active_at = timezone.now()
    manor.save()
    return user, manor


def _make_guest(
    manor: Manor,
    *,
    key: str = "test_warrior",
    name: str = "测试战将",
    level: int = 80,
    force: int = 1200,
    defense_stat: int = 600,
    agility: int = 300,
    hp: int = 12000,
    current_hp: int | None = None,
) -> Guest:
    tpl, _ = GuestTemplate.objects.get_or_create(
        key=key,
        defaults={
            "name": name,
            "archetype": "military",
            "rarity": GuestRarity.PURPLE,
            "base_attack": 200,
            "base_intellect": 100,
            "base_defense": 180,
            "base_agility": 140,
            "base_hp": 1000,
        },
    )
    guest = Guest.objects.create(
        manor=manor,
        template=tpl,
        level=level,
        force=force,
        intellect=200,
        defense_stat=defense_stat,
        agility=agility,
        luck=80,
        current_hp=current_hp if current_hp is not None else hp,
        status=GuestStatus.IDLE,
    )
    return guest


def _make_troop(manor: Manor, key: str = "dao_sheng", name: str = "刀圣", count: int = 500) -> PlayerTroop:
    tpl, _ = TroopTemplate.objects.get_or_create(
        key=key,
        defaults={
            "name": name,
            "base_attack": 20,
            "base_defense": 8,
            "base_hp": 60,
            "speed_bonus": 15,
            "default_count": 100,
        },
    )
    pt, _ = PlayerTroop.objects.update_or_create(
        manor=manor,
        troop_template=tpl,
        defaults={"count": count},
    )
    return pt


def _ensure_items(*keys: str) -> None:
    for key in keys:
        ItemTemplate.objects.get_or_create(
            key=key,
            defaults={
                "name": f"物品_{key}",
                "effect_type": "resource",
                "rarity": "blue",
                "price": 1000,
                "storage_space": 5,
            },
        )


def _ensure_hermit_template(key: str = "hero_wang_xu", name: str = "王诩") -> GuestTemplate:
    tpl, _ = GuestTemplate.objects.get_or_create(
        key=key,
        defaults={
            "name": name,
            "archetype": "civil",
            "rarity": GuestRarity.BLACK,
            "is_hermit": True,
            "recruitable": True,
            "base_attack": 20,
            "base_intellect": 22,
            "base_defense": 11,
            "base_agility": 23,
            "base_luck": 120,
            "base_hp": 100,
            "growth_range": [8, 14],
        },
    )
    return tpl


def _make_pool_node(
    *,
    now,
    initial_pool: dict[str, dict[str, int]],
    template_key: str = "t1_creek_silver",
    name: str = "浅溪银沙",
    tier: int = 1,
    region: str = "east",
    status: str = MapResourceNode.Status.OPEN,
    has_hermit: bool = False,
    first_clear_silver: int = 0,
    npc_cleared: bool = False,
    expires_at=None,
) -> MapResourceNode:
    return MapResourceNode.objects.create(
        template_key=template_key,
        name=name,
        tier=tier,
        node_kind=MapResourceNode.NodeKind.SILVER,
        region=region,
        coordinate_x=150,
        coordinate_y=250,
        status=status,
        base_hourly_yield={"resources": {"silver": 10000}, "items": {}, "item_pools": []},
        initial_pool=initial_pool,
        remaining_pool={
            "resources": dict(initial_pool.get("resources") or {}),
            "items": dict(initial_pool.get("items") or {}),
        },
        pool_units_total=POOL_PROGRESS_SCALE,
        pool_units_remaining=POOL_PROGRESS_SCALE,
        first_clear_reward={"resources": {"silver": first_clear_silver}, "items": {}} if first_clear_silver else {},
        npc_cleared=npc_cleared,
        has_hermit=has_hermit,
        expires_at=expires_at or (now + timedelta(hours=24)),
    )


class TestResourceNodeConfigIntegrity:
    def test_yaml_config_pool_and_hermit_probability_calibration(self):
        cfg = get_resource_node_config()
        assert cfg.rules.base_travel_time_seconds == 1800
        assert cfg.rules.pool_base_hours == pytest.approx(9.0)
        assert cfg.rules.max_hold_seconds == 43200
        assert cfg.rules.max_concurrent_active == 1
        assert cfg.rules.early_recall_keep_ratio == pytest.approx(0.80)
        assert cfg.rules.robbery_ratio == pytest.approx(0.70)
        assert cfg.rules.capture_recall_lock_seconds == 0
        assert cfg.hermit.max_active_global == 1
        assert cfg.hermit.tick_interval_seconds == 600
        assert cfg.hermit.max_ticks_per_node == 36

        # 核查所有配置物品均存在于现役 materials_and_consumables.yaml，且无退役或红线硬通货。
        materials_path = Path(settings.BASE_DIR) / "data" / "items" / "materials_and_consumables.yaml"
        materials_raw = yaml.safe_load(materials_path.read_text(encoding="utf-8"))
        valid_item_keys = {entry["key"] for entry in materials_raw.get("items") or []}
        forbidden_keys = {
            "iron_essence",
            "junior_guest_card",
            "gold_bar",
            "chunqiu_coin",
            "red_ruby",
            "xisuidan",
        }

        for spec in cfg.templates:
            for item_key in spec.hourly_items:
                assert item_key in valid_item_keys, f"Missing item key {item_key} in {spec.key}"
                assert item_key not in forbidden_keys, f"Forbidden item {item_key} in {spec.key}"
            for pool in spec.hourly_item_pools:
                for item_key in pool.items:
                    assert item_key in valid_item_keys
                    assert item_key not in forbidden_keys

        # 核查 20 位隐士 key 全部存在于 hermits.yaml，且 1~8 级 36次10分判定+采空终极判定 累计期望锚定 2%/3%/4%/5.5%/7%/9%/11.5%/14.5%。
        hermits_path = Path(settings.BASE_DIR) / "data" / "guests" / "hermits.yaml"
        hermits_raw = yaml.safe_load(hermits_path.read_text(encoding="utf-8"))
        yaml_hermit_keys = {entry["key"] for entry in hermits_raw["heroes"]["black"]}
        configured_hermit_keys = {k for keys in cfg.hermit.pools.values() for k in keys}
        assert configured_hermit_keys == yaml_hermit_keys

        assert cfg.hermit.global_cooldown_seconds == 172800
        assert cfg.hermit.pity_boost_after_seconds == 259200
        assert cfg.hermit.pity_boost_multiplier == 1.5
        assert cfg.hermit.personal_cooldown_days == 21
        assert cfg.hermit.pool_weights_by_tier[8]["apex"] == 30

        expected_total = {1: 0.02, 2: 0.03, 3: 0.04, 4: 0.055, 5: 0.07, 6: 0.09, 7: 0.115, 8: 0.145}
        for tier in range(1, 9):
            p_tick = cfg.hermit.tick_chance_by_tier[tier]
            p_dep = cfg.hermit.deplete_chance_by_tier[tier]
            assert p_tick > 0 and p_dep > 0
            combined = 1.0 - ((1.0 - p_tick) ** cfg.hermit.max_ticks_per_node) * (1.0 - p_dep)
            assert abs(combined - expected_total[tier]) < 0.0035
            assert cfg.hermit.pool_weights_by_tier[tier]["apex"] > 0

        # REGION_CHOICES 保持纯洁五大洲，未被 resource_nodes 污染。
        assert "resource_nodes" not in dict(REGION_CHOICES)
        assert len(REGION_CHOICES) == 5


class TestYieldMathAndSpawning:
    def test_gathering_multiplier_scales_with_guests_and_troops_and_caps(self):
        cfg = get_resource_node_config().gathering_multiplier
        bp_min = calculate_gathering_multiplier_bp(guest_count=1, troop_count=0, config=cfg)
        bp_mid = calculate_gathering_multiplier_bp(guest_count=9, troop_count=1800, config=cfg)
        bp_max = calculate_gathering_multiplier_bp(guest_count=20, troop_count=4000, config=cfg)
        bp_over = calculate_gathering_multiplier_bp(guest_count=30, troop_count=9000, config=cfg)

        assert bp_min == 6450
        assert bp_mid == 14550
        assert bp_max == 25000
        assert bp_over == 25000
        assert bp_min < bp_mid < bp_max

    def test_fixed_pool_extraction_strict_conservation_and_eta_estimation(self):
        cfg = get_resource_node_config()
        base = {
            "resources": {"silver": 40000},
            "items": {"xuan_tie_essence": 0.90},
            "item_pools": [
                {"key": "elemental", "label": "四元素石", "rate_per_hour": 0.75, "items": ["fire_stone", "water_stone"]}
            ],
        }
        initial_pool = build_initial_pool_from_hourly_yield(base, pool_base_hours=9.0, rng=random.Random(7))
        assert initial_pool["resources"]["silver"] == 360_000
        assert initial_pool["items"]["xuan_tie_essence"] == 8
        assert initial_pool["items"]["fire_stone"] + initial_pool["items"]["water_stone"] == 7

        # 2.5x 倍率采空 9 小时矿池精确需要 3.6 小时（12960 秒）；1.5x 需要 6 小时（21600 秒）；0.645x 触发 12 小时兜底上限。
        assert (
            compute_estimated_deplete_seconds(
                pool_units_remaining=POOL_PROGRESS_SCALE,
                pool_units_total=POOL_PROGRESS_SCALE,
                effective_multiplier_bp=25000,
                daily_occupied_seconds_before=0,
                time_scale_multiplier=1.0,
                rules=cfg.rules,
            )
            == 12960
        )
        assert (
            compute_estimated_deplete_seconds(
                pool_units_remaining=POOL_PROGRESS_SCALE,
                pool_units_total=POOL_PROGRESS_SCALE,
                effective_multiplier_bp=15000,
                daily_occupied_seconds_before=0,
                time_scale_multiplier=1.0,
                rules=cfg.rules,
            )
            == 21600
        )
        assert (
            compute_estimated_deplete_seconds(
                pool_units_remaining=POOL_PROGRESS_SCALE,
                pool_units_total=POOL_PROGRESS_SCALE,
                effective_multiplier_bp=6450,
                daily_occupied_seconds_before=0,
                time_scale_multiplier=1.0,
                rules=cfg.rules,
            )
            == 43200
        )

        # 分成 18 段（每段 720 秒 = 12 分钟）结算 vs 一次性 12960 秒结算，结果必须完全一致且 100% 守恒！
        accrued_seg = {"resources": {}, "items": {}}
        rem_pool_seg = {
            "resources": dict(initial_pool["resources"]),
            "items": dict(initial_pool["items"]),
        }
        units_seg = POOL_PROGRESS_SCALE
        rem_state_seg: dict = {}
        daily_used = 0
        depleted_seg = False
        for _ in range(18):
            accrued_seg, rem_pool_seg, units_seg, rem_state_seg, added, depleted_seg = settle_pool_extraction(
                initial_pool=initial_pool,
                remaining_pool=rem_pool_seg,
                pool_units_total=POOL_PROGRESS_SCALE,
                pool_units_remaining=units_seg,
                effective_multiplier_bp=25000,
                elapsed_real_seconds=720,
                time_scale_multiplier=1.0,
                daily_occupied_seconds_before=daily_used,
                rules=cfg.rules,
                remainder_state=rem_state_seg,
                accrued_yield=accrued_seg,
            )
            daily_used += added
            # 每一步严格守恒：已采 + 剩余 == 初始矿池
            assert accrued_seg["resources"].get("silver", 0) + rem_pool_seg["resources"].get("silver", 0) == 360_000
            assert (
                accrued_seg["items"].get("xuan_tie_essence", 0) + rem_pool_seg["items"].get("xuan_tie_essence", 0) == 8
            )

        assert depleted_seg is True
        assert units_seg == 0
        assert rem_pool_seg == {"resources": {}, "items": {}}
        assert accrued_seg == initial_pool

        # 超过当日 12 小时（43200s）后采速衰减为 30%（1.0x 下 1 小时原本采 1/9，衰减后仅采 0.3/9）
        accrued_over, _rem_over, units_over, _, _, depleted_over = settle_pool_extraction(
            initial_pool={"resources": {"silver": 90_000}, "items": {}},
            remaining_pool={"resources": {"silver": 90_000}, "items": {}},
            pool_units_total=POOL_PROGRESS_SCALE,
            pool_units_remaining=POOL_PROGRESS_SCALE,
            effective_multiplier_bp=10000,
            elapsed_real_seconds=3600,
            time_scale_multiplier=1.0,
            daily_occupied_seconds_before=43200,
            rules=cfg.rules,
            remainder_state={},
            accrued_yield={},
        )
        assert depleted_over is False
        assert 2999 <= accrued_over["resources"]["silver"] <= 3000
        assert units_over > 960_000

    def test_robbery_and_early_recall_split_integer_conservation(self):
        loot, kept = split_robbery_yield(
            {"resources": {"silver": 100_001}, "items": {"xuan_tie_essence": 7, "gaolu": 1}},
            robbery_ratio=0.70,
        )
        assert loot["resources"]["silver"] + kept["resources"]["silver"] == 100_001
        assert loot["resources"]["silver"] == 70_000
        assert loot["items"]["xuan_tie_essence"] == 4
        assert kept["items"]["xuan_tie_essence"] == 3
        assert loot["items"].get("gaolu", 0) + kept["items"].get("gaolu", 0) == 1

        # 无敌情提前召回 20% 损耗 / 80% 保留：单件物品不扣光，多件严格 80/20
        lost20, kept80 = split_robbery_yield(
            {"resources": {"silver": 100_000}, "items": {"xuan_tie_essence": 5, "gaolu": 1}},
            robbery_ratio=0.20,
        )
        assert kept80["resources"]["silver"] == 80_000
        assert lost20["resources"]["silver"] == 20_000
        assert kept80["items"]["xuan_tie_essence"] == 4
        assert lost20["items"]["xuan_tie_essence"] == 1
        assert kept80["items"]["gaolu"] == 1
        assert lost20["items"].get("gaolu", 0) == 0

    def test_dynamic_spawning_excludes_bots_initializes_pools_and_caps_single_global_hermit(self):
        cfg = get_resource_node_config()
        assert sum(compute_target_tier_counts(3, cfg.spawning).values()) == 6
        assert sum(compute_target_tier_counts(30, cfg.spawning).values()) == 6
        prod_tiers = compute_target_tier_counts(138, cfg.spawning)
        assert prod_tiers == {1: 3, 2: 3, 3: 3, 4: 2, 5: 2, 6: 2, 7: 2, 8: 1}
        big_tiers = compute_target_tier_counts(200, cfg.spawning)
        assert sum(big_tiers.values()) == 20
        assert big_tiers == {1: 3, 2: 3, 3: 3, 4: 3, 5: 3, 6: 2, 7: 2, 8: 1}
        assert big_tiers[8] == 1

        now = timezone.now()
        _u, _human = _make_user_and_manor("real_p1")
        for idx in range(10):
            _bu, bot_manor = _make_user_and_manor(f"bot_p{idx}")
            BotProfile.objects.create(
                manor=bot_manor,
                prestige_band="P1",
                growth_seed=idx + 1,
                next_growth_at=now + timedelta(hours=1),
                abandon_at=now + timedelta(days=30),
                retire_at=now + timedelta(days=60),
            )

        class AlwaysZeroRng(random.Random):
            def random(self) -> float:
                return 0.0

        summary = sync_map_resource_nodes(rng=AlwaysZeroRng(1))
        assert summary["active_humans"] == 1
        assert summary["target_total"] == 6
        assert summary["created_count"] == 6
        assert summary["trimmed_count"] == 0
        assert summary["active_hermit_count"] == 1
        assert MapResourceNode.objects.filter(has_hermit=True).count() == 1
        for node in MapResourceNode.objects.all():
            assert node.pool_units_total == POOL_PROGRESS_SCALE
            assert node.pool_units_remaining == POOL_PROGRESS_SCALE
            assert node.initial_pool == node.remaining_pool
            assert bool(node.initial_pool.get("resources") or node.initial_pool.get("items"))

    def test_daily_noon_refresh_schedule_and_expiry_alignment(self):
        """资源点刷新改为每日业务时区 12:00 统一执行，新点位过期时间严格对齐次日 12:00:00。"""
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from django.conf import settings

        from gameplay.services.resource_nodes.spawning import _compute_node_expires_at

        schedule_entry = settings.CELERY_BEAT_SCHEDULE["sync-map-resource-nodes"]
        cron = schedule_entry["schedule"]
        assert settings.CELERY_TIMEZONE == "Asia/Shanghai"
        assert cron.hour == {12}
        assert cron.minute == {0}
        assert schedule_entry["options"]["expires"] == 3600

        tz = ZoneInfo("Asia/Shanghai")
        # 1) 12:00:00.5 触发 -> 对齐次日 12:00:00.000（无秒级漂移）
        noon_run = datetime(2026, 12, 19, 12, 0, 0, 500000, tzinfo=tz)
        exp_after_noon = timezone.localtime(_compute_node_expires_at(noon_run), tz)
        assert exp_after_noon == datetime(2026, 12, 20, 12, 0, 0, tzinfo=tz)

        # 2) 次日 12:00:00.05 提前 0.45 秒触发时，旧点位依然满足 expires_at <= current_time
        next_day_run = datetime(2026, 12, 20, 12, 0, 0, 50000, tzinfo=tz)
        assert exp_after_noon <= next_day_run

        # 3) 11:30 手动补刷（距当日 12:00 不足 1 小时）-> 顺延次日 12:00，防短命点位
        near_noon_run = datetime(2026, 12, 19, 11, 30, 0, tzinfo=tz)
        exp_near_noon = timezone.localtime(_compute_node_expires_at(near_noon_run), tz)
        assert exp_near_noon == datetime(2026, 12, 20, 12, 0, 0, tzinfo=tz)

        # 4) 09:00 手动补刷 -> 对齐当日 12:00:00
        morning_run = datetime(2026, 12, 19, 9, 0, 0, tzinfo=tz)
        exp_morning = timezone.localtime(_compute_node_expires_at(morning_run), tz)
        assert exp_morning == datetime(2026, 12, 19, 12, 0, 0, tzinfo=tz)

        # 5) 实际调用 sync_map_resource_nodes 写入的 expires_at 严格对齐 12:00:00
        _u, _human = _make_user_and_manor("noon_sync_human")
        sync_map_resource_nodes(now=noon_run)
        created_node = MapResourceNode.objects.order_by("-id").first()
        assert created_node is not None
        assert timezone.localtime(created_node.expires_at, tz) == datetime(2026, 12, 20, 12, 0, 0, tzinfo=tz)

    def test_sync_trims_surplus_idle_open_nodes_while_protecting_active_and_special_nodes(self):
        """目标上限下调后，同步逻辑仅安全裁减多余的空闲无主点，严禁动占领中/在途行军/遗留物资/活跃隐士点。"""
        _u, manor = _make_user_and_manor("trim_guard_owner")
        g1 = _make_guest(manor, key="tg_1", name="护矿将1", level=50)
        g2 = _make_guest(manor, key="tg_2", name="护矿将2", level=50)
        now = timezone.now()

        # 1 级点（1 名活跃真人目标为 1 个）：准备 3 个多余空闲无主点 + 4 个受保护点（占领中/在途/遗留/活跃隐士）
        idle_1 = _make_pool_node(
            now=now, name="空闲1级点A", tier=1, initial_pool={"resources": {"silver": 10_000}, "items": {}}
        )
        idle_2 = _make_pool_node(
            now=now, name="空闲1级点B", tier=1, initial_pool={"resources": {"silver": 10_000}, "items": {}}
        )
        idle_3 = _make_pool_node(
            now=now, name="空闲1级点C", tier=1, initial_pool={"resources": {"silver": 10_000}, "items": {}}
        )

        hermit_open = _make_pool_node(
            now=now,
            name="隐士1级点",
            tier=1,
            initial_pool={"resources": {"silver": 10_000}, "items": {}},
            has_hermit=True,
        )
        loot_open = _make_pool_node(
            now=now,
            name="遗留1级点",
            tier=1,
            initial_pool={"resources": {"silver": 10_000}, "items": {}},
        )
        loot_open.dropped_loot = {"resources": {"silver": 1234}, "items": {}}
        loot_open.save(update_fields=["dropped_loot"])

        marching_open = _make_pool_node(
            now=now,
            name="在途1级点",
            tier=1,
            initial_pool={"resources": {"silver": 10_000}, "items": {}},
        )
        ResourceNodeOccupation.objects.create(
            node=marching_open,
            manor=manor,
            status=ResourceNodeOccupation.Status.MARCHING,
            guest_snapshots=build_full_hp_snapshots_for_occupation([g1]),
            initial_troops={},
            travel_time=1800,
            started_at=now - timedelta(minutes=5),
            arrive_at=now + timedelta(minutes=25),
            effective_multiplier_bp=10000,
        )

        occupied_node = _make_pool_node(
            now=now,
            name="占领1级点",
            tier=1,
            status=MapResourceNode.Status.OCCUPIED,
            initial_pool={"resources": {"silver": 10_000}, "items": {}},
            npc_cleared=True,
        )
        occ = ResourceNodeOccupation.objects.create(
            node=occupied_node,
            manor=manor,
            status=ResourceNodeOccupation.Status.OCCUPYING,
            guest_snapshots=build_full_hp_snapshots_for_occupation([g2]),
            initial_troops={},
            travel_time=1800,
            started_at=now - timedelta(hours=1),
            arrive_at=now - timedelta(minutes=30),
            occupied_at=now - timedelta(minutes=30),
            last_settled_at=now,
            last_hermit_tick_at=now,
            max_hold_until=now + timedelta(hours=11),
            effective_multiplier_bp=10000,
        )
        occupied_node.current_occupation = occ
        occupied_node.save(update_fields=["current_occupation"])

        summary = sync_map_resource_nodes(now=now)
        assert summary["trimmed_count"] == 3

        for trimmed in (idle_1, idle_2, idle_3):
            trimmed.refresh_from_db()
            assert trimmed.status == MapResourceNode.Status.EXPIRED

        for protected, expected_status in (
            (hermit_open, MapResourceNode.Status.OPEN),
            (loot_open, MapResourceNode.Status.OPEN),
            (marching_open, MapResourceNode.Status.OPEN),
            (occupied_node, MapResourceNode.Status.OCCUPIED),
        ):
            protected.refresh_from_db()
            assert protected.status == expected_status


class TestResourceNodeLifecycleAndCombat:
    def test_depletion_lifecycle_single_slot_zero_loss_and_deplete_hermit_claim(self):
        _ensure_items("xuan_tie_essence", "tie")
        hermit_tpl = _ensure_hermit_template("hero_wang_xu", "王诩")
        _u1, manor1 = _make_user_and_manor("alice")
        guest1 = _make_guest(manor1, key="alice_hero", name="白起", level=95, force=5000, hp=80000, current_hp=50000)
        squad_guests = [
            guest1,
            *[_make_guest(manor1, key=f"alice_sub_{i}", name=f"副将{i}", level=80, force=2000) for i in range(2)],
        ]
        _make_troop(manor1, "dao_sheng", "刀圣", 350)

        now = timezone.localtime(timezone.now()).replace(hour=9, minute=0, second=0, microsecond=0)
        assert compute_resource_node_travel_seconds(manor1, get_resource_node_config().rules) == 1800

        node = _make_pool_node(
            now=now,
            initial_pool={"resources": {"silver": 90_000}, "items": {"tie": 9}},
            has_hermit=True,
            first_clear_silver=5000,
        )
        node2 = _make_pool_node(
            now=now,
            template_key="t1_wild_grain",
            name="荒野麦田",
            initial_pool={"resources": {"grain": 100_000}, "items": {}},
        )

        # 1) 出征（3将默认敏捷300 -> -25% -> 单程1350秒；3将+300护院 -> 0.81x，约 11.1 小时采空 9 小时矿池，既触发 36 次周期判定又能采空，且预留聚贤庄空位领隐士）
        occ = deploy_to_resource_node(manor1, node.pk, [g.pk for g in squad_guests], {"dao_sheng": 300}, now=now)
        assert occ.travel_time == 1350
        assert occ.status == ResourceNodeOccupation.Status.MARCHING
        guest1.refresh_from_db()
        assert guest1.status == GuestStatus.DEPLOYED
        assert find_orphaned_deployed_guest_ids([guest1.pk], grace_seconds=0) == []
        assert guest1.pk in collect_injury_recovery_occupied_guest_ids(manor1.pk, [guest1.pk])
        assert PlayerTroop.objects.get(manor=manor1, troop_template__key="dao_sheng").count == 50

        with pytest.raises(GameError, match="单次只能占领或前往 1 个资源点"):
            guest_extra = _make_guest(manor1, key="alice_extra", name="蒙恬")
            deploy_to_resource_node(manor1, node2.pk, [guest_extra.pk], {}, now=now)

        # 2) 30 分钟抵达击败 NPC 驻军（零兵损、无经验果/装备回收、满血入战）。
        arrive_time = now + timedelta(seconds=1800)
        assert process_resource_node_arrival(occ.pk, now=arrive_time) is True
        occ.refresh_from_db()
        node.refresh_from_db()
        assert occ.status == ResourceNodeOccupation.Status.OCCUPYING
        assert node.status == MapResourceNode.Status.OCCUPIED
        assert node.current_occupation_id == occ.pk
        assert occ.protected_bonus["resources"]["silver"] == 5000
        assert occ.last_hermit_tick_at == arrive_time
        report = occ.battle_report
        assert report is not None
        assert report.battle_type == "wild_resource"
        assert report.drops == {}
        assert report.losses["attacker"]["troops_lost"] == 0
        guest1.refresh_from_db()
        assert guest1.current_hp == 50000

        # 3) 中途 10 分钟周期判定全部未命中（且总次数封顶 36 次）-> 采空时终极判定命中隐士！
        class MissThenHitDepleteRng(random.Random):
            def __init__(self, miss_count: int):
                super().__init__(1)
                self._remaining_misses = miss_count

            def random(self) -> float:
                if self._remaining_misses > 0:
                    self._remaining_misses -= 1
                    return 0.9999
                return 0.0

        # 故意跳过全部 36 次周期判定后由采空终极判定命中
        hold_end = occ.max_hold_until
        assert hold_end is not None
        assert complete_resource_node_occupation(occ.pk, now=hold_end, rng=MissThenHitDepleteRng(36)) is True
        occ.refresh_from_db()
        node.refresh_from_db()
        assert node.status == MapResourceNode.Status.DEPLETED
        assert node.pool_units_remaining == 0
        assert node.remaining_pool == {"resources": {}, "items": {}}
        assert node.hermit_ticks_used == 36
        assert node.hermit_resolved is True
        assert node.is_active_hermit is False
        assert occ.status == ResourceNodeOccupation.Status.RETURNING
        assert occ.end_reason == ResourceNodeOccupation.EndReason.NODE_DEPLETED
        assert occ.hermit_outcome["triggered"] is True
        assert occ.hermit_outcome["trigger_mode"] == "depletion"
        assert occ.hermit_outcome["template_key"] == hermit_tpl.key
        spawn_state = ResourceNodeSpawnState.objects.get(singleton_key="default")
        assert spawn_state.next_hermit_spawn_after is not None and spawn_state.next_hermit_spawn_after > hold_end

        # 隐士附件邮件已落库且受删除保护，点击领取即可迎接入庄！
        hermit_mail = Message.objects.filter(manor=manor1, title__contains=hermit_tpl.name).first()
        assert hermit_mail is not None
        assert hermit_mail.has_protected_attachments is True
        with pytest.raises(ProtectedError):
            hermit_mail.delete()

        claimed = claim_message_attachments(hermit_mail)
        assert f"hermit_guest_{hermit_tpl.name}" in claimed
        assert manor1.guests.filter(template=hermit_tpl).exists()

        # 4) 归队后 100% 返还护院 + 全额入账固定矿池全部银两(90,000 + 5,000首破)与铁矿(9) + 收到结算邮件。
        return_time = hold_end + timedelta(seconds=1800)
        silver_before = Manor.objects.get(pk=manor1.pk).silver
        assert finalize_resource_node_return(occ.pk, now=return_time) is True
        occ.refresh_from_db()
        guest1.refresh_from_db()
        manor1.refresh_from_db()
        assert occ.status == ResourceNodeOccupation.Status.COMPLETED
        assert guest1.status == GuestStatus.IDLE
        assert PlayerTroop.objects.get(manor=manor1, troop_template__key="dao_sheng").count == 350
        assert manor1.silver == silver_before + 95_000
        assert InventoryItem.objects.get(manor=manor1, template__key="tie").quantity == 9
        assert Message.objects.filter(manor=manor1, title__startswith="资源点收益结算").exists()

    def test_periodic_10min_hermit_tick_awards_immediately_while_node_keeps_mining(self):
        hermit_tpl = _ensure_hermit_template("hero_xiao_lou", "萧楼")
        _u1, manor1 = _make_user_and_manor("tick_miner")
        guest1 = _make_guest(manor1, key="tm_g", name="巡山将", level=80, force=4000, hp=60000)
        _make_troop(manor1, "dao_sheng", "刀圣", 200)

        now = timezone.localtime(timezone.now()).replace(hour=10, minute=0, second=0, microsecond=0)
        node = _make_pool_node(
            now=now,
            initial_pool={"resources": {"silver": 180_000}, "items": {}},
            has_hermit=True,
            npc_cleared=True,
        )
        occ = deploy_to_resource_node(manor1, node.pk, [guest1.pk], {"dao_sheng": 200}, now=now)
        arrive_time = now + timedelta(seconds=1800)
        assert process_resource_node_arrival(occ.pk, now=arrive_time) is True

        # 占领 10 分钟整：触发第 1 次周期判定并命中隐士！
        class AlwaysHitRng(random.Random):
            def random(self) -> float:
                return 0.0

        tick_time = arrive_time + timedelta(minutes=10)
        assert process_hermit_node_ticks(manor=manor1, now=tick_time, rng=AlwaysHitRng(1)) == 1
        node.refresh_from_db()
        occ.refresh_from_db()
        # 隐士已被结缘带走（标记立即消失 + 启动全服 18h 冷却 + 邮件已发），但点位仍处于 OCCUPYING 继续采矿！
        assert node.hermit_resolved is True
        assert node.is_active_hermit is False
        assert node.hermit_ticks_used == 1
        assert node.status == MapResourceNode.Status.OCCUPIED
        assert occ.status == ResourceNodeOccupation.Status.OCCUPYING
        assert occ.hermit_outcome["trigger_mode"] == "periodic"
        assert Message.objects.filter(manor=manor1, title__contains=hermit_tpl.name).exists()
        spawn_state = ResourceNodeSpawnState.objects.get(singleton_key="default")
        assert spawn_state.next_hermit_spawn_after is not None and spawn_state.next_hermit_spawn_after > tick_time

    def test_early_manual_recall_keeps_80_percent_and_leaves_remaining_pool_intact(self):
        _ensure_items("tie")
        _u1, miner1 = _make_user_and_manor("early_recall_p1")
        _u2, miner2 = _make_user_and_manor("early_recall_p2")
        g1 = _make_guest(miner1, key="er_g1", name="先遣将", level=80, force=4000, hp=60000)
        g2 = _make_guest(miner2, key="er_g2", name="接力将", level=80, force=4000, hp=60000)
        _make_troop(miner1, "dao_sheng", "刀圣", 200)
        _make_troop(miner2, "dao_sheng", "刀圣", 200)

        now = timezone.localtime(timezone.now()).replace(hour=10, minute=0, second=0, microsecond=0)
        node = _make_pool_node(
            now=now,
            initial_pool={"resources": {"silver": 90_000}, "items": {"tie": 10}},
            first_clear_silver=5000,
        )
        occ1 = ResourceNodeOccupation.objects.create(
            node=node,
            manor=miner1,
            status=ResourceNodeOccupation.Status.OCCUPYING,
            guest_snapshots=build_full_hp_snapshots_for_occupation([g1]),
            initial_troops={"dao_sheng": 200},
            protected_bonus={"resources": {"silver": 5000}, "items": {}},
            travel_time=1800,
            started_at=now - timedelta(hours=5),
            arrive_at=now - timedelta(hours=4, minutes=30),
            occupied_at=now - timedelta(hours=4, minutes=30),
            last_settled_at=now - timedelta(hours=4, minutes=30),
            last_hermit_tick_at=now - timedelta(hours=4, minutes=30),
            max_hold_until=now + timedelta(hours=4, minutes=30),
            effective_multiplier_bp=10000,  # 1.0x，4.5小时正好采出 50%（45,000银 + 5铁）
        )
        occ1.guests.set([g1])
        g1.status = GuestStatus.DEPLOYED
        g1.save(update_fields=["status"])
        PlayerTroop.objects.filter(manor=miner1, troop_template__key="dao_sheng").update(count=0)
        node.status = MapResourceNode.Status.OCCUPIED
        node.npc_cleared = True
        node.current_occupation = occ1
        node.save(update_fields=["status", "npc_cleared", "current_occupation"])

        # 无敌情主动提前召回：已采 45,000 银 + 5 铁 -> 保留 80%（36,000 银 + 4 铁），损耗 20%（9,000 银 + 1 铁），首破 5,000 银 100% 保留！
        recall_resource_node_occupation(miner1, occ1.pk, now=now)
        occ1.refresh_from_db()
        node.refresh_from_db()
        assert occ1.status == ResourceNodeOccupation.Status.RETURNING
        assert occ1.end_reason == ResourceNodeOccupation.EndReason.MANUAL_RECALL
        assert occ1.accrued_yield == {"resources": {"silver": 36_000}, "items": {"tie": 4}}
        assert occ1.lost_to_robbery == {"resources": {"silver": 9_000}, "items": {"tie": 1}}
        assert occ1.protected_bonus == {"resources": {"silver": 5000}, "items": {}}
        # 矿池保留剩余 50%（损耗的 20% 不退回矿池！）
        assert node.status == MapResourceNode.Status.OPEN
        assert node.pool_units_remaining == POOL_PROGRESS_SCALE // 2
        assert node.remaining_pool == {"resources": {"silver": 45_000}, "items": {"tie": 5}}

        # 归队结算邮件提示「提前召回损耗（20%）」并入账 36,000 + 5,000 = 41,000 银 + 4 铁
        silver_before = miner1.silver
        assert finalize_resource_node_return(occ1.pk, now=now + timedelta(seconds=1800)) is True
        miner1.refresh_from_db()
        assert miner1.silver == silver_before + 41_000
        assert InventoryItem.objects.get(manor=miner1, template__key="tie").quantity == 4
        mail = Message.objects.filter(manor=miner1, title__startswith="资源点收益结算").first()
        assert mail is not None and "提前召回损耗（20%）" in mail.body

        # 玩家 2 接力占领该残矿，仅需采完剩余 50%（45,000 银 + 5 铁）即枯竭消失！
        occ2 = deploy_to_resource_node(miner2, node.pk, [g2.pk], {"dao_sheng": 200}, now=now)
        arr2 = now + timedelta(seconds=1800)
        assert process_resource_node_arrival(occ2.pk, now=arr2) is True
        occ2.refresh_from_db()
        assert occ2.max_hold_until is not None
        assert complete_resource_node_occupation(occ2.pk, now=occ2.max_hold_until) is True
        occ2.refresh_from_db()
        node.refresh_from_db()
        assert node.status == MapResourceNode.Status.DEPLETED
        assert node.pool_units_remaining == 0
        assert occ2.accrued_yield == {"resources": {"silver": 45_000}, "items": {"tie": 5}}

    def test_pvp_70_percent_robbery_and_relay_depletion_total_conservation(self):
        _u1, defender = _make_user_and_manor("holder")
        _u2, attacker = _make_user_and_manor("robber")
        def_guest = _make_guest(defender, key="def_g", name="守将", level=30, force=200, hp=2000)
        atk_guest = _make_guest(attacker, key="atk_g", name="猛将", level=95, force=6000, hp=90000)
        _make_troop(defender, "dao_ke", "刀客", 100)
        _make_troop(attacker, "dao_sheng", "刀圣", 200)

        now = timezone.localtime(timezone.now()).replace(hour=10, minute=0, second=0, microsecond=0)
        # 总储量 90,000 银（1.0x 下 9 小时采空 = 10,000/小时）
        node = _make_pool_node(
            now=now,
            template_key="t3_rich_silver_mine",
            name="富银矿洞",
            tier=3,
            region="south",
            status=MapResourceNode.Status.OCCUPIED,
            initial_pool={"resources": {"silver": 90_000}, "items": {}},
            npc_cleared=True,
        )
        # 守方以 1.0x 占领 3 小时，抵达时共 3.5 小时 -> 采出 35,000 银，矿池剩 55,000 银！
        def_occ = ResourceNodeOccupation.objects.create(
            node=node,
            manor=defender,
            status=ResourceNodeOccupation.Status.OCCUPYING,
            guest_snapshots=build_full_hp_snapshots_for_occupation([def_guest]),
            initial_troops={"dao_ke": 100},
            travel_time=1800,
            started_at=now - timedelta(hours=3, minutes=30),
            arrive_at=now - timedelta(hours=3),
            occupied_at=now - timedelta(hours=3),
            last_settled_at=now - timedelta(hours=3),
            last_hermit_tick_at=now - timedelta(hours=3),
            max_hold_until=now + timedelta(hours=6),
            effective_multiplier_bp=10000,
        )
        def_occ.guests.set([def_guest])
        def_guest.status = GuestStatus.DEPLOYED
        def_guest.save(update_fields=["status"])
        PlayerTroop.objects.filter(manor=defender, troop_template__key="dao_ke").update(count=0)
        node.current_occupation = def_occ
        node.save(update_fields=["current_occupation"])

        atk_occ = deploy_to_resource_node(attacker, node.pk, [atk_guest.pk], {"dao_sheng": 200}, now=now)
        with pytest.raises(GameError, match="弃点撤军"):
            recall_resource_node_occupation(defender, def_occ.pk, confirm_flee=False, now=now + timedelta(minutes=5))

        arrive_time = now + timedelta(seconds=1800)
        assert process_resource_node_arrival(atk_occ.pk, now=arrive_time) is True
        atk_occ.refresh_from_db()
        def_occ.refresh_from_db()
        node.refresh_from_db()

        # 守方 3.5h 采出约 35,000（定点向下取整为 34,999）-> 攻方抢 70%，守方留 30%，矿池剩约 55,000，总计严格守恒！
        assert atk_occ.status == ResourceNodeOccupation.Status.OCCUPYING
        assert def_occ.status == ResourceNodeOccupation.Status.RETURNING
        assert def_occ.end_reason == ResourceNodeOccupation.EndReason.DEFEATED
        assert 24_499 <= atk_occ.loot_yield["resources"]["silver"] <= 24_500
        assert 10_500 <= def_occ.accrued_yield["resources"]["silver"] <= 10_501
        assert def_occ.lost_to_robbery["resources"]["silver"] == atk_occ.loot_yield["resources"]["silver"]
        remaining_after_rob = node.remaining_pool["resources"]["silver"]
        assert 55_000 <= remaining_after_rob <= 55_001
        assert node.protection_until is not None and node.protection_until > arrive_time
        # 立足锁已移除（capture_recall_lock_seconds == 0）
        assert atk_occ.recall_locked_until is None

        # 攻方接着把剩余矿池采空 -> 双方合计拿到的总银两严格等于初始矿池 90,000，零通胀！
        assert atk_occ.max_hold_until is not None
        assert complete_resource_node_occupation(atk_occ.pk, now=atk_occ.max_hold_until) is True
        atk_occ.refresh_from_db()
        node.refresh_from_db()
        assert node.status == MapResourceNode.Status.DEPLETED
        assert atk_occ.accrued_yield["resources"]["silver"] == remaining_after_rob
        total_distributed = (
            def_occ.accrued_yield["resources"]["silver"]
            + atk_occ.loot_yield["resources"]["silver"]
            + atk_occ.accrued_yield["resources"]["silver"]
        )
        assert total_distributed == 90_000

        # 防守方 100% 护院完好无损归队
        assert finalize_resource_node_return(def_occ.pk, now=arrive_time + timedelta(seconds=1800)) is True
        assert PlayerTroop.objects.get(manor=defender, troop_template__key="dao_ke").count == 100
        assert ManorResourceNodeState.objects.get(manor=attacker).daily_robbery_count == 1

    def test_flee_under_attack_drops_70_percent_and_daily_robbery_cap_blocks_fourth_rob(self):
        _u1, holder = _make_user_and_manor("flee_holder")
        _u2, raider = _make_user_and_manor("flee_raider")
        h_guest = _make_guest(holder, key="fh_g", name="留守将", level=30, force=200, hp=2000)
        r_guest = _make_guest(raider, key="fr_g", name="追击将", level=95, force=6000, hp=90000)
        _make_troop(holder, "dao_ke", "刀客", 100)
        _make_troop(raider, "dao_sheng", "刀圣", 200)

        now = timezone.localtime(timezone.now()).replace(hour=10, minute=0, second=0, microsecond=0)
        node = _make_pool_node(
            now=now,
            region="west",
            status=MapResourceNode.Status.OCCUPIED,
            initial_pool={"resources": {"silver": 90_000}, "items": {}},
            first_clear_silver=5000,
            npc_cleared=True,
        )
        h_occ = ResourceNodeOccupation.objects.create(
            node=node,
            manor=holder,
            status=ResourceNodeOccupation.Status.OCCUPYING,
            guest_snapshots=build_full_hp_snapshots_for_occupation([h_guest]),
            initial_troops={"dao_ke": 100},
            travel_time=1800,
            started_at=now - timedelta(hours=2, minutes=30),
            arrive_at=now - timedelta(hours=2),
            occupied_at=now - timedelta(hours=2),
            last_settled_at=now - timedelta(hours=2),
            last_hermit_tick_at=now - timedelta(hours=2),
            max_hold_until=now + timedelta(hours=7),
            effective_multiplier_bp=10000,
        )
        h_occ.guests.set([h_guest])
        h_guest.status = GuestStatus.DEPLOYED
        h_guest.save(update_fields=["status"])
        PlayerTroop.objects.filter(manor=holder, troop_template__key="dao_ke").update(count=0)
        node.current_occupation = h_occ
        node.save(update_fields=["current_occupation"])

        # 敌军来袭时确认弃点逃离：原地掉落 70%（2h 采出 20,000 -> 掉落 14,000，留 6,000，矿池剩 70,000）
        r_occ = deploy_to_resource_node(raider, node.pk, [r_guest.pk], {"dao_sheng": 200}, now=now)
        recall_resource_node_occupation(holder, h_occ.pk, confirm_flee=True, now=now)
        h_occ.refresh_from_db()
        node.refresh_from_db()
        assert h_occ.end_reason == ResourceNodeOccupation.EndReason.FLED_UNDER_ATTACK
        assert h_occ.accrued_yield["resources"]["silver"] == 6000
        dropped_silver = h_occ.lost_to_robbery["resources"]["silver"]
        assert 13999 <= dropped_silver <= 14000
        assert node.dropped_loot["resources"]["silver"] == dropped_silver
        assert (
            h_occ.accrued_yield["resources"]["silver"] + dropped_silver + node.remaining_pool["resources"]["silver"]
            == 90_000
        )
        assert node.status == MapResourceNode.Status.OPEN

        # 来袭方抵达空点击败守军并拾取前任遗留物资（且不重复拿首破赏金，并计入 1 次当日掠夺次数）
        arrive_time = now + timedelta(seconds=1800)
        assert process_resource_node_arrival(r_occ.pk, now=arrive_time) is True
        r_occ.refresh_from_db()
        node.refresh_from_db()
        assert r_occ.status == ResourceNodeOccupation.Status.OCCUPYING
        assert r_occ.loot_yield["resources"]["silver"] == dropped_silver
        assert r_occ.protected_bonus == {}
        assert node.dropped_loot == {"resources": {}, "items": {}}
        assert ManorResourceNodeState.objects.get(manor=raider).daily_robbery_count == 1

        # 再验证：当攻方当日已触发 3 次 70% 掠夺时，第 4 次 PvP 胜出只夺点接力采剩矿，不抢 70% 收益
        _u3, capped_raider = _make_user_and_manor("capped_raider")
        cr_guest1 = _make_guest(
            capped_raider, key="cr_g1", name="四次掠夺将甲", level=99, force=20000, defense_stat=6000, agility=900
        )
        cr_guest2 = _make_guest(
            capped_raider, key="cr_g2", name="四次掠夺将乙", level=99, force=20000, defense_stat=6000, agility=900
        )
        _make_troop(capped_raider, "dao_sheng", "刀圣", 400)
        ManorResourceNodeState.objects.update_or_create(
            manor=capped_raider,
            defaults={"stat_date": timezone.localdate(arrive_time), "daily_robbery_count": 3},
        )
        attack_start = arrive_time + timedelta(hours=1)
        cr_occ = deploy_to_resource_node(
            capped_raider, node.pk, [cr_guest1.pk, cr_guest2.pk], {"dao_sheng": 400}, now=attack_start
        )
        cr_arrive = attack_start + timedelta(seconds=1800)
        assert process_resource_node_arrival(cr_occ.pk, now=cr_arrive) is True
        cr_occ.refresh_from_db()
        r_occ.refresh_from_db()
        assert cr_occ.status == ResourceNodeOccupation.Status.OCCUPYING
        assert cr_occ.loot_yield == {"resources": {}, "items": {}}
        assert r_occ.lost_to_robbery == {"resources": {}, "items": {}}
        assert r_occ.accrued_yield["resources"]["silver"] > 14000

    def test_hermit_mail_capacity_duplicate_fallback_and_expiry(self):
        _ensure_items("xuan_tie_essence")
        hermit_tpl = _ensure_hermit_template("hero_fan_li", "范蠡")
        _u, manor = _make_user_and_manor("collector")
        now = timezone.now()

        # 1) 满员时拒绝领取且不丢信
        for idx in range(manor.guest_capacity):
            _make_guest(manor, key=f"filler_{idx}", name=f"门客{idx}")
        msg = Message.objects.create(
            manor=manor,
            kind=Message.Kind.REWARD,
            title="山野奇遇：隐士范蠡",
            body="测试",
            attachments={
                "hermit_guest": {
                    "template_key": hermit_tpl.key,
                    "guest_name": hermit_tpl.name,
                    "rarity": "black",
                    "rarity_label": "隐士",
                    "expires_at": (now + timedelta(days=7)).isoformat(),
                }
            },
        )
        with pytest.raises(GameError, match="聚贤庄已满"):
            claim_message_attachments(msg)
        msg.refresh_from_db()
        assert msg.is_claimed is False

        # 2) 已拥有同隐士时自动折算高士赠礼（40万银 + 10玄铁精华）
        manor.guests.first().delete()
        Guest.objects.create(manor=manor, template=hermit_tpl, level=1)
        silver_before = manor.silver
        result = claim_all_message_attachments(manor)
        assert result.claimed_count == 1
        manor.refresh_from_db()
        assert manor.silver == silver_before + 400_000
        assert InventoryItem.objects.get(manor=manor, template__key="xuan_tie_essence").quantity == 10

        # 3) 过期隐士附件拒绝领取并解除删除保护
        expired_msg = Message.objects.create(
            manor=manor,
            kind=Message.Kind.REWARD,
            title="过期隐士",
            body="测试",
            attachments={
                "hermit_guest": {
                    "template_key": hermit_tpl.key,
                    "guest_name": hermit_tpl.name,
                    "rarity": "black",
                    "rarity_label": "隐士",
                    "expires_at": (now - timedelta(minutes=1)).isoformat(),
                }
            },
        )
        with pytest.raises(GameError, match="超过领取时限"):
            claim_message_attachments(expired_msg)
        expired_msg.refresh_from_db()
        assert expired_msg.has_protected_attachments is False


class TestResourceNodeViewsAndApis:
    def test_map_region_selector_and_resource_node_api_end_to_end(self, client):
        user, manor = _make_user_and_manor("view_tester")
        guest = _make_guest(manor, key="vt_guest", name="出征将", level=50)
        _make_troop(manor, "dao_ke", "刀客", 100)
        sync_map_resource_nodes()
        node = MapResourceNode.objects.filter(status=MapResourceNode.Status.OPEN).first()
        assert node is not None

        client.force_login(user)

        map_resp = client.get(reverse("gameplay:map"), {"region": "resource_nodes"})
        assert map_resp.status_code == 200
        body = map_resp.content.decode("utf-8")
        assert 'value="resource_nodes"' in body
        assert "野外资源点" in body

        list_resp = client.get(reverse("gameplay:resource_nodes_list_api"))
        assert list_resp.status_code == 200
        list_data = list_resp.json()
        assert list_data["success"] is True
        assert list_data["total"] >= 4
        assert list_data["summary"]["slot_limit"] == 1
        assert list_data["results"][0]["remaining_percent"] == pytest.approx(100.0)
        assert len(list_data["results"][0]["remaining_pool"]) >= 1
        assert all("amount" not in entry for entry in list_data["results"][0]["remaining_pool"])
        assert "initial_pool" not in list_data["results"][0]
        assert "hourly_yield" not in list_data["results"][0]
        assert "first_clear_silver" not in list_data["results"][0]
        assert "has_first_clear_reward" in list_data["results"][0]
        assert "garrison_guest_count" not in list_data["results"][0]
        assert "garrison_troop_total" not in list_data["results"][0]

        deploy_page = client.get(reverse("gameplay:resource_node_deploy", kwargs={"node_id": node.pk}))
        assert deploy_page.status_code == 200
        deploy_html = deploy_page.content.decode("utf-8")
        assert "resource-node-deploy-page.js" in deploy_html
        assert "点位产出类型" in deploy_html
        assert "当前剩余储量明细" not in deploy_html
        assert "将 / " not in deploy_html

        # 独立弹窗片段模式（?modal=1）：直接返回派兵片段，不含整页骨架
        modal_resp = client.get(reverse("gameplay:resource_node_deploy", kwargs={"node_id": node.pk}), {"modal": "1"})
        assert modal_resp.status_code == 200
        modal_html = modal_resp.content.decode("utf-8")
        assert "<!DOCTYPE html>" not in modal_html
        assert "data-resource-node-deploy-page" in modal_html
        assert "data-rn-auto-troops" in modal_html
        assert "data-rn-cancel" in modal_html

        deploy_resp = client.post(
            reverse("gameplay:deploy_resource_node_api"),
            data=json.dumps({"node_id": node.pk, "guest_ids": [guest.pk], "troop_loadout": {"dao_ke": 50}}),
            content_type="application/json",
        )
        assert deploy_resp.status_code == 200
        occ_id = deploy_resp.json()["occupation_id"]

        # 已有活跃占领/行军槽位时，弹窗接口返回 400 JSON 错误而非 302 重定向
        blocked_modal = client.get(
            reverse("gameplay:resource_node_deploy", kwargs={"node_id": node.pk}),
            {"modal": "1"},
        )
        assert blocked_modal.status_code == 400
        assert blocked_modal.json()["success"] is False

        retreat_resp = client.post(
            reverse("gameplay:retreat_resource_node_api", kwargs={"occupation_id": occ_id}),
            data=json.dumps({}),
            content_type="application/json",
        )
        assert retreat_resp.status_code == 200
        assert retreat_resp.json()["success"] is True

        ResourceNodeOccupation.objects.filter(pk=occ_id).update(return_at=timezone.now() - timedelta(seconds=5))
        refresh_resp = client.post(
            reverse("gameplay:refresh_resource_node_activity_api"),
            data=json.dumps({}),
            content_type="application/json",
        )
        assert refresh_resp.status_code == 200
        assert refresh_resp.json()["refreshed"] == 1
        assert ResourceNodeOccupation.objects.get(pk=occ_id).status == ResourceNodeOccupation.Status.COMPLETED

    def test_resource_node_hides_concrete_quantities_for_exploration_while_keeping_self_accrued(self, client):
        """野外资源点列表与出征页仅展示产出种类与矿池百分比，脱敏所有具体数值，同时保留己方驻守中的实时累计收益。"""
        u_owner, owner_manor = _make_user_and_manor("rn_qty_owner")
        u_viewer, _viewer_manor = _make_user_and_manor("rn_qty_viewer")
        _ensure_items("tie")
        tie_label = ItemTemplate.objects.get(key="tie").name
        owner_guest = _make_guest(owner_manor, key="rn_qty_g", name="采矿将", level=50)
        now = timezone.now()

        open_node = _make_pool_node(
            now=now,
            name="未知储量古矿",
            tier=3,
            initial_pool={"resources": {"silver": 98_765}, "items": {"tie": 43}},
            first_clear_silver=6789,
            npc_cleared=False,
        )
        open_node.dropped_loot = {"resources": {"silver": 5432}, "items": {"tie": 7}}
        open_node.save(update_fields=["dropped_loot"])

        occ_node = _make_pool_node(
            now=now,
            name="他人已占灵脉",
            tier=3,
            status=MapResourceNode.Status.OCCUPIED,
            initial_pool={"resources": {"silver": 87_654}, "items": {}},
            npc_cleared=True,
        )
        occ = ResourceNodeOccupation.objects.create(
            node=occ_node,
            manor=owner_manor,
            status=ResourceNodeOccupation.Status.OCCUPYING,
            guest_snapshots=build_full_hp_snapshots_for_occupation([owner_guest]),
            initial_troops={},
            travel_time=1800,
            started_at=now - timedelta(hours=1),
            arrive_at=now - timedelta(minutes=30),
            occupied_at=now - timedelta(minutes=30),
            last_settled_at=now,
            last_hermit_tick_at=now,
            max_hold_until=now + timedelta(hours=11),
            effective_multiplier_bp=10000,
            accrued_yield={"resources": {"silver": 3210}, "items": {}},
        )
        occ.guests.set([owner_guest])
        occ_node.current_occupation = occ
        occ_node.save(update_fields=["current_occupation"])

        # 1) 外部探索者视角：列表 API 不暴露任何具体储量、时产、首破赏金、遗留与对方已采数额
        client.force_login(u_viewer)
        list_resp = client.get(reverse("gameplay:resource_nodes_list_api"))
        assert list_resp.status_code == 200
        raw_list_json = list_resp.content.decode("utf-8")
        for secret in ("98765", "98,765", "6789", "6,789", "5432", "5,432", "87654", "87,654", "3210", "3,210"):
            assert secret not in raw_list_json

        list_data = list_resp.json()
        open_row = next(row for row in list_data["results"] if row["id"] == open_node.pk)
        occ_row = next(row for row in list_data["results"] if row["id"] == occ_node.pk)

        assert open_row["has_first_clear_reward"] is True
        assert open_row["remaining_pool"] == [
            {"kind": "resource", "key": "silver", "label": "银两"},
            {"kind": "item", "key": "tie", "label": tie_label},
        ]
        assert open_row["dropped_loot"] == [
            {"kind": "resource", "key": "silver", "label": "银两"},
            {"kind": "item", "key": "tie", "label": tie_label},
        ]
        for forbidden_key in ("initial_pool", "hourly_yield", "first_clear_silver"):
            assert forbidden_key not in open_row
            assert forbidden_key not in occ_row

        assert occ_row["has_first_clear_reward"] is False
        assert occ_row["owner"]["robbable_yield"] == [{"kind": "resource", "key": "silver", "label": "银两"}]

        # 2) 出征弹窗（无主点 + 抢夺点）：仅展示产出类型与定性标签，内联配置 JSON 也不含储量/时产
        open_modal = client.get(
            reverse("gameplay:resource_node_deploy", kwargs={"node_id": open_node.pk}), {"modal": "1"}
        )
        assert open_modal.status_code == 200
        open_html = open_modal.content.decode("utf-8")
        assert "点位产出类型" in open_html
        assert "含首破赏金" in open_html
        assert "遗留 银两" in open_html
        assert f"遗留 {tie_label}" in open_html
        for secret in ("98765", "6789", "5432", "×43", "×7", "rate_per_hour", '"entries"', '"remaining_pool"'):
            assert secret not in open_html

        rob_modal = client.get(
            reverse("gameplay:resource_node_deploy", kwargs={"node_id": occ_node.pk}), {"modal": "1"}
        )
        assert rob_modal.status_code == 200
        rob_html = rob_modal.content.decode("utf-8")
        assert "对方已采 银两（胜抢70%）" in rob_html
        for secret in ("87654", "3210", "rate_per_hour", '"entries"', '"remaining_pool"'):
            assert secret not in rob_html

        # 3) 占领者本人视角：顶部「我的资源点驻守」保留实时累计收益数量，但仍不泄露剩余矿池/时产具体数额
        client.force_login(u_owner)
        owner_list = client.get(reverse("gameplay:resource_nodes_list_api")).json()
        summary_occ = next(row for row in owner_list["summary"]["occupations"] if row["id"] == occ.pk)
        assert summary_occ["estimated_yield"][0]["key"] == "silver"
        assert summary_occ["estimated_yield"][0]["amount"] >= 3210
        assert summary_occ["node_remaining_pool"] == [{"kind": "resource", "key": "silver", "label": "银两"}]
        assert "base_hourly_yield" not in summary_occ

    def test_wild_resource_battle_report_view_renders_zero_loss_notice(self, client):
        user, manor = _make_user_and_manor("report_viewer")
        now = timezone.now()
        report = BattleReport.objects.create(
            manor=manor,
            opponent_name="1级浅溪银沙·初阶山野守卫",
            battle_type="wild_resource",
            winner="attacker",
            drops={},
            starts_at=now,
            completed_at=now,
        )
        client.force_login(user)
        resp = client.get(reverse("battle:report_detail", kwargs={"pk": report.pk}))
        assert resp.status_code == 200
        html = resp.content.decode("utf-8")
        assert "野外资源点争夺" in html
        assert "不产出经验果与装备回收" in html

    def test_settlement_mail_opens_detail_with_overflow_and_pvp_defender_report_perspective(self, client):
        u_def, defender = _make_user_and_manor("pvp_def_viewer", silver=990_000)
        u_atk, attacker = _make_user_and_manor("pvp_atk_viewer")
        defender.silver_capacity = 1_000_000
        defender.save(update_fields=["silver_capacity"])

        def_guest = _make_guest(defender, key="pd_g", name="守点将", level=30, force=200, hp=2000)
        atk_guest = _make_guest(attacker, key="pa_g", name="夺点将", level=95, force=6000, hp=90000)
        _make_troop(defender, "dao_ke", "刀客", 100)
        _make_troop(attacker, "dao_sheng", "刀圣", 200)

        now = timezone.localtime(timezone.now()).replace(hour=10, minute=0, second=0, microsecond=0)
        node = _make_pool_node(
            now=now,
            template_key="t3_rich_silver_mine",
            name="富银矿洞",
            tier=3,
            region="south",
            status=MapResourceNode.Status.OCCUPIED,
            initial_pool={"resources": {"silver": 180_000}, "items": {}},
            npc_cleared=True,
            expires_at=now - timedelta(minutes=10),
        )
        def_occ = ResourceNodeOccupation.objects.create(
            node=node,
            manor=defender,
            status=ResourceNodeOccupation.Status.OCCUPYING,
            guest_snapshots=build_full_hp_snapshots_for_occupation([def_guest]),
            initial_troops={"dao_ke": 100},
            travel_time=1800,
            started_at=now - timedelta(hours=3, minutes=30),
            arrive_at=now - timedelta(hours=3),
            occupied_at=now - timedelta(hours=3),
            last_settled_at=now - timedelta(hours=3),
            last_hermit_tick_at=now - timedelta(hours=3),
            max_hold_until=now + timedelta(hours=6),
            effective_multiplier_bp=10000,
        )
        def_occ.guests.set([def_guest])
        def_guest.status = GuestStatus.DEPLOYED
        def_guest.save(update_fields=["status"])
        PlayerTroop.objects.filter(manor=defender, troop_template__key="dao_ke").update(count=0)
        node.current_occupation = def_occ
        node.save(update_fields=["current_occupation"])

        atk_occ = deploy_to_resource_node(attacker, node.pk, [atk_guest.pk], {"dao_sheng": 200}, now=now)
        arrive_time = now + timedelta(seconds=1800)
        assert process_resource_node_arrival(atk_occ.pk, now=arrive_time) is True
        atk_occ.refresh_from_db()
        def_occ.refresh_from_db()
        report = atk_occ.battle_report
        assert report is not None

        client.force_login(u_atk)
        atk_resp = client.get(reverse("battle:report_detail", kwargs={"pk": report.pk}))
        assert atk_resp.status_code == 200
        assert "抢夺成功" in atk_resp.content.decode("utf-8")

        client.force_login(u_def)
        def_resp = client.get(reverse("battle:report_detail", kwargs={"pk": report.pk}))
        assert def_resp.status_code == 200
        def_html = def_resp.content.decode("utf-8")
        assert "资源点失守" in def_html
        assert "我方（防守方）" in def_html

        assert finalize_resource_node_return(def_occ.pk, now=arrive_time + timedelta(seconds=1800)) is True
        settle_mail = Message.objects.filter(manor=defender, title__startswith="资源点收益结算").first()
        assert settle_mail is not None
        assert settle_mail.battle_report_id is None
        assert settle_mail.attachments.get("resources", {}).get("silver", 0) > 0
        detail_resp = client.get(reverse("gameplay:view_message", kwargs={"pk": settle_mail.pk}))
        assert detail_resp.status_code == 200
        detail_html = detail_resp.content.decode("utf-8")
        assert "本次已自动入库收益" in detail_html
        assert "仓库空间不足" in detail_html

    def test_flee_on_past_expiry_node_preserves_dropped_loot_and_overdue_guards(self):
        _u1, holder = _make_user_and_manor("past_exp_holder")
        _u2, raider = _make_user_and_manor("past_exp_raider")
        h_guest = _make_guest(holder, key="peh_g", name="旧点守将", level=30, force=200, hp=2000)
        r_guest = _make_guest(raider, key="per_g", name="抢点猛将", level=95, force=6000, hp=90000)
        _make_troop(holder, "dao_ke", "刀客", 100)
        _make_troop(raider, "dao_sheng", "刀圣", 200)

        now = timezone.localtime(timezone.now()).replace(hour=10, minute=0, second=0, microsecond=0)
        node = _make_pool_node(
            now=now,
            status=MapResourceNode.Status.OCCUPIED,
            initial_pool={"resources": {"silver": 90_000}, "items": {}},
            npc_cleared=True,
            expires_at=now - timedelta(hours=1),
        )
        h_occ = ResourceNodeOccupation.objects.create(
            node=node,
            manor=holder,
            status=ResourceNodeOccupation.Status.OCCUPYING,
            guest_snapshots=build_full_hp_snapshots_for_occupation([h_guest]),
            initial_troops={"dao_ke": 100},
            travel_time=1800,
            started_at=now - timedelta(hours=2, minutes=30),
            arrive_at=now - timedelta(hours=2),
            occupied_at=now - timedelta(hours=2),
            last_settled_at=now - timedelta(hours=2),
            last_hermit_tick_at=now - timedelta(hours=2),
            max_hold_until=now + timedelta(hours=7),
            effective_multiplier_bp=10000,
        )
        h_occ.guests.set([h_guest])
        h_guest.status = GuestStatus.DEPLOYED
        h_guest.save(update_fields=["status"])
        PlayerTroop.objects.filter(manor=holder, troop_template__key="dao_ke").update(count=0)
        node.current_occupation = h_occ
        node.save(update_fields=["current_occupation"])

        # 无来袭时随时可主动提前召回（80% 保留），有敌袭时必须确认弃点逃离（掉 70%）
        r_occ = deploy_to_resource_node(raider, node.pk, [r_guest.pk], {"dao_sheng": 200}, now=now)
        summary_attacked = get_manor_resource_node_summary(holder, now=now)
        assert summary_attacked["occupations"][0]["can_recall"] is True
        assert summary_attacked["occupations"][0]["requires_flee_confirm"] is True

        recall_resource_node_occupation(holder, h_occ.pk, confirm_flee=True, now=now)
        node.refresh_from_db()
        assert node.status == MapResourceNode.Status.OPEN
        assert node.expires_at > now + timedelta(seconds=1800)
        dropped_silver = node.dropped_loot["resources"]["silver"]
        assert 13_999 <= dropped_silver <= 14_000

        arrive_time = now + timedelta(seconds=1800)
        assert process_resource_node_arrival(r_occ.pk, now=arrive_time) is True
        r_occ.refresh_from_db()
        assert r_occ.loot_yield["resources"]["silver"] == dropped_silver

        overdue_time = r_occ.max_hold_until + timedelta(seconds=10)
        overdue_summary = get_manor_resource_node_summary(raider, now=overdue_time)
        assert overdue_summary["occupations"][0]["can_recall"] is False
        _u3, late_manor = _make_user_and_manor("late_attacker")
        l_guest = _make_guest(late_manor, key="late_g", name="迟到将")
        with pytest.raises(GameError, match="正在结算驻守，暂无法出征"):
            deploy_to_resource_node(late_manor, node.pk, [l_guest.pk], {}, now=overdue_time)

    def test_expired_hermit_mail_shows_expired_badge_and_allows_deletion(self, client):
        user, manor = _make_user_and_manor("expired_hermit_viewer")
        hermit_tpl = _ensure_hermit_template("hero_jiang_ziya", "姜尚")
        expired_msg = Message.objects.create(
            manor=manor,
            kind=Message.Kind.REWARD,
            title="山野奇遇：隐士「姜尚」愿入庄相助",
            body="测试过期隐士邮件",
            attachments={
                "hermit_guest": {
                    "template_key": hermit_tpl.key,
                    "guest_name": hermit_tpl.name,
                    "rarity": "black",
                    "rarity_label": "隐士",
                    "expires_at": (timezone.now() - timedelta(hours=1)).isoformat(),
                }
            },
        )
        client.force_login(user)

        list_resp = client.get(reverse("gameplay:messages"))
        assert list_resp.status_code == 200
        list_html = list_resp.content.decode("utf-8")
        assert "已过期" in list_html
        assert reverse("gameplay:claim_attachment", kwargs={"pk": expired_msg.pk}) not in list_html

        detail_resp = client.get(reverse("gameplay:view_message", kwargs={"pk": expired_msg.pk}))
        assert detail_resp.status_code == 200
        assert "已过期失效" in detail_resp.content.decode("utf-8")

        del_resp = client.post(reverse("gameplay:delete_messages"), {"message_ids": [expired_msg.pk]})
        assert del_resp.status_code == 302
        assert not Message.objects.filter(pk=expired_msg.pk).exists()

    def test_midnight_rollover_hermit_tick_overnight_depletion_and_resolved_hermit_sorting(self):
        _u, manor = _make_user_and_manor("midnight_miner")
        guest = _make_guest(manor, key="mn_g", name="守夜将", level=80)
        _make_troop(manor, "dao_sheng", "刀圣", 200)

        day1_night = timezone.localtime(timezone.now()).replace(hour=23, minute=0, second=0, microsecond=0)
        day2_early = day1_night + timedelta(hours=1, minutes=15)  # 00:15 次日
        day2_done = day1_night + timedelta(hours=5)  # 04:00 次日（远早于 12 小时兜底 max_hold_until）

        # 昨日已用满 12 小时 + 3 次抢夺上限
        ManorResourceNodeState.objects.create(
            manor=manor,
            stat_date=timezone.localdate(day1_night),
            daily_occupied_seconds=43200,
            daily_robbery_count=3,
        )
        # 1.0x 满矿需 9 小时，2.5x 满速仅需 3.6 小时；因昨夜按 30% 估算，max_hold_until 被设在 12 小时后（11:00）
        node_hermit = _make_pool_node(
            now=day1_night,
            name="夜半隐士矿",
            tier=1,
            status=MapResourceNode.Status.OCCUPIED,
            initial_pool={"resources": {"silver": 90_000}, "items": {}},
            has_hermit=True,
            npc_cleared=True,
        )
        occ = ResourceNodeOccupation.objects.create(
            node=node_hermit,
            manor=manor,
            status=ResourceNodeOccupation.Status.OCCUPYING,
            guest_snapshots=build_full_hp_snapshots_for_occupation([guest]),
            initial_troops={"dao_sheng": 200},
            travel_time=1800,
            started_at=day1_night - timedelta(minutes=30),
            arrive_at=day1_night,
            occupied_at=day1_night,
            last_settled_at=day1_night,
            last_hermit_tick_at=day1_night,
            max_hold_until=day1_night + timedelta(hours=12),
            effective_multiplier_bp=25000,
        )
        occ.guests.set([guest])
        node_hermit.current_occupation = occ
        node_hermit.save(update_fields=["current_occupation"])

        # 1) 跨零点后首次执行 process_hermit_node_ticks 必须把重置后的日上限 0/0 一并落库！
        class AlwaysMissRng(random.Random):
            def random(self) -> float:
                return 0.9999

        assert process_hermit_node_ticks(manor=manor, now=day2_early, rng=AlwaysMissRng(1)) == 1
        state = ManorResourceNodeState.objects.get(manor=manor)
        assert state.stat_date == timezone.localdate(day2_early)
        assert state.daily_occupied_seconds == 0
        assert state.daily_robbery_count == 0

        # 2) 次日恢复 100% 采速后：昨日 [23:00, 00:00) 已按 30% 衰减采出 0.75h/9h，
        #    次日从 00:00 起采完余下 8.25h/2.5x = 3.3h（11880秒 -> 03:18）并在 03:48 归队，
        #    且次日日配额仅计入 11880 秒（绝不把昨日 1 小时误计入次日配额）！
        assert refresh_resource_node_activities(manor=manor, now=day2_done) >= 1
        node_hermit.refresh_from_db()
        occ.refresh_from_db()
        state.refresh_from_db()
        assert node_hermit.status == MapResourceNode.Status.DEPLETED
        expected_deplete_at = day1_night + timedelta(hours=1, seconds=11880)
        assert occ.last_settled_at is not None
        assert abs((occ.last_settled_at - expected_deplete_at).total_seconds()) <= 1
        assert 11880 <= state.daily_occupied_seconds <= 11881
        assert occ.status == ResourceNodeOccupation.Status.COMPLETED
        assert occ.end_reason == ResourceNodeOccupation.EndReason.NODE_DEPLETED

        # 3) 列表排序与遗留战利品展示：已结算隐士的 1 级点必须排在 5 级普通点之后，未结算隐士点排最前，无主点展示 dropped_loot。
        _u2, viewer = _make_user_and_manor("sort_viewer")
        n_resolved_t1 = _make_pool_node(
            now=day2_done,
            name="已结缘隐士低阶点",
            tier=1,
            initial_pool={"resources": {"silver": 10_000}, "items": {}},
            has_hermit=True,
        )
        n_resolved_t1.hermit_resolved = True
        n_resolved_t1.dropped_loot = {"resources": {"silver": 7777}, "items": {}}
        n_resolved_t1.save(update_fields=["hermit_resolved", "dropped_loot"])

        n_normal_t5 = _make_pool_node(
            now=day2_done,
            template_key="t5_xuantie_sanctum",
            name="五级秘境点",
            tier=5,
            initial_pool={"resources": {"silver": 360_000}, "items": {}},
            has_hermit=False,
        )
        n_active_hermit_t2 = _make_pool_node(
            now=day2_done,
            name="活跃隐士二级点",
            tier=2,
            initial_pool={"resources": {"silver": 50_000}, "items": {}},
            has_hermit=True,
        )

        listing = list_resource_nodes(viewer, now=day2_done)
        ordered_ids = [row["id"] for row in listing["results"]]
        assert ordered_ids.index(n_active_hermit_t2.pk) < ordered_ids.index(n_normal_t5.pk)
        assert ordered_ids.index(n_normal_t5.pk) < ordered_ids.index(n_resolved_t1.pk)
        resolved_row = next(row for row in listing["results"] if row["id"] == n_resolved_t1.pk)
        assert resolved_row["has_hermit"] is False
        assert resolved_row["dropped_loot"] == [{"kind": "resource", "key": "silver", "label": "银两"}]

    def test_audit_hardening_one_second_exploit_dropped_cap_peace_shield_and_ally_march(self):
        """终审回归：1秒防掏空稀缺道具、弃点拾取受每日3次掠夺上限约束、免战牌不影响抢点、新手保护抵达复检、同帮友军不误锁召回、过期隐士不反复计入一键领取失败。"""
        from guilds.models import Guild, GuildMember

        cfg = get_resource_node_config()
        now = timezone.now()

        # 1) C1：1秒采集不可前置掏空稀缺单件道具；采满100%后严格全额守恒
        rare_pool = {
            "resources": {"silver": 90_000},
            "items": {
                "xuan_tie_essence": 2,
                "gaolu": 1,
                "fire_stone": 1,
                "water_stone": 1,
            },
        }
        accrued_1s, rem_1s, units_1s, rem_state_1s, _g1, depleted_1s = settle_pool_extraction(
            initial_pool=rare_pool,
            remaining_pool=rare_pool,
            pool_units_total=POOL_PROGRESS_SCALE,
            pool_units_remaining=POOL_PROGRESS_SCALE,
            effective_multiplier_bp=10000,
            elapsed_real_seconds=1.0,
            time_scale_multiplier=1.0,
            daily_occupied_seconds_before=0,
            rules=cfg.rules,
            remainder_state={},
            accrued_yield={},
        )
        assert depleted_1s is False
        assert accrued_1s["items"] == {}
        assert rem_1s["items"] == rare_pool["items"]

        accrued_end, rem_end, units_end, _s2, _g2, depleted_end = settle_pool_extraction(
            initial_pool=rare_pool,
            remaining_pool=rem_1s,
            pool_units_total=POOL_PROGRESS_SCALE,
            pool_units_remaining=units_1s,
            effective_multiplier_bp=10000,
            elapsed_real_seconds=9 * 3600,
            time_scale_multiplier=1.0,
            daily_occupied_seconds_before=0,
            rules=cfg.rules,
            remainder_state=rem_state_1s,
            accrued_yield=accrued_1s,
        )
        assert depleted_end is True
        assert units_end == 0
        assert accrued_end == rare_pool
        assert rem_end == {"resources": {}, "items": {}}

        # 2) H1：每日掠夺上限满 3 次后，无法通过“小号弃点 -> 捡 dropped_loot”白嫖第 4 次
        _uc, capped_manor = _make_user_and_manor("dropped_cap_raider")
        g_cap = _make_guest(capped_manor, key="dc_g", name="上限测试将", level=80, force=8000, defense_stat=3000)
        _make_troop(capped_manor, "dao_sheng", "刀圣", 200)
        ManorResourceNodeState.objects.update_or_create(
            manor=capped_manor,
            defaults={"stat_date": timezone.localdate(now), "daily_robbery_count": 3},
        )
        open_dropped_node = _make_pool_node(
            now=now,
            name="遗留物资点",
            tier=1,
            initial_pool={"resources": {"silver": 60_000}, "items": {}},
        )
        open_dropped_node.dropped_loot = {"resources": {"silver": 25_000}, "items": {}}
        open_dropped_node.save(update_fields=["dropped_loot"])
        cap_occ = deploy_to_resource_node(capped_manor, open_dropped_node.pk, [g_cap.pk], {"dao_sheng": 200}, now=now)
        assert process_resource_node_arrival(cap_occ.pk, now=now + timedelta(seconds=1800)) is True
        cap_occ.refresh_from_db()
        open_dropped_node.refresh_from_db()
        assert cap_occ.status == ResourceNodeOccupation.Status.OCCUPYING
        assert not cap_occ.loot_yield or cap_occ.loot_yield == {"resources": {}, "items": {}}
        assert open_dropped_node.dropped_loot == {"resources": {"silver": 25_000}, "items": {}}

        # 3) H2：免战牌不影响高阶资源点占领与抢夺；新手保护期在行军途中点位被他人抢先占领时抵达免战折返
        _up, shielded_manor = _make_user_and_manor("shield_raider")
        shielded_manor.peace_shield_until = now + timedelta(hours=12)
        shielded_manor.save(update_fields=["peace_shield_until"])
        g_sh = _make_guest(shielded_manor, key="sh_g", name="免战抢点将", level=99, force=20000, defense_stat=6000)
        _make_troop(shielded_manor, "dao_sheng", "刀圣", 200)
        t5_node = _make_pool_node(
            now=now,
            template_key="t5_xuantie_sanctum",
            name="免战五级点",
            tier=5,
            initial_pool={"resources": {"silver": 360_000}, "items": {}},
        )
        sh_occ = deploy_to_resource_node(shielded_manor, t5_node.pk, [g_sh.pk], {"dao_sheng": 200}, now=now)
        assert sh_occ.status == ResourceNodeOccupation.Status.MARCHING

        _un, newbie_manor = _make_user_and_manor("newbie_enroute")
        newbie_manor.newbie_protection_until = now + timedelta(hours=24)
        newbie_manor.save(update_fields=["newbie_protection_until"])
        g_nb = _make_guest(newbie_manor, key="nb_g", name="新手将", level=20, force=500, defense_stat=200)
        t1_race = _make_pool_node(
            now=now,
            name="新手竞速点",
            tier=1,
            initial_pool={"resources": {"silver": 40_000}, "items": {}},
        )
        nb_occ = deploy_to_resource_node(newbie_manor, t1_race.pk, [g_nb.pk], {}, now=now)
        # 途中被非新手玩家先占领
        _uf, fast_manor = _make_user_and_manor("fast_holder")
        g_fast = _make_guest(fast_manor, key="fast_g", name="先行将", level=60, force=3000, defense_stat=1000)
        fast_occ = ResourceNodeOccupation.objects.create(
            node=t1_race,
            manor=fast_manor,
            status=ResourceNodeOccupation.Status.OCCUPYING,
            guest_snapshots=build_full_hp_snapshots_for_occupation([g_fast]),
            travel_time=1800,
            started_at=now,
            arrive_at=now + timedelta(minutes=5),
            occupied_at=now + timedelta(minutes=5),
            last_settled_at=now + timedelta(minutes=5),
            last_hermit_tick_at=now + timedelta(minutes=5),
            max_hold_until=now + timedelta(hours=6),
            effective_multiplier_bp=10000,
        )
        t1_race.status = MapResourceNode.Status.OCCUPIED
        t1_race.current_occupation = fast_occ
        t1_race.save(update_fields=["status", "current_occupation"])
        assert process_resource_node_arrival(nb_occ.pk, now=now + timedelta(seconds=1800)) is True
        nb_occ.refresh_from_db()
        assert nb_occ.status == ResourceNodeOccupation.Status.RETURNING
        assert nb_occ.battle_report_id is None

        # 4) M2：同帮友军行军不被计为敌军来袭，允许按无敌情 80% 正常召回
        u_g1, ally_holder = _make_user_and_manor("ally_holder")
        u_g2, ally_marcher = _make_user_and_manor("ally_marcher")
        ally_guild = Guild.objects.create(name="同帮友军测试帮", founder=u_g1, is_active=True)
        GuildMember.objects.create(guild=ally_guild, user=u_g1, position="leader", is_active=True)
        GuildMember.objects.create(guild=ally_guild, user=u_g2, position="member", is_active=True)
        g_ah = _make_guest(ally_holder, key="ah_g", name="守点帮友", level=50, force=2000)
        g_am = _make_guest(ally_marcher, key="am_g", name="行军帮友", level=50, force=2000)
        ally_node = _make_pool_node(
            now=now,
            name="友军测试点",
            tier=2,
            status=MapResourceNode.Status.OCCUPIED,
            initial_pool={"resources": {"silver": 90_000}, "items": {}},
        )
        ah_occ = ResourceNodeOccupation.objects.create(
            node=ally_node,
            manor=ally_holder,
            status=ResourceNodeOccupation.Status.OCCUPYING,
            guest_snapshots=build_full_hp_snapshots_for_occupation([g_ah]),
            travel_time=1800,
            started_at=now - timedelta(hours=1),
            arrive_at=now - timedelta(minutes=30),
            occupied_at=now - timedelta(minutes=30),
            last_settled_at=now - timedelta(minutes=30),
            last_hermit_tick_at=now - timedelta(minutes=30),
            max_hold_until=now + timedelta(hours=5),
            effective_multiplier_bp=10000,
        )
        ally_node.current_occupation = ah_occ
        ally_node.save(update_fields=["current_occupation"])
        ResourceNodeOccupation.objects.create(
            node=ally_node,
            manor=ally_marcher,
            status=ResourceNodeOccupation.Status.MARCHING,
            guest_snapshots=build_full_hp_snapshots_for_occupation([g_am]),
            travel_time=1800,
            started_at=now,
            arrive_at=now + timedelta(minutes=30),
            effective_multiplier_bp=10000,
        )
        summary_ally = get_manor_resource_node_summary(ally_holder, now=now)
        assert summary_ally["occupations"][0]["incoming_count"] == 0
        recalled_ally = recall_resource_node_occupation(ally_holder, ah_occ.pk, confirm_flee=False, now=now)
        assert recalled_ally.end_reason == ResourceNodeOccupation.EndReason.MANUAL_RECALL

        # 5) L2：已标记过期的纯隐士邮件在后续一键领取时不再反复累加 failed_count
        hermit_tpl = _ensure_hermit_template("hero_fan_li", "范蠡")
        exp_mail = Message.objects.create(
            manor=ally_holder,
            kind=Message.Kind.REWARD,
            title="已过期隐士邮件",
            body="测试",
            attachments={
                "hermit_guest": {
                    "template_key": hermit_tpl.key,
                    "guest_name": hermit_tpl.name,
                    "rarity": "black",
                    "rarity_label": "隐士",
                    "expires_at": (now - timedelta(hours=1)).isoformat(),
                }
            },
        )
        first_bulk = claim_all_message_attachments(ally_holder)
        assert first_bulk.failed_count == 1
        second_bulk = claim_all_message_attachments(ally_holder)
        assert second_bulk.failed_count == 0
        exp_mail.refresh_from_db()
        assert exp_mail.is_deletion_protected is False


class TestResourceNodeReinforcement:
    """野外资源点增援规则：仅占领中可增援、10点行动力、总门客受悠嘻宝塔上限约束、合流提速、方案1途中易主/撤离零损折返。"""

    def test_reinforcement_cap_merge_retreat_and_modal_api(self, client):
        user, manor = _make_user_and_manor("reinf_owner")
        assert manor.max_squad_size == 5  # 0 级悠嘻宝塔基础上限 5 人

        guests = [
            _make_guest(manor, key=f"rf_g{i}", name=f"增援将{i}", level=85, force=3500, defense_stat=1500, hp=40000)
            for i in range(6)
        ]
        _make_troop(manor, "dao_ke", "刀客", 600)

        now = timezone.localtime(timezone.now()).replace(hour=10, minute=0, second=0, microsecond=0)
        node = _make_pool_node(
            now=now,
            template_key="t1_silver_stream",
            name="浅溪银沙",
            tier=1,
            region="east",
            status=MapResourceNode.Status.OPEN,
            initial_pool={"resources": {"silver": 90_000}, "items": {}},
        )
        other_node = _make_pool_node(
            now=now,
            template_key="t2_iron_vein",
            name="赤铁矿脉",
            tier=2,
            region="west",
            status=MapResourceNode.Status.OPEN,
            initial_pool={"resources": {"silver": 90_000}, "items": {}},
        )

        # 1) 先遣队（2 将 + 100 护院）行军中，禁止提前增援
        ap_before_initial = manor.action_points
        main_occ = deploy_to_resource_node(manor, node.pk, [guests[0].pk, guests[1].pk], {"dao_ke": 100}, now=now)
        manor.refresh_from_db()
        assert manor.action_points == ap_before_initial - 10
        assert main_occ.is_reinforcement is False

        with pytest.raises(GameError, match="先遣部队尚在行军途中"):
            deploy_to_resource_node(manor, node.pk, [guests[2].pk], {}, now=now + timedelta(minutes=5))

        # 2) 先遣队抵达并占领
        t_occ = now + timedelta(seconds=main_occ.travel_time)
        assert process_resource_node_arrival(main_occ.pk, now=t_occ) is True
        main_occ.refresh_from_db()
        assert main_occ.status == ResourceNodeOccupation.Status.OCCUPYING
        old_mult_bp = main_occ.effective_multiplier_bp
        old_max_hold = main_occ.max_hold_until
        assert old_max_hold is not None

        # 列表 API、摘要与独立增援弹窗视图校验
        client.force_login(user)
        list_data = list_resource_nodes(manor, now=t_occ + timedelta(minutes=1))
        node_row = next(row for row in list_data["results"] if row["id"] == node.pk)
        assert node_row["is_reinforcement"] is True
        assert node_row["can_deploy"] is True
        assert node_row["action_label"] == "增援"
        assert node_row["remaining_squad_slots"] == 3
        assert node_row["owner"]["guest_count"] == 2
        assert node_row["owner"]["troop_count"] == 100
        assert list_data["summary"]["slot_used"] == 1
        assert list_data["summary"]["occupations"][0]["can_reinforce"] is True
        assert list_data["summary"]["occupations"][0]["remaining_squad_slots"] == 3

        # 其他玩家查看列表接口时，不得泄露占领者兵力与无主驻军兵力
        _u_spy, spy_manor = _make_user_and_manor("reinf_spy_viewer")
        spy_list = list_resource_nodes(spy_manor, now=t_occ + timedelta(minutes=1))
        spy_node_row = next(row for row in spy_list["results"] if row["id"] == node.pk)
        assert spy_node_row["owner"]["is_self"] is False
        assert "guest_count" not in spy_node_row["owner"]
        assert "troop_count" not in spy_node_row["owner"]
        assert "garrison_guest_count" not in spy_node_row
        assert "garrison_troop_total" not in spy_node_row

        modal_resp = client.get(reverse("gameplay:resource_node_deploy", kwargs={"node_id": node.pk}), {"modal": "1"})
        assert modal_resp.status_code == 200
        modal_html = modal_resp.content.decode("utf-8")
        assert "增援己方" in modal_html
        assert "出兵增援" in modal_html
        assert 'data-max-squad-size="3"' in modal_html

        # 3) 超出悠嘻宝塔上限（2 驻守 + 4 新派 = 6 > 5）必须被拦截
        with pytest.raises(GameError, match="当前最多还可增援 3 名门客"):
            deploy_to_resource_node(
                manor,
                node.pk,
                [guests[2].pk, guests[3].pk, guests[4].pk, guests[5].pk],
                {},
                now=t_occ + timedelta(minutes=10),
            )

        # 4) 派出第 1 波增援（2 将 + 200 护院），消耗同样 10 点行动力，且不给自己发敌袭警报
        t_reinf1 = t_occ + timedelta(minutes=10)
        Manor.objects.filter(pk=manor.pk).update(action_points=5, action_points_updated_at=t_reinf1)
        manor.refresh_from_db()
        with pytest.raises(GameError, match="增援资源点需要 10 点行动力"):
            deploy_to_resource_node(manor, node.pk, [guests[2].pk], {}, now=t_reinf1)

        Manor.objects.filter(pk=manor.pk).update(action_points=50, action_points_updated_at=t_reinf1)
        manor.refresh_from_db()
        alert_before = Message.objects.filter(manor=manor, title__contains="正遭敌军进犯").count()
        reinf1 = deploy_to_resource_node(
            manor,
            node.pk,
            [guests[2].pk, guests[3].pk],
            {"dao_ke": 200},
            now=t_reinf1,
        )
        manor.refresh_from_db()
        assert reinf1.is_reinforcement is True
        assert manor.action_points == 40
        assert Message.objects.filter(manor=manor, title__contains="正遭敌军进犯").count() == alert_before

        # 仍不可出征其他资源点，且第 2 波不能超过剩余 1 个宝塔编额（2 + 2 在途 = 4，仅剩 1）
        with pytest.raises(GameError, match="单次只能占领或前往 1 个资源点"):
            deploy_to_resource_node(manor, other_node.pk, [guests[4].pk], {}, now=t_reinf1 + timedelta(minutes=1))
        with pytest.raises(GameError, match="当前最多还可增援 1 名门客"):
            deploy_to_resource_node(
                manor,
                node.pk,
                [guests[4].pk, guests[5].pk],
                {},
                now=t_reinf1 + timedelta(minutes=1),
            )

        # 摘要中 slot_used 仍计为 1/1，且己方增援不被算入敌袭来袭
        mid_summary = get_manor_resource_node_summary(manor, now=t_reinf1 + timedelta(minutes=2))
        assert mid_summary["slot_used"] == 1
        occ_main_item = next(item for item in mid_summary["occupations"] if item["id"] == main_occ.pk)
        occ_reinf_item = next(item for item in mid_summary["occupations"] if item["id"] == reinf1.pk)
        assert occ_main_item["incoming_count"] == 0
        assert occ_main_item["in_flight_guest_count"] == 2
        assert occ_main_item["remaining_squad_slots"] == 1
        assert occ_reinf_item["status_display"] == "增援行军中"

        # 5) 派出第 2 波增援（1 将 + 100 护院）占满 5/5 宝塔上限
        t_reinf2 = t_reinf1 + timedelta(minutes=5)
        reinf2 = deploy_to_resource_node(manor, node.pk, [guests[4].pk], {"dao_ke": 100}, now=t_reinf2)
        assert reinf2.is_reinforcement is True
        full_list = list_resource_nodes(manor, now=t_reinf2 + timedelta(minutes=1))
        full_row = next(row for row in full_list["results"] if row["id"] == node.pk)
        assert full_row["can_deploy"] is False
        assert full_row["action_label"] == "已满编"
        with pytest.raises(GameError, match="已达悠嘻宝塔上限"):
            deploy_to_resource_node(manor, node.pk, [guests[5].pk], {}, now=t_reinf2 + timedelta(minutes=1))

        # 6) 主动中途撤退第 2 波增援：仅撤回第 2 波，主队不受影响且立即空出 1 编额
        t_retreat2 = t_reinf2 + timedelta(minutes=10)
        retreat_resource_node_march(manor, reinf2.pk, now=t_retreat2)
        reinf2.refresh_from_db()
        assert reinf2.status == ResourceNodeOccupation.Status.RETREATED
        assert finalize_resource_node_return(reinf2.pk, now=reinf2.return_at + timedelta(seconds=1)) is True
        guests[4].refresh_from_db()
        assert guests[4].status == GuestStatus.IDLE
        assert PlayerTroop.objects.get(manor=manor, troop_template__key="dao_ke").count == 300  # 600 - 100 - 200

        # 7) 第 1 波增援抵达合流：合并门客/快照/护院、提升效率、缩短预计采空时间、清空增援 M2M 并防二次退兵
        t_merge = t_reinf1 + timedelta(seconds=reinf1.travel_time)
        assert process_resource_node_arrival(reinf1.pk, now=t_merge) is True
        main_occ.refresh_from_db()
        reinf1.refresh_from_db()
        assert reinf1.status == ResourceNodeOccupation.Status.COMPLETED
        assert reinf1.end_reason == ResourceNodeOccupation.EndReason.REINFORCED
        assert reinf1.troops_released is True
        assert reinf1.guests.count() == 0

        assert main_occ.status == ResourceNodeOccupation.Status.OCCUPYING
        assert main_occ.guests.count() == 4
        assert len(main_occ.guest_snapshots) == 4
        assert main_occ.initial_troops == {"dao_ke": 300}
        assert main_occ.effective_multiplier_bp > old_mult_bp
        assert main_occ.max_hold_until is not None and main_occ.max_hold_until < old_max_hold
        assert Message.objects.filter(manor=manor, title__startswith="增援合流成功").exists()
        assert find_orphaned_deployed_guest_ids([g.pk for g in guests[:4]], grace_seconds=0) == []

        # 8) 主队采空归队：全部 4 名门客释放为 IDLE，全部 300 护院（100+200）归还至满额 600，绝无孤儿门客或双倍退兵
        t_deplete = main_occ.max_hold_until + timedelta(seconds=1)
        assert complete_resource_node_occupation(main_occ.pk, now=t_deplete) is True
        main_occ.refresh_from_db()
        assert finalize_resource_node_return(main_occ.pk, now=main_occ.return_at + timedelta(seconds=1)) is True
        for idx in range(4):
            guests[idx].refresh_from_db()
            assert guests[idx].status == GuestStatus.IDLE
        assert PlayerTroop.objects.get(manor=manor, troop_template__key="dao_ke").count == 600
        assert not manor.guests.filter(status=GuestStatus.DEPLOYED).exists()

    def test_reinforcement_aborts_safely_on_defeat_recall_or_enemy_takeover(self):
        # 场景 A：主队被敌军抢夺击败 -> 己方在途增援自动安全折返（方案 1：零战斗、零损失）
        _u1, holder = _make_user_and_manor("reinf_holder_a")
        _u2, raider = _make_user_and_manor("reinf_raider_a")
        h_main = _make_guest(holder, key="rha_m", name="弱守将", level=25, force=150, hp=1500)
        h_reinf = _make_guest(holder, key="rha_r", name="在途增援将", level=80, force=3000, hp=30000)
        r_atk = _make_guest(raider, key="rra_a", name="强攻将", level=95, force=7000, hp=95000)
        _make_troop(holder, "dao_ke", "刀客", 200)
        _make_troop(raider, "dao_sheng", "刀圣", 200)

        now = timezone.localtime(timezone.now()).replace(hour=10, minute=0, second=0, microsecond=0)
        node_a = _make_pool_node(
            now=now,
            name="易主测试矿",
            tier=2,
            status=MapResourceNode.Status.OCCUPIED,
            initial_pool={"resources": {"silver": 90_000}, "items": {}},
            npc_cleared=True,
        )
        main_a = ResourceNodeOccupation.objects.create(
            node=node_a,
            manor=holder,
            status=ResourceNodeOccupation.Status.OCCUPYING,
            guest_snapshots=build_full_hp_snapshots_for_occupation([h_main]),
            initial_troops={"dao_ke": 100},
            travel_time=1800,
            started_at=now - timedelta(hours=1),
            arrive_at=now - timedelta(minutes=30),
            occupied_at=now - timedelta(minutes=30),
            last_settled_at=now - timedelta(minutes=30),
            last_hermit_tick_at=now - timedelta(minutes=30),
            max_hold_until=now + timedelta(hours=6),
            effective_multiplier_bp=10000,
        )
        main_a.guests.set([h_main])
        h_main.status = GuestStatus.DEPLOYED
        h_main.save(update_fields=["status"])
        PlayerTroop.objects.filter(manor=holder, troop_template__key="dao_ke").update(count=100)
        node_a.current_occupation = main_a
        node_a.save(update_fields=["current_occupation"])

        raider_occ = deploy_to_resource_node(raider, node_a.pk, [r_atk.pk], {"dao_sheng": 200}, now=now)
        reinf_a = deploy_to_resource_node(
            holder, node_a.pk, [h_reinf.pk], {"dao_ke": 100}, now=now + timedelta(minutes=10)
        )
        assert reinf_a.is_reinforcement is True

        # 敌军于 now+30m 先到并击败主队，在途增援于同一事务内自动对称折返
        t_battle = now + timedelta(seconds=raider_occ.travel_time)
        assert process_resource_node_arrival(raider_occ.pk, now=t_battle) is True
        reinf_a.refresh_from_db()
        assert reinf_a.status == ResourceNodeOccupation.Status.RETREATED
        assert reinf_a.end_reason == ResourceNodeOccupation.EndReason.REINFORCEMENT_ABORTED
        assert reinf_a.battle_report_id is None
        assert finalize_resource_node_return(reinf_a.pk, now=reinf_a.return_at + timedelta(seconds=1)) is True
        h_reinf.refresh_from_db()
        assert h_reinf.status == GuestStatus.IDLE
        assert PlayerTroop.objects.get(manor=holder, troop_template__key="dao_ke").count == 100

        # 场景 B：主队主动提前召回 -> 在途增援自动折返，且归队零损
        _u3, holder_b = _make_user_and_manor("reinf_holder_b")
        hb_main = _make_guest(holder_b, key="rhb_m", name="召回主将", level=50)
        hb_reinf = _make_guest(holder_b, key="rhb_r", name="召回增援将", level=50)
        _make_troop(holder_b, "dao_ke", "刀客", 150)
        node_b = _make_pool_node(
            now=now,
            name="召回测试矿",
            tier=1,
            status=MapResourceNode.Status.OCCUPIED,
            initial_pool={"resources": {"silver": 90_000}, "items": {}},
            npc_cleared=True,
        )
        main_b = ResourceNodeOccupation.objects.create(
            node=node_b,
            manor=holder_b,
            status=ResourceNodeOccupation.Status.OCCUPYING,
            guest_snapshots=build_full_hp_snapshots_for_occupation([hb_main]),
            initial_troops={"dao_ke": 50},
            travel_time=1800,
            started_at=now - timedelta(hours=1),
            arrive_at=now - timedelta(minutes=30),
            occupied_at=now - timedelta(minutes=30),
            last_settled_at=now - timedelta(minutes=30),
            last_hermit_tick_at=now - timedelta(minutes=30),
            max_hold_until=now + timedelta(hours=6),
            effective_multiplier_bp=10000,
        )
        main_b.guests.set([hb_main])
        hb_main.status = GuestStatus.DEPLOYED
        hb_main.save(update_fields=["status"])
        PlayerTroop.objects.filter(manor=holder_b, troop_template__key="dao_ke").update(count=100)
        node_b.current_occupation = main_b
        node_b.save(update_fields=["current_occupation"])

        reinf_b = deploy_to_resource_node(holder_b, node_b.pk, [hb_reinf.pk], {"dao_ke": 80}, now=now)
        recall_resource_node_occupation(holder_b, main_b.pk, now=now + timedelta(minutes=5))
        reinf_b.refresh_from_db()
        assert reinf_b.status == ResourceNodeOccupation.Status.RETREATED
        assert reinf_b.end_reason == ResourceNodeOccupation.EndReason.REINFORCEMENT_ABORTED
        assert finalize_resource_node_return(reinf_b.pk, now=reinf_b.return_at + timedelta(seconds=1)) is True
        hb_reinf.refresh_from_db()
        assert hb_reinf.status == GuestStatus.IDLE
        assert PlayerTroop.objects.get(manor=holder_b, troop_template__key="dao_ke").count == 100

        # 场景 C：增援队直接抵达一个已易主他人的节点（Case R1 兜底）-> 不开战、安全返程、保留新占领者矿池进度
        _u4, holder_c = _make_user_and_manor("reinf_holder_c")
        hc_guest = _make_guest(holder_c, key="rhc_g", name="迟到增援将", level=70)
        reinf_c = ResourceNodeOccupation.objects.create(
            node=node_a,
            manor=holder_c,
            status=ResourceNodeOccupation.Status.MARCHING,
            is_reinforcement=True,
            guest_snapshots=build_full_hp_snapshots_for_occupation([hc_guest]),
            initial_troops={},
            travel_time=1800,
            started_at=t_battle,
            arrive_at=t_battle + timedelta(minutes=30),
            effective_multiplier_bp=10000,
        )
        reinf_c.guests.set([hc_guest])
        hc_guest.status = GuestStatus.DEPLOYED
        hc_guest.save(update_fields=["status"])

        assert process_resource_node_arrival(reinf_c.pk, now=t_battle + timedelta(minutes=30)) is True
        reinf_c.refresh_from_db()
        assert reinf_c.status == ResourceNodeOccupation.Status.RETURNING
        assert reinf_c.end_reason == ResourceNodeOccupation.EndReason.REINFORCEMENT_ABORTED
        assert reinf_c.battle_report_id is None
        raider_occ.refresh_from_db()
        assert raider_occ.status == ResourceNodeOccupation.Status.OCCUPYING
        assert raider_occ.last_settled_at == t_battle + timedelta(minutes=30)

        # 增援无收益折返归队邮件标题应明确为「增援部队归队」而非「资源点收益结算」
        assert finalize_resource_node_return(reinf_c.pk, now=reinf_c.return_at + timedelta(seconds=1)) is True
        reinf_mail = Message.objects.filter(manor=holder_c, title__startswith="增援部队归队").first()
        assert reinf_mail is not None
        assert "你的增援部队已从" in reinf_mail.body

    def test_empty_return_mail_behavior_scheme_a(self):
        # 1) 占领/抢夺失利空返：正常完成结算并归还门客/护院，不再额外补发收益结算或归队邮件
        _u1, loser = _make_user_and_manor("rn_battle_lost_empty")
        g_lost = _make_guest(loser, key="rn_bl_g", name="失利门客", level=50)
        _make_troop(loser, "dao_ke", "刀客", 0)
        now = timezone.now()
        node = _make_pool_node(
            now=now,
            name="险峻矿脉",
            tier=2,
            status=MapResourceNode.Status.OPEN,
            initial_pool={"resources": {"silver": 20_000}, "items": {}},
        )
        lost_occ = ResourceNodeOccupation.objects.create(
            node=node,
            manor=loser,
            status=ResourceNodeOccupation.Status.RETURNING,
            end_reason=ResourceNodeOccupation.EndReason.BATTLE_LOST,
            guest_snapshots=build_full_hp_snapshots_for_occupation([g_lost]),
            initial_troops={"dao_ke": 25},
            travel_time=600,
            started_at=now - timedelta(minutes=20),
            arrive_at=now - timedelta(minutes=10),
            return_at=now,
            effective_multiplier_bp=10000,
        )
        lost_occ.guests.set([g_lost])
        g_lost.status = GuestStatus.DEPLOYED
        g_lost.save(update_fields=["status"])

        assert finalize_resource_node_return(lost_occ.pk, now=now + timedelta(seconds=1)) is True
        lost_occ.refresh_from_db()
        g_lost.refresh_from_db()
        assert lost_occ.status == ResourceNodeOccupation.Status.COMPLETED
        assert lost_occ.troops_released is True
        assert g_lost.status == GuestStatus.IDLE
        assert PlayerTroop.objects.get(manor=loser, troop_template__key="dao_ke").count == 25
        assert Message.objects.filter(manor=loser).count() == 0

        # 2) 其他非增援空返（如半途撤退）：邮件标题改为「出征部队归队」，类型保持 SYSTEM
        _u2, retreater = _make_user_and_manor("rn_retreat_empty")
        g_ret = _make_guest(retreater, key="rn_ret_g", name="撤退门客", level=50)
        ret_occ = ResourceNodeOccupation.objects.create(
            node=node,
            manor=retreater,
            status=ResourceNodeOccupation.Status.RETURNING,
            end_reason=ResourceNodeOccupation.EndReason.RETREATED_ENROUTE,
            guest_snapshots=build_full_hp_snapshots_for_occupation([g_ret]),
            initial_troops={},
            travel_time=600,
            started_at=now - timedelta(minutes=10),
            arrive_at=now,
            return_at=now,
            effective_multiplier_bp=10000,
        )
        ret_occ.guests.set([g_ret])
        g_ret.status = GuestStatus.DEPLOYED
        g_ret.save(update_fields=["status"])

        assert finalize_resource_node_return(ret_occ.pk, now=now + timedelta(seconds=1)) is True
        ret_mail = Message.objects.filter(manor=retreater).first()
        assert ret_mail is not None
        assert ret_mail.kind == Message.Kind.SYSTEM
        assert ret_mail.title == f"出征部队归队：{node.tier}级「{node.name}」"
        assert "你的部队已从" in ret_mail.body

        # 3) 若 BATTLE_LOST 存在损失记录（非空返），仍保留「资源点收益结算」邮件避免吞掉明细
        _u3, loss_manor = _make_user_and_manor("rn_battle_lost_with_loss")
        g_loss = _make_guest(loss_manor, key="rn_bll_g", name="损益门客", level=50)
        loss_occ = ResourceNodeOccupation.objects.create(
            node=node,
            manor=loss_manor,
            status=ResourceNodeOccupation.Status.RETURNING,
            end_reason=ResourceNodeOccupation.EndReason.BATTLE_LOST,
            lost_to_robbery={"resources": {"silver": 100}, "items": {}},
            guest_snapshots=build_full_hp_snapshots_for_occupation([g_loss]),
            initial_troops={},
            travel_time=600,
            started_at=now - timedelta(minutes=20),
            arrive_at=now - timedelta(minutes=10),
            return_at=now,
            effective_multiplier_bp=10000,
        )
        loss_occ.guests.set([g_loss])
        assert finalize_resource_node_return(loss_occ.pk, now=now + timedelta(seconds=1)) is True
        loss_mail = Message.objects.filter(manor=loss_manor).first()
        assert loss_mail is not None
        assert loss_mail.title == f"资源点收益结算：{node.tier}级「{node.name}」"

    def test_reinforcement_summary_sync_alert_scoping_and_overnight_depletion_guard(self, client):
        # 1) 摘要实时矿池投影同步、敌袭警报仅挂载到主队 OCCUPYING 卡、以及 map.html SSR 顶部卡展示校验
        u_owner, owner = _make_user_and_manor("sync_owner")
        _u_enemy, enemy = _make_user_and_manor("sync_enemy")
        g_main = _make_guest(owner, key="sync_m", name="同步主将", level=60)
        g_reinf = _make_guest(owner, key="sync_r", name="同步增援", level=60)
        g_enemy = _make_guest(enemy, key="sync_e", name="来袭敌将", level=60)
        _make_troop(owner, "dao_ke", "刀客", 200)

        now = timezone.now() - timedelta(minutes=10)
        node = _make_pool_node(
            now=now,
            name="同步矿点",
            tier=2,
            status=MapResourceNode.Status.OCCUPIED,
            initial_pool={"resources": {"silver": 90_000}, "items": {}},
            npc_cleared=True,
        )
        main_occ = ResourceNodeOccupation.objects.create(
            node=node,
            manor=owner,
            status=ResourceNodeOccupation.Status.OCCUPYING,
            guest_snapshots=build_full_hp_snapshots_for_occupation([g_main]),
            initial_troops={"dao_ke": 100},
            travel_time=1800,
            started_at=now - timedelta(hours=3, minutes=30),
            arrive_at=now - timedelta(hours=3),
            occupied_at=now - timedelta(hours=3),
            last_settled_at=now - timedelta(hours=3),
            last_hermit_tick_at=now - timedelta(hours=3),
            max_hold_until=now + timedelta(hours=6),
            effective_multiplier_bp=10000,
        )
        main_occ.guests.set([g_main])
        g_main.status = GuestStatus.DEPLOYED
        g_main.save(update_fields=["status"])
        PlayerTroop.objects.filter(manor=owner, troop_template__key="dao_ke").update(count=100)
        node.current_occupation = main_occ
        node.save(update_fields=["current_occupation"])

        reinf_occ = deploy_to_resource_node(owner, node.pk, [g_reinf.pk], {"dao_ke": 50}, now=now)
        deploy_to_resource_node(enemy, node.pk, [g_enemy.pk], {}, now=now)

        summary = get_manor_resource_node_summary(owner, now=now + timedelta(minutes=5))
        main_row = next(r for r in summary["occupations"] if r["id"] == main_occ.pk)
        reinf_row = next(r for r in summary["occupations"] if r["id"] == reinf_occ.pk)
        assert main_row["node_remaining_percent"] < 80.0
        assert reinf_row["node_remaining_percent"] == main_row["node_remaining_percent"]
        assert main_row["incoming_count"] == 1
        assert main_row["in_flight_guest_count"] == 1
        assert reinf_row["incoming_count"] == 0
        assert reinf_row["is_reinforcement"] is True
        assert reinf_row["status_display"] == "增援行军中"

        client.force_login(u_owner)
        map_html = client.get(reverse("gameplay:map")).content.decode("utf-8")
        assert "当前战况" not in map_html
        assert "data-active-battle-section" not in map_html

        # 2) 跨零点恢复全速后矿池已在内存态实时采空（但 max_hold_until 尚未到）-> 禁止增援并退回不扣行动力
        _u_ov, ov_manor = _make_user_and_manor("ov_reinf_owner")
        ov_g1 = _make_guest(ov_manor, key="ovr_g1", name="跨夜主将", level=80)
        ov_g2 = _make_guest(ov_manor, key="ovr_g2", name="跨夜增援", level=80)
        day1_night = timezone.localtime(timezone.now()).replace(hour=23, minute=0, second=0, microsecond=0)
        day2_done = day1_night + timedelta(hours=5)  # 04:00 次日：9h 矿池按 2.5x 在次日早已采空
        ManorResourceNodeState.objects.create(
            manor=ov_manor,
            stat_date=timezone.localdate(day1_night),
            daily_occupied_seconds=43200,
            daily_robbery_count=0,
        )
        ov_node = _make_pool_node(
            now=day1_night,
            name="跨夜采空矿",
            tier=3,
            status=MapResourceNode.Status.OCCUPIED,
            initial_pool={"resources": {"silver": 90_000}, "items": {}},
            npc_cleared=True,
        )
        ov_occ = ResourceNodeOccupation.objects.create(
            node=ov_node,
            manor=ov_manor,
            status=ResourceNodeOccupation.Status.OCCUPYING,
            guest_snapshots=build_full_hp_snapshots_for_occupation([ov_g1]),
            initial_troops={},
            travel_time=1800,
            started_at=day1_night - timedelta(minutes=30),
            arrive_at=day1_night,
            occupied_at=day1_night,
            last_settled_at=day1_night,
            last_hermit_tick_at=day1_night,
            max_hold_until=day1_night + timedelta(hours=12),
            effective_multiplier_bp=25000,
        )
        ov_occ.guests.set([ov_g1])
        ov_g1.status = GuestStatus.DEPLOYED
        ov_g1.save(update_fields=["status"])
        ov_node.current_occupation = ov_occ
        ov_node.save(update_fields=["current_occupation"])

        Manor.objects.filter(pk=ov_manor.pk).update(action_points=60, action_points_updated_at=day2_done)
        ov_manor.refresh_from_db()
        with pytest.raises(GameError, match="该资源点已采空"):
            deploy_to_resource_node(ov_manor, ov_node.pk, [ov_g2.pk], {}, now=day2_done)
        ov_manor.refresh_from_db()
        assert ov_manor.action_points == 60

        # 读路径跨零点两段投影：在 00:30（前日1h按30%效率 + 今日0.5h按100%效率，总有效 0.8h * 2.5x = 2.0h/9h）准确匹配
        day2_mid = day1_night + timedelta(hours=1, minutes=30)
        mid_list = list_resource_nodes(ov_manor, now=day2_mid)
        ov_row = next(row for row in mid_list["results"] if row["id"] == ov_node.pk)
        # 2.0 / 9.0 = 22.22% 已采 => 剩余约 77.8%（若错把前日1h也按全速算则是 3.75/9 => 58.3%）
        assert 76.0 <= ov_row["remaining_percent"] <= 79.0

        # 3) 昨夜 23:40 到期、次日 00:05 延迟触发收口时：同日段仍须沿用前日 12h 降速配额（30%）且不污染次日配额
        _u_late, late_manor = _make_user_and_manor("late_rollover_owner")
        lg = _make_guest(late_manor, key="lro_g", name="延迟结算将", level=60)
        day1_22 = timezone.localtime(timezone.now()).replace(hour=22, minute=0, second=0, microsecond=0)
        day1_23 = day1_22 + timedelta(hours=1)
        day2_0005 = day1_22 + timedelta(hours=2, minutes=5)
        ManorResourceNodeState.objects.create(
            manor=late_manor,
            stat_date=timezone.localdate(day1_22),
            daily_occupied_seconds=43200,
            daily_robbery_count=0,
        )
        late_node = _make_pool_node(
            now=day1_22,
            name="昨夜到期矿",
            tier=1,
            status=MapResourceNode.Status.OCCUPIED,
            initial_pool={"resources": {"silver": 90_000}, "items": {}},
            npc_cleared=True,
        )
        late_occ = ResourceNodeOccupation.objects.create(
            node=late_node,
            manor=late_manor,
            status=ResourceNodeOccupation.Status.OCCUPYING,
            guest_snapshots=build_full_hp_snapshots_for_occupation([lg]),
            initial_troops={},
            travel_time=1800,
            started_at=day1_22 - timedelta(minutes=30),
            arrive_at=day1_22,
            occupied_at=day1_22,
            last_settled_at=day1_22,
            last_hermit_tick_at=day1_22,
            max_hold_until=day1_23,
            effective_multiplier_bp=10000,
        )
        late_occ.guests.set([lg])
        lg.status = GuestStatus.DEPLOYED
        lg.save(update_fields=["status"])
        late_node.current_occupation = late_occ
        late_node.save(update_fields=["current_occupation"])

        assert complete_resource_node_occupation(late_occ.pk, now=day2_0005) is True
        late_occ.refresh_from_db()
        # 1h @ 1.0x @ 30% 前日超额效率 = 0.3h / 9h * 90000 = 3000 银（若误用次日0配额会给出 10000 银）
        assert 2900 <= late_occ.accrued_yield["resources"]["silver"] <= 3100
        late_state = ManorResourceNodeState.objects.get(manor=late_manor)
        assert late_state.stat_date == timezone.localdate(day2_0005)
        assert late_state.daily_occupied_seconds == 0


class TestResourceNodeAuditRegressions:
    def test_return_troops_respects_manor_capacity_and_overflows_to_troop_bank(self):
        from gameplay.models import TroopBankStorage

        _u, manor = _make_user_and_manor("rn_troop_cap")
        guest = _make_guest(manor, key="rn_tc_g", name="满编将", level=80)
        player_troop = _make_troop(manor, "dao_ke", "刀客", 8000)
        troop_tpl = player_troop.troop_template

        now = timezone.now()
        node = _make_pool_node(
            now=now,
            name="兵力溢出矿",
            status=MapResourceNode.Status.OPEN,
            initial_pool={"resources": {"silver": 90_000}, "items": {}},
        )
        occ = deploy_to_resource_node(manor, node.pk, [guest.pk], {"dao_ke": 100}, now=now)
        # 派兵后庄园剩余 7900；模拟期间新募兵把庄园填到 7950
        PlayerTroop.objects.filter(pk=player_troop.pk).update(count=7950)
        retreat_resource_node_march(manor, occ.pk, now=now + timedelta(seconds=10))
        occ.refresh_from_db()
        assert finalize_resource_node_return(occ.pk, now=occ.return_at + timedelta(seconds=1)) is True

        manor_troop = PlayerTroop.objects.get(manor=manor, troop_template=troop_tpl)
        bank_troop = TroopBankStorage.objects.get(manor=manor, troop_template=troop_tpl)
        assert manor_troop.count == 8000
        assert bank_troop.count == 50

    def test_cross_midnight_overdue_completion_truncates_at_live_deplete_time(self):
        _u, manor = _make_user_and_manor("rn_midnight_trunc")
        guest = _make_guest(manor, key="rn_mt_g", name="截断将", level=80)
        day1_23 = timezone.localtime(timezone.now()).replace(hour=23, minute=0, second=0, microsecond=0)
        day2_noon = day1_23 + timedelta(hours=13)  # 12:00 次日，已超过 11:00 的 max_hold_until
        ManorResourceNodeState.objects.create(
            manor=manor,
            stat_date=timezone.localdate(day1_23),
            daily_occupied_seconds=43200,
            daily_robbery_count=0,
        )
        node = _make_pool_node(
            now=day1_23,
            name="跨夜截断矿",
            tier=3,
            status=MapResourceNode.Status.OCCUPIED,
            initial_pool={"resources": {"silver": 90_000}, "items": {}},
            npc_cleared=True,
        )
        occ = ResourceNodeOccupation.objects.create(
            node=node,
            manor=manor,
            status=ResourceNodeOccupation.Status.OCCUPYING,
            guest_snapshots=build_full_hp_snapshots_for_occupation([guest]),
            initial_troops={},
            travel_time=1800,
            started_at=day1_23 - timedelta(minutes=30),
            arrive_at=day1_23,
            occupied_at=day1_23,
            last_settled_at=day1_23,
            last_hermit_tick_at=day1_23,
            max_hold_until=day1_23 + timedelta(hours=12),
            effective_multiplier_bp=25000,
        )
        occ.guests.set([guest])
        guest.status = GuestStatus.DEPLOYED
        guest.save(update_fields=["status"])
        node.current_occupation = occ
        node.save(update_fields=["current_occupation"])

        assert complete_resource_node_occupation(occ.pk, now=day2_noon) is True
        state = ManorResourceNodeState.objects.get(manor=manor)
        # 23:00-24:00 消耗 0.3*2.5=0.75h 矿池，剩余 8.25h 在次日按 2.5x 只需 3.3h（约 11880s）即采空，远小于 11h（39600s）
        assert state.stat_date == timezone.localdate(day2_noon)
        assert 11500 <= state.daily_occupied_seconds <= 12500

    def test_world_unique_release_reconciles_active_resource_node_occupation(self):
        from guests.models import WorldUniqueGuest
        from guests.services.world_unique import WORLD_UNIQUE_LUBU_TEMPLATE_KEY, _release_world_unique_guest

        _u, manor = _make_user_and_manor("rn_wu_owner")
        lubu_tpl, _ = GuestTemplate.objects.update_or_create(
            key=WORLD_UNIQUE_LUBU_TEMPLATE_KEY,
            defaults={
                "name": "吕布",
                "rarity": GuestRarity.BLACK,
                "archetype": "military",
                "base_attack": 200,
                "base_intellect": 80,
                "base_defense": 150,
                "base_agility": 160,
                "base_luck": 100,
                "base_hp": 3000,
            },
        )
        lubu = Guest.objects.create(
            manor=manor,
            template=lubu_tpl,
            status=GuestStatus.DEPLOYED,
            level=80,
            force=2000,
            intellect=800,
            defense_stat=1500,
            agility=1500,
            luck=500,
            current_hp=30000,
        )
        WorldUniqueGuest.objects.update_or_create(
            template=lubu_tpl,
            defaults={
                "status": WorldUniqueGuest.Status.SERVING,
                "owner_manor": manor,
                "owner_guest": lubu,
                "owner_prisoner": None,
            },
        )
        now = timezone.now()
        node = _make_pool_node(
            now=now,
            name="吕布守点矿",
            status=MapResourceNode.Status.OCCUPIED,
            initial_pool={"resources": {"silver": 90_000}, "items": {}},
            npc_cleared=True,
        )
        occ = ResourceNodeOccupation.objects.create(
            node=node,
            manor=manor,
            status=ResourceNodeOccupation.Status.OCCUPYING,
            guest_snapshots=build_full_hp_snapshots_for_occupation([lubu]),
            initial_troops={},
            travel_time=1800,
            started_at=now - timedelta(hours=1),
            arrive_at=now - timedelta(minutes=30),
            occupied_at=now - timedelta(minutes=30),
            last_settled_at=now - timedelta(minutes=30),
            last_hermit_tick_at=now - timedelta(minutes=30),
            max_hold_until=now + timedelta(hours=8),
            effective_multiplier_bp=10000,
        )
        occ.guests.set([lubu])
        node.current_occupation = occ
        node.save(update_fields=["current_occupation"])

        released = _release_world_unique_guest(
            manor,
            guest_id=lubu.pk,
            template_key=WORLD_UNIQUE_LUBU_TEMPLATE_KEY,
            source="inactivity",
        )
        assert released is not None
        occ.refresh_from_db()
        assert occ.guests.count() == 0
        assert occ.guest_snapshots == []
        assert occ.max_hold_until <= timezone.now()
        # 触发 on_commit 后的收口结算（django_db 外层事务内手动执行等价收口）
        assert complete_resource_node_occupation(occ.pk, now=timezone.now()) is True
        occ.refresh_from_db()
        node.refresh_from_db()
        assert occ.status == ResourceNodeOccupation.Status.RETURNING
        assert node.status == MapResourceNode.Status.OPEN
        assert node.current_occupation_id is None

    def test_refresh_resource_node_activities_isolates_poison_pill_record(self, monkeypatch):
        from gameplay.services.resource_nodes import commands as rn_commands

        _u1, m1 = _make_user_and_manor("rn_pp_1")
        _u2, m2 = _make_user_and_manor("rn_pp_2")
        g1 = _make_guest(m1, key="rn_pp_g1", name="毒丸将1")
        g2 = _make_guest(m2, key="rn_pp_g2", name="正常将2")
        now = timezone.now()

        n1 = _make_pool_node(
            now=now,
            name="毒丸矿1",
            status=MapResourceNode.Status.OCCUPIED,
            initial_pool={"resources": {"silver": 90_000}, "items": {}},
            npc_cleared=True,
        )
        n2 = _make_pool_node(
            now=now,
            name="正常矿2",
            status=MapResourceNode.Status.OCCUPIED,
            initial_pool={"resources": {"silver": 90_000}, "items": {}},
            npc_cleared=True,
        )
        occ1 = ResourceNodeOccupation.objects.create(
            node=n1,
            manor=m1,
            status=ResourceNodeOccupation.Status.OCCUPYING,
            guest_snapshots=build_full_hp_snapshots_for_occupation([g1]),
            initial_troops={},
            travel_time=1800,
            started_at=now - timedelta(hours=10),
            arrive_at=now - timedelta(hours=9, minutes=30),
            occupied_at=now - timedelta(hours=9, minutes=30),
            last_settled_at=now - timedelta(hours=9, minutes=30),
            last_hermit_tick_at=now - timedelta(hours=9, minutes=30),
            max_hold_until=now - timedelta(minutes=5),
            effective_multiplier_bp=10000,
        )
        occ1.guests.set([g1])
        n1.current_occupation = occ1
        n1.save(update_fields=["current_occupation"])

        occ2 = ResourceNodeOccupation.objects.create(
            node=n2,
            manor=m2,
            status=ResourceNodeOccupation.Status.OCCUPYING,
            guest_snapshots=build_full_hp_snapshots_for_occupation([g2]),
            initial_troops={},
            travel_time=1800,
            started_at=now - timedelta(hours=10),
            arrive_at=now - timedelta(hours=9, minutes=30),
            occupied_at=now - timedelta(hours=9, minutes=30),
            last_settled_at=now - timedelta(hours=9, minutes=30),
            last_hermit_tick_at=now - timedelta(hours=9, minutes=30),
            max_hold_until=now - timedelta(minutes=5),
            effective_multiplier_bp=10000,
        )
        occ2.guests.set([g2])
        n2.current_occupation = occ2
        n2.save(update_fields=["current_occupation"])

        orig_complete = rn_commands.complete_resource_node_occupation

        def _flaky_complete(occ_id, **kwargs):
            if occ_id == occ1.pk:
                raise RuntimeError("boom poison pill")
            return orig_complete(occ_id, **kwargs)

        monkeypatch.setattr(rn_commands, "complete_resource_node_occupation", _flaky_complete)
        processed = refresh_resource_node_activities(now=now)
        assert processed >= 1
        occ2.refresh_from_db()
        assert occ2.status in (ResourceNodeOccupation.Status.RETURNING, ResourceNodeOccupation.Status.COMPLETED)

    def test_expired_hermit_mail_cleanup_and_mixed_attachment_claim(self):
        from gameplay.services.utils.messages import delete_expired_messages

        _u, manor = _make_user_and_manor("rn_hermit_mixed", silver=10_000)
        hermit_tpl = _ensure_hermit_template("hero_jiang_ziya", "姜尚")
        now = timezone.now()

        only_expired = Message.objects.create(
            manor=manor,
            kind=Message.Kind.REWARD,
            title="过期隐士邮件",
            body="已过期",
            attachments={
                "hermit_guest": {
                    "template_key": hermit_tpl.key,
                    "guest_name": hermit_tpl.name,
                    "expires_at": (now - timedelta(hours=2)).isoformat(),
                }
            },
        )
        Message.objects.filter(pk=only_expired.pk).update(created_at=now - timedelta(days=30))
        delete_expired_messages(now - timedelta(days=7))
        assert not Message.objects.filter(pk=only_expired.pk).exists()

        mixed_msg = Message.objects.create(
            manor=manor,
            kind=Message.Kind.REWARD,
            title="混合附件邮件",
            body="测试",
            attachments={
                "resources": {"silver": 1234},
                "hermit_guest": {
                    "template_key": hermit_tpl.key,
                    "guest_name": hermit_tpl.name,
                    "expires_at": (now - timedelta(minutes=5)).isoformat(),
                },
            },
        )
        claimed = claim_message_attachments(mixed_msg)
        assert claimed["silver"] == 1234
        mixed_msg.refresh_from_db()
        assert mixed_msg.is_claimed is True
        manor.refresh_from_db()
        assert manor.silver == 11_234

    def test_recall_api_strict_confirm_flee_boolean_and_reload_runtime_configs(self, client):
        from gameplay.services.runtime_configs import reload_runtime_configs

        u_holder, holder = _make_user_and_manor("rn_flee_bool_h")
        _u_atk, attacker = _make_user_and_manor("rn_flee_bool_a")
        gh = _make_guest(holder, key="rfb_h", name="守将")
        ga = _make_guest(attacker, key="rfb_a", name="攻将")
        now = timezone.now()
        node = _make_pool_node(
            now=now,
            name="逃离确认矿",
            status=MapResourceNode.Status.OCCUPIED,
            initial_pool={"resources": {"silver": 90_000}, "items": {}},
            npc_cleared=True,
        )
        occ = ResourceNodeOccupation.objects.create(
            node=node,
            manor=holder,
            status=ResourceNodeOccupation.Status.OCCUPYING,
            guest_snapshots=build_full_hp_snapshots_for_occupation([gh]),
            initial_troops={},
            travel_time=1800,
            started_at=now - timedelta(hours=1),
            arrive_at=now - timedelta(minutes=30),
            occupied_at=now - timedelta(minutes=30),
            last_settled_at=now - timedelta(minutes=30),
            last_hermit_tick_at=now - timedelta(minutes=30),
            max_hold_until=now + timedelta(hours=8),
            effective_multiplier_bp=10000,
        )
        occ.guests.set([gh])
        node.current_occupation = occ
        node.save(update_fields=["current_occupation"])
        deploy_to_resource_node(attacker, node.pk, [ga.pk], {}, now=now)

        client.force_login(u_holder)
        resp = client.post(
            reverse("gameplay:recall_resource_node_api", kwargs={"occupation_id": occ.pk}),
            data=json.dumps({"confirm_flee": "false"}),
            content_type="application/json",
        )
        assert resp.status_code == 400
        payload = resp.json()
        assert payload["success"] is False
        assert "敌" in payload["error"] or "来袭" in payload["error"] or "弃点" in payload["error"]
        occ.refresh_from_db()
        assert occ.status == ResourceNodeOccupation.Status.OCCUPYING

        summary = reload_runtime_configs()
        assert summary["map_resource_node_templates"] > 0

    def test_open_node_expiring_before_arrival_blocks_deploy_and_protection_window_returns_safely(self):
        _u1, m1 = _make_user_and_manor("rn_exp_arr_1")
        _u2, m2 = _make_user_and_manor("rn_exp_arr_2")
        g1 = _make_guest(m1, key="rea_g1", name="先遣将")
        g2 = _make_guest(m2, key="rea_g2", name="护盾后至将")
        now = timezone.now()

        expiring_node = _make_pool_node(
            now=now,
            name="临期无主矿",
            status=MapResourceNode.Status.OPEN,
            initial_pool={"resources": {"silver": 90_000}, "items": {}},
            expires_at=now + timedelta(seconds=60),
        )
        with pytest.raises(GameError, match="即将过期"):
            deploy_to_resource_node(m1, expiring_node.pk, [g1.pk], {}, now=now)

        # 受保护矿点到达时直接安全折返不触发战斗
        prot_node = _make_pool_node(
            now=now,
            name="保护期矿",
            status=MapResourceNode.Status.OCCUPIED,
            initial_pool={"resources": {"silver": 90_000}, "items": {}},
            npc_cleared=True,
        )
        holder_occ = ResourceNodeOccupation.objects.create(
            node=prot_node,
            manor=m1,
            status=ResourceNodeOccupation.Status.OCCUPYING,
            guest_snapshots=build_full_hp_snapshots_for_occupation([g1]),
            initial_troops={},
            travel_time=1800,
            started_at=now - timedelta(hours=1),
            arrive_at=now - timedelta(minutes=30),
            occupied_at=now - timedelta(minutes=30),
            last_settled_at=now - timedelta(minutes=30),
            last_hermit_tick_at=now - timedelta(minutes=30),
            max_hold_until=now + timedelta(hours=8),
            effective_multiplier_bp=10000,
        )
        holder_occ.guests.set([g1])
        prot_node.current_occupation = holder_occ
        prot_node.protection_until = None
        prot_node.save(update_fields=["current_occupation", "protection_until"])

        atk_occ = deploy_to_resource_node(m2, prot_node.pk, [g2.pk], {}, now=now)
        arrive_time = atk_occ.arrive_at
        MapResourceNode.objects.filter(pk=prot_node.pk).update(protection_until=arrive_time + timedelta(minutes=10))
        assert process_resource_node_arrival(atk_occ.pk, now=arrive_time) is True
        atk_occ.refresh_from_db()
        assert atk_occ.status == ResourceNodeOccupation.Status.RETURNING
        assert atk_occ.battle_report_id is None
        assert atk_occ.end_reason == ResourceNodeOccupation.EndReason.NODE_UNAVAILABLE

    def test_defender_refresh_advances_overdue_incoming_enemy_march(self):
        """守方页面倒计时归零触发 refresh_resource_node_activities(manor=holder) 时，必须同时推进指向其点位的到期敌军来袭。"""
        _uh, holder = _make_user_and_manor("rn_def_ref_h")
        _ua, attacker = _make_user_and_manor("rn_def_ref_a")
        gh = _make_guest(holder, key="drh_g1", name="守点大将", force=400, defense_stat=200, agility=100)
        ga = _make_guest(attacker, key="dra_g1", name="袭矿劲敌", force=2000, defense_stat=1000, agility=500)
        now = timezone.now()

        node = _make_pool_node(
            now=now,
            name="守方刷新测试矿",
            status=MapResourceNode.Status.OCCUPIED,
            initial_pool={"resources": {"silver": 90_000}, "items": {}},
            npc_cleared=True,
        )
        holder_occ = ResourceNodeOccupation.objects.create(
            node=node,
            manor=holder,
            status=ResourceNodeOccupation.Status.OCCUPYING,
            guest_snapshots=build_full_hp_snapshots_for_occupation([gh]),
            initial_troops={},
            travel_time=1800,
            started_at=now - timedelta(hours=1),
            arrive_at=now - timedelta(minutes=30),
            occupied_at=now - timedelta(minutes=30),
            last_settled_at=now - timedelta(minutes=30),
            last_hermit_tick_at=now - timedelta(minutes=30),
            max_hold_until=now + timedelta(hours=8),
            effective_multiplier_bp=10000,
        )
        holder_occ.guests.set([gh])
        node.current_occupation = holder_occ
        node.protection_until = None
        node.save(update_fields=["current_occupation", "protection_until"])

        enemy_occ = deploy_to_resource_node(attacker, node.pk, [ga.pk], {}, now=now)
        arrive_time = enemy_occ.arrive_at
        assert arrive_time is not None

        processed = refresh_resource_node_activities(manor=holder, now=arrive_time)
        assert processed >= 1

        enemy_occ.refresh_from_db()
        holder_occ.refresh_from_db()
        assert enemy_occ.status != ResourceNodeOccupation.Status.MARCHING
        assert enemy_occ.battle_report_id is not None

    def test_lubu_removal_during_occupying_preserves_old_multiplier_and_extends_max_hold(self):
        from gameplay.services.resource_nodes.commands import recalculate_resource_node_occupation
        from gameplay.tasks.resource_nodes import recalculate_resource_node_occupation_task
        from guests.models import WorldUniqueGuest
        from guests.services.world_unique import WORLD_UNIQUE_LUBU_TEMPLATE_KEY, _release_world_unique_guest

        _u, manor = _make_user_and_manor("rn_lubu_keep")
        lubu_tpl, _ = GuestTemplate.objects.update_or_create(
            key=WORLD_UNIQUE_LUBU_TEMPLATE_KEY,
            defaults={
                "name": "吕布",
                "rarity": GuestRarity.BLACK,
                "archetype": "military",
                "base_attack": 200,
                "base_intellect": 80,
                "base_defense": 150,
                "base_agility": 160,
                "base_luck": 100,
                "base_hp": 3000,
            },
        )
        lubu = Guest.objects.create(
            manor=manor,
            template=lubu_tpl,
            status=GuestStatus.DEPLOYED,
            level=90,
            force=2500,
            intellect=800,
            defense_stat=1500,
            agility=1500,
            luck=500,
            current_hp=30000,
        )
        companion = _make_guest(manor, key="rn_lubu_comp", name="副将张辽", level=50, force=1000)
        companion.status = GuestStatus.DEPLOYED
        companion.save(update_fields=["status"])
        _make_troop(manor, "dao_sheng", "刀圣", 1000)
        PlayerTroop.objects.filter(manor=manor, troop_template__key="dao_sheng").update(count=0)

        WorldUniqueGuest.objects.update_or_create(
            template=lubu_tpl,
            defaults={
                "status": WorldUniqueGuest.Status.SERVING,
                "owner_manor": manor,
                "owner_guest": lubu,
                "owner_prisoner": None,
            },
        )

        cfg = get_resource_node_config()
        t_start = timezone.localtime(timezone.now()).replace(hour=8, minute=0, second=0, microsecond=0)
        t_remove = t_start + timedelta(hours=3)
        old_mult_bp = 20000  # 2.0x：9h 矿池预计 4.5h 采空
        old_max_hold = t_start + timedelta(hours=4, minutes=30)

        node = _make_pool_node(
            now=t_start,
            name="吕布合驻矿",
            tier=3,
            status=MapResourceNode.Status.OCCUPIED,
            initial_pool={"resources": {"silver": 90_000}, "items": {}},
            npc_cleared=True,
        )
        snapshots = build_full_hp_snapshots_for_occupation([lubu, companion])
        # 给吕布设高带兵上限、副将设低带兵上限，确保移除吕布时裁减超限护院。
        for snap in snapshots:
            if int(snap["guest_id"]) == lubu.pk:
                snap["troop_capacity"] = 900
            else:
                snap["troop_capacity"] = 100
        occ = ResourceNodeOccupation.objects.create(
            node=node,
            manor=manor,
            status=ResourceNodeOccupation.Status.OCCUPYING,
            guest_snapshots=snapshots,
            initial_troops={"dao_sheng": 1000},
            travel_time=1800,
            started_at=t_start - timedelta(minutes=30),
            arrive_at=t_start,
            occupied_at=t_start,
            last_settled_at=t_start,
            last_hermit_tick_at=t_start,
            max_hold_until=old_max_hold,
            effective_multiplier_bp=old_mult_bp,
        )
        occ.guests.set([lubu, companion])
        node.current_occupation = occ
        node.save(update_fields=["current_occupation"])

        released = _release_world_unique_guest(
            manor,
            guest_id=lubu.pk,
            template_key=WORLD_UNIQUE_LUBU_TEMPLATE_KEY,
            source="inactivity",
        )
        assert released is not None

        occ.refresh_from_db()
        # 移除瞬间严禁就地覆写 effective_multiplier_bp，避免追溯削减前 3 小时已采收益
        assert occ.effective_multiplier_bp == old_mult_bp
        assert len(occ.guest_snapshots) == 1
        assert int(occ.guest_snapshots[0]["guest_id"]) == companion.pk
        assert occ.initial_troops == {"dao_sheng": 100}
        assert PlayerTroop.objects.get(manor=manor, troop_template__key="dao_sheng").count == 900

        # 执行延迟重算：先按旧 2.0x 结清前 3h（3*2/9 * 90000 = 60,000 银），再按新编制降速并延长 max_hold_until
        assert recalculate_resource_node_occupation(occ.pk, now=t_remove, config=cfg) is True
        occ.refresh_from_db()
        node.refresh_from_db()
        expected_new_bp = calculate_gathering_multiplier_bp(
            guest_count=1,
            troop_count=100,
            config=cfg.gathering_multiplier,
        )
        assert occ.effective_multiplier_bp == expected_new_bp
        assert occ.effective_multiplier_bp < old_mult_bp
        assert 59_999 <= occ.accrued_yield["resources"]["silver"] <= 60_000
        assert occ.last_settled_at == t_remove
        # 剩余 1/3 矿池按 ~0.67x 约需 4.48h -> 新 max_hold_until 必须显著晚于旧的 4.5h，不会提前触发 MAX_HOLD_REACHED
        assert occ.max_hold_until is not None
        assert occ.max_hold_until > old_max_hold
        assert occ.max_hold_until <= t_start + timedelta(seconds=cfg.rules.max_hold_seconds)

        # 按延长后的 max_hold_until 收口：整池 90,000 银完整采空归队，且 task 包装器对非 OCCUPYING 幂等返回 False
        assert complete_resource_node_occupation(occ.pk, now=occ.max_hold_until, config=cfg) is True
        occ.refresh_from_db()
        node.refresh_from_db()
        assert occ.end_reason == ResourceNodeOccupation.EndReason.NODE_DEPLETED
        assert node.status == MapResourceNode.Status.DEPLETED
        assert occ.accrued_yield["resources"]["silver"] == 90_000
        assert recalculate_resource_node_occupation_task(occ.pk) is False

    def test_lubu_sole_guest_removal_during_occupying_preserves_old_multiplier_for_settlement(self):
        from guests.models import WorldUniqueGuest
        from guests.services.world_unique import WORLD_UNIQUE_LUBU_TEMPLATE_KEY, _release_world_unique_guest

        _u, manor = _make_user_and_manor("rn_lubu_sole")
        lubu_tpl, _ = GuestTemplate.objects.update_or_create(
            key=WORLD_UNIQUE_LUBU_TEMPLATE_KEY,
            defaults={
                "name": "吕布",
                "rarity": GuestRarity.BLACK,
                "archetype": "military",
                "base_attack": 200,
                "base_intellect": 80,
                "base_defense": 150,
                "base_agility": 160,
                "base_luck": 100,
                "base_hp": 3000,
            },
        )
        lubu = Guest.objects.create(
            manor=manor,
            template=lubu_tpl,
            status=GuestStatus.DEPLOYED,
            level=90,
            force=2500,
            intellect=800,
            defense_stat=1500,
            agility=1500,
            luck=500,
            current_hp=30000,
        )
        WorldUniqueGuest.objects.update_or_create(
            template=lubu_tpl,
            defaults={
                "status": WorldUniqueGuest.Status.SERVING,
                "owner_manor": manor,
                "owner_guest": lubu,
                "owner_prisoner": None,
            },
        )

        now = timezone.localtime(timezone.now()).replace(hour=12, minute=0, second=0, microsecond=0)
        t_start = now - timedelta(hours=3)
        node = _make_pool_node(
            now=t_start,
            name="吕布独守矿",
            status=MapResourceNode.Status.OCCUPIED,
            initial_pool={"resources": {"silver": 90_000}, "items": {}},
            npc_cleared=True,
        )
        occ = ResourceNodeOccupation.objects.create(
            node=node,
            manor=manor,
            status=ResourceNodeOccupation.Status.OCCUPYING,
            guest_snapshots=build_full_hp_snapshots_for_occupation([lubu]),
            initial_troops={},
            travel_time=1800,
            started_at=t_start - timedelta(minutes=30),
            arrive_at=t_start,
            occupied_at=t_start,
            last_settled_at=t_start,
            last_hermit_tick_at=t_start,
            max_hold_until=t_start + timedelta(hours=4, minutes=30),
            effective_multiplier_bp=20000,
        )
        occ.guests.set([lubu])
        node.current_occupation = occ
        node.save(update_fields=["current_occupation"])

        _release_world_unique_guest(
            manor,
            guest_id=lubu.pk,
            template_key=WORLD_UNIQUE_LUBU_TEMPLATE_KEY,
            source="inactivity",
        )
        occ.refresh_from_db()
        assert occ.effective_multiplier_bp == 20000
        assert occ.guest_snapshots == []
        # 强制使用精确移除时间结算，确保 3h @ 2.0x 产出的 60,000 银不被错按 0.6x 砍掉
        ResourceNodeOccupation.objects.filter(pk=occ.pk).update(max_hold_until=now)
        assert complete_resource_node_occupation(occ.pk, now=now + timedelta(seconds=1)) is True
        occ.refresh_from_db()
        assert 59_999 <= occ.accrued_yield["resources"]["silver"] <= 60_000

    def test_mixed_expired_hermit_mail_ui_and_bulk_claim_show_expired_not_recruited(self, client):
        user, manor = _make_user_and_manor("rn_mixed_hermit_ui", silver=50_000)
        hermit_tpl = _ensure_hermit_template("hero_jiang_ziya", "姜尚")
        now = timezone.now()

        mixed_msg = Message.objects.create(
            manor=manor,
            kind=Message.Kind.REWARD,
            title="混合隐士奖励邮件",
            body="测试混合附件",
            attachments={
                "resources": {"silver": 2500},
                "hermit_guest": {
                    "template_key": hermit_tpl.key,
                    "guest_name": hermit_tpl.name,
                    "rarity": "black",
                    "rarity_label": "隐士",
                    "expires_at": (now - timedelta(hours=2)).isoformat(),
                },
            },
        )
        assert mixed_msg.has_expired_hermit_guest is True
        assert mixed_msg.has_claimable_attachments is True

        client.force_login(user)
        # 列表页与详情页必须展示可领取按钮，不得因隐士过期而隐藏可领银两
        list_html = client.get(reverse("gameplay:messages")).content.decode("utf-8")
        assert reverse("gameplay:claim_attachment", kwargs={"pk": mixed_msg.pk}) in list_html

        detail_before = client.get(reverse("gameplay:view_message", kwargs={"pk": mixed_msg.pk})).content.decode(
            "utf-8"
        )
        assert "领取附件" in detail_before
        assert "已过期失效" not in detail_before
        assert "隐士已云游远去" in detail_before

        # 一键领取：领走银两、顶层与 claimed 均写入 expired=True，不招募隐士
        bulk_res = claim_all_message_attachments(manor)
        assert bulk_res.claimed_count == 1
        assert bulk_res.claimed_summary.get("silver") == 2500
        mixed_msg.refresh_from_db()
        assert mixed_msg.is_claimed is True
        assert mixed_msg.attachments["hermit_guest"]["expired"] is True
        assert mixed_msg.attachments["claimed"]["hermit_guest"]["expired"] is True
        assert not manor.guests.filter(template=hermit_tpl).exists()

        # 领取后的详情页仍须提示“隐士已云游远去”，绝不能误报“已礼聘迎接入聚贤庄”
        detail_after = client.get(reverse("gameplay:view_message", kwargs={"pk": mixed_msg.pk})).content.decode("utf-8")
        assert "隐士已云游远去" in detail_after
        assert "已礼聘迎接入聚贤庄" not in detail_after

    def test_enemy_march_arriving_during_protection_window_no_alert_no_flee_and_jitter_safe(self):
        from gameplay.services.runtime_configs import format_runtime_config_summary, reload_runtime_configs

        _uh, holder = _make_user_and_manor("rn_prot_holder")
        _ua, attacker = _make_user_and_manor("rn_prot_attacker")
        gh = _make_guest(holder, key="rph_g", name="护盾守将", level=50)
        ga = _make_guest(attacker, key="rpa_g", name="撞盾敌将", level=95, force=5000)

        now = timezone.localtime(timezone.now()).replace(hour=10, minute=0, second=0, microsecond=0)
        node = _make_pool_node(
            now=now,
            name="易主护盾矿",
            tier=3,
            status=MapResourceNode.Status.OCCUPIED,
            initial_pool={"resources": {"silver": 90_000}, "items": {}},
            npc_cleared=True,
        )
        holder_occ = ResourceNodeOccupation.objects.create(
            node=node,
            manor=holder,
            status=ResourceNodeOccupation.Status.OCCUPYING,
            guest_snapshots=build_full_hp_snapshots_for_occupation([gh]),
            initial_troops={},
            travel_time=1800,
            started_at=now - timedelta(hours=1),
            arrive_at=now - timedelta(minutes=30),
            occupied_at=now - timedelta(minutes=30),
            last_settled_at=now - timedelta(minutes=30),
            last_hermit_tick_at=now - timedelta(minutes=30),
            max_hold_until=now + timedelta(hours=8),
            effective_multiplier_bp=10000,
        )
        holder_occ.guests.set([gh])
        node.current_occupation = holder_occ
        # 节点易主保护期持续至 now+20m；敌军抵达时刻在 now+10m（保护期内）
        node.protection_until = now + timedelta(minutes=20)
        node.save(update_fields=["current_occupation", "protection_until"])

        enemy_occ = ResourceNodeOccupation.objects.create(
            node=node,
            manor=attacker,
            status=ResourceNodeOccupation.Status.MARCHING,
            guest_snapshots=build_full_hp_snapshots_for_occupation([ga]),
            initial_troops={},
            travel_time=1800,
            started_at=now - timedelta(minutes=20),
            arrive_at=now + timedelta(minutes=10),
            effective_multiplier_bp=10000,
        )
        enemy_occ.guests.set([ga])

        # 1) 抵达撞上保护期的敌军不触发来袭警报，也不强制 70% 弃点逃离
        summary = get_manor_resource_node_summary(holder, now=now)
        assert summary["occupations"][0]["incoming_count"] == 0
        assert summary["occupations"][0]["requires_flee_confirm"] is False

        # 2) 即使 Celery 调度抖动使实际处理时刻晚于 protection_until，因 arrive_at 仍在保护期内仍须安全免战返程
        jittered_now = node.protection_until + timedelta(seconds=5)
        assert process_resource_node_arrival(enemy_occ.pk, now=jittered_now) is True
        enemy_occ.refresh_from_db()
        assert enemy_occ.status == ResourceNodeOccupation.Status.RETURNING
        assert enemy_occ.end_reason == ResourceNodeOccupation.EndReason.NODE_UNAVAILABLE
        assert enemy_occ.battle_report_id is None

        # 3) 再造一支撞盾敌军验证无敌情 80% 正常召回放行
        ga2 = _make_guest(attacker, key="rpa_g2", name="撞盾敌将2", level=95, force=5000)
        ResourceNodeOccupation.objects.create(
            node=node,
            manor=attacker,
            status=ResourceNodeOccupation.Status.MARCHING,
            guest_snapshots=build_full_hp_snapshots_for_occupation([ga2]),
            initial_troops={},
            travel_time=1800,
            started_at=now - timedelta(minutes=15),
            arrive_at=now + timedelta(minutes=15),
            effective_multiplier_bp=10000,
        )
        recalled = recall_resource_node_occupation(holder, holder_occ.pk, confirm_flee=False, now=now)
        assert recalled.end_reason == ResourceNodeOccupation.EndReason.MANUAL_RECALL

        # 4) 验证满编但已到期占领在列表中优先展示「结算中」而非「已满编」，且 runtime_configs 摘要含资源点模板计数
        full_guests = [
            _make_guest(holder, key=f"rph_full_{i}", name=f"满编将{i}", level=50) for i in range(holder.max_squad_size)
        ]
        due_node = _make_pool_node(
            now=now,
            name="满编到期矿",
            tier=2,
            status=MapResourceNode.Status.OCCUPIED,
            initial_pool={"resources": {"silver": 90_000}, "items": {}},
            npc_cleared=True,
        )
        due_occ = ResourceNodeOccupation.objects.create(
            node=due_node,
            manor=holder,
            status=ResourceNodeOccupation.Status.OCCUPYING,
            guest_snapshots=build_full_hp_snapshots_for_occupation(full_guests),
            initial_troops={},
            travel_time=1800,
            started_at=now - timedelta(hours=10),
            arrive_at=now - timedelta(hours=9, minutes=30),
            occupied_at=now - timedelta(hours=9, minutes=30),
            last_settled_at=now - timedelta(hours=9, minutes=30),
            last_hermit_tick_at=now - timedelta(hours=9, minutes=30),
            max_hold_until=now - timedelta(seconds=10),
            effective_multiplier_bp=10000,
        )
        due_occ.guests.set(full_guests)
        due_node.current_occupation = due_occ
        due_node.save(update_fields=["current_occupation"])

        listing = list_resource_nodes(holder, now=now)
        due_row = next(row for row in listing["results"] if row["id"] == due_node.pk)
        assert due_row["action_label"] == "结算中"

        rt_summary = reload_runtime_configs()
        assert f"map_resource_node_templates={rt_summary['map_resource_node_templates']}" in (
            format_runtime_config_summary(rt_summary)
        )

    def test_refresh_orders_incoming_enemy_before_later_own_reinforcement_and_hermit_rollover_depletes(self):
        from unittest.mock import patch

        from gameplay.services.resource_nodes import commands as rn_commands

        _uh, holder = _make_user_and_manor("rn_order_holder")
        _ua, attacker = _make_user_and_manor("rn_order_attacker")
        gh1 = _make_guest(holder, key="rno_h1", name="守点主将", level=50)
        gh2 = _make_guest(holder, key="rno_h2", name="增援副将", level=50)
        ga1 = _make_guest(attacker, key="rno_a1", name="来犯敌将", level=50)

        now = timezone.localtime(timezone.now()).replace(hour=10, minute=0, second=0, microsecond=0)
        node = _make_pool_node(
            now=now,
            name="时序校验矿",
            tier=2,
            status=MapResourceNode.Status.OCCUPIED,
            initial_pool={"resources": {"silver": 90_000}, "items": {}},
            npc_cleared=True,
        )
        holder_occ = ResourceNodeOccupation.objects.create(
            node=node,
            manor=holder,
            status=ResourceNodeOccupation.Status.OCCUPYING,
            guest_snapshots=build_full_hp_snapshots_for_occupation([gh1]),
            initial_troops={},
            travel_time=1800,
            started_at=now - timedelta(hours=1),
            arrive_at=now - timedelta(minutes=30),
            occupied_at=now - timedelta(minutes=30),
            last_settled_at=now - timedelta(minutes=30),
            last_hermit_tick_at=now - timedelta(minutes=30),
            max_hold_until=now + timedelta(hours=5),
            effective_multiplier_bp=10000,
        )
        holder_occ.guests.set([gh1])
        node.current_occupation = holder_occ
        node.save(update_fields=["current_occupation"])

        # 敌军早于己方增援 2 分钟到达
        enemy_march = ResourceNodeOccupation.objects.create(
            node=node,
            manor=attacker,
            status=ResourceNodeOccupation.Status.MARCHING,
            is_reinforcement=False,
            guest_snapshots=build_full_hp_snapshots_for_occupation([ga1]),
            initial_troops={},
            travel_time=1800,
            started_at=now - timedelta(minutes=34),
            arrive_at=now - timedelta(minutes=4),
            effective_multiplier_bp=10000,
        )
        enemy_march.guests.set([ga1])

        own_reinf = ResourceNodeOccupation.objects.create(
            node=node,
            manor=holder,
            status=ResourceNodeOccupation.Status.MARCHING,
            is_reinforcement=True,
            guest_snapshots=build_full_hp_snapshots_for_occupation([gh2]),
            initial_troops={},
            travel_time=1800,
            started_at=now - timedelta(minutes=32),
            arrive_at=now - timedelta(minutes=2),
            effective_multiplier_bp=10000,
        )
        own_reinf.guests.set([gh2])

        arrival_order: list[int] = []
        with patch.object(
            rn_commands,
            "process_resource_node_arrival",
            side_effect=lambda occ_id, **_kw: arrival_order.append(int(occ_id)) or True,
        ):
            refresh_resource_node_activities(manor=holder, now=now)

        assert arrival_order == [enemy_march.pk, own_reinf.pk]

        # 隐士跨夜周期扫描若在昨夜已采空，须直接终态收口为 RETURNING + DEPLETED，避免留下 0 储量占领态。
        _ur, hermit_owner = _make_user_and_manor("rn_hermit_rollover")
        gh_roll = _make_guest(hermit_owner, key="rno_roll", name="跨夜守将", level=60)
        today_morning = timezone.localtime(timezone.now()).replace(hour=8, minute=0, second=0, microsecond=0)
        yesterday_night = today_morning - timedelta(hours=10)
        tiny_node = _make_pool_node(
            now=yesterday_night,
            name="跨夜采空隐士矿",
            tier=1,
            status=MapResourceNode.Status.OCCUPIED,
            initial_pool={"resources": {"silver": 1000}, "items": {}},
            npc_cleared=True,
            has_hermit=True,
        )
        tiny_node.pool_units_total = 1_000_000
        tiny_node.pool_units_remaining = 10_000  # 仅余 1% 矿池，昨夜几分钟即采空
        tiny_node.save(update_fields=["pool_units_total", "pool_units_remaining"])
        roll_occ = ResourceNodeOccupation.objects.create(
            node=tiny_node,
            manor=hermit_owner,
            status=ResourceNodeOccupation.Status.OCCUPYING,
            guest_snapshots=build_full_hp_snapshots_for_occupation([gh_roll]),
            initial_troops={},
            travel_time=1800,
            started_at=yesterday_night - timedelta(minutes=30),
            arrive_at=yesterday_night,
            occupied_at=yesterday_night,
            last_settled_at=yesterday_night,
            last_hermit_tick_at=yesterday_night,
            max_hold_until=today_morning + timedelta(hours=4),
            effective_multiplier_bp=10000,
        )
        roll_occ.guests.set([gh_roll])
        tiny_node.current_occupation = roll_occ
        tiny_node.save(update_fields=["current_occupation"])

        processed_ticks = process_hermit_node_ticks(manor=hermit_owner, now=today_morning)
        assert processed_ticks == 1
        roll_occ.refresh_from_db()
        tiny_node.refresh_from_db()
        assert roll_occ.status == ResourceNodeOccupation.Status.RETURNING
        assert roll_occ.end_reason == ResourceNodeOccupation.EndReason.NODE_DEPLETED
        assert tiny_node.status == MapResourceNode.Status.DEPLETED
        assert tiny_node.current_occupation_id is None

        # 已领取的混合过期隐士邮件，列表摘要仍须保留「（已过期）」标识。
        claimed_mixed_msg = Message.objects.create(
            manor=hermit_owner,
            kind=Message.Kind.REWARD,
            title="已领混合过期隐士邮件",
            is_claimed=True,
            attachments={
                "resources": {"silver": 1000},
                "hermit_guest": {
                    "template_key": "hero_jiang_ziya",
                    "guest_name": "姜尚",
                    "expires_at": (today_morning - timedelta(days=2)).isoformat(),
                    "expired": True,
                },
            },
        )
        assert "隐士「姜尚」（已过期）" in claimed_mixed_msg.get_attachment_summary()
