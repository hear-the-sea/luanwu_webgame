"""为吕布套装 4 件套无双反击增加 30% 概率造成虚弱（weakened，1 回合）效果。"""

from __future__ import annotations

from copy import deepcopy
from importlib import import_module

from django.db import migrations

from guests.services.equipment_payloads import build_gear_template_defaults
from guests.utils.equipment_utils import EQUIP_SLOT_MAP

LVBU_SET_KEYS = (
    "equip_shufazijinkuan",
    "equip_longlinzhanjia",
    "equip_lvbuzhanxue",
    "equip_fangtianhuaji",
    "equip_chituma",
)
LVBU_SET_BONUS: dict[str, object] = {
    "pieces": 4,
    "bonus": {},
    "combat_effects": [
        {
            "type": "set_counter",
            "chance": 0.4,
            "damage_multiplier": 6.5,
            "scale_stat": "force",
            "use_defense": True,
            "melee_only": True,
            "max_per_action": 1,
            "log_name": "无双反击",
            "status_effect": "weakened",
            "status_probability": 0.3,
            "status_duration": 1,
        }
    ],
    "effect_description": "近战受击有40%概率以6.5倍武力反击，反击时有30%概率造成虚弱（1回合）",
}


def _with_lvbu_counter_weaken(raw_payload: object) -> dict[str, object] | None:
    if not isinstance(raw_payload, dict):
        return None
    if raw_payload.get("set_bonus") == LVBU_SET_BONUS:
        return None
    updated = deepcopy(raw_payload)
    updated["set_bonus"] = deepcopy(LVBU_SET_BONUS)
    return updated


def _build_expected_payloads() -> dict[str, dict[str, object]]:
    lvbu_277 = import_module("gameplay.migrations.0277_lvbu_set_concise_effect_description")
    rebalance_284 = import_module("gameplay.migrations.0284_equipment_luck_rebalance")
    payloads: dict[str, dict[str, object]] = {}
    for key in LVBU_SET_KEYS:
        source = rebalance_284.EQUIPMENT_PAYLOADS.get(key) or lvbu_277.EQUIPMENT_PAYLOADS[key]
        payloads[key] = _with_lvbu_counter_weaken(source) or deepcopy(source)
    return payloads


EQUIPMENT_PAYLOADS: dict[str, dict[str, object]] = _build_expected_payloads()


def apply_lvbu_set_counter_weaken(apps, schema_editor) -> None:
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    GearTemplate = apps.get_model("guests", "GearTemplate")

    base_items = ItemTemplate.objects.using(database).filter(key__in=LVBU_SET_KEYS).order_by("pk")
    affix_items = (
        ItemTemplate.objects.using(database)
        .filter(effect_type__startswith="equip_", effect_payload__equipment_base_key__in=list(LVBU_SET_KEYS))
        .order_by("pk")
    )
    for item in (*base_items, *affix_items):
        updated_payload = _with_lvbu_counter_weaken(item.effect_payload)
        if updated_payload is not None:
            item.effect_payload = updated_payload
            item.save(using=database, update_fields=["effect_payload"])
        slot = EQUIP_SLOT_MAP.get(item.effect_type)
        if slot:
            defaults = build_gear_template_defaults(item, slot=slot)
            GearTemplate.objects.using(database).update_or_create(key=item.key, defaults=defaults)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0285_grant_blue_to_purple_pills"),
    ]

    operations = [
        migrations.RunPython(apply_lvbu_set_counter_weaken, migrations.RunPython.noop, atomic=True),
    ]
