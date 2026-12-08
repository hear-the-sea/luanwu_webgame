from __future__ import annotations

from itertools import count
from types import SimpleNamespace

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from gameplay.models import InventoryItem, ItemTemplate
from gameplay.services.equipment_template_sync import invalidate_gear_set_catalog_cache
from gameplay.services.utils.template_cache import clear_all_template_caches
from gameplay.services.virtual_player_core.maintenance_candidates import build_equipment_equip_candidates
from gameplay.services.virtual_player_core.projection import StrengthSummary
from gameplay.services.virtual_player_core.strategy import BotDevelopmentPlan
from gameplay.services.virtual_player_core.virtual_candidate_pools import build_virtual_equipment_candidates
from guests.models import (
    GearItem,
    GearSlot,
    GearTemplate,
    Guest,
    GuestArchetype,
    GuestRarity,
    GuestStatus,
    GuestTemplate,
)
from guests.utils.equipment_utils import (
    clear_gear_template_set_info_cache,
    compute_set_bonus,
    compute_set_combat_effects,
    get_gear_template_set_info_map,
)

pytestmark = pytest.mark.django_db
_COUNTER = count(1)


def _key(prefix: str) -> str:
    return f"{prefix}_{next(_COUNTER)}"


def _plan() -> BotDevelopmentPlan:
    return BotDevelopmentPlan(
        schema_version=1,
        optimization_bias=0.75,
        inertia_bias=0.4,
        roster_focus=0.8,
        preferred_guest_archetypes=("civil", "military"),
        primary_troop_class="dao",
        secondary_troop_class="qiang",
        troop_mix=(("dao", 0.7), ("qiang", 0.3)),
        preferred_gear_stats=("force",),
        preferred_skill_kinds=("active",),
        building_focuses=("farm",),
        technology_focuses=("farming",),
    )


def _create_guest(manor, *, level: int = 50) -> Guest:
    tpl = GuestTemplate.objects.create(
        key=_key("cache_guest_tpl"),
        name="测试门客",
        archetype=GuestArchetype.MILITARY,
        rarity=GuestRarity.BLUE,
        base_attack=50,
        base_intellect=30,
        base_defense=40,
        base_agility=35,
        base_hp=400,
    )
    return Guest.objects.create(
        manor=manor,
        template=tpl,
        level=level,
        force=120,
        intellect=60,
        defense_stat=80,
        agility=70,
        status=GuestStatus.IDLE,
    )


def test_compute_set_bonus_caches_base_gear_set_info_and_invalidates_on_template_write():
    base_non_set = GearTemplate.objects.create(
        key=_key("base_plain_sword"),
        name="玄铁剑",
        slot=GearSlot.WEAPON,
        rarity=GuestRarity.BLUE,
        attack_bonus=20,
    )
    derived_non_set = GearTemplate.objects.create(
        key=f"{base_non_set.key}_affix_1",
        base_key=base_non_set.key,
        name="锋利玄铁剑",
        slot=GearSlot.WEAPON,
        rarity=GuestRarity.BLUE,
        attack_bonus=26,
    )
    base_set_weapon = GearTemplate.objects.create(
        key=_key("base_tiger_blade"),
        name="虎啸刀",
        slot=GearSlot.WEAPON,
        rarity=GuestRarity.PURPLE,
        set_key="tiger_set",
        set_description="虎啸套",
        set_bonus={"pieces": 2, "bonus": {"force": 15}},
        attack_bonus=30,
    )
    base_set_armor = GearTemplate.objects.create(
        key=_key("base_tiger_armor"),
        name="虎啸甲",
        slot=GearSlot.ARMOR,
        rarity=GuestRarity.PURPLE,
        set_key="tiger_set",
        set_description="虎啸套",
        set_bonus={"pieces": 2, "bonus": {"force": 15}},
        defense_bonus=25,
    )
    derived_set_weapon = GearTemplate.objects.create(
        key=f"{base_set_weapon.key}_affix_1",
        base_key=base_set_weapon.key,
        name="精锻虎啸刀",
        slot=GearSlot.WEAPON,
        rarity=GuestRarity.PURPLE,
        attack_bonus=36,
    )
    derived_set_armor = GearTemplate.objects.create(
        key=f"{base_set_armor.key}_affix_1",
        base_key=base_set_armor.key,
        name="精锻虎啸甲",
        slot=GearSlot.ARMOR,
        rarity=GuestRarity.PURPLE,
        defense_bonus=31,
    )

    clear_gear_template_set_info_cache()
    plain_gears = [SimpleNamespace(template=derived_non_set)]
    set_gears = [SimpleNamespace(template=derived_set_weapon), SimpleNamespace(template=derived_set_armor)]

    with CaptureQueriesContext(connection) as first_queries:
        assert compute_set_bonus(plain_gears) == {}
        assert compute_set_bonus(set_gears) == {"force": 15}
    assert len(first_queries) == 1

    # 后续无论是非套装派生装备还是套装派生装备都命中进程内缓存，0 次 DB 查询。
    with CaptureQueriesContext(connection) as warm_queries:
        for _ in range(50):
            assert compute_set_bonus(plain_gears) == {}
            assert compute_set_bonus(set_gears) == {"force": 15}
            assert compute_set_combat_effects(set_gears) == []
    assert len(warm_queries) == 0

    # 更新基础装备套装定义时通过 post_save 信号立即失效并生效。
    base_set_weapon.set_bonus = {"pieces": 2, "bonus": {"force": 28}}
    base_set_weapon.save(update_fields=["set_bonus"])
    base_set_armor.set_bonus = {"pieces": 2, "bonus": {"force": 28}}
    base_set_armor.save(update_fields=["set_bonus"])

    with CaptureQueriesContext(connection) as after_update_queries:
        assert compute_set_bonus(set_gears) == {"force": 28}
        assert compute_set_bonus(set_gears) == {"force": 28}
    assert len(after_update_queries) == 1

    # 删除基础装备触发 post_delete 信号失效。
    base_set_armor.delete()
    assert compute_set_bonus(set_gears) == {}

    # 统一缓存清理接口联动生效。
    _ = get_gear_template_set_info_map()
    clear_all_template_caches()
    with CaptureQueriesContext(connection) as after_clear_queries:
        _ = get_gear_template_set_info_map()
    assert len(after_clear_queries) == 1

    invalidate_gear_set_catalog_cache()
    with CaptureQueriesContext(connection) as after_invalidate_queries:
        cached_map = get_gear_template_set_info_map()
    assert len(after_invalidate_queries) == 1

    # 缓存映射为只读视图，防止调用方误改共享状态。
    with pytest.raises(TypeError):
        cached_map["mutated"] = ("x", "y", {})  # type: ignore[index]

    # 非派生模板（base_key == key）或自身已有完整 set_key/set_bonus 的模板不应错误继承缓存覆盖。
    base_override = SimpleNamespace(
        key=base_set_weapon.key,
        base_key=base_set_weapon.key,
        set_key="",
        set_description="",
        set_bonus={},
    )
    assert compute_set_bonus([SimpleNamespace(template=base_override)]) == {}


def test_virtual_equipment_candidates_avoids_per_pair_geartemplate_queries(manor_factory):
    manor, _user = manor_factory()
    guests = tuple(_create_guest(manor) for _ in range(4))

    base_plain = GearTemplate.objects.create(
        key=_key("base_plain_gear"),
        name="铁刀",
        slot=GearSlot.WEAPON,
        rarity=GuestRarity.BLUE,
        attack_bonus=15,
    )
    base_set_w = GearTemplate.objects.create(
        key=_key("base_dragon_weapon"),
        name="青龙戟",
        slot=GearSlot.WEAPON,
        rarity=GuestRarity.PURPLE,
        set_key="dragon_cache_set",
        set_description="青龙套",
        set_bonus={"pieces": 2, "bonus": {"force": 30}},
        attack_bonus=35,
    )
    base_set_a = GearTemplate.objects.create(
        key=_key("base_dragon_armor"),
        name="青龙铠",
        slot=GearSlot.ARMOR,
        rarity=GuestRarity.PURPLE,
        set_key="dragon_cache_set",
        set_description="青龙套",
        set_bonus={"pieces": 2, "bonus": {"force": 30}},
        defense_bonus=30,
    )
    templates = [base_plain, base_set_w, base_set_a]
    for i in range(30):
        templates.append(
            GearTemplate.objects.create(
                key=f"{base_plain.key}_v{i}",
                base_key=base_plain.key,
                name=f"词条铁刀{i}",
                slot=GearSlot.WEAPON,
                rarity=GuestRarity.BLUE,
                attack_bonus=16 + i,
            )
        )
    derived_set_w = GearTemplate.objects.create(
        key=f"{base_set_w.key}_v1",
        base_key=base_set_w.key,
        name="精锻青龙戟",
        slot=GearSlot.WEAPON,
        rarity=GuestRarity.PURPLE,
        attack_bonus=42,
    )
    templates.append(derived_set_w)

    equipped_armor = GearItem.objects.create(manor=manor, template=base_set_a, guest=guests[0])
    strength_before = StrengthSummary(composite=1000.0, components={"arena_lineup_power": 1000, "troop_total": 0})
    clear_gear_template_set_info_cache()

    with CaptureQueriesContext(connection) as first_queries:
        intents, specs = build_virtual_equipment_candidates(
            manor_id=manor.pk,
            prestige_band="middle",
            strength_before=strength_before,
            development_plan=_plan(),
            guests=guests,
            gear_templates=tuple(templates),
            equipped_items=(equipped_armor,),
            growth_stage=12,
        )
    # 4 门客 × 34 装备模板 = 136 组评估，只应加载 1 次全表套装元数据。
    assert len(first_queries) == 1
    assert intents and specs
    # 验证穿戴青龙铠的 0 号门客搭配精锻青龙戟时正确触发继承套装加成。
    matching_keys = [
        k for k, spec in specs.items() if spec.guest_id == guests[0].id and spec.item_key == derived_set_w.key
    ]
    assert matching_keys

    # 热缓存后第二次完全 0 次数据库查询，且结果完全一致。
    with CaptureQueriesContext(connection) as warm_queries:
        intents_2, specs_2 = build_virtual_equipment_candidates(
            manor_id=manor.pk,
            prestige_band="middle",
            strength_before=strength_before,
            development_plan=_plan(),
            guests=guests,
            gear_templates=tuple(templates),
            equipped_items=(equipped_armor,),
            growth_stage=12,
        )
    assert len(warm_queries) == 0
    assert intents_2 == intents
    assert specs_2 == specs


def test_inventory_equipment_candidates_avoids_per_pair_geartemplate_queries(manor_factory):
    manor, _user = manor_factory()
    guests = tuple(_create_guest(manor) for _ in range(3))

    base_plain = GearTemplate.objects.create(
        key=_key("inv_base_plain"),
        name="铁枪",
        slot=GearSlot.WEAPON,
        rarity=GuestRarity.BLUE,
        attack_bonus=10,
    )
    inv_items = []
    for i in range(12):
        item_tpl = ItemTemplate.objects.create(
            key=f"{base_plain.key}_affix_{i}",
            name=f"词条铁枪{i}",
            effect_type="equip_weapon",
            rarity=GuestRarity.BLUE,
            effect_payload={
                "equipment_base_key": base_plain.key,
                "equipment_base_name": base_plain.name,
                "equipment_attack_bonus": 15 + i,
                "force": 5 + i,
            },
        )
        inv_items.append(
            InventoryItem.objects.create(
                manor=manor,
                template=item_tpl,
                quantity=1,
                storage_location=InventoryItem.StorageLocation.WAREHOUSE,
            )
        )

    strength_before = StrengthSummary(composite=1000.0, components={"arena_lineup_power": 1000, "troop_total": 0})
    config = {"projection": {"gear_max_rarity_by_stage": {1: "green", 7: "blue", 11: "purple", 16: "orange"}}}
    clear_gear_template_set_info_cache()

    with CaptureQueriesContext(connection) as first_queries:
        intents, specs = build_equipment_equip_candidates(
            manor_id=manor.pk,
            prestige_band="middle",
            strength_before=strength_before,
            development_plan=_plan(),
            growth_stage=10,
            config=config,
            guests=guests,
            gear_items=(),
            warehouse_items=tuple(inv_items),
        )
    assert len(first_queries) == 1
    assert intents and specs

    with CaptureQueriesContext(connection) as warm_queries:
        intents_2, specs_2 = build_equipment_equip_candidates(
            manor_id=manor.pk,
            prestige_band="middle",
            strength_before=strength_before,
            development_plan=_plan(),
            growth_stage=10,
            config=config,
            guests=guests,
            gear_items=(),
            warehouse_items=tuple(inv_items),
        )
    assert len(warm_queries) == 0
    assert intents_2 == intents
    assert specs_2 == specs
