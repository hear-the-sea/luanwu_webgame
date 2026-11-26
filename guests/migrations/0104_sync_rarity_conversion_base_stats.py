"""将存量绿转蓝/蓝转紫转换模板及已转生门客的基础属性面板同步至目标稀有度标准值。"""

from __future__ import annotations

from django.db import migrations

from core.config import GUEST
from guests.constants import RARITY_CONVERSION_TEMPLATE_KEY_PREFIX
from guests.growth_rules import get_rarity_base_attribute_profile
from guests.guest_rules import compute_guest_level_hp_bonus

TEMPLATE_STAT_FIELDS = (
    "base_attack",
    "base_intellect",
    "base_defense",
    "base_agility",
    "base_luck",
    "base_hp",
)
ATTRIBUTE_PAIRS = (
    ("force", "initial_force", "base_attack"),
    ("intellect", "initial_intellect", "base_intellect"),
    ("defense_stat", "initial_defense", "base_defense"),
    ("agility", "initial_agility", "base_agility"),
)
BATCH_SIZE = 500


def _compute_max_hp(*, base_hp: int, hp_bonus: int, defense_stat: int, level: int, archetype: str) -> int:
    defense_hp = int(defense_stat) * int(GUEST.DEFENSE_TO_HP_MULTIPLIER)
    level_hp = compute_guest_level_hp_bonus(level, archetype=archetype)
    return int(max(int(GUEST.MIN_HP_FLOOR), int(base_hp) + int(hp_bonus) + defense_hp)) + level_hp


def sync_rarity_conversion_base_stats(apps, schema_editor) -> None:
    database = schema_editor.connection.alias
    GuestTemplate = apps.get_model("guests", "GuestTemplate")
    Guest = apps.get_model("guests", "Guest")

    templates = list(
        GuestTemplate.objects.using(database)
        .select_for_update()
        .filter(key__startswith=RARITY_CONVERSION_TEMPLATE_KEY_PREFIX)
        .order_by("pk")
    )
    for template in templates:
        target_profile = get_rarity_base_attribute_profile(template.rarity, template.archetype)
        if not target_profile:
            continue

        old_stats = {field: int(getattr(template, field) or 0) for field in TEMPLATE_STAT_FIELDS}
        if all(old_stats[field] == target_profile[field] for field in TEMPLATE_STAT_FIELDS):
            continue

        deltas = {field: target_profile[field] - old_stats[field] for field in TEMPLATE_STAT_FIELDS}
        update_fields = (
            "force",
            "intellect",
            "defense_stat",
            "agility",
            "initial_force",
            "initial_intellect",
            "initial_defense",
            "initial_agility",
            "luck",
            "current_hp",
        )
        qs = Guest.objects.using(database).select_for_update().filter(template_id=template.pk).order_by("pk")
        last_pk = 0
        while batch := list(qs.filter(pk__gt=last_pk)[:BATCH_SIZE]):
            last_pk = batch[-1].pk
            for guest in batch:
                old_max_hp = _compute_max_hp(
                    base_hp=old_stats["base_hp"],
                    hp_bonus=int(guest.hp_bonus or 0),
                    defense_stat=int(guest.defense_stat or 0),
                    level=int(guest.level or 1),
                    archetype=template.archetype,
                )
                for stat_field, initial_field, base_field in ATTRIBUTE_PAIRS:
                    delta = deltas[base_field]
                    if delta:
                        setattr(guest, stat_field, max(1, int(getattr(guest, stat_field) or 0) + delta))
                        setattr(guest, initial_field, max(1, int(getattr(guest, initial_field) or 0) + delta))
                if deltas["base_luck"]:
                    guest.luck = max(1, int(guest.luck or 0) + deltas["base_luck"])

                new_max_hp = _compute_max_hp(
                    base_hp=target_profile["base_hp"],
                    hp_bonus=int(guest.hp_bonus or 0),
                    defense_stat=int(guest.defense_stat or 0),
                    level=int(guest.level or 1),
                    archetype=template.archetype,
                )
                current_hp = int(guest.current_hp or 0)
                if current_hp <= 0:
                    guest.current_hp = 0
                elif current_hp >= old_max_hp:
                    guest.current_hp = new_max_hp
                else:
                    guest.current_hp = max(1, min(new_max_hp, current_hp * new_max_hp // max(1, old_max_hp)))

            Guest.objects.using(database).bulk_update(batch, update_fields, batch_size=BATCH_SIZE)

        for field in TEMPLATE_STAT_FIELDS:
            setattr(template, field, target_profile[field])
        template.save(using=database, update_fields=list(TEMPLATE_STAT_FIELDS))


class Migration(migrations.Migration):
    dependencies = [
        ("guests", "0103_shenyi_poxu_formula_rebalance"),
    ]

    operations = [
        migrations.RunPython(sync_rarity_conversion_base_stats, migrations.RunPython.noop, atomic=True),
    ]
