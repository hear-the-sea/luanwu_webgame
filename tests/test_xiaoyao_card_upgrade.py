from __future__ import annotations

import random
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from django.apps import apps
from django.conf import settings
from django.contrib.messages import get_messages
from django.core.files.storage import FileSystemStorage
from django.db import connection
from django.urls import reverse
from PIL import Image

from core.exceptions import BuildingMaxLevelError, GameError, InsufficientStockError, ItemNotUsableError
from core.game_data.item_catalog import load_item_templates_payload
from core.utils.yaml_validators import validate_auction_items, validate_item_templates
from gameplay.constants import BUILDING_MAX_LEVELS, BuildingKeys
from gameplay.models import Building, BuildingType, InventoryItem, ItemTemplate
from gameplay.services.inventory.use import use_inventory_item
from gameplay.services.manor.core import quote_building_upgrade
from gameplay.services.xiaoyao_upgrade import (
    XIAOYAO_CARD_ITEM_KEY,
    XIAOYAO_CARD_MIN_BUILDING_LEVEL,
    calculate_xiaoyao_card_upgrade_cost,
    get_xiaoyao_card_upgrade_state,
    upgrade_xiaoyao_with_cards,
)
from guests.models import Guest, GuestArchetype, GuestRarity, GuestStatus, GuestTemplate
from guests.services.vacation import move_guest_to_xiaoyao
from trade.services.auction_config import get_auction_config, reload_auction_config, select_round_lineup

migration_0386 = import_module("gameplay.migrations.0386_xiaoyao_card_item_and_description")


def _set_xiaoyao_level(manor, level: int, *, is_upgrading: bool = False) -> Building:
    building = manor.buildings.select_related("building_type").get(building_type__key=BuildingKeys.XIAOYAO_SHANZHUANG)
    building.level = level
    building.is_upgrading = is_upgrading
    building.save(update_fields=["level", "is_upgrading"])
    manor.invalidate_building_cache()
    return building


def _ensure_xiaoyao_card_template() -> ItemTemplate:
    tpl, _ = ItemTemplate.objects.update_or_create(
        key=XIAOYAO_CARD_ITEM_KEY,
        defaults={
            "name": "逍遥卡",
            "description": "满10级逍遥山庄突破升级道具",
            "effect_type": ItemTemplate.EffectType.TOOL,
            "category": "utility_item",
            "subcategory": "manor_utility",
            "rarity": "purple",
            "tradeable": True,
            "default_bound": False,
            "price": 50000,
            "storage_space": 50,
            "is_usable": False,
            "effect_payload": {"action": "upgrade_xiaoyao_shanzhuang"},
        },
    )
    return tpl


def _grant_xiaoyao_cards(
    manor,
    quantity: int,
    *,
    bound_quantity: int = 0,
    storage_location: str = InventoryItem.StorageLocation.WAREHOUSE,
) -> InventoryItem:
    tpl = _ensure_xiaoyao_card_template()
    item, created = InventoryItem.objects.get_or_create(
        manor=manor,
        template=tpl,
        storage_location=storage_location,
        defaults={"quantity": quantity, "bound_quantity": bound_quantity},
    )
    if not created:
        item.quantity = quantity
        item.bound_quantity = bound_quantity
        item.save(update_fields=["quantity", "bound_quantity"])
    return item


def _create_guest(manor, key: str) -> Guest:
    template, _ = GuestTemplate.objects.get_or_create(
        key=key,
        defaults={
            "name": key,
            "archetype": GuestArchetype.MILITARY,
            "rarity": GuestRarity.GRAY,
            "is_world_unique": False,
        },
    )
    return Guest.objects.create(manor=manor, template=template)


def test_xiaoyao_card_yaml_schema_icon_and_auction_config():
    data_dir = Path(settings.BASE_DIR) / "data"
    items_payload = load_item_templates_payload(data_dir / "item_templates.yaml")
    assert validate_item_templates(items_payload).is_valid

    entries = {row["key"]: row for row in items_payload["items"]}
    entry = entries[XIAOYAO_CARD_ITEM_KEY]
    assert entry["name"] == "逍遥卡"
    assert entry["effect_type"] == "tool"
    assert entry["category"] == "utility_item"
    assert entry["subcategory"] == "manor_utility"
    assert entry["rarity"] == "purple"
    assert entry["tradeable"] is True
    assert entry["is_usable"] is False
    assert entry["image"] == "xiaoyao_card.png"
    assert entry["effect_payload"] == {"action": "upgrade_xiaoyao_shanzhuang"}

    icon_path = data_dir / "images" / "items" / "xiaoyao_card.png"
    assert icon_path.exists()
    with Image.open(icon_path) as img:
        assert img.format == "PNG"
        assert img.size == (1024, 1024)

    auction_raw = yaml.safe_load((data_dir / "auction_items.yaml").read_text(encoding="utf-8"))
    assert validate_auction_items(auction_raw, item_keys=set(entries)).is_valid

    reload_auction_config()
    cfg = get_auction_config()
    by_key = {item.item_key: item for item in cfg.items if item.enabled}
    assert XIAOYAO_CARD_ITEM_KEY in by_key
    auc = by_key[XIAOYAO_CARD_ITEM_KEY]
    assert auc.pool == ""
    assert (auc.slots, auc.quantity_per_slot, auc.bundle_quantity, auc.starting_price, auc.min_increment) == (
        1,
        2,
        1,
        10,
        1,
    )

    enabled = [item for item in cfg.items if item.enabled]
    for round_number in (1, 2, 3):
        _theme, lineup = select_round_lineup(
            enabled,
            pools=cfg.pools,
            themes=cfg.themes,
            round_number=round_number,
            rng=random.Random(100 + round_number),
        )
        assert XIAOYAO_CARD_ITEM_KEY in {item.item_key for item in lineup}

    market_rules = yaml.safe_load((data_dir / "trade_market_rules.yaml").read_text(encoding="utf-8"))
    assert market_rules["pricing"]["reference_price_overrides"][XIAOYAO_CARD_ITEM_KEY] == 1_200_000


@pytest.mark.django_db
def test_migration_0386_idempotent_creates_item_webp_and_syncs_building_description(tmp_path, monkeypatch):
    storage = FileSystemStorage(location=tmp_path / "media")
    monkeypatch.setattr(migration_0386, "default_storage", storage)

    ItemTemplate.objects.filter(key=XIAOYAO_CARD_ITEM_KEY).delete()
    bt, _ = BuildingType.objects.get_or_create(
        key=BuildingKeys.XIAOYAO_SHANZHUANG,
        defaults={"name": "逍遥山庄", "category": "special", "description": "旧说明"},
    )
    bt.description = "旧说明"
    bt.save(update_fields=["description"])

    schema = SimpleNamespace(connection=connection)
    for _ in range(2):
        migration_0386.apply_xiaoyao_card_item_and_description(apps, schema)

    tpl = ItemTemplate.objects.get(key=XIAOYAO_CARD_ITEM_KEY)
    assert tpl.name == "逍遥卡"
    assert tpl.rarity == "purple"
    assert tpl.tradeable is True
    assert tpl.is_usable is False
    assert tpl.image.name.startswith("items/") and tpl.image.name.endswith(".webp")
    with storage.open(tpl.image.name, "rb") as stream, Image.open(stream) as img:
        assert img.format == "WEBP"
        img.verify()

    bt.refresh_from_db()
    assert "逍遥卡" in bt.description


@pytest.mark.django_db
def test_xiaoyao_card_upgrade_rules_escalation_binding_and_capacity(manor_factory):
    manor, _user = manor_factory(username="xiaoyao_card_rules")
    assert XIAOYAO_CARD_MIN_BUILDING_LEVEL == BUILDING_MAX_LEVELS[BuildingKeys.XIAOYAO_SHANZHUANG] == 10

    # 未满 10 级禁止使用，且不扣卡
    _set_xiaoyao_level(manor, 9)
    item = _grant_xiaoyao_cards(manor, 5)
    assert item.can_use_in_warehouse is False
    assert item.warehouse_use_hint == "请在建筑列表或逍遥山庄页面使用"
    assert "逍遥山庄满10级后" in item.effect_summary
    with pytest.raises(ItemNotUsableError):
        use_inventory_item(item, manor)
    with pytest.raises(GameError, match="满级 10 级"):
        upgrade_xiaoyao_with_cards(manor)
    item.refresh_from_db()
    assert item.quantity == 5

    # 正在常规升级中禁止使用
    _set_xiaoyao_level(manor, 10, is_upgrading=True)
    with pytest.raises(GameError, match="常规升级中"):
        upgrade_xiaoyao_with_cards(manor)

    # 满 10 级后连续使用：10→11 耗 1，11→12 耗 2，12→13 耗 3（共 6 张）
    # 同时验证优先消耗绑定卡，且不消耗藏宝阁中的逍遥卡
    building = _set_xiaoyao_level(manor, 10, is_upgrading=False)
    _grant_xiaoyao_cards(manor, 9, bound_quantity=2, storage_location=InventoryItem.StorageLocation.WAREHOUSE)
    treasury_item = _grant_xiaoyao_cards(
        manor, 10, bound_quantity=0, storage_location=InventoryItem.StorageLocation.TREASURY
    )

    assert calculate_xiaoyao_card_upgrade_cost(10) == 1
    assert calculate_xiaoyao_card_upgrade_cost(11) == 2
    assert calculate_xiaoyao_card_upgrade_cost(12) == 3

    res1 = upgrade_xiaoyao_with_cards(manor)
    assert (res1["previous_level"], res1["new_level"], res1["cards_consumed"], res1["next_required_cards"]) == (
        10,
        11,
        1,
        2,
    )
    building.refresh_from_db()
    assert building.level == 11
    assert manor.xiaoyao_capacity == 11
    wh_item = InventoryItem.objects.get(
        manor=manor, template__key=XIAOYAO_CARD_ITEM_KEY, storage_location=InventoryItem.StorageLocation.WAREHOUSE
    )
    assert (wh_item.quantity, wh_item.bound_quantity) == (8, 1)

    # 突破至 11 级后，常规建筑升级依然被拦截
    with pytest.raises(BuildingMaxLevelError):
        quote_building_upgrade(manor, building)

    res2 = upgrade_xiaoyao_with_cards(manor)
    assert (res2["previous_level"], res2["new_level"], res2["cards_consumed"], res2["next_required_cards"]) == (
        11,
        12,
        2,
        3,
    )
    wh_item.refresh_from_db()
    assert (wh_item.quantity, wh_item.bound_quantity) == (6, 0)

    res3 = upgrade_xiaoyao_with_cards(manor)
    assert (res3["previous_level"], res3["new_level"], res3["cards_consumed"], res3["next_required_cards"]) == (
        12,
        13,
        3,
        4,
    )
    wh_item.refresh_from_db()
    assert (wh_item.quantity, wh_item.bound_quantity) == (3, 0)
    assert manor.xiaoyao_capacity == 13

    # 13→14 级需要 4 张，仓库仅剩 3 张（即使藏宝阁有 10 张）必须失败并回滚
    with pytest.raises(InsufficientStockError):
        upgrade_xiaoyao_with_cards(manor)
    building.refresh_from_db()
    wh_item.refresh_from_db()
    treasury_item.refresh_from_db()
    assert building.level == 13
    assert wh_item.quantity == 3
    assert treasury_item.quantity == 10

    # 验证突破后的额外归闲位可真实容纳超过 10 位门客
    guests = [_create_guest(manor, f"xiaoyao_extra_guest_{i}") for i in range(11)]
    for guest in guests:
        move_guest_to_xiaoyao(manor, guest.pk)
    assert manor.guests.filter(status=GuestStatus.VACATION).count() == 11


@pytest.mark.django_db
def test_xiaoyao_card_upgrade_views_on_dashboard_and_xiaoyao_page(manor_factory, client):
    manor, user = manor_factory(username="xiaoyao_card_views")
    client.force_login(user)

    # 未满 10 级：山庄页提示需常规升级至满级 10 级，建筑页显示常规升级按钮
    _set_xiaoyao_level(manor, 9)
    _grant_xiaoyao_cards(manor, 3)

    page_9 = client.get(reverse("gameplay:xiaoyao_shanzhuang"))
    assert page_9.status_code == 200
    body_9 = page_9.content.decode("utf-8")
    assert "常规升级至满级" in body_9
    assert "9 / 10 级" in body_9

    dash_9 = client.get(reverse("gameplay:buildings_category", args=["special"]))
    assert dash_9.status_code == 200
    assert "逍遥卡升级" not in dash_9.content.decode("utf-8")

    # 达到 10 级后：建筑列表页显示逍遥卡升级入口并可直接升级到 11 级
    building = _set_xiaoyao_level(manor, 10)
    dash_10 = client.get(reverse("gameplay:buildings_category", args=["special"]))
    body_10 = dash_10.content.decode("utf-8")
    assert "逍遥卡 1 张（仓库持有 3 张）" in body_10
    assert "逍遥卡升级（1张）" in body_10

    next_url = f"{reverse('gameplay:buildings_category', args=['special'])}#building-{building.pk}"
    post_dash = client.post(reverse("gameplay:upgrade_xiaoyao_shanzhuang"), {"next": next_url})
    assert post_dash.status_code == 302
    assert post_dash.url == next_url
    flashes = [str(m) for m in get_messages(post_dash.wsgi_request)]
    assert any("已消耗 1 张逍遥卡，逍遥山庄升至 11 级" in msg for msg in flashes)

    # 11 级建筑列表页徽章显示“等级 11 · 逍遥突破”，不再显示“11 / 10”
    dash_11 = client.get(reverse("gameplay:buildings_category", args=["special"]))
    body_11 = dash_11.content.decode("utf-8")
    assert "等级 11 · 逍遥突破" in body_11
    assert "11 / 10" not in body_11
    assert "逍遥卡 2 张（仓库持有 2 张）" in body_11
    assert "逍遥卡升级（2张）" in body_11

    # 在逍遥山庄页面直接消耗剩余 2 张升至 12 级
    page_11 = client.get(reverse("gameplay:xiaoyao_shanzhuang"))
    body_page_11 = page_11.content.decode("utf-8")
    assert "当前 <strong>11 级</strong>" in body_page_11
    assert "使用逍遥卡升级（消耗 2 张）" in body_page_11

    post_page = client.post(
        reverse("gameplay:upgrade_xiaoyao_shanzhuang"),
        {"next": reverse("gameplay:xiaoyao_shanzhuang")},
    )
    assert post_page.status_code == 302
    assert post_page.url == reverse("gameplay:xiaoyao_shanzhuang")
    building.refresh_from_db()
    assert building.level == 12

    # 此时 0 张逍遥卡（下级需 3 张），山庄页禁用按钮并展示前往拍卖行入口
    page_12 = client.get(reverse("gameplay:xiaoyao_shanzhuang"))
    body_page_12 = page_12.content.decode("utf-8")
    assert "逍遥卡不足（0/3）" in body_page_12
    assert "前往拍卖行" in body_page_12

    state_12 = get_xiaoyao_card_upgrade_state(manor)
    assert state_12["current_level"] == 12
    assert state_12["required_cards"] == 3
    assert state_12["owned_cards"] == 0
    assert state_12["can_upgrade"] is False


@pytest.mark.django_db
def test_xiaoyao_card_defensive_use_inventory_item_guard(manor_factory):
    """即使模板 is_usable 被误改为 True，仓库使用入口仍会防御性拦截逍遥卡。"""
    manor, _user = manor_factory(username="xiaoyao_card_use_guard")
    item = _grant_xiaoyao_cards(manor, 1)
    ItemTemplate.objects.filter(key=XIAOYAO_CARD_ITEM_KEY).update(is_usable=True)
    item.refresh_from_db()

    with pytest.raises(ItemNotUsableError, match="建筑列表或逍遥山庄页面"):
        use_inventory_item(item, manor)
    item.refresh_from_db()
    assert item.quantity == 1
