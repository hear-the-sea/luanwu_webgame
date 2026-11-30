from __future__ import annotations

from types import SimpleNamespace

import pytest

from gameplay.models import InventoryItem, ItemTemplate
from gameplay.services.manor.core import ensure_manor
from guests.models import GearItem, GearSlot, GearTemplate, Guest, GuestArchetype, GuestRarity, GuestTemplate
from guests.services.equipment_inventory import list_available_equippable_gear_options
from guests.services.equipment_payloads import build_gear_template_preview
from guests.services.equipment_stats import apply_set_bonuses


def _build_item_template_stub(**overrides):
    payload = {
        "key": "split_preview_item",
        "name": "拆分测试装备",
        "effect_type": "equip_weapon",
        "rarity": GuestRarity.GREEN,
        "effect_payload": {"force": 12},
    }
    payload.update(overrides)
    return SimpleNamespace(**payload)


def test_payload_module_builds_preview_with_nested_set_bonus():
    preview = build_gear_template_preview(
        _build_item_template_stub(
            effect_payload={
                "force": 12,
                "set_key": "split_set",
                "set_description": "拆分测试套装",
                "set_bonus": {
                    "pieces": 4,
                    "bonus": {
                        "force": 8,
                    },
                },
            }
        )
    )

    assert preview is not None
    assert preview.slot == GearSlot.WEAPON
    assert preview.set_bonus == {"pieces": 4, "bonus": {"force": 8}}


def test_payload_module_builds_preview_with_multi_tier_set_bonus():
    set_bonus = [
        {"pieces": 2, "bonus": {"attack": 40, "defense": 30}},
        {"pieces": 4, "bonus": {"hp": 600, "agility": 25, "luck": 20}},
    ]

    preview = build_gear_template_preview(
        _build_item_template_stub(
            effect_payload={
                "force": 12,
                "set_key": "multi_tier_split_set",
                "set_description": "多档测试套装",
                "set_bonus": set_bonus,
            }
        )
    )

    assert preview is not None
    assert preview.slot == GearSlot.WEAPON
    assert preview.set_bonus == set_bonus


def test_payload_module_attaches_device_troop_bonus_summary_to_preview():
    preview = build_gear_template_preview(
        _build_item_template_stub(
            effect_type="equip_device",
            effect_payload={
                "force": 25,
                "troop_stat_bonus": {"gong": {"hp_pct": 0.01}},
            },
        )
    )

    assert preview is not None
    assert preview.slot == GearSlot.DEVICE
    assert preview.troop_stat_bonus_summary == "弓系生命+1%"


@pytest.mark.django_db
def test_inventory_module_lists_equippable_options_without_materializing_gear(django_user_model):
    user = django_user_model.objects.create_user(username="split_inventory_options", password="pass123")
    manor = ensure_manor(user)
    template = ItemTemplate.objects.create(
        key="split_inventory_weapon",
        name="拆分测试刀",
        effect_type="equip_weapon",
        rarity=GuestRarity.GREEN,
        effect_payload={"force": 7},
    )
    InventoryItem.objects.create(
        manor=manor,
        template=template,
        quantity=2,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
    )

    options = list_available_equippable_gear_options(manor, slot=GearSlot.WEAPON)

    assert len(options) == 1
    assert options[0]["template_key"] == template.key
    assert options[0]["count"] == 2
    assert not GearItem.objects.filter(manor=manor, template__key=template.key).exists()


@pytest.mark.django_db
def test_inventory_module_attaches_device_bonus_to_existing_free_gear(django_user_model):
    user = django_user_model.objects.create_user(username="split_free_device_bonus", password="pass123")
    manor = ensure_manor(user)
    item_template = ItemTemplate.objects.create(
        key="split_free_device_bonus",
        name="机械猫测试",
        effect_type="equip_device",
        rarity=GuestRarity.BLUE,
        effect_payload={"troop_stat_bonus": {"gong": {"hp_pct": 0.01}}},
    )
    gear_template = GearTemplate.objects.create(
        key=item_template.key,
        name=item_template.name,
        slot=GearSlot.DEVICE,
        rarity=GuestRarity.BLUE,
    )
    gear = GearItem.objects.create(manor=manor, template=gear_template)

    options = list_available_equippable_gear_options(manor, slot=GearSlot.DEVICE)

    assert len(options) == 1
    assert options[0]["id"] == gear.id
    assert options[0]["template"].troop_stat_bonus_summary == "弓系生命+1%"


@pytest.mark.django_db
def test_inventory_module_caps_projected_gear_count_to_warehouse_stock(django_user_model):
    from guests.services.equipment import equip_guest

    user = django_user_model.objects.create_user(username="split_projected_cap", password="pass123")
    manor = ensure_manor(user)
    guest_template = GuestTemplate.objects.create(
        key="split_projected_cap_guest",
        name="投影计数门客",
        archetype=GuestArchetype.MILITARY,
        rarity=GuestRarity.BLUE,
    )
    guest = Guest.objects.create(manor=manor, template=guest_template, status="idle")
    item_template = ItemTemplate.objects.create(
        key="split_projected_cap_weapon",
        name="青锋剑",
        effect_type="equip_weapon",
        rarity=GuestRarity.BLUE,
        effect_payload={"force": 15},
    )
    gear_template = GearTemplate.objects.create(
        key=item_template.key,
        name=item_template.name,
        slot=GearSlot.WEAPON,
        rarity=GuestRarity.BLUE,
        extra_stats={"force": 15},
    )
    InventoryItem.objects.create(
        manor=manor,
        template=item_template,
        quantity=1,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
    )
    GearItem.objects.create(manor=manor, template=gear_template, guest=None, inventory_backed=True)
    GearItem.objects.create(manor=manor, template=gear_template, guest=None, inventory_backed=True)

    options = list_available_equippable_gear_options(manor, slot=GearSlot.WEAPON)

    assert len(options) == 1
    assert options[0]["template_key"] == item_template.key
    assert options[0]["count"] == 1

    equip_guest(str(options[0]["id"]), guest, slot=GearSlot.WEAPON)

    assert list_available_equippable_gear_options(manor, slot=GearSlot.WEAPON) == []


@pytest.mark.django_db
def test_inventory_module_sums_standalone_free_gear_with_warehouse_stock(django_user_model):
    user = django_user_model.objects.create_user(username="split_standalone_plus_warehouse", password="pass123")
    manor = ensure_manor(user)
    item_template = ItemTemplate.objects.create(
        key="split_standalone_plus_warehouse_weapon",
        name="龙渊剑",
        effect_type="equip_weapon",
        rarity=GuestRarity.PURPLE,
        effect_payload={"force": 20},
    )
    gear_template = GearTemplate.objects.create(
        key=item_template.key,
        name=item_template.name,
        slot=GearSlot.WEAPON,
        rarity=GuestRarity.PURPLE,
        extra_stats={"force": 20},
    )
    standalone_gear = GearItem.objects.create(
        manor=manor,
        template=gear_template,
        guest=None,
        inventory_backed=False,
    )
    InventoryItem.objects.create(
        manor=manor,
        template=item_template,
        quantity=1,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
    )

    options_without_projection = list_available_equippable_gear_options(manor, slot=GearSlot.WEAPON)
    assert len(options_without_projection) == 1
    assert options_without_projection[0]["id"] == standalone_gear.id
    assert options_without_projection[0]["count"] == 2

    GearItem.objects.create(manor=manor, template=gear_template, guest=None, inventory_backed=True)
    GearItem.objects.create(manor=manor, template=gear_template, guest=None, inventory_backed=True)

    options_with_projections = list_available_equippable_gear_options(manor, slot=GearSlot.WEAPON)
    assert len(options_with_projections) == 1
    assert options_with_projections[0]["id"] == standalone_gear.id
    assert options_with_projections[0]["count"] == 2


@pytest.mark.django_db
def test_stats_module_apply_set_bonuses_rejects_invalid_previous_payload(django_user_model):
    user = django_user_model.objects.create_user(username="split_stats_payload", password="pass123")
    manor = ensure_manor(user)
    guest_template = GuestTemplate.objects.create(
        key="split_stats_guest_tpl",
        name="拆分测试门客",
        archetype=GuestArchetype.CIVIL,
        rarity=GuestRarity.GRAY,
    )
    guest = Guest.objects.create(
        manor=manor,
        template=guest_template,
        gear_set_bonus={"force": "bad"},
        status="idle",
    )

    with pytest.raises(AssertionError, match="invalid guest equipment set_bonus\\[force\\]"):
        apply_set_bonuses(guest)


@pytest.mark.django_db
def test_stats_module_apply_set_bonuses_accumulates_multi_tier_set_bonus(django_user_model):
    user = django_user_model.objects.create_user(username="split_stats_multi_tier_set", password="pass123")
    manor = ensure_manor(user)
    guest_template = GuestTemplate.objects.create(
        key="split_stats_multi_tier_guest_tpl",
        name="多档套装门客",
        archetype=GuestArchetype.MILITARY,
        rarity=GuestRarity.BLUE,
    )
    guest = Guest.objects.create(manor=manor, template=guest_template, status="idle")
    set_bonus = [
        {"pieces": 2, "bonus": {"attack": 40, "defense": 30}},
        {"pieces": 4, "bonus": {"hp": 600, "agility": 25, "luck": 20}},
    ]
    for index in range(4):
        template = GearTemplate.objects.create(
            key=f"split_stats_multi_tier_gear_{index}",
            name=f"多档套装装备{index}",
            slot=GearSlot.DEVICE,
            rarity=GuestRarity.BLUE,
            set_key="multi_tier_test_set",
            set_bonus=set_bonus,
        )
        GearItem.objects.create(manor=manor, template=template, guest=guest)

    result = apply_set_bonuses(guest)

    guest.refresh_from_db()
    assert result == {"attack": 40, "defense": 30, "hp": 600, "agility": 25, "luck": 20}
    assert guest.attack_bonus == 40
    assert guest.defense_stat == 110
    assert guest.defense_bonus == 0
    assert guest.hp_bonus == 600
    assert guest.agility == 105
    assert guest.luck == 70
