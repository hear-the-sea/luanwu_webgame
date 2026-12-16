from __future__ import annotations

from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from core.exceptions import GameError, InsufficientStockError, ItemNotUsableError
from gameplay.models import Building, InventoryItem, ItemTemplate, PlayerTechnology, UpgradeSpeedupDailyUsage
from gameplay.services.inventory.core import add_item_to_inventory, get_item_quantity
from gameplay.services.inventory.use import use_inventory_item
from gameplay.services.manor.core import cancel_building_upgrade, get_manor
from gameplay.services.technology import calculate_upgrade_cost, cancel_technology_upgrade
from gameplay.services.upgrade_speedup import (
    UPGRADE_SPEEDUP_CARD_KEY,
    UPGRADE_SPEEDUP_DAILY_LIMIT,
    UPGRADE_SPEEDUP_SHOP_PRICE,
    get_upgrade_speedup_state,
    speedup_building_upgrade,
    speedup_technology_upgrade,
)
from trade.services.shop_service import buy_item, get_sellable_inventory, get_shop_items_for_display


def _ensure_speedup_card_template() -> ItemTemplate:
    template, _ = ItemTemplate.objects.update_or_create(
        key=UPGRADE_SPEEDUP_CARD_KEY,
        defaults={
            "name": "建筑科技加速卡",
            "description": "班门急令，匠心催工。每张可减少建筑或科技升级时间1小时（每日全庄园共用限用8张）。",
            "effect_type": ItemTemplate.EffectType.TOOL,
            "category": "utility_item",
            "subcategory": "manor_utility",
            "rarity": "blue",
            "tradeable": False,
            "default_bound": True,
            "price": 0,
            "storage_space": 25,
            "is_usable": False,
            "image": "recruitment_speedup_card.png",
            "effect_payload": {"action": "speedup_upgrade", "seconds": 3600},
        },
    )
    return template


def _grant_speedup_cards(manor, quantity: int) -> InventoryItem:
    _ensure_speedup_card_template()
    return add_item_to_inventory(manor, UPGRADE_SPEEDUP_CARD_KEY, quantity)


def _start_mock_building_upgrade(
    manor,
    *,
    building_key: str = "tax_office",
    remaining_seconds: int = 10800,
    now=None,
) -> Building:
    current_time = now or timezone.now()
    building = manor.buildings.select_related("building_type").get(building_type__key=building_key)
    building.is_upgrading = True
    building.upgrade_complete_at = current_time + timedelta(seconds=remaining_seconds)
    building.save(update_fields=["is_upgrading", "upgrade_complete_at"])
    return building


def _start_mock_tech_upgrade(
    manor,
    *,
    tech_key: str = "architecture",
    level: int = 1,
    remaining_seconds: int = 10800,
    now=None,
) -> PlayerTechnology:
    current_time = now or timezone.now()
    tech, _ = PlayerTechnology.objects.update_or_create(
        manor=manor,
        tech_key=tech_key,
        defaults={
            "level": level,
            "is_upgrading": True,
            "upgrade_complete_at": current_time + timedelta(seconds=remaining_seconds),
        },
    )
    return tech


@pytest.mark.django_db
def test_shop_buy_speedup_card_costs_150k_is_bound_and_not_sellable_or_direct_usable(django_user_model):
    _ensure_speedup_card_template()
    user = django_user_model.objects.create_user(username="speedup_shop_user", password="password123")
    manor = get_manor(user)
    manor.silver = 500_000
    manor.save(update_fields=["silver"])

    shop_items = get_shop_items_for_display()
    card_entry = next((item for item in shop_items if item.key == UPGRADE_SPEEDUP_CARD_KEY), None)
    assert card_entry is not None
    assert card_entry.price == UPGRADE_SPEEDUP_SHOP_PRICE
    assert card_entry.stock == -1

    prestige_before = manor.prestige
    result = buy_item(manor, UPGRADE_SPEEDUP_CARD_KEY, 2)
    assert result["total_cost"] == 300_000

    manor.refresh_from_db()
    assert manor.silver == 200_000
    assert manor.prestige == prestige_before

    inv = InventoryItem.objects.get(manor=manor, template__key=UPGRADE_SPEEDUP_CARD_KEY)
    assert inv.quantity == 2
    assert inv.bound_quantity == 2
    assert inv.unbound_quantity == 0

    sellable_keys = [entry.inventory_item.template.key for entry in get_sellable_inventory(manor)]
    assert UPGRADE_SPEEDUP_CARD_KEY not in sellable_keys

    with pytest.raises(ItemNotUsableError):
        use_inventory_item(inv, manor=manor)


@pytest.mark.django_db
def test_speedup_building_reduces_time_and_completes_with_prestige(django_user_model):
    user = django_user_model.objects.create_user(username="speedup_bldg_user", password="password123")
    manor = get_manor(user)
    _grant_speedup_cards(manor, 5)

    now = timezone.now()
    building = manor.buildings.select_related("building_type").get(building_type__key="tax_office")
    initial_level = building.level
    building.is_upgrading = True
    building.upgrade_complete_at = now + timedelta(hours=3, minutes=30)
    building.save(update_fields=["is_upgrading", "upgrade_complete_at"])

    # 使用 2 张卡：剩余从 3h30m 变为 1h30m
    res1 = speedup_building_upgrade(manor, building.pk, quantity=2, now=now)
    assert res1["completed"] is False
    assert res1["cards_consumed"] == 2
    assert res1["daily_used"] == 2
    assert res1["daily_remaining"] == UPGRADE_SPEEDUP_DAILY_LIMIT - 2
    building.refresh_from_db()
    assert building.is_upgrading is True
    assert building.level == initial_level
    assert building.upgrade_complete_at == now + timedelta(hours=1, minutes=30)
    assert get_item_quantity(manor, UPGRADE_SPEEDUP_CARD_KEY) == 3

    # 剩余 1h30m 提交 5 张卡：自动截断只扣 2 张并立即完成升级
    prestige_spent_before = manor.prestige_silver_spent
    expected_silver_for_prestige = int(building.next_level_cost().get("silver", 0))
    res2 = speedup_building_upgrade(manor, building.pk, quantity=5, now=now)
    assert res2["completed"] is True
    assert res2["free_settlement"] is False
    assert res2["cards_consumed"] == 2
    assert res2["new_level"] == initial_level + 1
    assert res2["daily_used"] == 4

    building.refresh_from_db()
    manor.refresh_from_db()
    assert building.is_upgrading is False
    assert building.upgrade_complete_at is None
    assert building.level == initial_level + 1
    assert get_item_quantity(manor, UPGRADE_SPEEDUP_CARD_KEY) == 1
    assert manor.prestige_silver_spent == prestige_spent_before + expected_silver_for_prestige


@pytest.mark.django_db
def test_speedup_technology_reduces_time_and_completes_with_prestige(django_user_model):
    user = django_user_model.objects.create_user(username="speedup_tech_user", password="password123")
    manor = get_manor(user)
    _grant_speedup_cards(manor, 4)

    now = timezone.now()
    tech = _start_mock_tech_upgrade(manor, tech_key="architecture", level=2, remaining_seconds=5400, now=now)
    expected_cost = calculate_upgrade_cost("architecture", 2)
    prestige_spent_before = manor.prestige_silver_spent

    res1 = speedup_technology_upgrade(manor, "architecture", quantity=1, now=now)
    assert res1["completed"] is False
    assert res1["cards_consumed"] == 1
    tech.refresh_from_db()
    assert tech.is_upgrading is True
    assert tech.level == 2
    assert tech.upgrade_complete_at == now + timedelta(seconds=1800)

    # 剩余 30 分钟提交 3 张，自动截断只扣 1 张立即完成
    res2 = speedup_technology_upgrade(manor, "architecture", quantity=3, now=now)
    assert res2["completed"] is True
    assert res2["cards_consumed"] == 1
    assert res2["new_level"] == 3

    tech.refresh_from_db()
    manor.refresh_from_db()
    assert tech.is_upgrading is False
    assert tech.upgrade_complete_at is None
    assert tech.level == 3
    assert get_item_quantity(manor, UPGRADE_SPEEDUP_CARD_KEY) == 2
    assert manor.prestige_silver_spent == prestige_spent_before + expected_cost


@pytest.mark.django_db
def test_speedup_already_due_upgrade_is_free_and_does_not_consume_card_or_quota(django_user_model):
    user = django_user_model.objects.create_user(username="speedup_due_user", password="password123")
    manor = get_manor(user)
    _grant_speedup_cards(manor, 1)

    now = timezone.now()
    building = manor.buildings.select_related("building_type").get(building_type__key="farm")
    initial_level = building.level
    building.is_upgrading = True
    building.upgrade_complete_at = now - timedelta(seconds=5)
    building.save(update_fields=["is_upgrading", "upgrade_complete_at"])

    res = speedup_building_upgrade(manor, building.pk, quantity=1, now=now)
    assert res["completed"] is True
    assert res["free_settlement"] is True
    assert res["cards_consumed"] == 0
    assert res["daily_used"] == 0

    building.refresh_from_db()
    assert building.level == initial_level + 1
    assert building.is_upgrading is False
    assert get_item_quantity(manor, UPGRADE_SPEEDUP_CARD_KEY) == 1
    assert not UpgradeSpeedupDailyUsage.objects.filter(manor=manor).exists()


@pytest.mark.django_db
def test_daily_limit_is_shared_between_building_and_tech_and_resets_next_day(django_user_model):
    user = django_user_model.objects.create_user(username="speedup_limit_user", password="password123")
    manor = get_manor(user)
    _grant_speedup_cards(manor, 20)

    day1 = timezone.now().replace(hour=12, minute=0, second=0, microsecond=0)
    building = _start_mock_building_upgrade(manor, building_key="tax_office", remaining_seconds=20 * 3600, now=day1)
    _start_mock_tech_upgrade(manor, tech_key="march_art", level=1, remaining_seconds=20 * 3600, now=day1)

    # 建筑用 5 张
    speedup_building_upgrade(manor, building.pk, quantity=5, now=day1)
    # 科技想用 4 张但今日仅剩 3 张 -> 拒绝
    with pytest.raises(GameError, match="今日最多还可再使用 3 张"):
        speedup_technology_upgrade(manor, "march_art", quantity=4, now=day1)

    # 科技用 3 张 -> 合计 8 张达上限
    res = speedup_technology_upgrade(manor, "march_art", quantity=3, now=day1)
    assert res["daily_used"] == UPGRADE_SPEEDUP_DAILY_LIMIT
    assert res["daily_remaining"] == 0

    # 第 9 张无论建筑还是科技都拒绝且不扣卡
    cards_before = get_item_quantity(manor, UPGRADE_SPEEDUP_CARD_KEY)
    with pytest.raises(GameError, match="今日建筑/科技加速次数已达上限"):
        speedup_building_upgrade(manor, building.pk, quantity=1, now=day1)
    with pytest.raises(GameError, match="今日建筑/科技加速次数已达上限"):
        speedup_technology_upgrade(manor, "march_art", quantity=1, now=day1)
    assert get_item_quantity(manor, UPGRADE_SPEEDUP_CARD_KEY) == cards_before

    # 取消已加速的升级不会返还已用加速卡或今日额度
    assert cancel_building_upgrade(manor, building.pk) is True
    assert cancel_technology_upgrade(manor, "march_art") is True
    assert get_item_quantity(manor, UPGRADE_SPEEDUP_CARD_KEY) == cards_before
    assert get_upgrade_speedup_state(manor, now=day1)["daily_remaining"] == 0

    # 次日自然重置，可重新使用
    day2 = day1 + timedelta(days=1)
    building2 = _start_mock_building_upgrade(manor, building_key="farm", remaining_seconds=5 * 3600, now=day2)
    assert get_upgrade_speedup_state(manor, now=day2)["daily_remaining"] == UPGRADE_SPEEDUP_DAILY_LIMIT
    res_day2 = speedup_building_upgrade(manor, building2.pk, quantity=2, now=day2)
    assert res_day2["daily_used"] == 2
    assert res_day2["daily_remaining"] == UPGRADE_SPEEDUP_DAILY_LIMIT - 2


@pytest.mark.django_db
def test_speedup_rejects_invalid_state_insufficient_cards_and_other_manor(django_user_model):
    user1 = django_user_model.objects.create_user(username="speedup_owner", password="password123")
    user2 = django_user_model.objects.create_user(username="speedup_other", password="password123")
    manor1 = get_manor(user1)
    manor2 = get_manor(user2)

    idle_building = manor1.buildings.first()
    assert idle_building is not None
    with pytest.raises(GameError, match="未在升级中"):
        speedup_building_upgrade(manor1, idle_building.pk, quantity=1)
    with pytest.raises(GameError, match="未在升级中"):
        speedup_technology_upgrade(manor1, "architecture", quantity=1)

    upgrading = _start_mock_building_upgrade(manor1, building_key="tax_office", remaining_seconds=7200)
    with pytest.raises(InsufficientStockError):
        speedup_building_upgrade(manor1, upgrading.pk, quantity=1)

    _grant_speedup_cards(manor2, 2)
    with pytest.raises(GameError, match="未在升级中"):
        speedup_building_upgrade(manor2, upgrading.pk, quantity=1)

    with pytest.raises(GameError, match="正整数"):
        speedup_building_upgrade(manor1, upgrading.pk, quantity=0)


@pytest.mark.django_db
def test_views_render_speedup_buttons_and_handle_post_requests(client, django_user_model):
    user = django_user_model.objects.create_user(username="speedup_ui_user", password="password123")
    manor = get_manor(user)
    _grant_speedup_cards(manor, 4)

    building = _start_mock_building_upgrade(manor, building_key="tax_office", remaining_seconds=3 * 3600)
    _start_mock_tech_upgrade(manor, tech_key="architecture", level=1, remaining_seconds=3 * 3600)

    client.force_login(user)

    # 1. 庄园首页保持简洁，不展示加速按钮（仅在建筑/科技页展示）
    home_resp = client.get(reverse("home"))
    assert home_resp.status_code == 200
    home_html = home_resp.content.decode("utf-8")
    assert reverse("gameplay:speedup_building_upgrade", args=[building.pk]) not in home_html
    assert reverse("gameplay:speedup_technology_upgrade", args=["architecture"]) not in home_html
    assert "data-upgrade-speedup-trigger" not in home_html
    assert "upgrade-speedup.js" not in home_html

    # 2. 建筑页面渲染加速按钮
    dash_resp = client.get(reverse("gameplay:buildings_category", args=["resource"]))
    assert dash_resp.status_code == 200
    dash_html = dash_resp.content.decode("utf-8")
    assert reverse("gameplay:speedup_building_upgrade", args=[building.pk]) in dash_html
    assert 'data-card-count="4"' in dash_html

    # 3. 科技页面渲染加速按钮
    tech_resp = client.get(f"{reverse('gameplay:technology')}?tab=basic")
    assert tech_resp.status_code == 200
    tech_html = tech_resp.content.decode("utf-8")
    assert reverse("gameplay:speedup_technology_upgrade", args=["architecture"]) in tech_html

    # 4. 商铺按名称搜索可命中 150,000 银两加速卡
    shop_resp = client.get(f"{reverse('trade:trade')}?tab=shop&view=buy&q=建筑科技加速卡")
    assert shop_resp.status_code == 200
    shop_html = shop_resp.content.decode("utf-8")
    assert "建筑科技加速卡" in shop_html
    assert "150000 银两" in shop_html

    # 5. POST 加速建筑 1 张
    post_bldg = client.post(
        reverse("gameplay:speedup_building_upgrade", args=[building.pk]),
        {"quantity": "1", "next": reverse("home")},
        follow=True,
    )
    assert post_bldg.status_code == 200
    assert "已使用 1 张建筑科技加速卡" in post_bldg.content.decode("utf-8")

    # 5. POST 加速科技 2 张
    post_tech = client.post(
        reverse("gameplay:speedup_technology_upgrade", args=["architecture"]),
        {"quantity": "2", "tab": "basic", "next": f"{reverse('gameplay:technology')}?tab=basic"},
        follow=True,
    )
    assert post_tech.status_code == 200
    assert "已使用 2 张建筑科技加速卡" in post_tech.content.decode("utf-8")
    assert get_item_quantity(manor, UPGRADE_SPEEDUP_CARD_KEY) == 1


@pytest.mark.django_db
def test_free_only_protects_against_client_clock_skew_and_rejects_float_quantity(django_user_model):
    user = django_user_model.objects.create_user(username="speedup_clock_skew", password="password123")
    manor = get_manor(user)
    _grant_speedup_cards(manor, 3)

    now = timezone.now()
    building = _start_mock_building_upgrade(manor, building_key="tax_office", remaining_seconds=5, now=now)
    _start_mock_tech_upgrade(manor, tech_key="architecture", level=1, remaining_seconds=5, now=now)

    # 客户端时钟偏快时发起 free_only=True，服务端尚未到点必须拒绝且绝不扣卡或扣每日额度
    with pytest.raises(GameError, match="未消耗建筑科技加速卡"):
        speedup_building_upgrade(manor, building.pk, quantity=0, free_only=True, now=now)
    with pytest.raises(GameError, match="未消耗建筑科技加速卡"):
        speedup_technology_upgrade(manor, "architecture", quantity=0, free_only=True, now=now)
    assert get_item_quantity(manor, UPGRADE_SPEEDUP_CARD_KEY) == 3
    assert get_upgrade_speedup_state(manor, now=now)["daily_used"] == 0

    # 编程调用传入浮点数应直接拒绝
    with pytest.raises(GameError, match="正整数"):
        speedup_building_upgrade(manor, building.pk, quantity=1.5, now=now)  # type: ignore[arg-type]

    # 真正到点后 free_only=True 允许免费结算完成且不扣卡
    due_now = now + timedelta(seconds=10)
    res_bldg = speedup_building_upgrade(manor, building.pk, quantity=0, free_only=True, now=due_now)
    res_tech = speedup_technology_upgrade(manor, "architecture", quantity=0, free_only=True, now=due_now)
    assert res_bldg["free_settlement"] is True and res_bldg["cards_consumed"] == 0
    assert res_tech["free_settlement"] is True and res_tech["cards_consumed"] == 0
    assert get_item_quantity(manor, UPGRADE_SPEEDUP_CARD_KEY) == 3
