from __future__ import annotations

import pytest
from django.test import Client
from django.urls import reverse

from core.exceptions import GameError, InsufficientStockError
from gameplay.models import InventoryItem, ItemTemplate
from gameplay.services import luanwu_shop
from gameplay.services.buildings.blueprint_catalog import BlueprintCatalogEntry
from gameplay.services.inventory.core import TREASURY_BLOCKED_ITEM_KEYS
from gameplay.services.manor.core import ensure_manor


def _create_item_template(key: str, name: str, **overrides) -> ItemTemplate:
    defaults = {
        "effect_type": ItemTemplate.EffectType.TOOL,
        "rarity": "blue",
        "tradeable": True,
    }
    defaults.update(overrides)
    template, _created = ItemTemplate.objects.update_or_create(
        key=key,
        defaults={"name": name, **defaults},
    )
    return template


@pytest.mark.django_db
def test_luanwu_shop_page_shows_products_and_warehouse_coin_balance(django_user_model, monkeypatch):
    user = django_user_model.objects.create_user(username="luanwu_shop_page", password="pass123")
    manor = ensure_manor(user)
    coin = _create_item_template("chunqiu_coin", "春秋币", effect_type=ItemTemplate.EffectType.RESOURCE)
    _create_item_template("fangdajing", "放大镜")
    _create_item_template("mission_card", "任务卡")
    _create_item_template("biwu_zhaoqin_ticket", "比武招亲门票", effect_type=ItemTemplate.EffectType.RESOURCE)
    _create_item_template("recruitment_card", "招募卡")
    _create_item_template("recruitment_speedup_card", "招募加速卡")
    _create_item_template("action_point_potion", "行动力药水", is_usable=True)
    _create_item_template("relocation_order", "迁城令", is_usable=False)
    _create_item_template("march_order", "行军令", is_usable=True)
    _create_item_template("guest_disguise_card", "门客易容卡", is_usable=True)
    _create_item_template("aladdin_magic_lamp", "阿拉丁神灯", rarity="purple", is_usable=True)
    blueprint = _create_item_template("blueprint_shop_device", "机关猫图纸", rarity="purple")
    InventoryItem.objects.create(manor=manor, template=coin, quantity=12)
    monkeypatch.setattr(luanwu_shop, "get_device_blueprint_templates", lambda: [blueprint])

    browser = Client()
    assert browser.login(username="luanwu_shop_page", password="pass123")

    response = browser.get(reverse("gameplay:luanwu_shop"))
    second_page = browser.get(reverse("gameplay:luanwu_shop"), {"page": 2})

    assert response.status_code == second_page.status_code == 200
    assert response.context["chunqiu_coin_quantity"] == 12
    assert len(response.context["luanwu_shop_products"]) == 19
    assert len(second_page.context["luanwu_shop_products"]) == 19
    first_body = response.content.decode()
    second_body = second_page.content.decode()
    assert "乱舞商城" in first_body
    assert "放大镜" in first_body
    assert "任务卡" in first_body
    assert "比武招亲门票" in first_body
    assert "招募卡" in first_body
    assert "招募加速卡" in first_body
    assert "行动力药水" in first_body
    assert "迁城令" in first_body + second_body
    assert "行军令" in first_body + second_body
    assert "门客易容卡" in second_body
    assert "×2" in first_body
    assert "×1" in first_body
    assert "用于为所选招募方式增加1次今日次数" in first_body
    assert "机关图纸宝箱" in second_body
    assert "随机池内共" not in first_body + second_body
    assert "查看可能获得的图纸" not in first_body + second_body
    assert "items/large.png" in second_body
    assert "items/chunqiu_coin.png" in first_body
    assert "今日可兑换" not in first_body + second_body
    assert "秘市货架" not in first_body + second_body
    assert "查看仓库" not in first_body + second_body
    assert "12" in first_body
    assert 'aria-label="乱舞商城商品分页"' in first_body


@pytest.mark.django_db
def test_luanwu_shop_fixed_purchase_consumes_warehouse_coins_and_grants_pack(django_user_model):
    user = django_user_model.objects.create_user(username="luanwu_shop_fixed", password="pass123")
    manor = ensure_manor(user)
    coin = _create_item_template("chunqiu_coin", "春秋币", effect_type=ItemTemplate.EffectType.RESOURCE)
    magnifying_glass = _create_item_template("fangdajing", "放大镜")
    InventoryItem.objects.create(manor=manor, template=coin, quantity=3)

    result = luanwu_shop.purchase_luanwu_shop_item(manor, "fangdajing")

    assert result["total_cost"] == 1
    assert result["product_name"] == "放大镜"
    assert result["granted_items"] == {"fangdajing": 10}
    assert InventoryItem.objects.get(manor=manor, template=coin).quantity == 2
    assert InventoryItem.objects.get(manor=manor, template=magnifying_glass).quantity == 10


@pytest.mark.django_db
def test_luanwu_shop_recruitment_card_purchase_grants_two_cards_per_coin(django_user_model):
    user = django_user_model.objects.create_user(username="luanwu_shop_recruitment_card", password="pass123")
    manor = ensure_manor(user)
    coin = _create_item_template("chunqiu_coin", "春秋币", effect_type=ItemTemplate.EffectType.RESOURCE)
    recruitment_card = _create_item_template("recruitment_card", "招募卡")
    InventoryItem.objects.create(manor=manor, template=coin, quantity=2)

    result = luanwu_shop.purchase_luanwu_shop_item(manor, "recruitment_card")

    assert result["total_cost"] == 1
    assert result["granted_items"] == {"recruitment_card": 2}
    assert InventoryItem.objects.get(manor=manor, template=coin).quantity == 1
    assert InventoryItem.objects.get(manor=manor, template=recruitment_card).quantity == 2


@pytest.mark.django_db
def test_luanwu_shop_biwu_zhaoqin_ticket_purchase_grants_one_per_coin(django_user_model):
    user = django_user_model.objects.create_user(username="luanwu_shop_biwu_ticket", password="pass123")
    manor = ensure_manor(user)
    coin = _create_item_template("chunqiu_coin", "春秋币", effect_type=ItemTemplate.EffectType.RESOURCE)
    ticket = _create_item_template(
        "biwu_zhaoqin_ticket",
        "比武招亲门票",
        effect_type=ItemTemplate.EffectType.RESOURCE,
    )
    InventoryItem.objects.create(manor=manor, template=coin, quantity=3)

    result = luanwu_shop.purchase_luanwu_shop_item(manor, "biwu_zhaoqin_ticket")

    assert result["total_cost"] == 1
    assert result["granted_items"] == {"biwu_zhaoqin_ticket": 1}
    assert InventoryItem.objects.get(manor=manor, template=coin).quantity == 2
    assert InventoryItem.objects.get(manor=manor, template=ticket).quantity == 1


@pytest.mark.django_db
def test_luanwu_shop_action_point_potion_purchase_grants_one_per_two_coins(django_user_model):
    user = django_user_model.objects.create_user(username="luanwu_shop_action_potion", password="pass123")
    manor = ensure_manor(user)
    coin = _create_item_template("chunqiu_coin", "春秋币", effect_type=ItemTemplate.EffectType.RESOURCE)
    potion = _create_item_template("action_point_potion", "行动力药水", is_usable=True)
    InventoryItem.objects.create(manor=manor, template=coin, quantity=2)

    result = luanwu_shop.purchase_luanwu_shop_item(manor, "action_point_potion")

    assert result["total_cost"] == 2
    assert result["granted_items"] == {"action_point_potion": 1}
    assert not InventoryItem.objects.filter(manor=manor, template=coin).exists()
    assert InventoryItem.objects.get(manor=manor, template=potion).quantity == 1


@pytest.mark.django_db
def test_luanwu_shop_guest_disguise_card_purchase_grants_one_per_coin(django_user_model):
    user = django_user_model.objects.create_user(username="luanwu_shop_guest_disguise", password="pass123")
    manor = ensure_manor(user)
    coin = _create_item_template("chunqiu_coin", "春秋币", effect_type=ItemTemplate.EffectType.RESOURCE)
    disguise_card = _create_item_template("guest_disguise_card", "门客易容卡", is_usable=True)
    InventoryItem.objects.create(manor=manor, template=coin, quantity=2)

    result = luanwu_shop.purchase_luanwu_shop_item(manor, "guest_disguise_card")

    assert result["total_cost"] == 1
    assert result["granted_items"] == {"guest_disguise_card": 1}
    assert InventoryItem.objects.get(manor=manor, template=coin).quantity == 1
    assert InventoryItem.objects.get(manor=manor, template=disguise_card).quantity == 1


@pytest.mark.django_db
def test_luanwu_shop_xisuidan_purchase_costs_eight_coins(django_user_model):
    user = django_user_model.objects.create_user(username="luanwu_shop_xisuidan", password="pass123")
    manor = ensure_manor(user)
    coin = _create_item_template("chunqiu_coin", "春秋币", effect_type=ItemTemplate.EffectType.RESOURCE)
    xisuidan = _create_item_template("xisuidan", "洗髓丹", rarity="orange", is_usable=True)
    InventoryItem.objects.create(manor=manor, template=coin, quantity=10)

    result = luanwu_shop.purchase_luanwu_shop_item(manor, "xisuidan")

    assert result["total_cost"] == 8
    assert result["granted_items"] == {"xisuidan": 1}
    assert InventoryItem.objects.get(manor=manor, template=coin).quantity == 2
    assert InventoryItem.objects.get(manor=manor, template=xisuidan).quantity == 1


@pytest.mark.django_db
def test_luanwu_shop_qizheng_xiangsheng_book_purchase_costs_fifty_coins(django_user_model):
    user = django_user_model.objects.create_user(username="luanwu_shop_qizheng", password="pass123")
    manor = ensure_manor(user)
    coin = _create_item_template("chunqiu_coin", "春秋币", effect_type=ItemTemplate.EffectType.RESOURCE)
    book = _create_item_template(
        "book_qizheng_xiangsheng",
        "《奇正相生》秘术",
        effect_type=ItemTemplate.EffectType.SKILL_BOOK,
        rarity="purple",
    )
    InventoryItem.objects.create(manor=manor, template=coin, quantity=55)

    result = luanwu_shop.purchase_luanwu_shop_item(manor, "book_qizheng_xiangsheng")

    assert result["total_cost"] == 50
    assert result["granted_items"] == {"book_qizheng_xiangsheng": 1}
    assert InventoryItem.objects.get(manor=manor, template=coin).quantity == 5
    assert InventoryItem.objects.get(manor=manor, template=book).quantity == 1


@pytest.mark.django_db
def test_luanwu_shop_purchase_uses_reloaded_yaml_price_and_reward_quantity(django_user_model, tmp_path, monkeypatch):
    user = django_user_model.objects.create_user(username="luanwu_shop_yaml_reload", password="pass123")
    manor = ensure_manor(user)
    coin = _create_item_template("chunqiu_coin", "春秋币", effect_type=ItemTemplate.EffectType.RESOURCE)
    magnifying_glass = _create_item_template("fangdajing", "放大镜")
    InventoryItem.objects.create(manor=manor, template=coin, quantity=2)

    config_path = tmp_path / "luanwu_shop.yaml"
    config_path.write_text(
        """currency_item_key: chunqiu_coin
items:
  - key: fangdajing
    price: 2
    item_key: fangdajing
    reward_type: item
    reward_quantity: 4
""",
        encoding="utf-8",
    )

    monkeypatch.setattr(luanwu_shop, "LUANWU_SHOP_CONFIG_PATH", config_path)
    try:
        luanwu_shop.clear_luanwu_shop_config_cache()
        result = luanwu_shop.purchase_luanwu_shop_item(manor, "fangdajing")
    finally:
        monkeypatch.undo()
        luanwu_shop.clear_luanwu_shop_config_cache()

    assert result["total_cost"] == 2
    assert result["granted_items"] == {"fangdajing": 4}
    assert not InventoryItem.objects.filter(manor=manor, template=coin).exists()
    assert InventoryItem.objects.get(manor=manor, template=magnifying_glass).quantity == 4


@pytest.mark.django_db
def test_luanwu_shop_purchase_view_redirects_with_success_message(django_user_model):
    user = django_user_model.objects.create_user(username="luanwu_shop_view", password="pass123")
    manor = ensure_manor(user)
    coin = _create_item_template("chunqiu_coin", "春秋币", effect_type=ItemTemplate.EffectType.RESOURCE)
    magnifying_glass = _create_item_template("fangdajing", "放大镜")
    InventoryItem.objects.create(manor=manor, template=coin, quantity=1)
    browser = Client()
    assert browser.login(username="luanwu_shop_view", password="pass123")

    response = browser.post(
        reverse("gameplay:purchase_luanwu_shop_item"),
        {"product_key": "fangdajing", "quantity": "1"},
    )

    assert response.status_code == 302
    assert response.url == reverse("gameplay:luanwu_shop")
    assert InventoryItem.objects.get(manor=manor, template=magnifying_glass).quantity == 10
    assert "兑换成功" in "".join(message.message for message in response.wsgi_request._messages)


@pytest.mark.django_db
def test_luanwu_shop_random_device_blueprint_selects_only_device_blueprints(django_user_model, monkeypatch):
    user = django_user_model.objects.create_user(username="luanwu_shop_random", password="pass123")
    manor = ensure_manor(user)
    coin = _create_item_template("chunqiu_coin", "春秋币", effect_type=ItemTemplate.EffectType.RESOURCE)
    blueprint_a = _create_item_template("blueprint_shop_device_a", "机关甲图纸", rarity="green")
    blueprint_b = _create_item_template("blueprint_shop_device_b", "机关乙图纸", rarity="blue")
    blueprint_c = _create_item_template("blueprint_shop_device_c", "机关丙图纸", rarity="purple")
    blueprint_orange = _create_item_template("blueprint_shop_device_orange", "机关丁橙图纸", rarity="orange")
    result_a = _create_item_template("equip_shop_device_a", "机关甲", effect_type="equip_device", rarity="green")
    result_b = _create_item_template("equip_shop_device_b", "机关乙", effect_type="equip_device", rarity="blue")
    result_c = _create_item_template("equip_shop_device_c", "机关丙", effect_type="equip_device", rarity="purple")
    result_orange = _create_item_template(
        "equip_shop_device_orange", "机关丁", effect_type="equip_device", rarity="orange"
    )
    weapon_result = _create_item_template(
        "equip_shop_weapon",
        "测试长剑",
        effect_type="equip_weapon",
        rarity="blue",
    )
    InventoryItem.objects.create(manor=manor, template=coin, quantity=10)
    monkeypatch.setattr(
        luanwu_shop,
        "load_blueprint_catalog",
        lambda: {
            blueprint_a.key: BlueprintCatalogEntry(
                key=blueprint_a.key,
                rarity=blueprint_a.rarity,
                result_key=result_a.key,
                result_rarity=result_a.rarity,
            ),
            blueprint_b.key: BlueprintCatalogEntry(
                key=blueprint_b.key,
                rarity=blueprint_b.rarity,
                result_key=result_b.key,
                result_rarity=result_b.rarity,
            ),
            blueprint_c.key: BlueprintCatalogEntry(
                key=blueprint_c.key,
                rarity=blueprint_c.rarity,
                result_key=result_c.key,
                result_rarity=result_c.rarity,
            ),
            blueprint_orange.key: BlueprintCatalogEntry(
                key=blueprint_orange.key,
                rarity=blueprint_orange.rarity,
                result_key=result_orange.key,
                result_rarity=result_orange.rarity,
            ),
            "blueprint_shop_weapon": BlueprintCatalogEntry(
                key="blueprint_shop_weapon",
                rarity="blue",
                result_key=weapon_result.key,
                result_rarity=weapon_result.rarity,
            ),
        },
    )

    assert {tpl.key for tpl in luanwu_shop.get_device_blueprint_templates()} == {
        blueprint_a.key,
        blueprint_b.key,
        blueprint_c.key,
    }
    keys, weights = luanwu_shop._get_weighted_device_blueprint_pool()
    assert keys == [blueprint_a.key, blueprint_b.key, blueprint_c.key]
    assert weights == [50, 35, 15]

    class FixedUniform:
        def uniform(self, low, high):
            assert (low, high) == (0, 100)
            return 90.0

    result = luanwu_shop.purchase_luanwu_shop_item(
        manor,
        "device_blueprint",
        rng=FixedUniform(),
    )

    assert result["total_cost"] == 10
    assert result["granted_items"] == {blueprint_c.key: 1}
    assert not InventoryItem.objects.filter(manor=manor, template=coin).exists()
    assert InventoryItem.objects.get(manor=manor, template=blueprint_c).quantity == 1
    assert not InventoryItem.objects.filter(manor=manor, template=blueprint_a).exists()
    assert not InventoryItem.objects.filter(manor=manor, template=blueprint_orange).exists()


@pytest.mark.django_db
def test_luanwu_shop_weighted_device_pool_preserves_exact_rarity_ratios(monkeypatch):
    entries = {}
    specs = [
        ("green", 2),
        ("blue", 4),
        ("purple", 5),
        ("orange", 3),
    ]
    for rarity, count in specs:
        for idx in range(count):
            bp_key = f"blueprint_ratio_{rarity}_{idx}"
            res_key = f"equip_ratio_{rarity}_{idx}"
            _create_item_template(bp_key, f"{rarity}图纸{idx}", rarity=rarity)
            _create_item_template(res_key, f"{rarity}器械{idx}", effect_type="equip_device", rarity=rarity)
            entries[bp_key] = BlueprintCatalogEntry(
                key=bp_key,
                rarity=rarity,
                result_key=res_key,
                result_rarity=rarity,
            )
    monkeypatch.setattr(luanwu_shop, "load_blueprint_catalog", lambda: entries)

    keys, weights = luanwu_shop._get_weighted_device_blueprint_pool()
    assert len(keys) == 11
    assert all("orange" not in key for key in keys)
    total = sum(weights)
    by_rarity = {
        rarity: sum(weight for key, weight in zip(keys, weights) if entries[key].rarity == rarity)
        for rarity in ("green", "blue", "purple")
    }
    assert by_rarity["green"] * 100 == total * 50
    assert by_rarity["blue"] * 100 == total * 35
    assert by_rarity["purple"] * 100 == total * 15


@pytest.mark.django_db
def test_luanwu_shop_does_not_consume_treasury_coins(django_user_model):
    user = django_user_model.objects.create_user(username="luanwu_shop_treasury", password="pass123")
    manor = ensure_manor(user)
    coin = _create_item_template("chunqiu_coin", "春秋币", effect_type=ItemTemplate.EffectType.RESOURCE)
    magnifying_glass = _create_item_template("fangdajing", "放大镜")
    treasury_coin = InventoryItem.objects.create(
        manor=manor,
        template=coin,
        quantity=5,
        storage_location=InventoryItem.StorageLocation.TREASURY,
    )

    with pytest.raises(InsufficientStockError, match="春秋币"):
        luanwu_shop.purchase_luanwu_shop_item(manor, "fangdajing")

    treasury_coin.refresh_from_db()
    assert treasury_coin.quantity == 5
    assert not InventoryItem.objects.filter(manor=manor, template=magnifying_glass).exists()
    assert "chunqiu_coin" in TREASURY_BLOCKED_ITEM_KEYS


@pytest.mark.django_db
def test_luanwu_shop_rejects_quantity_above_server_limit(django_user_model):
    user = django_user_model.objects.create_user(username="luanwu_shop_quantity_limit", password="pass123")
    manor = ensure_manor(user)
    _create_item_template("chunqiu_coin", "春秋币", effect_type=ItemTemplate.EffectType.RESOURCE)
    _create_item_template("fangdajing", "放大镜")

    with pytest.raises(GameError, match="单次最多兑换"):
        luanwu_shop.purchase_luanwu_shop_item(
            manor,
            "fangdajing",
            luanwu_shop.LUANWU_SHOP_MAX_PURCHASE_QUANTITY + 1,
        )


@pytest.mark.django_db
def test_luanwu_shop_checks_currency_before_random_blueprint_selection(django_user_model, monkeypatch):
    user = django_user_model.objects.create_user(username="luanwu_shop_check_order", password="pass123")
    manor = ensure_manor(user)
    _create_item_template("chunqiu_coin", "春秋币", effect_type=ItemTemplate.EffectType.RESOURCE)
    _create_item_template("device_blueprint_a", "器械图纸甲", effect_type=ItemTemplate.EffectType.TOOL)

    called = False

    def _unexpected_selection(*, rng=None):
        nonlocal called
        called = True
        raise AssertionError("random blueprint selection must not run before affordability check")

    monkeypatch.setattr(luanwu_shop, "select_random_device_blueprint_key", _unexpected_selection)

    with pytest.raises(InsufficientStockError, match="春秋币"):
        luanwu_shop.purchase_luanwu_shop_item(
            manor,
            "device_blueprint",
        )

    assert called is False


@pytest.mark.django_db
def test_edward_guest_scrolls_and_0350_migration_are_idempotent_and_reversible():
    from importlib import import_module
    from pathlib import Path
    from types import SimpleNamespace

    from django.apps import apps
    from django.db import connection

    from core.game_data.item_catalog import load_item_templates_payload

    migration_350 = import_module("gameplay.migrations.0350_rebalance_edward_scroll_gold_bars")
    data_dir = Path(__file__).resolve().parents[1] / "data"
    items_by_key = {row["key"]: row for row in load_item_templates_payload(data_dir / "item_templates.yaml")["items"]}

    for key, spec in migration_350.EDWARD_SCROLL_UPDATES.items():
        yaml_item = items_by_key[key]
        assert yaml_item["description"] == spec["description"]
        assert yaml_item["effect_payload"]["required_items"]["gold_bar"] == spec["gold_bar"]
        assert yaml_item["effect_payload"]["confirm_text"] == spec["confirm_text"]

    assert migration_350.EDWARD_SCROLL_UPDATES["edward_blue_guest_scroll"]["gold_bar"] == 30
    assert migration_350.EDWARD_SCROLL_UPDATES["edward_purple_guest_scroll"]["gold_bar"] == 80

    blue, _ = ItemTemplate.objects.update_or_create(
        key="edward_blue_guest_scroll",
        defaults={
            "name": "蓝色爱德华召唤卷轴",
            "description": migration_350.PREVIOUS_EDWARD_SCROLL_UPDATES["edward_blue_guest_scroll"]["description"],
            "effect_type": ItemTemplate.EffectType.TOOL,
            "rarity": "blue",
            "price": 2000000,
            "is_usable": True,
            "image": "items/keep_edward_blue.webp",
            "effect_payload": {
                "action": "summon_guest",
                "required_items": {"gold_bar": 50},
                "confirm_title": "使用确认",
                "confirm_text": migration_350.PREVIOUS_EDWARD_SCROLL_UPDATES["edward_blue_guest_scroll"][
                    "confirm_text"
                ],
                "confirm_ok_text": "确认使用",
                "choices": [{"template_key": "orig_edward_blue", "weight": 100}],
            },
        },
    )
    purple, _ = ItemTemplate.objects.update_or_create(
        key="edward_purple_guest_scroll",
        defaults={
            "name": "紫色爱德华召唤卷轴",
            "description": migration_350.PREVIOUS_EDWARD_SCROLL_UPDATES["edward_purple_guest_scroll"]["description"],
            "effect_type": ItemTemplate.EffectType.TOOL,
            "rarity": "purple",
            "price": 3500000,
            "is_usable": True,
            "image": "items/keep_edward_purple.webp",
            "effect_payload": {
                "action": "summon_guest",
                "required_items": {"gold_bar": 150},
                "confirm_title": "使用确认",
                "confirm_text": migration_350.PREVIOUS_EDWARD_SCROLL_UPDATES["edward_purple_guest_scroll"][
                    "confirm_text"
                ],
                "confirm_ok_text": "确认使用",
                "choices": [{"template_key": "orig_edward_purple", "weight": 100}],
            },
        },
    )
    unrelated = ItemTemplate.objects.create(
        key="unrelated_0350_scroll",
        name="保留卷轴",
        description="原样保留",
        effect_type=ItemTemplate.EffectType.TOOL,
        effect_payload={"action": "summon_guest", "required_items": {"gold_bar": 99}},
    )

    schema = SimpleNamespace(connection=connection)
    for _ in range(2):
        migration_350.apply_edward_scroll_gold_bars(apps, schema)

    blue.refresh_from_db()
    purple.refresh_from_db()
    unrelated.refresh_from_db()
    assert blue.description == migration_350.EDWARD_SCROLL_UPDATES["edward_blue_guest_scroll"]["description"]
    assert blue.effect_payload["required_items"] == {"gold_bar": 30}
    assert blue.effect_payload["confirm_text"] == (
        migration_350.EDWARD_SCROLL_UPDATES["edward_blue_guest_scroll"]["confirm_text"]
    )
    assert blue.effect_payload["choices"] == [{"template_key": "orig_edward_blue", "weight": 100}]
    assert blue.image.name == "items/keep_edward_blue.webp"
    assert purple.description == migration_350.EDWARD_SCROLL_UPDATES["edward_purple_guest_scroll"]["description"]
    assert purple.effect_payload["required_items"] == {"gold_bar": 80}
    assert purple.effect_payload["confirm_text"] == (
        migration_350.EDWARD_SCROLL_UPDATES["edward_purple_guest_scroll"]["confirm_text"]
    )
    assert purple.effect_payload["choices"] == [{"template_key": "orig_edward_purple", "weight": 100}]
    assert purple.image.name == "items/keep_edward_purple.webp"
    assert unrelated.effect_payload == {"action": "summon_guest", "required_items": {"gold_bar": 99}}

    migration_350.revert_edward_scroll_gold_bars(apps, schema)
    blue.refresh_from_db()
    purple.refresh_from_db()
    assert blue.description == migration_350.PREVIOUS_EDWARD_SCROLL_UPDATES["edward_blue_guest_scroll"]["description"]
    assert blue.effect_payload["required_items"] == {"gold_bar": 50}
    assert blue.effect_payload["confirm_text"] == (
        migration_350.PREVIOUS_EDWARD_SCROLL_UPDATES["edward_blue_guest_scroll"]["confirm_text"]
    )
    assert (
        purple.description == migration_350.PREVIOUS_EDWARD_SCROLL_UPDATES["edward_purple_guest_scroll"]["description"]
    )
    assert purple.effect_payload["required_items"] == {"gold_bar": 150}
    assert purple.effect_payload["confirm_text"] == (
        migration_350.PREVIOUS_EDWARD_SCROLL_UPDATES["edward_purple_guest_scroll"]["confirm_text"]
    )
