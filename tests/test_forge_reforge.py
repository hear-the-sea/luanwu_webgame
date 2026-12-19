"""铁匠铺装备前缀重铸功能（服务层、YAML 校验、视图与页面交互）回归测试。"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
import yaml
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from core.exceptions import ForgeOperationError
from core.utils.yaml_validators import validate_all_configs, validate_forge_reforge
from gameplay.constants import UIConstants
from gameplay.models import InventoryItem, ItemTemplate
from gameplay.services.buildings import forge as forge_service
from gameplay.services.equipment_affixes import (
    AFFIX_FIELD,
    BASE_KEY_FIELD,
    equipment_affix_key,
    get_or_create_equipment_affix_template,
)
from gameplay.services.manor.core import ensure_manor
from gameplay.services.runtime_configs import reload_runtime_configs
from trade.models import FrozenGoldBar

pytestmark = pytest.mark.django_db


class _SequenceRng:
    """确定性 RNG 桩：按序返回 random() 浮点值，便于精确验证 70%/30% 分支。"""

    def __init__(self, values: list[float]):
        self._values = list(values)
        self._index = 0

    def random(self) -> float:
        value = self._values[self._index % len(self._values)]
        self._index += 1
        return value


def _ensure_reforge_materials() -> dict[str, ItemTemplate]:
    specs = {
        "gold_bar": ("金条", "green"),
        "wood_essence": ("木质精华", "green"),
        "copper_essence": ("铜质精华", "green"),
        "xuan_tie_essence": ("玄铁精华", "blue"),
        "jingangmei": ("金刚煤", "green"),
        "gaolu": ("高炉", "blue"),
    }
    templates: dict[str, ItemTemplate] = {}
    for key, (name, rarity) in specs.items():
        tpl, _ = ItemTemplate.objects.get_or_create(
            key=key,
            defaults={
                "name": name,
                "effect_type": ItemTemplate.EffectType.RESOURCE,
                "rarity": rarity,
                "tradeable": True,
                "price": 1000,
            },
        )
        templates[key] = tpl
    return templates


def _grant_item(manor, template: ItemTemplate, quantity: int, *, bound_quantity: int = 0) -> InventoryItem:
    item, _ = InventoryItem.objects.update_or_create(
        manor=manor,
        template=template,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        defaults={"quantity": quantity, "bound_quantity": bound_quantity},
    )
    return item


def _create_base_equipment(
    *,
    key: str,
    name: str,
    rarity: str = "purple",
    effect_type: str = "equip_weapon",
    payload: dict | None = None,
) -> ItemTemplate:
    return ItemTemplate.objects.create(
        key=key,
        name=name,
        effect_type=effect_type,
        rarity=rarity,
        tradeable=True,
        price=10000,
        effect_payload=payload if payload is not None else {"force": 20, "intellect": 20, "defense": 20, "agility": 20},
    )


def test_forge_reforge_yaml_and_validator_contracts():
    config_path = Path("data/forge_reforge.yaml")
    data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    result = validate_forge_reforge(data)
    assert result.is_valid, result.errors

    all_result = validate_all_configs(Path("data"))
    assert all_result.is_valid, all_result.errors

    assert not validate_forge_reforge("bad").is_valid
    assert not validate_forge_reforge({}).is_valid
    assert not validate_forge_reforge(
        {"supported_rarities": ["green", "legendary"], "costs_by_rarity": {"green": {"gold_bar": 1}}}
    ).is_valid
    assert not validate_forge_reforge(
        {"supported_rarities": ["green"], "costs_by_rarity": {"green": {"gold_bar": 0}}}
    ).is_valid
    assert not validate_forge_reforge(
        {"supported_rarities": ["green"], "costs_by_rarity": {"green": {"missing_mat": 1}}},
        item_keys={"gold_bar"},
    ).is_valid
    assert not validate_forge_reforge(
        {"supported_rarities": ["green", "blue"], "costs_by_rarity": {"green": {"gold_bar": 1}}}
    ).is_valid

    summary = reload_runtime_configs()
    assert summary["forge_reforge_rarities"] == 4


@pytest.mark.parametrize(
    ("rarity", "expected_materials"),
    [
        ("green", {"wood_essence": 2, "copper_essence": 2}),
        ("blue", {"xuan_tie_essence": 1, "jingangmei": 2}),
        ("purple", {"gold_bar": 1, "xuan_tie_essence": 2, "gaolu": 1}),
        ("orange", {"gold_bar": 1, "xuan_tie_essence": 4, "gaolu": 2}),
    ],
)
def test_reforge_consumes_tiered_materials_per_rarity_and_rolls_affix(django_user_model, rarity, expected_materials):
    user = django_user_model.objects.create_user(username=f"reforge_tier_{rarity}", password="pass12345")
    manor = ensure_manor(user)
    materials = _ensure_reforge_materials()

    for key, amount in expected_materials.items():
        _grant_item(manor, materials[key], amount + 2, bound_quantity=0)

    base_eq = _create_base_equipment(
        key=f"equip_reforge_tier_{rarity}",
        name=f"测试{rarity}剑",
        rarity=rarity,
    )
    _grant_item(manor, base_eq, 1, bound_quantity=0)

    options = forge_service.get_reforge_equipment_options(manor)
    assert len(options) == 1
    assert options[0]["can_afford"] is True
    assert {cost["key"] for cost in options[0]["costs"]} == set(expected_materials.keys())
    if rarity in {"green", "blue"}:
        assert "gold_bar" not in expected_materials
        assert "金条" not in options[0]["cost_summary"]
    else:
        assert expected_materials["gold_bar"] == 1
        assert "金条×1" in options[0]["cost_summary"]

    # 首个随机数 0.1 < 0.7 必出前缀，次随机数 0.0 命中第一个候选前缀（agility）
    result = forge_service.reforge_equipment_affix(manor, base_eq.key, rng=_SequenceRng([0.1, 0.0]))

    assert result["source_key"] == base_eq.key
    assert result["result_affix"] == "agility"
    assert result["result_name"] == f"敏捷之{base_eq.name}"
    assert result["is_bound"] is False
    assert result["costs"] == expected_materials

    # 原装备被消耗，新前缀装备入库且非绑定
    assert not InventoryItem.objects.filter(manor=manor, template=base_eq).exists()
    new_inv = InventoryItem.objects.get(
        manor=manor,
        template__key=result["result_key"],
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
    )
    assert (new_inv.quantity, new_inv.bound_quantity) == (1, 0)

    # 每项消耗材料精确扣减对应数量
    for key, amount in expected_materials.items():
        mat_inv = InventoryItem.objects.get(
            manor=manor,
            template=materials[key],
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        )
        assert mat_inv.quantity == 2


def test_reforge_follows_70_30_roll_for_affixed_equipment_including_reset_to_plain_and_same_affix(django_user_model):
    user = django_user_model.objects.create_user(username="reforge_70_30", password="pass12345")
    manor = ensure_manor(user)
    materials = _ensure_reforge_materials()
    _grant_item(manor, materials["gold_bar"], 5)
    _grant_item(manor, materials["xuan_tie_essence"], 10)
    _grant_item(manor, materials["gaolu"], 5)

    base_eq = _create_base_equipment(key="equip_reforge_7030_sword", name="青虹剑", rarity="purple")
    with transaction.atomic():
        force_eq = get_or_create_equipment_affix_template(base_eq, "force")
    _grant_item(manor, force_eq, 1, bound_quantity=0)

    # 1) 0.9 >= 0.7 -> 30% 分支：带前缀装备恢复为无前缀基础装备
    plain_result = forge_service.reforge_equipment_affix(manor, force_eq.key, rng=_SequenceRng([0.9]))
    assert plain_result["result_key"] == base_eq.key
    assert plain_result["result_affix"] == ""
    assert plain_result["result_affix_label"] == "无前缀"
    assert InventoryItem.objects.get(manor=manor, template=base_eq).quantity == 1
    assert not InventoryItem.objects.filter(manor=manor, template=force_eq).exists()

    # 2) 0.2 < 0.7 -> 70% 分支：无前缀基础装备重新获得前缀（选到 agility）
    affixed_result = forge_service.reforge_equipment_affix(manor, base_eq.key, rng=_SequenceRng([0.2, 0.0]))
    assert affixed_result["result_affix"] == "agility"
    agility_key = affixed_result["result_key"]

    # 3) 再次重铸又抽到同一个前缀 agility：先删后加不丢件也不多件
    same_result = forge_service.reforge_equipment_affix(manor, agility_key, rng=_SequenceRng([0.2, 0.0]))
    assert same_result["result_key"] == agility_key
    agility_inv = InventoryItem.objects.get(manor=manor, template__key=agility_key)
    assert (agility_inv.quantity, agility_inv.bound_quantity) == (1, 0)


def test_reforge_inherits_only_source_equipment_binding_and_supports_mixed_binding_mode(django_user_model):
    user = django_user_model.objects.create_user(username="reforge_binding_rule", password="pass12345")
    manor = ensure_manor(user)
    materials = _ensure_reforge_materials()

    # 材料和金条全部使用绑定件，验证材料绑定绝不传染给非绑定装备产物
    _grant_item(manor, materials["gold_bar"], 5, bound_quantity=5)
    _grant_item(manor, materials["xuan_tie_essence"], 10, bound_quantity=10)
    _grant_item(manor, materials["gaolu"], 5, bound_quantity=5)

    base_eq = _create_base_equipment(key="equip_reforge_bind_armor", name="玄甲", rarity="purple")
    # 混合堆叠：共 3 件（1 件绑定 + 2 件非绑定）
    _grant_item(manor, base_eq, 3, bound_quantity=1)

    # 1) 指定消耗非绑定件 -> 产物必须保持非绑定（即使消耗的都是绑定金条与绑定材料）
    unbound_res = forge_service.reforge_equipment_affix(
        manor,
        base_eq.key,
        binding_mode="unbound",
        rng=_SequenceRng([0.1, 0.0]),
    )
    assert unbound_res["is_bound"] is False
    out_inv = InventoryItem.objects.get(manor=manor, template__key=unbound_res["result_key"])
    assert (out_inv.quantity, out_inv.bound_quantity) == (1, 0)
    src_inv = InventoryItem.objects.get(manor=manor, template=base_eq)
    assert (src_inv.quantity, src_inv.bound_quantity) == (2, 1)

    # 2) 指定消耗绑定件 -> 产物必须保持绑定
    bound_res = forge_service.reforge_equipment_affix(
        manor,
        base_eq.key,
        binding_mode="bound",
        rng=_SequenceRng([0.1, 0.0]),
    )
    assert bound_res["is_bound"] is True
    out_inv.refresh_from_db()
    assert (out_inv.quantity, out_inv.bound_quantity) == (2, 1)
    src_inv.refresh_from_db()
    assert (src_inv.quantity, src_inv.bound_quantity) == (1, 0)

    # 3) 绑定件已耗尽时再选 binding_mode="bound" 必须报错且不扣材料
    gold_before = InventoryItem.objects.get(manor=manor, template=materials["gold_bar"]).quantity
    with pytest.raises(ForgeOperationError, match="绑定"):
        forge_service.reforge_equipment_affix(manor, base_eq.key, binding_mode="bound", rng=_SequenceRng([0.1, 0.0]))
    assert InventoryItem.objects.get(manor=manor, template=materials["gold_bar"]).quantity == gold_before


def test_reforge_zero_gold_bar_allows_green_and_blue_but_blocks_purple_and_orange(django_user_model):
    user = django_user_model.objects.create_user(username="reforge_zero_gold", password="pass12345")
    manor = ensure_manor(user)
    materials = _ensure_reforge_materials()

    _grant_item(manor, materials["wood_essence"], 2)
    _grant_item(manor, materials["copper_essence"], 2)
    _grant_item(manor, materials["xuan_tie_essence"], 7)
    _grant_item(manor, materials["jingangmei"], 2)
    _grant_item(manor, materials["gaolu"], 3)

    green_eq = _create_base_equipment(key="equip_reforge_zero_green", name="青铜刀", rarity="green")
    blue_eq = _create_base_equipment(key="equip_reforge_zero_blue", name="寒铁刀", rarity="blue")
    purple_eq = _create_base_equipment(key="equip_reforge_zero_purple", name="紫电刀", rarity="purple")
    orange_eq = _create_base_equipment(key="equip_reforge_zero_orange", name="赤霄刀", rarity="orange")
    for tpl in (green_eq, blue_eq, purple_eq, orange_eq):
        _grant_item(manor, tpl, 1)

    options_by_key = {row["key"]: row for row in forge_service.get_reforge_equipment_options(manor)}
    assert options_by_key[green_eq.key]["can_afford"] is True
    assert "金条" not in options_by_key[green_eq.key]["cost_summary"]
    assert options_by_key[blue_eq.key]["can_afford"] is True
    assert "金条" not in options_by_key[blue_eq.key]["cost_summary"]
    assert options_by_key[purple_eq.key]["can_afford"] is False
    assert options_by_key[orange_eq.key]["can_afford"] is False

    # 0 根金条时绿装、蓝装仍可正常重铸
    assert forge_service.reforge_equipment_affix(manor, green_eq.key, rng=_SequenceRng([0.1, 0.0]))["costs"] == {
        "wood_essence": 2,
        "copper_essence": 2,
    }
    assert forge_service.reforge_equipment_affix(manor, blue_eq.key, rng=_SequenceRng([0.1, 0.0]))["costs"] == {
        "xuan_tie_essence": 1,
        "jingangmei": 2,
    }

    # 紫装、橙装仍需 1 根金条，0 金条时报错且不扣装备
    for high_eq in (purple_eq, orange_eq):
        with pytest.raises(ForgeOperationError, match="金条不足"):
            forge_service.reforge_equipment_affix(manor, high_eq.key, rng=_SequenceRng([0.1, 0.0]))
        assert InventoryItem.objects.get(manor=manor, template=high_eq).quantity == 1


def test_reforge_respects_frozen_auction_gold_bars_and_atomic_rollback(django_user_model):
    user = django_user_model.objects.create_user(username="reforge_frozen_gold", password="pass12345")
    manor = ensure_manor(user)
    materials = _ensure_reforge_materials()

    # 1 根非绑定金条被拍卖冻结 -> 可用金条为 0
    _grant_item(manor, materials["gold_bar"], 1, bound_quantity=0)
    _grant_item(manor, materials["wood_essence"], 2)
    _grant_item(manor, materials["copper_essence"], 2)
    _grant_item(manor, materials["xuan_tie_essence"], 2)
    _grant_item(manor, materials["gaolu"], 1)
    FrozenGoldBar.objects.create(
        manor=manor,
        amount=1,
        reason=FrozenGoldBar.Reason.AUCTION_BID,
        is_frozen=True,
    )

    green_eq = _create_base_equipment(key="equip_reforge_frozen_green", name="青铜盔", rarity="green")
    purple_eq = _create_base_equipment(key="equip_reforge_frozen_helm", name="玄铁盔", rarity="purple")
    _grant_item(manor, green_eq, 1)
    _grant_item(manor, purple_eq, 1)

    options_by_key = {row["key"]: row for row in forge_service.get_reforge_equipment_options(manor)}
    assert set(options_by_key.keys()) == {green_eq.key, purple_eq.key}
    assert options_by_key[green_eq.key]["can_afford"] is True
    assert all(cost["key"] != "gold_bar" for cost in options_by_key[green_eq.key]["costs"])
    assert options_by_key[purple_eq.key]["can_afford"] is False
    gold_cost = next(cost for cost in options_by_key[purple_eq.key]["costs"] if cost["key"] == "gold_bar")
    assert (gold_cost["current"], gold_cost["required"]) == (0, 1)

    with pytest.raises(ForgeOperationError, match="正被拍卖冻结"):
        forge_service.reforge_equipment_affix(manor, purple_eq.key, rng=_SequenceRng([0.1, 0.0]))

    # 紫装与材料未被误扣
    assert InventoryItem.objects.get(manor=manor, template=purple_eq).quantity == 1
    assert InventoryItem.objects.get(manor=manor, template=materials["xuan_tie_essence"]).quantity == 2
    assert InventoryItem.objects.get(manor=manor, template=materials["gaolu"]).quantity == 1

    # 绿装不受拍卖冻结金条影响，可直接重铸且不触碰冻结金条
    green_res = forge_service.reforge_equipment_affix(manor, green_eq.key, rng=_SequenceRng([0.1, 0.0]))
    assert green_res["result_affix"] == "agility"
    assert InventoryItem.objects.get(manor=manor, template=materials["gold_bar"]).quantity == 1

    # 再加 1 根绑定金条（总计 2 根：1 绑定 + 1 冻结非绑定）-> 可用金条为 1，紫装可重铸且保留冻结的非绑定金条
    _grant_item(manor, materials["gold_bar"], 2, bound_quantity=1)
    assert forge_service.get_reforge_available_gold_bars(manor) == 1
    res = forge_service.reforge_equipment_affix(manor, purple_eq.key, rng=_SequenceRng([0.1, 0.0]))
    assert res["result_affix"] == "agility"
    gold_after = InventoryItem.objects.get(manor=manor, template=materials["gold_bar"])
    assert (gold_after.quantity, gold_after.bound_quantity) == (1, 0)


def test_reforge_filters_out_ineligible_equipment_and_rejects_direct_calls(django_user_model):
    user = django_user_model.objects.create_user(username="reforge_ineligible", password="pass12345")
    manor = ensure_manor(user)
    materials = _ensure_reforge_materials()
    _grant_item(manor, materials["gold_bar"], 5)
    _grant_item(manor, materials["wood_essence"], 10)
    _grant_item(manor, materials["copper_essence"], 10)
    _grant_item(manor, materials["xuan_tie_essence"], 10)
    _grant_item(manor, materials["gaolu"], 5)

    gray_eq = _create_base_equipment(key="equip_reforge_gray", name="粗布衣", rarity="gray")
    mount_eq = _create_base_equipment(
        key="equip_reforge_mount",
        name="汗血马",
        rarity="purple",
        effect_type="equip_mount",
    )
    ornament_eq = _create_base_equipment(
        key="equip_reforge_ornament",
        name="玉佩",
        rarity="purple",
        effect_type="equip_ornament",
    )
    device_eq = _create_base_equipment(
        key="equip_reforge_device",
        name="机关鸢",
        rarity="purple",
        effect_type="equip_device",
    )
    soulorn_eq = _create_base_equipment(
        key="soulorn_reforge_test",
        name="战魂饰",
        rarity="purple",
        effect_type="equip_weapon",
    )
    low_stat_eq = _create_base_equipment(
        key="equip_reforge_tiny_stats",
        name="微弱短刀",
        rarity="green",
        payload={"force": 4, "intellect": 3, "defense": 2, "agility": 1},
    )
    valid_eq = _create_base_equipment(key="equip_reforge_valid", name="龙渊剑", rarity="purple")

    for tpl in (gray_eq, mount_eq, ornament_eq, device_eq, soulorn_eq, low_stat_eq, valid_eq):
        _grant_item(manor, tpl, 1)

    options = forge_service.get_reforge_equipment_options(manor)
    assert [opt["key"] for opt in options] == [valid_eq.key]

    for bad_tpl in (gray_eq, mount_eq, ornament_eq, device_eq, soulorn_eq, low_stat_eq):
        with pytest.raises(ForgeOperationError, match="不支持前缀重铸"):
            forge_service.reforge_equipment_affix(manor, bad_tpl.key)


def test_forge_reforge_view_rendering_pagination_and_post_flow(client, django_user_model, monkeypatch):
    user = django_user_model.objects.create_user(username="reforge_view_player", password="pass12345")
    user.date_joined = timezone.now() - timedelta(days=5)
    user.save(update_fields=["date_joined"])
    manor = ensure_manor(user)
    materials = _ensure_reforge_materials()
    _grant_item(manor, materials["gold_bar"], 3)
    _grant_item(manor, materials["xuan_tie_essence"], 10)
    _grant_item(manor, materials["gaolu"], 5)

    # 造 7 件紫装验证分页（每页 6 件）与分类筛选
    weapons = []
    for idx in range(UIConstants.FORGE_REFORGE_ITEMS_PER_PAGE + 1):
        eq = _create_base_equipment(
            key=f"equip_reforge_page_sword_{idx}",
            name=f"重铸测试剑{idx}",
            rarity="purple",
            effect_type="equip_weapon",
        )
        _grant_item(manor, eq, 2 if idx == 0 else 1, bound_quantity=1 if idx == 0 else 0)
        weapons.append(eq)

    helmet = _create_base_equipment(
        key="equip_reforge_page_helmet",
        name="重铸测试盔",
        rarity="purple",
        effect_type="equip_helmet",
    )
    _grant_item(manor, helmet, 1)

    client.force_login(user)

    # 1) GET mode=reforge 渲染 200，只暴露 4 类装备分类，展示可用金条与混合绑定下拉框
    resp = client.get(reverse("gameplay:forge"), {"mode": "reforge", "category": "all"})
    assert resp.status_code == 200
    assert resp.context["current_mode"] == "reforge"
    assert list(resp.context["equipment_categories"].keys()) == ["all", "helmet", "armor", "shoes", "weapon"]
    assert resp.context["reforge_available_gold_bars"] == 3
    reforge_page = resp.context["reforge_page_obj"]
    assert reforge_page.paginator.per_page == UIConstants.FORGE_REFORGE_ITEMS_PER_PAGE
    assert reforge_page.has_next()
    html = resp.content.decode("utf-8")
    assert "装备前缀重铸" in html
    assert "js-reforge-form" in html
    assert 'name="binding_mode"' in html

    # 2) 按分类过滤头盔仅返回头盔
    helmet_resp = client.get(reverse("gameplay:forge"), {"mode": "reforge", "category": "helmet"})
    assert helmet_resp.status_code == 200
    assert [row["key"] for row in helmet_resp.context["reforgeable_equipment"]] == [helmet.key]

    # 3) POST 重铸装备，校验重定向保留 mode/category/page 及 flash 消息
    monkeypatch.setattr(
        "gameplay.services.buildings.forge._forge_reforge.roll_equipment_reward_items_locked",
        lambda item_quantities, **kw: (
            {get_or_create_equipment_affix_template(helmet, "intellect").key: 1},
            {
                get_or_create_equipment_affix_template(helmet, "intellect").key: get_or_create_equipment_affix_template(
                    helmet, "intellect"
                )
            },
        ),
    )
    post_resp = client.post(
        reverse("gameplay:reforge_equipment"),
        {
            "equipment_key": helmet.key,
            "binding_mode": "unbound",
            "category": "helmet",
            "mode": "reforge",
            "page": "1",
        },
        follow=True,
    )
    assert post_resp.status_code == 200
    assert post_resp.redirect_chain[-1][0].endswith(f"{reverse('gameplay:forge')}?mode=reforge&category=helmet&page=1")
    messages_list = [str(msg) for msg in post_resp.context["messages"]]
    assert any("前缀重铸完成：重铸测试盔 → 智力之重铸测试盔" in msg and "非绑定" in msg for msg in messages_list)

    new_helmet = InventoryItem.objects.select_related("template").get(
        manor=manor,
        template__key=equipment_affix_key(helmet.key, "intellect"),
    )
    assert new_helmet.template.effect_payload[BASE_KEY_FIELD] == helmet.key
    assert new_helmet.template.effect_payload[AFFIX_FIELD] == "intellect"
    assert (new_helmet.quantity, new_helmet.bound_quantity) == (1, 0)

    # 4) 缺少 equipment_key 与非法 binding_mode 走友好错误提示而非 500
    missing_resp = client.post(
        reverse("gameplay:reforge_equipment"),
        {"category": "helmet", "mode": "reforge", "page": "1"},
        follow=True,
    )
    assert missing_resp.status_code == 200
    assert any("请选择要重铸的装备" in str(msg) for msg in missing_resp.context["messages"])

    bad_mode_resp = client.post(
        reverse("gameplay:reforge_equipment"),
        {"equipment_key": new_helmet.template.key, "binding_mode": "invalid", "category": "helmet", "mode": "reforge"},
        follow=True,
    )
    assert bad_mode_resp.status_code == 200
    assert any("绑定类型无效" in str(msg) for msg in bad_mode_resp.context["messages"])
