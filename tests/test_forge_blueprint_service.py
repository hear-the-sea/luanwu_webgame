from __future__ import annotations

import pytest

from core.exceptions import ForgeOperationError
from gameplay.models import InventoryItem, ItemTemplate, PlayerTechnology
from gameplay.services.buildings import forge as forge_service
from gameplay.services.inventory.core import get_item_quantity
from gameplay.services.manor.core import ensure_manor


def _create_item_template(
    key: str,
    name: str,
    effect_type: str,
    rarity: str = "black",
    *,
    effect_payload: dict | None = None,
) -> ItemTemplate:
    return ItemTemplate.objects.create(
        key=key,
        name=name,
        effect_type=effect_type,
        effect_payload=effect_payload or {},
        rarity=rarity,
        tradeable=True,
        is_usable=False,
    )


@pytest.mark.django_db
def test_get_blueprint_synthesis_options_only_shows_owned_blueprints(django_user_model, monkeypatch):
    user = django_user_model.objects.create_user(username="forge_bp_list", password="pass123")
    manor = ensure_manor(user)
    PlayerTechnology.objects.create(manor=manor, tech_key="forging", level=6)

    blueprint = _create_item_template("bp_qingmang", "青芒剑图纸", "tool", "blue")
    _create_item_template("equip_qingmangjian", "青芒剑", "equip_weapon", "blue")
    tong = _create_item_template("tong", "铜", "resource", "black")
    xi = _create_item_template("xi", "锡", "resource", "black")

    InventoryItem.objects.create(manor=manor, template=blueprint, quantity=2)
    InventoryItem.objects.create(manor=manor, template=tong, quantity=10)
    InventoryItem.objects.create(manor=manor, template=xi, quantity=1)

    monkeypatch.setattr(
        forge_service,
        "load_forge_blueprint_config",
        lambda: {
            "recipes": [
                {
                    "blueprint_key": "bp_qingmang",
                    "result_item_key": "equip_qingmangjian",
                    "required_forging": 5,
                    "quantity_out": 1,
                    "description": "",
                    "costs": {"tong": 5, "xi": 2},
                },
                {
                    "blueprint_key": "bp_not_owned",
                    "result_item_key": "equip_qingmangjian",
                    "required_forging": 5,
                    "quantity_out": 1,
                    "description": "",
                    "costs": {"tong": 1},
                },
            ]
        },
    )

    options = forge_service.get_blueprint_synthesis_options(manor)
    assert len(options) == 1
    option = options[0]
    assert option["blueprint_key"] == "bp_qingmang"
    assert option["blueprint_count"] == 2
    assert option["result_name"] == "青芒剑"
    assert option["max_synthesis_quantity"] == 0  # 锡不足（1/2）
    assert option["can_synthesize"] is False


@pytest.mark.django_db
def test_get_blueprint_synthesis_options_reads_latest_runtime_blueprint_config(django_user_model, monkeypatch):
    user = django_user_model.objects.create_user(username="forge_bp_runtime_refresh", password="pass123")
    manor = ensure_manor(user)
    PlayerTechnology.objects.create(manor=manor, tech_key="forging", level=9)

    old_blueprint = _create_item_template("bp_runtime_old", "旧图纸", "tool", "blue")
    new_blueprint = _create_item_template("bp_runtime_new", "新图纸", "tool", "purple")
    _create_item_template("equip_runtime_old", "旧产物", "equip_weapon", "blue")
    _create_item_template("equip_runtime_new", "新产物", "equip_weapon", "purple")
    tong = _create_item_template("tong", "铜", "resource", "black")

    InventoryItem.objects.create(manor=manor, template=old_blueprint, quantity=1)
    InventoryItem.objects.create(manor=manor, template=new_blueprint, quantity=1)
    InventoryItem.objects.create(manor=manor, template=tong, quantity=10)

    payload = {
        "value": {
            "recipes": [
                {
                    "blueprint_key": "bp_runtime_old",
                    "result_item_key": "equip_runtime_old",
                    "required_forging": 5,
                    "quantity_out": 1,
                    "description": "",
                    "costs": {"tong": 1},
                }
            ]
        }
    }
    monkeypatch.setattr(forge_service, "load_yaml_data", lambda *args, **kwargs: payload["value"])

    try:
        forge_service.clear_forge_blueprint_cache()
        options = forge_service.get_blueprint_synthesis_options(manor)

        assert [row["blueprint_key"] for row in options] == ["bp_runtime_old"]
        assert options[0]["result_name"] == "旧产物"

        payload["value"] = {
            "recipes": [
                {
                    "blueprint_key": "bp_runtime_new",
                    "result_item_key": "equip_runtime_new",
                    "required_forging": 7,
                    "quantity_out": 1,
                    "description": "",
                    "costs": {"tong": 2},
                }
            ]
        }

        forge_service.clear_forge_blueprint_cache()
        options = forge_service.get_blueprint_synthesis_options(manor)

        assert [row["blueprint_key"] for row in options] == ["bp_runtime_new"]
        assert options[0]["result_name"] == "新产物"
    finally:
        forge_service.clear_forge_blueprint_cache()


@pytest.mark.django_db
def test_get_blueprint_synthesis_options_reads_device_blueprint_from_runtime_config(django_user_model):
    user = django_user_model.objects.create_user(username="forge_bp_device_runtime", password="pass123")
    manor = ensure_manor(user)
    PlayerTechnology.objects.create(manor=manor, tech_key="forging", level=12)

    blueprint = _create_item_template("blueprint_xiaoxingjiguanshu", "小型机关鼠图纸", "tool", "green")
    _create_item_template(
        "equip_xiaoxingjiguanshu",
        "小型机关鼠",
        "equip_device",
        "green",
        effect_payload={
            "troop_stat_bonus": {
                troop_class: {"hp_pct": 0.005} for troop_class in ("dao", "qiang", "jian", "quan", "gong", "scout")
            }
        },
    )
    tong = _create_item_template("tong", "铜", "resource", "black")
    xi = _create_item_template("xi", "锡", "resource", "black")
    tie = _create_item_template("tie", "铁", "resource", "black")
    wood_essence = _create_item_template("wood_essence", "木质精华", "resource", "black")
    copper_essence = _create_item_template("copper_essence", "铜质精华", "resource", "black")
    air_stone = _create_item_template("air_stone", "空气之石", "resource", "black")
    forge_materials = [
        _create_item_template("shuiqumu", "水曲木", "resource", "black"),
        _create_item_template("tiemu", "铁木", "resource", "green"),
        _create_item_template("jingangmei", "金刚煤", "resource", "green"),
        _create_item_template("paozi", "刨子", "resource", "black"),
        _create_item_template("zaozi", "凿子", "resource", "black"),
        _create_item_template("experience_peach", "经验桃子", "experience_items", "green"),
    ]

    InventoryItem.objects.create(manor=manor, template=blueprint, quantity=2)
    InventoryItem.objects.create(manor=manor, template=tong, quantity=99)
    InventoryItem.objects.create(manor=manor, template=xi, quantity=99)
    InventoryItem.objects.create(manor=manor, template=tie, quantity=99)
    InventoryItem.objects.create(manor=manor, template=wood_essence, quantity=99)
    InventoryItem.objects.create(manor=manor, template=copper_essence, quantity=99)
    InventoryItem.objects.create(manor=manor, template=air_stone, quantity=99)
    for material in forge_materials:
        InventoryItem.objects.create(manor=manor, template=material, quantity=99)

    try:
        forge_service.clear_forge_blueprint_cache()
        options = forge_service.get_blueprint_synthesis_options(manor)
    finally:
        forge_service.clear_forge_blueprint_cache()

    device_options = [row for row in options if row["blueprint_key"] == "blueprint_xiaoxingjiguanshu"]
    assert len(device_options) == 1
    option = device_options[0]
    assert option["result_effect_type"] == "equip_device"
    assert option["result_name"] == "小型机关鼠"
    assert option["result_effect_summary"] == "全兵种生命+0.5%"
    assert option["required_forging"] == 6
    assert option["can_synthesize"] is True


@pytest.mark.django_db
def test_synthesize_equipment_with_blueprint_consumes_inputs_and_grants_output(django_user_model, monkeypatch):
    user = django_user_model.objects.create_user(username="forge_bp_make", password="pass123")
    manor = ensure_manor(user)
    PlayerTechnology.objects.create(manor=manor, tech_key="forging", level=8)

    blueprint = _create_item_template("bp_duanma", "断马剑图纸", "tool", "purple")
    result_item = _create_item_template("equip_duanmajian", "断马剑", "equip_weapon", "blue")
    tong = _create_item_template("tong", "铜", "resource", "black")
    tie = _create_item_template("tie", "铁", "resource", "black")

    InventoryItem.objects.create(manor=manor, template=blueprint, quantity=3)
    InventoryItem.objects.create(manor=manor, template=tong, quantity=30)
    InventoryItem.objects.create(manor=manor, template=tie, quantity=12)

    monkeypatch.setattr(
        forge_service,
        "_build_blueprint_recipe_index",
        lambda: {
            "bp_duanma": {
                "blueprint_key": "bp_duanma",
                "result_item_key": "equip_duanmajian",
                "required_forging": 7,
                "quantity_out": 1,
                "description": "",
                "costs": {"tong": 10, "tie": 4},
            }
        },
    )

    result = forge_service.synthesize_equipment_with_blueprint(manor, "bp_duanma", quantity=2)
    assert result["result_key"] == result_item.key
    assert result["quantity"] == 2

    assert get_item_quantity(manor, "bp_duanma") == 1
    assert get_item_quantity(manor, "tong") == 10
    assert get_item_quantity(manor, "tie") == 4
    assert get_item_quantity(manor, "equip_duanmajian") == 2


@pytest.mark.django_db
def test_synthesize_equipment_with_blueprint_requires_forging_level(django_user_model, monkeypatch):
    user = django_user_model.objects.create_user(username="forge_bp_lvl", password="pass123")
    manor = ensure_manor(user)
    PlayerTechnology.objects.create(manor=manor, tech_key="forging", level=2)

    blueprint = _create_item_template("bp_need_lvl", "高阶图纸", "tool", "purple")
    _create_item_template("equip_result_lvl", "高阶装备", "equip_weapon", "purple")
    _create_item_template("tong", "铜", "resource", "black")
    InventoryItem.objects.create(manor=manor, template=blueprint, quantity=1)

    monkeypatch.setattr(
        forge_service,
        "_build_blueprint_recipe_index",
        lambda: {
            "bp_need_lvl": {
                "blueprint_key": "bp_need_lvl",
                "result_item_key": "equip_result_lvl",
                "required_forging": 5,
                "quantity_out": 1,
                "description": "",
                "costs": {"tong": 1},
            }
        },
    )

    with pytest.raises(ForgeOperationError, match="锻造技5级"):
        forge_service.synthesize_equipment_with_blueprint(manor, "bp_need_lvl", quantity=1)


@pytest.mark.django_db
def test_synthesize_equipment_with_blueprint_rejects_malformed_recipe_contract(django_user_model, monkeypatch):
    user = django_user_model.objects.create_user(username="forge_bp_bad_recipe", password="pass123")
    manor = ensure_manor(user)
    PlayerTechnology.objects.create(manor=manor, tech_key="forging", level=8)

    blueprint = _create_item_template("bp_bad_recipe", "坏图纸", "tool", "purple")
    _create_item_template("equip_bad_recipe_result", "坏图纸产物", "equip_weapon", "blue")
    _create_item_template("tong", "铜", "resource", "black")

    InventoryItem.objects.create(manor=manor, template=blueprint, quantity=1)

    monkeypatch.setattr(
        forge_service,
        "_build_blueprint_recipe_index",
        lambda: {
            "bp_bad_recipe": {
                "blueprint_key": "bp_bad_recipe",
                "result_item_key": "equip_bad_recipe_result",
                "required_forging": "bad",
                "quantity_out": 1,
                "description": "",
                "costs": {"tong": 1},
            }
        },
    )

    with pytest.raises(AssertionError, match="invalid forge blueprint recipe required_forging"):
        forge_service.synthesize_equipment_with_blueprint(manor, "bp_bad_recipe", quantity=1)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "missing,expected_message",
    [
        ("material_stock", "试炼铜矿不足，需要 1 个（当前拥有 0 个）"),
        ("material_template", "所需材料不足，需要 1 个（当前拥有 0 个）"),
        ("result_template", "该图纸暂时无法合成，请联系管理员"),
    ],
)
def test_blueprint_missing_input_or_output_keeps_chinese_error_and_stock(
    django_user_model, monkeypatch, missing, expected_message
):
    manor = ensure_manor(django_user_model.objects.create_user(username="forge_missing_display"))
    blueprint = _create_item_template("blueprint_display_guard", "试炼装备图纸", "tool")
    stock = InventoryItem.objects.create(manor=manor, template=blueprint, quantity=1, bound_quantity=1)
    if missing != "material_template":
        _create_item_template("internal_missing_material", "试炼铜矿", "resource")
    if missing != "result_template":
        _create_item_template("internal_missing_result", "试炼装备", "equip_weapon")
    monkeypatch.setattr("gameplay.services.technology.get_player_technology_level", lambda *_args: 8)
    monkeypatch.setattr(
        forge_service,
        "_build_blueprint_recipe_index",
        lambda: {
            blueprint.key: {
                "blueprint_key": blueprint.key,
                "result_item_key": "internal_missing_result",
                "required_forging": 1,
                "quantity_out": 1,
                "costs": {"internal_missing_material": 1},
            }
        },
    )

    with pytest.raises(ForgeOperationError) as error:
        forge_service.synthesize_equipment_with_blueprint(manor, blueprint.key)

    assert str(error.value) == expected_message
    assert "internal_missing_" not in str(error.value)
    stock.refresh_from_db()
    assert (stock.quantity, stock.bound_quantity) == (1, 1)
    assert not InventoryItem.objects.filter(manor=manor, template__key="internal_missing_result").exists()


@pytest.mark.django_db
def test_blueprint_synthesis_excludes_auction_frozen_gold_bars_and_keeps_bound_gold_unbound(
    django_user_model, monkeypatch
):
    manor = ensure_manor(django_user_model.objects.create_user(username="forge_gold_bar_guard"))
    PlayerTechnology.objects.create(manor=manor, tech_key="forging", level=10)
    blueprint = _create_item_template("blueprint_gold_device", "金条机关图纸", "tool", "orange")
    result = _create_item_template("equip_gold_device", "金条机关", "equip_device", "orange")
    gold_bar = _create_item_template("gold_bar", "金条", "resource", "green")
    InventoryItem.objects.create(manor=manor, template=blueprint, quantity=1, bound_quantity=0)
    InventoryItem.objects.create(manor=manor, template=gold_bar, quantity=5, bound_quantity=4)

    recipe_config = {
        "recipes": [
            {
                "blueprint_key": blueprint.key,
                "result_item_key": result.key,
                "required_forging": 10,
                "quantity_out": 1,
                "costs": {"gold_bar": 4},
            }
        ]
    }
    monkeypatch.setattr(forge_service, "load_forge_blueprint_config", lambda: recipe_config)
    monkeypatch.setattr(
        forge_service, "_build_blueprint_recipe_index", lambda: {blueprint.key: recipe_config["recipes"][0]}
    )

    # 5 根金条中有 2 根被拍卖冻结，可用仅 3 根 < 所需 4 根：选项与合成都必须拦截。
    monkeypatch.setattr("gameplay.services.buildings.forge_blueprints.get_frozen_gold_bars", lambda _manor: 2)
    monkeypatch.setattr("gameplay.services.buildings.forge_blueprints.get_frozen_gold_bars_locked", lambda _manor: 2)

    options = forge_service.get_blueprint_synthesis_options(manor)
    assert len(options) == 1
    assert options[0]["can_synthesize"] is False
    assert options[0]["costs"][0]["current"] == 3
    assert options[0]["costs"][0]["required"] == 4

    with pytest.raises(ForgeOperationError, match="可用金条不足，需要 4 根（当前可用 3 根，2 根正被拍卖冻结）"):
        forge_service.synthesize_equipment_with_blueprint(manor, blueprint.key, quantity=1)
    assert get_item_quantity(manor, "gold_bar") == 5
    assert get_item_quantity(manor, blueprint.key) == 1

    # 解冻后可正常合成，且消耗绑定金条不会使非绑定图纸产物变绑定。
    monkeypatch.setattr("gameplay.services.buildings.forge_blueprints.get_frozen_gold_bars", lambda _manor: 1)
    monkeypatch.setattr("gameplay.services.buildings.forge_blueprints.get_frozen_gold_bars_locked", lambda _manor: 1)

    crafted = forge_service.synthesize_equipment_with_blueprint(manor, blueprint.key, quantity=1)
    assert crafted["quantity"] == 1
    assert crafted["bound_quantity"] == 0
    assert crafted["unbound_quantity"] == 1
    assert get_item_quantity(manor, "gold_bar") == 1
    crafted_row = InventoryItem.objects.get(manor=manor, template__key=result.key)
    assert (crafted_row.quantity, crafted_row.bound_quantity) == (1, 0)
