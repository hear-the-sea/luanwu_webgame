"""P0-1 帮会反小号防线专项回归测试。"""

from __future__ import annotations

from datetime import timedelta
from importlib import import_module
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.db import connection, transaction
from django.utils import timezone

import guilds.constants as guild_constants
from battle.models import TroopTemplate
from core.exceptions import GuildMembershipError, GuildValidationError, GuildWarehouseError
from gameplay.models import InventoryItem, ItemTemplate, Message, MissionRun, MissionTemplate, PlayerTroop
from gameplay.services.inventory.use import use_inventory_item
from gameplay.services.manor.core import ensure_manor
from guilds.models import (
    Guild,
    GuildExchangeRequest,
    GuildExchangeWhitelist,
    GuildMember,
    GuildMembershipHistory,
    GuildWarehouse,
    GuildWeeklyBossAttack,
)
from guilds.services import contribution as contribution_service
from guilds.services import exchange_requests as exchange_request_service
from guilds.services import exchange_whitelist as exchange_whitelist_service
from guilds.services import guild as guild_service
from guilds.services import guild_troops as guild_troops_service
from guilds.services import member as member_service
from guilds.services import personal_missions as personal_mission_service
from guilds.services import warehouse as warehouse_service
from guilds.services import warehouse_queries as warehouse_query_service
from guilds.services import weekly_boss as weekly_boss_service
from guilds.services.weekly_boss_rules import load_guild_weekly_boss_rules

pytestmark = pytest.mark.django_db


def _create_user_with_gold_bars(django_user_model, username: str, gold_bars: int = 100):
    user = django_user_model.objects.create_user(username=username, password="pass12345")
    manor = ensure_manor(user)
    manor.silver = 500_000
    manor.silver_capacity = 1_000_000
    manor.save(update_fields=["silver", "silver_capacity"])
    gold_tpl, _ = ItemTemplate.objects.get_or_create(
        key="gold_bar",
        defaults={"name": "金条", "effect_type": ItemTemplate.EffectType.TOOL, "tradeable": True, "price": 1000},
    )
    InventoryItem.objects.update_or_create(
        manor=manor,
        template=gold_tpl,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        defaults={"quantity": gold_bars, "bound_quantity": 0},
    )
    return user, manor


def _age_member(member: GuildMember, *, hours: int) -> None:
    joined_at = timezone.now() - timedelta(hours=hours)
    GuildMember.objects.filter(pk=member.pk).update(joined_at=joined_at)
    member.refresh_from_db()


def test_gold_bar_exchange_blocked_in_warehouse_whitelist_and_migration_0057(django_user_model):
    leader, _ = _create_user_with_gold_bars(django_user_model, "anti_alt_gb_leader")
    guild = guild_service.create_guild(user=leader, name="禁兑金条帮", description="")
    member = GuildMember.objects.get(guild=guild, user=leader)
    _age_member(member, hours=100)
    member.current_contribution = 100_000
    member.save(update_fields=["current_contribution"])

    GuildWarehouse.objects.update_or_create(
        guild=guild,
        item_key="gold_bar",
        defaults={"quantity": 20, "contribution_cost": 100},
    )

    # 帮会仓库页不展示可兑换金条
    warehouse_payload = warehouse_query_service.get_warehouse_items(guild, member=member)
    assert all(row.item_key != "gold_bar" for row in warehouse_payload["items"])

    # 领用申请、直接兑换与白名单配置全部拦截金条
    with pytest.raises(GuildWarehouseError, match="金条"):
        exchange_request_service.submit_exchange_request(member, "gold_bar", 1)
    with pytest.raises(GuildWarehouseError, match="金条"):
        warehouse_service.exchange_item(member, "gold_bar", 1)
    with pytest.raises(GuildWarehouseError, match="不可设为领用白名单"):
        exchange_whitelist_service.add_exchange_whitelist_item(guild, leader, "gold_bar")

    # 0057 迁移幂等清理历史遗留的 gold_bar 白名单与待审批请求
    GuildExchangeWhitelist.objects.create(guild=guild, item_key="gold_bar", added_by=leader)
    req = GuildExchangeRequest.objects.create(
        guild=guild,
        member=member,
        item_key="gold_bar",
        quantity=2,
        contribution_cost=200,
        status="pending",
    )
    migration = import_module("guilds.migrations.0057_guild_anti_alt_guards")
    migration.cleanup_disabled_gold_bar_exchanges(apps, SimpleNamespace(connection=connection))

    assert not GuildExchangeWhitelist.objects.filter(guild=guild, item_key="gold_bar").exists()
    req.refresh_from_db()
    assert req.status == "cancelled"
    assert "金条已禁止兑换" in req.review_note


def test_warehouse_exchange_binds_items_and_propagates_binding_on_loot_box_open(django_user_model):
    leader, manor = _create_user_with_gold_bars(django_user_model, "anti_alt_bind_leader")
    guild = guild_service.create_guild(user=leader, name="绑定资产帮", description="")
    member = GuildMember.objects.get(guild=guild, user=leader)
    _age_member(member, hours=100)
    member.current_contribution = 100_000
    member.save(update_fields=["current_contribution"])

    reward_tpl = ItemTemplate.objects.create(
        key="anti_alt_box_reward",
        name="帮会神兵碎片",
        effect_type=ItemTemplate.EffectType.TOOL,
        is_usable=True,
        tradeable=True,
        default_bound=False,
        price=5000,
    )
    box_tpl = ItemTemplate.objects.create(
        key="anti_alt_guild_box",
        name="帮会战利品宝箱",
        effect_type=ItemTemplate.EffectType.LOOT_BOX,
        is_usable=True,
        tradeable=True,
        default_bound=False,
        price=10000,
        effect_payload={"item_rewards": [{"item_key": reward_tpl.key, "min_quantity": 2, "max_quantity": 2}]},
    )
    GuildWarehouse.objects.create(guild=guild, item_key=reward_tpl.key, quantity=5, contribution_cost=100)
    GuildWarehouse.objects.create(guild=guild, item_key=box_tpl.key, quantity=5, contribution_cost=100)

    # 1) 帮会仓库兑换普通可交易道具 -> 强制绑定
    warehouse_service.exchange_item(member, reward_tpl.key, 2)
    direct_inv = InventoryItem.objects.get(
        manor=manor,
        template=reward_tpl,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
    )
    assert (direct_inv.quantity, direct_inv.bound_quantity) == (2, 2)

    # 2) 帮会仓库兑换宝箱 -> 宝箱强制绑定，开启后产出的道具也继承绑定
    warehouse_service.exchange_item(member, box_tpl.key, 1)
    box_inv = InventoryItem.objects.get(
        manor=manor,
        template=box_tpl,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
    )
    assert (box_inv.quantity, box_inv.bound_quantity) == (1, 1)

    use_inventory_item(box_inv, manor, quantity=1)
    direct_inv.refresh_from_db()
    assert (direct_inv.quantity, direct_inv.bound_quantity) == (4, 4)


def test_guild_rejoin_cooldown_disband_exemption_and_cross_guild_daily_donation_persistence(django_user_model):
    leader_a, _ = _create_user_with_gold_bars(django_user_model, "anti_alt_cd_leader_a")
    leader_b, _ = _create_user_with_gold_bars(django_user_model, "anti_alt_cd_leader_b")
    hopper, hopper_manor = _create_user_with_gold_bars(django_user_model, "anti_alt_cd_hopper")

    guild_a = guild_service.create_guild(user=leader_a, name="甲帮", description="")
    guild_b = guild_service.create_guild(user=leader_b, name="乙帮", description="")
    guild_b.auto_accept = True
    guild_b.save(update_fields=["auto_accept"])

    # 小号加入甲帮并捐献银两与护院
    app = member_service.apply_to_guild(hopper, guild_a, "申请入甲帮")
    member_service.approve_application(app, leader_a)
    hopper_member = GuildMember.objects.get(guild=guild_a, user=hopper)

    contribution_service.donate_resource(hopper_member, "silver", 50_000)
    troop_tpl, _ = TroopTemplate.objects.get_or_create(
        key="dao_ke",
        defaults={"name": "刀客"},
    )
    PlayerTroop.objects.update_or_create(manor=hopper_manor, troop_template=troop_tpl, defaults={"count": 50})
    guild_troops_service.donate_troops(member=hopper_member, troop_key=troop_tpl.key, quantity=10)
    today_troop_before = guild_troops_service.get_today_troop_contribution(hopper_member)
    assert today_troop_before > 0

    # 主动退帮后进入 24 小时冷却：不可申请入乙帮，也不可自建帮会
    member_service.leave_guild(hopper_member)
    with pytest.raises(GuildMembershipError, match="离开帮会冷却期"):
        member_service.apply_to_guild(hopper, guild_b, "秒跳乙帮")
    with pytest.raises(GuildMembershipError, match="离开帮会冷却期"):
        guild_service.create_guild(user=hopper, name="冷却期自建帮", description="")

    # 冷却期结束后同日加入乙帮：当日银两与护院捐献额度不重置
    GuildMembershipHistory.objects.filter(user=hopper).update(
        left_at=timezone.now() - timedelta(seconds=guild_constants.GUILD_REJOIN_COOLDOWN_SECONDS + 60)
    )
    member_service.apply_to_guild(hopper, guild_b, "冷却后入乙帮")
    hopper_member_b = GuildMember.objects.get(guild=guild_b, user=hopper, is_active=True)
    assert hopper_member_b.daily_donation_silver == 50_000
    assert guild_troops_service.get_today_troop_contribution(hopper_member_b) == today_troop_before

    # 解散帮会时：普通成员豁免冷却，主动解散的帮主仍受 24 小时冷却约束
    guild_service.disband_guild(guild_b, leader_b)
    history_hopper = GuildMembershipHistory.objects.filter(user=hopper, guild=guild_b).latest("id")
    history_leader = GuildMembershipHistory.objects.filter(user=leader_b, guild=guild_b).latest("id")
    assert history_hopper.leave_reason == "disbanded"
    assert history_leader.leave_reason == "left"

    # 普通成员可直接申请甲帮，帮主则被 24 小时冷却拦截
    guild_a.auto_accept = True
    guild_a.save(update_fields=["auto_accept"])
    member_service.apply_to_guild(hopper, guild_a, "解散后回归")
    assert GuildMember.objects.filter(guild=guild_a, user=hopper, is_active=True).exists()
    with pytest.raises(GuildMembershipError, match="离开帮会冷却期"):
        member_service.apply_to_guild(leader_b, guild_a, "帮主解散秒跳")


def test_warehouse_exchange_requires_72h_membership_tenure(django_user_model):
    leader, _ = _create_user_with_gold_bars(django_user_model, "anti_alt_72h_leader")
    rookie, _ = _create_user_with_gold_bars(django_user_model, "anti_alt_72h_rookie")
    guild = guild_service.create_guild(user=leader, name="观察期帮", description="")
    guild.auto_accept = True
    guild.save(update_fields=["auto_accept"])

    member_service.apply_to_guild(rookie, guild, "新人入帮")
    rookie_member = GuildMember.objects.get(guild=guild, user=rookie)
    rookie_member.current_contribution = 100_000
    rookie_member.save(update_fields=["current_contribution"])

    tpl = ItemTemplate.objects.create(
        key="anti_alt_72h_item",
        name="观察期道具",
        effect_type=ItemTemplate.EffectType.TOOL,
        is_usable=True,
        tradeable=True,
        price=1000,
    )
    GuildWarehouse.objects.create(guild=guild, item_key=tpl.key, quantity=5, contribution_cost=100)

    # 入帮未满 72 小时：查询标记不可兑换，申请与直接兑换均报错
    payload_rookie = warehouse_query_service.get_warehouse_items(guild, member=rookie_member)
    assert payload_rookie["warehouse_exchange_wait_seconds"] > 0
    item_row = next(row for row in payload_rookie["items"] if row.item_key == tpl.key)
    assert item_row.can_exchange is False
    assert "满72小时" in item_row.exchange_disabled_reason

    with pytest.raises(GuildWarehouseError, match="满72小时"):
        exchange_request_service.submit_exchange_request(rookie_member, tpl.key, 1)
    with pytest.raises(GuildWarehouseError, match="满72小时"):
        warehouse_service.exchange_item(rookie_member, tpl.key, 1)

    # 满 72 小时后恢复正常兑换
    _age_member(rookie_member, hours=73)
    payload_after = warehouse_query_service.get_warehouse_items(guild, member=rookie_member)
    assert payload_after["warehouse_exchange_wait_seconds"] == 0
    item_row_after = next(row for row in payload_after["items"] if row.item_key == tpl.key)
    assert item_row_after.can_exchange is True
    warehouse_service.exchange_item(rookie_member, tpl.key, 1)


def test_personal_guild_mission_requires_24h_tenure_and_enforces_guild_weekly_cap(django_user_model, monkeypatch):
    leader, leader_manor = _create_user_with_gold_bars(django_user_model, "anti_alt_pm_leader")
    member_u2, manor_u2 = _create_user_with_gold_bars(django_user_model, "anti_alt_pm_u2")
    member_u3, manor_u3 = _create_user_with_gold_bars(django_user_model, "anti_alt_pm_u3")

    guild = guild_service.create_guild(user=leader, name="帮会周常上限帮", description="")
    guild.auto_accept = True
    guild.save(update_fields=["auto_accept"])
    member_service.apply_to_guild(member_u2, guild, "成员2")
    member_service.apply_to_guild(member_u3, guild, "成员3")

    mission, _ = MissionTemplate.objects.update_or_create(
        key="guild_personal_zhenlong_qipu",
        defaults={
            "name": "珍珑棋谱",
            "difficulty": "normal",
            "guest_only": True,
            "drop_table": {"guild_contribution": 50},
        },
    )

    # 入帮未满 24 小时：状态展示等待秒数，报名被拒
    status_rookie = personal_mission_service.get_personal_guild_mission_status(member_u2)
    assert status_rookie["membership_wait_seconds"] > 0

    now = timezone.now()
    run_rookie = MissionRun.objects.create(
        manor=manor_u2,
        mission=mission,
        started_at=now,
        return_at=now + timedelta(seconds=120),
    )
    with pytest.raises(GuildValidationError, match="满24小时"):
        with transaction.atomic():
            personal_mission_service.register_personal_guild_mission_run(mission, manor_u2, run_rookie)

    # 3 名成员均满 24 小时，并将帮会周上限压低到 2 次验证跨成员总次数封顶
    for u in (leader, member_u2, member_u3):
        _age_member(GuildMember.objects.get(guild=guild, user=u), hours=25)
    monkeypatch.setattr(guild_constants, "GUILD_PERSONAL_MISSION_GUILD_WEEKLY_LIMIT", 2)

    for idx, manor_obj in enumerate((leader_manor, manor_u2), start=1):
        run = MissionRun.objects.create(
            manor=manor_obj,
            mission=mission,
            started_at=now + timedelta(seconds=idx),
            return_at=now + timedelta(seconds=120 + idx),
        )
        with transaction.atomic():
            personal_mission_service.register_personal_guild_mission_run(mission, manor_obj, run)

    status_full = personal_mission_service.get_personal_guild_mission_status(member_u3, now=now + timedelta(seconds=5))
    assert status_full["guild_used"] == 2
    assert status_full["guild_limit"] == 2
    assert status_full["guild_remaining"] == 0

    run_blocked = MissionRun.objects.create(
        manor=manor_u3,
        mission=mission,
        started_at=now + timedelta(seconds=5),
        return_at=now + timedelta(seconds=125),
    )
    with pytest.raises(GuildValidationError, match="本帮本周个人帮会任务总次数已达上限（2次）"):
        with transaction.atomic():
            personal_mission_service.register_personal_guild_mission_run(mission, manor_u3, run_blocked)


def test_weekly_boss_dividend_strictly_caps_pool_and_excludes_sub_1_percent_alts(django_user_model):
    # 1) 纯算法层面验证总额严格 <= pool_amount 且不会因小号凑人头超发
    damages = [(1, 100_000), *((uid, 50) for uid in range(2, 22))]
    alloc_filtered = weekly_boss_service._allocate_proportional_shares(
        damages,
        pool_amount=50,
        min_amount=5,
        min_damage_ratio=0.01,
    )
    assert alloc_filtered == {1: 50}
    alloc_tiny_pool = weekly_boss_service._allocate_proportional_shares(
        [(uid, 100) for uid in range(1, 21)],
        pool_amount=10,
        min_amount=5,
        min_damage_ratio=0.01,
    )
    assert sum(alloc_tiny_pool.values()) <= 10

    # 2) 全链路周常结算验证：1 主力 + 5 个挂件小号（0 伤及 <1% 伤害）
    now = timezone.now()
    rules = load_guild_weekly_boss_rules()
    pool_cfg = rules["member_dividend_pools"]["by_cleared_stages"]["1"]
    pool_coins = int(pool_cfg["pool_coins"])
    pool_silver = int(pool_cfg["pool_silver"])

    ItemTemplate.objects.get_or_create(
        key="experience_fruit",
        defaults={"name": "经验果", "effect_type": ItemTemplate.EffectType.TOOL, "tradeable": True, "price": 500},
    )

    carry_user, carry_manor = _create_user_with_gold_bars(django_user_model, "anti_alt_wb_carry")
    guild = Guild.objects.create(name="周常防白嫖帮", founder=carry_user, is_active=True)
    GuildMember.objects.create(guild=guild, user=carry_user, position="leader", is_active=True)

    alts = []
    for idx in range(5):
        alt_user, alt_manor = _create_user_with_gold_bars(django_user_model, f"anti_alt_wb_alt_{idx}")
        GuildMember.objects.create(guild=guild, user=alt_user, position="member", is_active=True)
        alts.append((alt_user, alt_manor))

    cycle = weekly_boss_service.get_or_create_active_weekly_boss_cycle(now=now)
    instance = weekly_boss_service.get_or_create_guild_weekly_boss_instance(guild, now=now)
    instance.cleared_stages = 1
    instance.cleared_at = now - timedelta(hours=1)
    instance.total_damage_dealt = 100_200
    instance.save(update_fields=["cleared_stages", "cleared_at", "total_damage_dealt"])

    # 主力打 100,000（99.8%），前 4 个小号各摸 50 伤害（<0.1%），第 5 个小号 0 伤害
    GuildWeeklyBossAttack.objects.create(
        instance=instance,
        manor=carry_manor,
        user=carry_user,
        stage_number=1,
        guest_ids=[],
        damage_dealt=100_000,
        killed_stage=True,
        attack_date=timezone.localdate(now),
    )
    for idx, (alt_user, alt_manor) in enumerate(alts):
        GuildWeeklyBossAttack.objects.create(
            instance=instance,
            manor=alt_manor,
            user=alt_user,
            stage_number=1,
            guest_ids=[],
            damage_dealt=0 if idx == 4 else 50,
            killed_stage=False,
            attack_date=timezone.localdate(now),
        )

    cycle.ends_at = now - timedelta(minutes=1)
    cycle.save(update_fields=["ends_at"])

    coins_before = {m.pk: int(m.arena_coins) for m in [carry_manor, *(m for _, m in alts)]}
    assert weekly_boss_service.settle_due_weekly_boss_cycles(now=now) == 1

    carry_manor.refresh_from_db()
    carry_coins_gained = int(carry_manor.arena_coins) - coins_before[carry_manor.pk]
    assert carry_coins_gained == pool_coins

    carry_mail = Message.objects.get(manor=carry_manor, kind=Message.Kind.REWARD, title__contains="周结分红")
    assert int(carry_mail.attachments.get("resources", {}).get("silver", 0)) == pool_silver

    total_coins_paid = carry_coins_gained
    total_silver_paid = int(carry_mail.attachments.get("resources", {}).get("silver", 0))
    for _alt_user, alt_manor in alts:
        alt_manor.refresh_from_db()
        alt_coins_gained = int(alt_manor.arena_coins) - coins_before[alt_manor.pk]
        assert alt_coins_gained == 0
        alt_mail = Message.objects.get(manor=alt_manor, kind=Message.Kind.REWARD, title__contains="周结分红")
        assert int(alt_mail.attachments.get("resources", {}).get("silver", 0)) == 0
        assert alt_mail.attachments.get("bound_items") == {"experience_fruit": 1}
        total_coins_paid += alt_coins_gained
        total_silver_paid += int(alt_mail.attachments.get("resources", {}).get("silver", 0))

    assert total_coins_paid <= pool_coins
    assert total_silver_paid <= pool_silver


def test_weekly_boss_carry_dedup_does_not_reset_denominator_for_alt_in_second_guild(django_user_model):
    """主力在甲帮领过奖后在乙帮带通，乙帮仅摸 50 伤害的小号绝不可因剔除主力而独吞 100% 奖池与第 1 名洗髓丹。"""
    now = timezone.now()
    ItemTemplate.objects.get_or_create(
        key="experience_fruit",
        defaults={"name": "经验果", "effect_type": ItemTemplate.EffectType.TOOL, "tradeable": True, "price": 500},
    )
    ItemTemplate.objects.get_or_create(
        key="xisuidan",
        defaults={"name": "洗髓丹", "effect_type": ItemTemplate.EffectType.TOOL, "tradeable": False, "price": 0},
    )

    carry_user, carry_manor = _create_user_with_gold_bars(django_user_model, "wb_carry_hopper_main")
    alt_user, alt_manor = _create_user_with_gold_bars(django_user_model, "wb_carry_hopper_alt")
    guild_1 = Guild.objects.create(name="周常甲帮", founder=carry_user, is_active=True)
    guild_2 = Guild.objects.create(name="周常乙帮", founder=alt_user, is_active=True)
    GuildMember.objects.create(guild=guild_1, user=carry_user, position="leader", is_active=True)
    GuildMember.objects.create(guild=guild_2, user=alt_user, position="leader", is_active=True)

    cycle = weekly_boss_service.get_or_create_active_weekly_boss_cycle(now=now)
    inst_1 = weekly_boss_service.get_or_create_guild_weekly_boss_instance(guild_1, now=now)
    inst_1.cleared_stages = 2
    inst_1.cleared_at = now - timedelta(hours=2)
    inst_1.total_damage_dealt = 200_000
    inst_1.save(update_fields=["cleared_stages", "cleared_at", "total_damage_dealt"])

    inst_2 = weekly_boss_service.get_or_create_guild_weekly_boss_instance(guild_2, now=now)
    inst_2.cleared_stages = 1
    inst_2.cleared_at = now - timedelta(hours=1)
    inst_2.total_damage_dealt = 100_050
    inst_2.save(update_fields=["cleared_stages", "cleared_at", "total_damage_dealt"])

    today = timezone.localdate(now)
    GuildWeeklyBossAttack.objects.create(
        instance=inst_1,
        manor=carry_manor,
        user=carry_user,
        stage_number=1,
        guest_ids=[],
        damage_dealt=200_000,
        attack_date=today,
    )
    GuildWeeklyBossAttack.objects.create(
        instance=inst_2,
        manor=carry_manor,
        user=carry_user,
        stage_number=1,
        guest_ids=[],
        damage_dealt=100_000,
        attack_date=today,
    )
    GuildWeeklyBossAttack.objects.create(
        instance=inst_2,
        manor=alt_manor,
        user=alt_user,
        stage_number=1,
        guest_ids=[],
        damage_dealt=50,
        attack_date=today,
    )

    cycle.ends_at = now - timedelta(minutes=1)
    cycle.save(update_fields=["ends_at"])

    alt_coins_before = int(alt_manor.arena_coins)
    assert weekly_boss_service.settle_due_weekly_boss_cycles(now=now) == 1

    alt_manor.refresh_from_db()
    assert int(alt_manor.arena_coins) == alt_coins_before
    alt_mail = Message.objects.get(manor=alt_manor, kind=Message.Kind.REWARD, title__contains="周结分红")
    assert int(alt_mail.attachments.get("resources", {}).get("silver", 0)) == 0
    assert "xisuidan" not in (alt_mail.attachments.get("bound_items") or {})
    assert alt_mail.attachments.get("bound_items") == {"experience_fruit": 1}


def test_have_recent_shared_guild_requires_actual_time_overlap(django_user_model):
    from guilds.services.membership_history import have_recent_shared_guild

    u1, _ = _create_user_with_gold_bars(django_user_model, "overlap_u1")
    u2, _ = _create_user_with_gold_bars(django_user_model, "overlap_u2")
    guild = Guild.objects.create(name="错峰同帮测试", founder=u1, is_active=True)
    now = timezone.now()

    # u1 在 D-15 ~ D-10 在帮，u2 在 D-3 ~ now 在帮：两段任期完全无重叠，不应误判为近期同帮
    GuildMembershipHistory.objects.create(
        user=u1,
        guild=guild,
        joined_at=now - timedelta(days=15),
        left_at=now - timedelta(days=10),
        leave_reason="left",
    )
    GuildMembershipHistory.objects.create(
        user=u2,
        guild=guild,
        joined_at=now - timedelta(days=3),
        left_at=None,
    )
    assert have_recent_shared_guild(u1.id, u2.id, within_days=7, now=now) is False

    # 若 u1 在 D-2 才离帮，与 u2 在 [D-3, D-2] 存在交集且交集落在近 7 天内 -> 返回 True
    GuildMembershipHistory.objects.filter(user=u1, guild=guild).update(left_at=now - timedelta(days=2))
    assert have_recent_shared_guild(u1.id, u2.id, within_days=7, now=now) is True


def test_disband_requires_leader_tenure_and_marks_founder_with_cooldown(django_user_model):
    founder, _ = _create_user_with_gold_bars(django_user_model, "disband_guard_founder")
    alt_leader, _ = _create_user_with_gold_bars(django_user_model, "disband_guard_alt")
    guild = guild_service.create_guild(user=founder, name="传位防解散帮", description="")
    app = member_service.apply_to_guild(alt_leader, guild, "入帮")
    member_service.approve_application(app, founder)
    alt_member = GuildMember.objects.get(guild=guild, user=alt_leader, is_active=True)
    founder_member = GuildMember.objects.get(guild=guild, user=founder, is_active=True)

    # 将帮主转给刚入帮不足 24h 的小号 -> 禁止立即解散
    member_service.transfer_leadership(founder_member, alt_member)
    with pytest.raises(GuildMembershipError, match="满24小时"):
        guild_service.disband_guild(guild, alt_leader)

    # 满足 24h 后小号解散帮会 -> 解散操作人(alt) 与 创始人(founder) 均标记 leave_reason='left'
    GuildMember.objects.filter(pk=alt_member.pk).update(joined_at=timezone.now() - timedelta(hours=25))
    guild_service.disband_guild(guild, alt_leader)
    h_alt = GuildMembershipHistory.objects.filter(user=alt_leader, guild=guild).latest("id")
    h_founder = GuildMembershipHistory.objects.filter(user=founder, guild=guild).latest("id")
    assert h_alt.leave_reason == "left"
    assert h_founder.leave_reason == "left"


def test_weekly_boss_audit_guards_stage0_threshold_single_guild_ends_at_and_zero_share(django_user_model):
    from core.exceptions import GuildValidationError
    from guests.models import Guest, GuestStatus, GuestTemplate

    # 1) _allocate_proportional_shares 过滤掉 0 份额条目
    alloc = weekly_boss_service._allocate_proportional_shares([(1, 1000), (2, 1)], pool_amount=1, min_amount=0)
    assert alloc == {1: 1}
    assert 2 not in alloc

    now = timezone.now()
    ItemTemplate.objects.get_or_create(
        key="experience_fruit",
        defaults={"name": "经验果", "effect_type": ItemTemplate.EffectType.TOOL, "tradeable": True, "price": 500},
    )
    solo_u, solo_m = _create_user_with_gold_bars(django_user_model, "wb_stage0_solo")
    other_u, _ = _create_user_with_gold_bars(django_user_model, "wb_stage0_other")
    solo_guild = Guild.objects.create(name="一人1伤白嫖帮", founder=solo_u, is_active=True)
    other_guild = Guild.objects.create(name="二帮周常测试", founder=other_u, is_active=True)
    GuildMember.objects.create(guild=solo_guild, user=solo_u, position="leader", is_active=True)
    member_other = GuildMember.objects.create(guild=other_guild, user=other_u, position="leader", is_active=True)

    tpl, _ = GuestTemplate.objects.get_or_create(
        key="wb_audit_guest", defaults={"name": "周常审计将", "rarity": "green"}
    )
    guest_solo = Guest.objects.create(manor=solo_m, template=tpl, status=GuestStatus.IDLE, current_hp=500)
    guest_other = Guest.objects.create(manor=other_u.manor, template=tpl, status=GuestStatus.IDLE, current_hp=500)

    cycle = weekly_boss_service.get_or_create_active_weekly_boss_cycle(now=now)
    inst_solo = weekly_boss_service.get_or_create_guild_weekly_boss_instance(solo_guild, now=now)
    inst_solo.cleared_stages = 0
    inst_solo.total_damage_dealt = 1
    inst_solo.save(update_fields=["cleared_stages", "total_damage_dealt"])
    GuildWeeklyBossAttack.objects.create(
        instance=inst_solo,
        manor=solo_m,
        user=solo_u,
        stage_number=1,
        guest_ids=[guest_solo.pk],
        damage_dealt=1,
        attack_date=timezone.localdate(now),
    )

    # 2) 单周期限一帮：solo_u 仅出过 1 刀（未达每日 2 刀上限）切帮到 other_guild 仍被拒绝
    GuildMember.objects.filter(user=solo_u).update(guild=other_guild)
    solo_in_other = GuildMember.objects.get(user=solo_u)
    with pytest.raises(GuildValidationError, match="同一周期仅限在一个帮会出战"):
        weekly_boss_service.execute_weekly_boss_attack(member=solo_in_other, guest_ids=[guest_solo.pk], now=now)

    # 3) 周期已过 ends_at（同周内即使 status 仍为 ACTIVE）禁止出刀
    cycle.ends_at = now - timedelta(seconds=1)
    cycle.save(update_fields=["ends_at"])
    with pytest.raises(GuildValidationError, match="已结束结算"):
        weekly_boss_service.execute_weekly_boss_attack(
            member=member_other,
            guest_ids=[guest_other.pk],
            now=now,
        )

    # 4) 0 阶段 1 伤害单人小号帮未达 1% 血量门槛，只发保底安慰奖，不发放整池分红
    GuildMember.objects.filter(user=solo_u).update(guild=solo_guild)
    cycle.ends_at = now - timedelta(minutes=1)
    cycle.save(update_fields=["ends_at"])
    coins_before = int(solo_m.arena_coins)
    assert weekly_boss_service.settle_due_weekly_boss_cycles(now=now) == 1
    solo_m.refresh_from_db()
    assert int(solo_m.arena_coins) == coins_before
    mail = Message.objects.get(manor=solo_m, kind=Message.Kind.REWARD, title__contains="周结分红")
    assert int(mail.attachments.get("resources", {}).get("silver", 0)) == 0
    assert mail.attachments.get("bound_items") == {"experience_fruit": 1}


def test_warehouse_non_usable_item_and_exchange_request_applicant_tenure(django_user_model):
    from guilds.models import GuildExchangeRequest, GuildWarehouse
    from guilds.services.exchange_requests import load_exchange_requests_page_data
    from guilds.services.warehouse_queries import get_warehouse_items

    leader, _ = _create_user_with_gold_bars(django_user_model, "wh_tenure_leader")
    rookie, _ = _create_user_with_gold_bars(django_user_model, "wh_tenure_rookie")
    guild = guild_service.create_guild(user=leader, name="观察期UI测试帮", description="")
    app = member_service.apply_to_guild(rookie, guild, "入帮")
    member_service.approve_application(app, leader)
    rookie_member = GuildMember.objects.get(guild=guild, user=rookie, is_active=True)
    leader_member = GuildMember.objects.get(guild=guild, user=leader, is_active=True)
    rookie_member.current_contribution = 50_000
    rookie_member.save(update_fields=["current_contribution"])

    non_usable_tpl, _ = ItemTemplate.objects.update_or_create(
        key="wh_non_usable_relic",
        defaults={
            "name": "不可兑换残片",
            "effect_type": ItemTemplate.EffectType.TOOL,
            "is_usable": False,
            "price": 100,
        },
    )
    usable_tpl, _ = ItemTemplate.objects.update_or_create(
        key="wh_usable_elixir",
        defaults={"name": "可兑换丹药", "effect_type": ItemTemplate.EffectType.TOOL, "is_usable": True, "price": 100},
    )
    GuildWarehouse.objects.create(guild=guild, item_key=non_usable_tpl.key, quantity=5, contribution_cost=100)
    GuildWarehouse.objects.create(guild=guild, item_key=usable_tpl.key, quantity=5, contribution_cost=100)

    # 观察期内不可兑换物品必须保持“此物品暂不可兑换”，而不误报 72h 提示
    wh_data = get_warehouse_items(guild, member=rookie_member)
    by_key = {row.item_key: row for row in wh_data["items"]}
    assert by_key["wh_non_usable_relic"].exchange_disabled_reason == "此物品暂不可兑换"
    assert (
        "72小时" in by_key["wh_usable_elixir"].exchange_disabled_reason
        or "72 小时" in by_key["wh_usable_elixir"].exchange_disabled_reason
    )

    # 若存在待审领用申请但申请人尚未满 72h 观察期，审批页应将 can_approve 置 False
    req = GuildExchangeRequest.objects.create(
        guild=guild,
        member=rookie_member,
        item_key=usable_tpl.key,
        quantity=1,
        contribution_cost=100,
        status="pending",
    )
    page_data = load_exchange_requests_page_data(guild=guild, member=leader_member)
    row = next(r for r in page_data["pending_requests"] if r.pk == req.pk)
    assert row.can_approve is False
    assert "72小时" in row.approve_disabled_reason or "72 小时" in row.approve_disabled_reason


def test_disband_guild_succeeds_when_founder_is_none(django_user_model):
    founder, _ = _create_user_with_gold_bars(django_user_model, "disband_null_founder")
    successor, _ = _create_user_with_gold_bars(django_user_model, "disband_null_successor")
    guild = guild_service.create_guild(user=founder, name="无创始人解散帮", description="")
    app = member_service.apply_to_guild(successor, guild, "入帮")
    member_service.approve_application(app, founder)
    founder_member = GuildMember.objects.get(guild=guild, user=founder, is_active=True)
    successor_member = GuildMember.objects.get(guild=guild, user=successor, is_active=True)
    member_service.transfer_leadership(founder_member, successor_member)

    # 模拟创始人账号被删除后 founder_id 置空
    Guild.objects.filter(pk=guild.pk).update(founder=None)
    guild.refresh_from_db()
    assert guild.founder_id is None

    # 继任帮主未满 24h 时仍按任期校验拦截（不抛 TypeError）
    with pytest.raises(GuildMembershipError, match="满24小时"):
        guild_service.disband_guild(guild, successor)

    # 满 24h 后正常解散成功
    _age_member(successor_member, hours=25)
    guild_service.disband_guild(guild, successor)
    guild.refresh_from_db()
    assert guild.is_active is False


def test_tasks_page_keeps_guild_mission_launch_enabled_when_guild_weekly_limit_is_zero(
    client, django_user_model, monkeypatch
):
    from django.test import RequestFactory
    from django.urls import reverse

    from gameplay.views.mission_page_context import build_task_board_context
    from guests.models import Guest, GuestStatus, GuestTemplate

    leader, leader_manor = _create_user_with_gold_bars(django_user_model, "pm_zero_cap_leader")
    guild = guild_service.create_guild(user=leader, name="无限周常测试帮", description="")
    leader_member = GuildMember.objects.get(guild=guild, user=leader, is_active=True)
    _age_member(leader_member, hours=25)

    mission, _ = MissionTemplate.objects.update_or_create(
        key="guild_personal_zhenlong_qipu",
        defaults={
            "name": "珍珑棋谱",
            "difficulty": "junior",
            "guest_only": True,
            "drop_table": {"guild_contribution": 50},
        },
    )
    guest_tpl, _ = GuestTemplate.objects.get_or_create(
        key="pm_zero_cap_guest",
        defaults={"name": "任务测试门客", "rarity": "green"},
    )
    Guest.objects.create(manor=leader_manor, template=guest_tpl, status=GuestStatus.IDLE, current_hp=500)

    monkeypatch.setattr(guild_constants, "GUILD_PERSONAL_MISSION_GUILD_WEEKLY_LIMIT", 0)

    req = RequestFactory().get("/gameplay/tasks/", {"mission": mission.key})
    req.user = leader
    ctx = build_task_board_context(req)
    assert ctx["selected_guild_pool_remaining"] is None
    assert ctx["guild_personal_mission_status"]["guild_limit"] == 0
    assert ctx["guild_personal_mission_status"]["guild_remaining"] is None
    row_data = next(item for item in ctx["guild_personal_mission_data"] if item["mission"].key == mission.key)
    assert row_data["guild_remaining"] is None

    client.force_login(leader)
    resp = client.get(reverse("gameplay:tasks"), {"mission": mission.key})
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    assert "本帮本周总次数已满" not in html
    assert "本帮本周总计" not in html
    assert "本帮本周 0 / 0" not in html
    assert "data-task-submit" in html
    assert "派遣出征" in html
    assert 'class="tw-btn-primary tw-btn-sm" href="?mission=guild_personal_zhenlong_qipu"' in html


def test_disband_excludes_operator_and_founder_from_50_percent_contribution_inheritance(django_user_model):
    founder, _ = _create_user_with_gold_bars(django_user_model, "inh_disband_founder")
    successor, _ = _create_user_with_gold_bars(django_user_model, "inh_disband_successor")
    innocent, _ = _create_user_with_gold_bars(django_user_model, "inh_disband_innocent")
    guild = guild_service.create_guild(user=founder, name="继承排除测试帮", description="")
    guild.auto_accept = True
    guild.save(update_fields=["auto_accept"])

    member_service.apply_to_guild(successor, guild, "继任者")
    member_service.apply_to_guild(innocent, guild, "普通成员")
    founder_m = GuildMember.objects.get(guild=guild, user=founder, is_active=True)
    successor_m = GuildMember.objects.get(guild=guild, user=successor, is_active=True)
    innocent_m = GuildMember.objects.get(guild=guild, user=innocent, is_active=True)

    # 给三人均写入当前贡献，并给 founder 预置一笔旧被动继承池验证不被篡改清零
    GuildMember.objects.filter(pk=founder_m.pk).update(current_contribution=4000, pending_inherited_contribution=100)
    GuildMember.objects.filter(pk=successor_m.pk).update(current_contribution=6000, pending_inherited_contribution=0)
    GuildMember.objects.filter(pk=innocent_m.pk).update(current_contribution=5001, pending_inherited_contribution=0)
    founder_m.refresh_from_db()
    successor_m.refresh_from_db()
    member_service.transfer_leadership(founder_m, successor_m)
    _age_member(successor_m, hours=25)

    guild_service.disband_guild(guild, successor)

    founder_m.refresh_from_db()
    successor_m.refresh_from_db()
    innocent_m.refresh_from_db()
    # 创始人与主动解散操作者均不得新增 50% 继承；普通成员正常保留 5001 // 2 = 2500
    assert founder_m.pending_inherited_contribution == 100
    assert founder_m.current_contribution == 0
    assert successor_m.pending_inherited_contribution == 0
    assert successor_m.current_contribution == 0
    assert innocent_m.pending_inherited_contribution == 2500
    assert innocent_m.current_contribution == 0


def test_guild_raid_anti_alt_pair_limit_member_overlap_and_shield_preservation(django_user_model, monkeypatch):
    import random

    from guilds.models import GuildRaidRun
    from guilds.services import guild_raid_loot, guild_raid_rules, guild_raids

    now = timezone.now()
    main_u, _ = _create_user_with_gold_bars(django_user_model, "gpvp_af_main")
    alt_u, _ = _create_user_with_gold_bars(django_user_model, "gpvp_af_alt")
    g_main = Guild.objects.create(
        name="帮战主帮",
        founder=main_u,
        is_active=True,
        silver=200_000,
        newbie_protection_until=now - timedelta(hours=1),
    )
    g_alt = Guild.objects.create(
        name="帮战小号帮",
        founder=alt_u,
        is_active=True,
        silver=200_000,
        newbie_protection_until=now - timedelta(hours=1),
    )
    GuildMember.objects.create(guild=g_main, user=main_u, position="leader", is_active=True)
    GuildMember.objects.create(guild=g_alt, user=alt_u, position="leader", is_active=True)
    GuildWarehouse.objects.create(guild=g_alt, item_key="gold_bar", quantity=20, contribution_cost=800)

    # 1) 双帮 24h 配对上限（2 次有效互战含反向），已撤退/失败不计数
    GuildRaidRun.objects.create(
        attacker_guild=g_main,
        defender_guild=g_alt,
        status=GuildRaidRun.Status.COMPLETED,
        started_at=now - timedelta(hours=3),
        battle_at=now - timedelta(hours=2),
    )
    GuildRaidRun.objects.create(
        attacker_guild=g_alt,
        defender_guild=g_main,
        status=GuildRaidRun.Status.RETREATED,
        started_at=now - timedelta(hours=2),
    )
    ok_second, _ = guild_raid_rules.can_attack_guild(attacker_guild=g_main, defender_guild=g_alt, now=now)
    assert ok_second is True

    GuildRaidRun.objects.create(
        attacker_guild=g_alt,
        defender_guild=g_main,
        status=GuildRaidRun.Status.COMPLETED,
        started_at=now - timedelta(hours=1),
        battle_at=now - timedelta(minutes=30),
    )
    blocked_third, reason_third = guild_raid_rules.can_attack_guild(
        attacker_guild=g_main, defender_guild=g_alt, now=now
    )
    assert blocked_third is False
    assert "互战已达上限" in reason_third

    # 2) 近 7 天同源成员高度重合 -> 禁止掠夺银两/金条、禁止回收与剧情进度；且单人正常转会不误伤大帮
    GuildMembershipHistory.objects.create(
        user=main_u,
        guild=g_main,
        joined_at=now - timedelta(days=10),
        left_at=None,
    )
    GuildMembershipHistory.objects.create(
        user=alt_u,
        guild=g_main,
        joined_at=now - timedelta(days=10),
        left_at=now - timedelta(days=2),
        leave_reason="left",
    )
    GuildMembershipHistory.objects.create(
        user=alt_u,
        guild=g_alt,
        joined_at=now - timedelta(days=1),
        left_at=None,
    )
    overlap_policy = guild_raid_rules.evaluate_guild_raid_anti_farm_policy(
        attacker_guild=g_main,
        defender_guild=g_alt,
        now=now,
    )
    assert overlap_policy["shared_member_blocked"] is True
    assert overlap_policy["loot_multiplier"] == 0.0
    assert overlap_policy["allow_salvage_reward"] is False
    assert overlap_policy["allow_story_progress"] is False

    loot_silver, loot_items, loot_costs = guild_raid_loot.reserve_guild_raid_loot(
        attacker_guild=g_main,
        defender_guild=g_alt,
        guests=[],
        troop_loadout={},
        battle_report=SimpleNamespace(winner="attacker"),
        rng=random.Random(1),
        loot_multiplier=overlap_policy["loot_multiplier"],
    )
    assert (loot_silver, loot_items, loot_costs) == (0, {}, {})
    g_alt.refresh_from_db()
    assert g_alt.silver == 200_000
    assert GuildWarehouse.objects.get(guild=g_alt, item_key="gold_bar").quantity == 20

    # 两个各 4 人的正常帮派之间仅有 1 名成员近期转会 -> 占比 0.25 < 0.5，不误杀
    legit_a_users = [django_user_model.objects.create_user(username=f"lg_a_{i}", password="p") for i in range(4)]
    legit_b_users = [django_user_model.objects.create_user(username=f"lg_b_{i}", password="p") for i in range(4)]
    g_legit_a = Guild.objects.create(name="正常甲帮", founder=legit_a_users[0], is_active=True)
    g_legit_b = Guild.objects.create(name="正常乙帮", founder=legit_b_users[0], is_active=True)
    for idx, u in enumerate(legit_a_users):
        GuildMember.objects.create(guild=g_legit_a, user=u, position="leader" if idx == 0 else "member", is_active=True)
        GuildMembershipHistory.objects.create(user=u, guild=g_legit_a, joined_at=now - timedelta(days=10), left_at=None)
    for idx, u in enumerate(legit_b_users):
        GuildMember.objects.create(guild=g_legit_b, user=u, position="leader" if idx == 0 else "member", is_active=True)
        GuildMembershipHistory.objects.create(user=u, guild=g_legit_b, joined_at=now - timedelta(days=10), left_at=None)
    GuildMembershipHistory.objects.create(
        user=legit_a_users[3],
        guild=g_legit_b,
        joined_at=now - timedelta(days=10),
        left_at=now - timedelta(days=3),
        leave_reason="left",
    )
    legit_policy = guild_raid_rules.evaluate_guild_raid_anti_farm_policy(
        attacker_guild=g_legit_a,
        defender_guild=g_legit_b,
        now=now,
    )
    assert legit_policy["shared_member_blocked"] is False
    assert legit_policy["loot_multiplier"] == 1.0
    assert legit_policy["allow_story_progress"] is True

    # 3) 处于 12h 战败保护期内的帮派主动出击后，不得清空自身 defeat_protection_until
    from guests.models import Guest, GuestStatus, GuestTemplate

    shield_until = now + timedelta(hours=6)
    g_shielded = Guild.objects.create(
        name="战败护盾帮",
        founder=main_u,
        is_active=True,
        silver=50_000,
        newbie_protection_until=now - timedelta(hours=1),
        defeat_protection_until=shield_until,
    )
    g_target = Guild.objects.create(
        name="护盾测试目标",
        founder=alt_u,
        is_active=True,
        silver=50_000,
        newbie_protection_until=now - timedelta(hours=1),
    )
    GuildMember.objects.filter(user=main_u).update(guild=g_shielded)
    shield_member = GuildMember.objects.get(guild=g_shielded, user=main_u)
    tpl, _ = GuestTemplate.objects.get_or_create(
        key="gpvp_shield_guest_tpl", defaults={"name": "盾测试将", "rarity": "green"}
    )
    guest = Guest.objects.create(manor=main_u.manor, template=tpl, status=GuestStatus.IDLE, current_hp=500)
    from guilds.models import GuildBattleLineupEntry, GuildHeroPoolEntry

    pool = GuildHeroPoolEntry.objects.create(
        guild=g_shielded, owner_member=shield_member, slot_index=1, source_guest=guest
    )
    GuildBattleLineupEntry.objects.create(guild=g_shielded, pool_entry=pool, slot_index=1)
    monkeypatch.setattr(guild_raids, "calculate_guild_raid_travel_time", lambda *_a, **_k: 120)
    monkeypatch.setattr(guild_raids, "schedule_guild_raid_completion", lambda *_a, **_k: None)
    monkeypatch.setattr(guild_raids, "send_guild_raid_warning_messages", lambda *_a, **_k: None)
    guild_raids.start_guild_raid(
        guild=g_shielded,
        defender_guild=g_target,
        operator=main_u,
        pool_entry_ids=[pool.pk],
        troop_loadout={},
    )
    g_shielded.refresh_from_db()
    assert g_shielded.defeat_protection_until is not None
    assert g_shielded.defeat_protection_until > now


def test_guild_raid_anti_farm_skips_free_defeat_shield_and_reports_blocked_reason(django_user_model, monkeypatch):
    from guilds.models import GuildRaidRun
    from guilds.services import guild_raid_messages, guild_raids

    now = timezone.now()
    u_atk, m_atk = _create_user_with_gold_bars(django_user_model, "gpvp_blk_atk")
    u_def, _ = _create_user_with_gold_bars(django_user_model, "gpvp_blk_def")
    g_atk = Guild.objects.create(
        name="防刷战报攻帮",
        founder=u_atk,
        is_active=True,
        silver=100_000,
        newbie_protection_until=now - timedelta(hours=1),
    )
    g_def = Guild.objects.create(
        name="防刷战报守帮",
        founder=u_def,
        is_active=True,
        silver=100_000,
        newbie_protection_until=now - timedelta(hours=1),
        defeat_protection_until=None,
    )
    m_atk_member = GuildMember.objects.create(guild=g_atk, user=u_atk, position="leader", is_active=True)
    GuildMember.objects.create(guild=g_def, user=u_def, position="leader", is_active=True)
    # 制造近 7 天成员重合（u_def 刚从 g_atk 转去 g_def）
    GuildMembershipHistory.objects.create(user=u_atk, guild=g_atk, joined_at=now - timedelta(days=10), left_at=None)
    GuildMembershipHistory.objects.create(
        user=u_def,
        guild=g_atk,
        joined_at=now - timedelta(days=10),
        left_at=now - timedelta(days=2),
        leave_reason="left",
    )
    GuildMembershipHistory.objects.create(user=u_def, guild=g_def, joined_at=now - timedelta(days=1), left_at=None)

    run = GuildRaidRun.objects.create(
        attacker_guild=g_atk,
        defender_guild=g_def,
        started_by=m_atk_member,
        status=GuildRaidRun.Status.MARCHING,
        selected_guest_count=1,
        guest_snapshots=[{"guest_id": 1, "name": "占位将", "level": 1}],
        troop_loadout={},
        battle_at=now - timedelta(seconds=1),
        return_at=now + timedelta(minutes=10),
        base_seed=1,
        rng_version=1,
        battle_engine_version="v1",
    )
    from battle.models import BattleReport

    fake_report = BattleReport.objects.create(
        manor=m_atk,
        opponent_name=g_def.name,
        winner="attacker",
        battle_type="guild_raid",
        starts_at=now,
        completed_at=now,
    )
    monkeypatch.setattr(guild_raids, "build_guest_snapshot_proxies", lambda *_a, **_k: [SimpleNamespace(id=1)])
    monkeypatch.setattr(guild_raids, "execute_battle", lambda *_a, **_k: fake_report)
    monkeypatch.setattr(guild_raids, "audit_battle_replay_metadata", lambda *_a, **_k: None)
    monkeypatch.setattr(guild_raids, "schedule_guild_raid_completion", lambda *_a, **_k: None)
    monkeypatch.setattr(guild_raids, "_schedule_guild_raid_report_messages", lambda *_a, **_k: None)
    monkeypatch.setattr(guild_raids, "reserve_guild_raid_loot", lambda **_k: (0, {}, {}))

    assert (
        guild_raids._process_guild_raid_battle_atomic(
            run,
            now=now,
            expected_report_owner_user_id=u_atk.id,
        )
        is True
    )
    g_def.refresh_from_db()
    run.refresh_from_db()
    # 命中反互刷拦截：守方不获赠免费 12h 战败护盾，且战报透出 blocked_reason
    assert g_def.defeat_protection_until is None
    assert "成员重合度过高" in run.blocked_reason
    payloads = guild_raid_messages._build_message_payloads(run, fake_report)
    assert len(payloads) == 2
    assert all(run.blocked_reason in p["body"] for p in payloads)


def test_guild_raid_loot_multiplier_rounding_and_constants_refresh(django_user_model, monkeypatch):
    import random

    from guilds.services import guild_raid_loot, guild_raid_rules

    u_atk, _ = _create_user_with_gold_bars(django_user_model, "gpvp_round_atk")
    u_def, _ = _create_user_with_gold_bars(django_user_model, "gpvp_round_def")
    g_atk = Guild.objects.create(name="精度攻帮", founder=u_atk, is_active=True, silver=50_000)
    g_def = Guild.objects.create(name="精度守帮", founder=u_def, is_active=True, silver=120_000)
    monkeypatch.setattr(guild_constants, "GUILD_PVP_SILVER_FLOOR", 20_000)
    monkeypatch.setattr(guild_constants, "GUILD_PVP_SILVER_LOOT_PERCENT", 20)
    monkeypatch.setattr(guild_constants, "GUILD_PVP_WAREHOUSE_LOOT_PERCENT", 0)
    monkeypatch.setattr(guild_constants, "GUILD_PVP_PAIR_WINDOW_SECONDS", 5400)
    monkeypatch.setattr(guild_constants, "GUILD_PVP_PAIR_MAX_BATTLES", 5)

    # 100_000 * 20 * 0.04 / 100 = 800（旧 int(20 * 0.04) 会被截断为 0）
    loot_silver, _, _ = guild_raid_loot.reserve_guild_raid_loot(
        attacker_guild=g_atk,
        defender_guild=g_def,
        guests=[],
        troop_loadout={},
        battle_report=SimpleNamespace(winner="attacker"),
        rng=random.Random(1),
        loot_multiplier=0.04,
    )
    assert loot_silver == 800

    # get_guild_pvp_anti_alt_rules 直接读取 guild_constants，无独立陈旧缓存
    rules = guild_raid_rules.get_guild_pvp_anti_alt_rules()
    assert rules["pair_window_seconds"] == 5400
    assert rules["pair_max_battles"] == 5

    # pair_window_seconds=0 回退默认 86400 而非静默钳制为 60s
    normalized = guild_constants.normalize_guild_rules({"pvp": {"pair_window_seconds": 0}})
    assert normalized["pvp"]["pair_window_seconds"] == 86400
    assert guild_raid_rules._format_pair_window_label(5400) == "近90分钟内"
    assert guild_raid_rules._format_pair_window_label(86400) == "近24小时内"
