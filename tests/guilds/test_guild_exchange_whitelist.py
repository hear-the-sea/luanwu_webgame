from __future__ import annotations

import pytest
from django.test import Client
from django.urls import reverse

import guilds.constants as guild_constants
from battle.models import TroopTemplate
from core.exceptions import GuildPermissionError, GuildWarehouseError
from gameplay.models import InventoryItem, ItemTemplate, Message, PlayerTroop
from gameplay.services.manor.core import ensure_manor
from guilds.models import (
    Guild,
    GuildExchangeLog,
    GuildExchangeRequest,
    GuildExchangeWhitelist,
    GuildMember,
    GuildTechnology,
    GuildWarehouse,
)
from guilds.services import guild as guild_service
from guilds.services.cavalry import CAVALRY_ITEM_KEY, CAVALRY_UNLOCK_TECH
from guilds.services.exchange_requests import submit_exchange_request
from guilds.services.exchange_whitelist import (
    WHITELIST_AUTO_APPROVE_NOTE,
    add_exchange_whitelist_item,
    load_exchange_whitelist_panel_data,
    remove_exchange_whitelist_item,
)
from guilds.services.warehouse import add_item_to_warehouse, get_warehouse_items

pytestmark = pytest.mark.django_db


@pytest.fixture
def whitelist_world(django_user_model):
    leader_user = django_user_model.objects.create_user(username="wl_leader", password="pass12345")
    admin_user = django_user_model.objects.create_user(username="wl_admin", password="pass12345")
    member_user = django_user_model.objects.create_user(username="wl_member", password="pass12345")
    other_member_user = django_user_model.objects.create_user(username="wl_other_member", password="pass12345")
    outsider_user = django_user_model.objects.create_user(username="wl_outsider", password="pass12345")

    ensure_manor(leader_user)
    ensure_manor(admin_user)
    member_manor = ensure_manor(member_user)
    other_manor = ensure_manor(other_member_user)
    ensure_manor(outsider_user)

    guild = Guild.objects.create(name="白名单帮会", founder=leader_user, silver=50_000, is_active=True)
    leader = GuildMember.objects.create(guild=guild, user=leader_user, position="leader", current_contribution=5000)
    admin = GuildMember.objects.create(guild=guild, user=admin_user, position="admin", current_contribution=5000)
    member = GuildMember.objects.create(guild=guild, user=member_user, position="member", current_contribution=1000)
    other_member = GuildMember.objects.create(
        guild=guild, user=other_member_user, position="member", current_contribution=1000
    )

    other_guild = Guild.objects.create(name="外帮白名单", founder=outsider_user, silver=10_000, is_active=True)
    outsider = GuildMember.objects.create(guild=other_guild, user=outsider_user, position="leader")
    from datetime import timedelta

    from django.utils import timezone

    eligible_joined_at = timezone.now() - timedelta(hours=73)
    GuildMember.objects.filter(pk__in=[leader.pk, admin.pk, member.pk, other_member.pk, outsider.pk]).update(
        joined_at=eligible_joined_at
    )
    for row in (leader, admin, member, other_member, outsider):
        row.refresh_from_db()

    ItemTemplate.objects.get_or_create(
        key="wl_item_a",
        defaults={"name": "玄玉灵丹", "effect_type": ItemTemplate.EffectType.TOOL, "is_usable": True},
    )
    ItemTemplate.objects.get_or_create(
        key="wl_item_b",
        defaults={"name": "碧水锦囊", "effect_type": ItemTemplate.EffectType.TOOL, "is_usable": True},
    )
    GuildWarehouse.objects.create(guild=guild, item_key="wl_item_a", quantity=1, contribution_cost=500)
    GuildWarehouse.objects.create(guild=guild, item_key="wl_item_b", quantity=2, contribution_cost=600)

    return {
        "guild": guild,
        "other_guild": other_guild,
        "leader": leader,
        "admin": admin,
        "member": member,
        "other_member": other_member,
        "outsider": outsider,
        "member_manor": member_manor,
        "other_manor": other_manor,
    }


def test_whitelist_direct_claim_and_zero_stock_persistence(whitelist_world):
    guild = whitelist_world["guild"]
    admin = whitelist_world["admin"]
    member = whitelist_world["member"]
    member_manor = whitelist_world["member_manor"]

    result = add_exchange_whitelist_item(guild, admin.user, "wl_item_a")
    assert result["created"] is True
    assert result["item_display_name"] == "玄玉灵丹"
    assert result["auto_approved_count"] == 0
    assert result["remaining_pending_count"] == 0
    assert GuildExchangeWhitelist.objects.filter(guild=guild, item_key="wl_item_a", added_by=admin.user).exists()

    # 白名单物品直接发放，不产生待审单，且库存清零删除仓库行后白名单仍保留
    log = submit_exchange_request(member, "wl_item_a", 1, note="忽略说明")
    assert isinstance(log, GuildExchangeLog)
    assert log.is_whitelist is True
    assert log.reviewed_by is None
    assert log.contribution_cost == 500
    assert not GuildExchangeRequest.objects.filter(guild=guild, member=member, item_key="wl_item_a").exists()
    assert not GuildWarehouse.objects.filter(guild=guild, item_key="wl_item_a").exists()
    assert GuildExchangeWhitelist.objects.filter(guild=guild, item_key="wl_item_a").exists()

    member.refresh_from_db()
    assert member.current_contribution == 500
    assert member.daily_exchange_count == 1
    assert InventoryItem.objects.get(manor=member_manor, template__key="wl_item_a").quantity == 1

    # 补货后无需重新配置，仍可直接免审领用
    add_item_to_warehouse(guild, "wl_item_a", 2, 500)
    log2 = submit_exchange_request(member, "wl_item_a", 1)
    assert isinstance(log2, GuildExchangeLog)
    assert log2.is_whitelist is True
    assert InventoryItem.objects.get(manor=member_manor, template__key="wl_item_a").quantity == 2

    # 移出白名单后恢复走审批流程
    member.current_contribution = 1000
    member.save(update_fields=["current_contribution"])
    removed = remove_exchange_whitelist_item(guild, admin.user, "wl_item_a")
    assert removed["removed"] is True
    req = submit_exchange_request(member, "wl_item_a", 1)
    assert isinstance(req, GuildExchangeRequest)
    assert req.status == "pending"

    # 重复移除幂等返回 removed=False
    assert remove_exchange_whitelist_item(guild, admin.user, "wl_item_a")["removed"] is False


def test_whitelist_rejects_gold_bar_and_supports_bloodthirsty_cavalry(whitelist_world):
    guild = whitelist_world["guild"]
    leader = whitelist_world["leader"]
    member = whitelist_world["member"]
    member_manor = whitelist_world["member_manor"]

    # 1. 金条已与银两/粮食一致，禁止兑换与加入免审批白名单
    ItemTemplate.objects.get_or_create(
        key="gold_bar", defaults={"name": "金条", "effect_type": ItemTemplate.EffectType.RESOURCE}
    )
    GuildWarehouse.objects.create(guild=guild, item_key="gold_bar", quantity=3, contribution_cost=800)
    with pytest.raises(GuildWarehouseError, match="不可设为领用白名单"):
        add_exchange_whitelist_item(guild, leader.user, "gold_bar")
    with pytest.raises(GuildWarehouseError, match="帮会金条禁止兑换"):
        submit_exchange_request(member, "gold_bar", 1)

    # 2. 嗜血铁骑免审直领
    TroopTemplate.objects.get_or_create(key=CAVALRY_ITEM_KEY, defaults={"name": "嗜血铁骑"})
    GuildTechnology.objects.create(guild=guild, tech_key=CAVALRY_UNLOCK_TECH, level=1)
    GuildWarehouse.objects.create(guild=guild, item_key=CAVALRY_ITEM_KEY, quantity=3, contribution_cost=100)
    add_exchange_whitelist_item(guild, leader.user, CAVALRY_ITEM_KEY)

    cavalry_log = submit_exchange_request(member, CAVALRY_ITEM_KEY, 1)
    assert isinstance(cavalry_log, GuildExchangeLog)
    assert cavalry_log.is_whitelist is True
    assert PlayerTroop.objects.get(manor=member_manor, troop_template__key=CAVALRY_ITEM_KEY).count == 1


def test_whitelist_direct_claim_enforces_reserved_contribution_and_limits(whitelist_world, monkeypatch):
    guild = whitelist_world["guild"]
    leader = whitelist_world["leader"]
    member = whitelist_world["member"]

    add_exchange_whitelist_item(guild, leader.user, "wl_item_a")

    # 先提交非白名单待审申请，预占 600 贡献，仅剩 400 可用贡献
    req_b = submit_exchange_request(member, "wl_item_b", 1)
    assert isinstance(req_b, GuildExchangeRequest)

    with pytest.raises(GuildWarehouseError, match="预占600"):
        submit_exchange_request(member, "wl_item_a", 1)

    # 每日次数上限（含今日待审）仍约束白名单直领
    member.current_contribution = 5000
    member.daily_exchange_count = guild_constants.DAILY_EXCHANGE_LIMIT - 1
    member.save(update_fields=["current_contribution", "daily_exchange_count"])
    with pytest.raises(GuildWarehouseError, match="今日兑换次数已达上限"):
        submit_exchange_request(member, "wl_item_a", 1)

    # 每周限购仍约束白名单直领
    member.daily_exchange_count = 0
    member.save(update_fields=["daily_exchange_count"])
    GuildWarehouse.objects.filter(guild=guild, item_key="wl_item_a").update(quantity=5)
    monkeypatch.setattr(
        "guilds.services.exchange_requests.get_weekly_personal_limit", lambda key: 1 if key == "wl_item_a" else 0
    )
    monkeypatch.setattr(
        "guilds.services.warehouse.get_weekly_personal_limit", lambda key: 1 if key == "wl_item_a" else 0
    )
    submit_exchange_request(member, "wl_item_a", 1)
    with pytest.raises(GuildWarehouseError, match="本周该物品兑换数量已达上限"):
        submit_exchange_request(member, "wl_item_a", 1)


def test_adding_to_whitelist_auto_approves_pending_requests_fifo_and_keeps_unfulfillable(
    whitelist_world, django_capture_on_commit_callbacks
):
    guild = whitelist_world["guild"]
    leader = whitelist_world["leader"]
    member = whitelist_world["member"]
    other_member = whitelist_world["other_member"]
    member_manor = whitelist_world["member_manor"]
    other_manor = whitelist_world["other_manor"]

    # 库存 2 件：第一单申请 3 件（不足，应跳过保留待审），第二单申请 2 件（可满足，应自动发放）
    GuildWarehouse.objects.filter(guild=guild, item_key="wl_item_a").update(quantity=2, contribution_cost=100)
    req_first = submit_exchange_request(member, "wl_item_a", 2)
    req_second = submit_exchange_request(other_member, "wl_item_a", 1)
    assert isinstance(req_first, GuildExchangeRequest)
    assert isinstance(req_second, GuildExchangeRequest)

    # 将库存减到 1 件，使第一单(2件)库存不足保留待审，第二单(1件)自动发放
    GuildWarehouse.objects.filter(guild=guild, item_key="wl_item_a").update(quantity=1)

    with django_capture_on_commit_callbacks(execute=True):
        result = add_exchange_whitelist_item(guild, leader.user, "wl_item_a")

    assert result["created"] is True
    assert result["auto_approved_count"] == 1
    assert result["remaining_pending_count"] == 1

    req_first.refresh_from_db()
    req_second.refresh_from_db()
    assert req_first.status == "pending"
    assert req_second.status == "approved"
    assert req_second.reviewed_by == leader.user
    assert req_second.review_note == WHITELIST_AUTO_APPROVE_NOTE

    assert not InventoryItem.objects.filter(manor=member_manor, template__key="wl_item_a").exists()
    assert InventoryItem.objects.get(manor=other_manor, template__key="wl_item_a").quantity == 1

    log = GuildExchangeLog.objects.get(guild=guild, member=other_member, item_key="wl_item_a")
    assert log.is_whitelist is True
    assert log.reviewed_by == leader.user
    assert Message.objects.filter(manor=other_manor, title="帮会领用申请已通过", body__contains="免审批白名单").exists()

    # 仍有待审单的成员在补货后不可绕过待审单重复直领同一物品
    add_item_to_warehouse(guild, "wl_item_a", 5, 100)
    with pytest.raises(GuildWarehouseError, match="等待审批"):
        submit_exchange_request(member, "wl_item_a", 1)


def test_whitelist_permissions_validation_and_cross_guild_isolation(whitelist_world):
    guild = whitelist_world["guild"]
    other_guild = whitelist_world["other_guild"]
    leader = whitelist_world["leader"]
    member = whitelist_world["member"]
    outsider = whitelist_world["outsider"]

    # 普通成员和外帮不可修改白名单
    with pytest.raises(GuildPermissionError):
        add_exchange_whitelist_item(guild, member.user, "wl_item_a")
    with pytest.raises(GuildPermissionError):
        remove_exchange_whitelist_item(guild, member.user, "wl_item_a")
    with pytest.raises(GuildPermissionError):
        add_exchange_whitelist_item(guild, outsider.user, "wl_item_a")

    # 禁止将红宝石、非法 key、不存在物品或不可兑换占位物品加入白名单
    ItemTemplate.objects.get_or_create(
        key="wl_unusable_ghost",
        defaults={"name": "不可用占位物", "effect_type": ItemTemplate.EffectType.TOOL, "is_usable": False},
    )
    GuildWarehouse.objects.create(guild=guild, item_key="wl_unusable_ghost", quantity=3, contribution_cost=100)
    for disallowed_key in ("red_ruby", "silver", "grain"):
        with pytest.raises(GuildWarehouseError, match="不可设为领用白名单"):
            add_exchange_whitelist_item(guild, leader.user, disallowed_key)

    # 即使存在历史遗留的银两/粮食白名单与待审批申请，也不允许提交直领或审批通过，且管理员可手动移除
    from importlib import import_module
    from types import SimpleNamespace

    from django.apps import apps
    from django.db import connection

    from guilds.services.exchange_requests import approve_exchange_request, load_exchange_requests_page_data

    GuildExchangeWhitelist.objects.create(guild=guild, item_key="silver", added_by=leader.user)
    with pytest.raises(GuildWarehouseError, match="帮会银两禁止兑换"):
        submit_exchange_request(member, "silver", 1_000)
    assert remove_exchange_whitelist_item(guild, leader.user, "silver")["removed"] is True

    legacy_wl = GuildExchangeWhitelist.objects.create(guild=guild, item_key="grain", added_by=leader.user)
    legacy_req = GuildExchangeRequest.objects.create(
        guild=guild, member=member, item_key="grain", quantity=2_000, contribution_cost=1, status="pending"
    )
    page_data = load_exchange_requests_page_data(guild, leader)
    matched = next(req for req in page_data["pending_requests"] if req.pk == legacy_req.pk)
    assert matched.can_approve is False
    with pytest.raises(GuildWarehouseError, match="帮会粮食禁止兑换"):
        approve_exchange_request(legacy_req, leader.user)

    migration_0056 = import_module("guilds.migrations.0056_disable_guild_silver_grain_exchange")
    migration_0056.cleanup_disabled_resource_exchanges(apps, SimpleNamespace(connection=connection))
    assert not GuildExchangeWhitelist.objects.filter(pk=legacy_wl.pk).exists()
    legacy_req.refresh_from_db()
    assert legacy_req.status == "cancelled"
    with pytest.raises(GuildWarehouseError, match="无效的物品标识"):
        add_exchange_whitelist_item(guild, leader.user, "../bad")
    with pytest.raises(GuildWarehouseError, match="不存在"):
        add_exchange_whitelist_item(guild, leader.user, "nonexistent_ghost_item_999")
    with pytest.raises(GuildWarehouseError, match="不可设为领用白名单"):
        add_exchange_whitelist_item(guild, leader.user, "wl_unusable_ghost")

    # 外帮配置白名单不影响本帮（非目录物品需外帮自身仓库有库存）
    GuildWarehouse.objects.create(guild=other_guild, item_key="wl_item_a", quantity=1, contribution_cost=500)
    add_exchange_whitelist_item(other_guild, outsider.user, "wl_item_a")
    req = submit_exchange_request(member, "wl_item_a", 1)
    assert isinstance(req, GuildExchangeRequest)
    assert req.status == "pending"

    # 解散帮会不可操作白名单
    guild_service.disband_guild(guild, leader.user)
    with pytest.raises(GuildWarehouseError, match="帮会已解散"):
        add_exchange_whitelist_item(guild, leader.user, "wl_item_a")


def test_whitelist_views_templates_and_catalog_ui(whitelist_world):
    guild = whitelist_world["guild"]
    member = whitelist_world["member"]

    leader_client = Client()
    assert leader_client.login(username="wl_leader", password="pass12345")
    member_client = Client()
    assert member_client.login(username="wl_member", password="pass12345")

    # 1. 普通成员访问审批页不显示白名单管理区，且 POST 白名单接口被管理装饰器拦截
    member_req_html = member_client.get(reverse("guilds:exchange_requests")).content.decode("utf-8")
    assert "免审批领用白名单" not in member_req_html
    resp_forbidden = member_client.post(
        reverse("guilds:add_exchange_whitelist"),
        {"item_key": "wl_item_a", "next": "warehouse"},
    )
    assert resp_forbidden.status_code == 302
    assert not GuildExchangeWhitelist.objects.filter(guild=guild, item_key="wl_item_a").exists()

    # 2. 帮主在仓库页一键设置白名单，保留页码返回；仓库页文案已统一为“帮会仓库”
    resp_add = leader_client.post(
        reverse("guilds:add_exchange_whitelist"),
        {"item_key": "wl_item_a", "next": "warehouse", "page": "2"},
    )
    assert resp_add.status_code == 302
    assert resp_add.url == f"{reverse('guilds:warehouse')}?page=2"
    assert GuildExchangeWhitelist.objects.filter(guild=guild, item_key="wl_item_a").exists()

    # 帮主在审批页提前添加零库存目录物品（如 soul_container）
    resp_preconfig = leader_client.post(
        reverse("guilds:add_exchange_whitelist"),
        {"item_key": "soul_container", "next": "https://evil.example/"},
    )
    assert resp_preconfig.status_code == 302
    assert resp_preconfig.url == reverse("guilds:exchange_requests")
    assert GuildExchangeWhitelist.objects.filter(guild=guild, item_key="soul_container").exists()

    # 3. 资产页渲染验证：白名单物品展示“免审批”与“立即兑换”，且帮主可见切换按钮，成员不可见
    items_data = get_warehouse_items(guild, member=member)
    by_key = {item.item_key: item for item in items_data["items"]}
    assert by_key["wl_item_a"].is_whitelisted is True
    assert by_key["wl_item_b"].is_whitelisted is False

    leader_wh_html = leader_client.get(reverse("guilds:warehouse")).content.decode("utf-8")
    assert "帮会仓库" in leader_wh_html
    assert "帮会资产" not in leader_wh_html
    assert "免审批" in leader_wh_html
    assert "立即兑换" in leader_wh_html
    assert "移出免审白名单" in leader_wh_html
    assert "设为免审批" in leader_wh_html

    member_wh_html = member_client.get(reverse("guilds:warehouse")).content.decode("utf-8")
    assert "帮会仓库" in member_wh_html
    assert "帮会资产" not in member_wh_html
    assert "立即兑换" in member_wh_html
    assert "移出免审白名单" not in member_wh_html
    assert "设为免审批" not in member_wh_html

    # 4. 审批页白名单面板渲染：零库存白名单显示“暂无库存（保留配置）”，且目录不再重复列出已配置项
    panel_data = load_exchange_whitelist_panel_data(guild)
    assert panel_data["whitelist_count"] == 2
    candidate_keys = {opt["item_key"] for group in panel_data["whitelist_candidate_groups"] for opt in group["options"]}
    assert "wl_item_a" not in candidate_keys
    assert "soul_container" not in candidate_keys
    assert "silver" not in candidate_keys
    assert "grain" not in candidate_keys
    assert "gold_bar" not in candidate_keys
    assert "bloodthirsty_cavalry" in candidate_keys
    # 已停产且零库存的旧版物品不应污染预配置下拉目录
    assert "resource_pack_silver" not in candidate_keys
    assert "guild_guard_box_basic" not in candidate_keys

    leader_req_html = leader_client.get(reverse("guilds:exchange_requests")).content.decode("utf-8")
    assert "免审批领用白名单（2）" in leader_req_html
    assert "暂无库存（保留配置）" in leader_req_html

    # 5. 普通成员通过视图直接兑换白名单物品，兑换记录显示“免审批”
    resp_exchange = member_client.post(
        reverse("guilds:exchange_item", args=["wl_item_a"]),
        {"quantity": 1, "page": 1},
    )
    assert resp_exchange.status_code == 302
    assert GuildExchangeLog.objects.filter(guild=guild, member=member, item_key="wl_item_a", is_whitelist=True).exists()

    logs_html = member_client.get(reverse("guilds:exchange_logs")).content.decode("utf-8")
    assert "免审批" in logs_html

    # 6. 帮主在审批页移除白名单
    resp_remove = leader_client.post(
        reverse("guilds:remove_exchange_whitelist"),
        {"item_key": "soul_container", "next": "exchange_requests"},
    )
    assert resp_remove.status_code == 302
    assert resp_remove.url == reverse("guilds:exchange_requests")
    assert not GuildExchangeWhitelist.objects.filter(guild=guild, item_key="soul_container").exists()


def test_whitelist_rejects_out_of_stock_non_catalog_and_paid_equipment_items(whitelist_world):
    guild = whitelist_world["guild"]
    leader = whitelist_world["leader"]

    ItemTemplate.objects.get_or_create(
        key="wl_oos_usable",
        defaults={"name": "缺货可用丹", "effect_type": ItemTemplate.EffectType.TOOL, "is_usable": True},
    )
    ItemTemplate.objects.get_or_create(
        key="wl_oos_equip",
        defaults={"name": "缺货装备", "effect_type": "equip_weapon", "is_usable": False},
    )
    ItemTemplate.objects.get_or_create(
        key="wl_paid_equip",
        defaults={"name": "付费装备", "effect_type": "equip_weapon", "is_usable": False},
    )
    ItemTemplate.objects.get_or_create(
        key="wl_free_equip",
        defaults={"name": "免费战利品装备", "effect_type": "equip_weapon", "is_usable": False},
    )
    GuildWarehouse.objects.create(guild=guild, item_key="wl_paid_equip", quantity=1, contribution_cost=100)
    GuildWarehouse.objects.create(guild=guild, item_key="wl_free_equip", quantity=1, contribution_cost=0)

    with pytest.raises(GuildWarehouseError, match="不可设为领用白名单"):
        add_exchange_whitelist_item(guild, leader.user, "wl_oos_usable")
    with pytest.raises(GuildWarehouseError, match="不可设为领用白名单"):
        add_exchange_whitelist_item(guild, leader.user, "wl_oos_equip")
    with pytest.raises(GuildWarehouseError, match="不可设为领用白名单"):
        add_exchange_whitelist_item(guild, leader.user, "wl_paid_equip")

    result = add_exchange_whitelist_item(guild, leader.user, "wl_free_equip")
    assert result["created"] is True
    assert GuildExchangeWhitelist.objects.filter(guild=guild, item_key="wl_free_equip").exists()
