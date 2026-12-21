"""新增通用紫色主动反敏技能「凝锋滞影」及可交易技能书《凝锋滞影》秘术。"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from django.core.cache import cache
from django.db import migrations, transaction

SKILL_KEY = "ningfeng_zhiying"
BOOK_KEY = "book_ningfeng_zhiying"

SKILL_DEFAULTS: dict[str, Any] = {
    "name": "凝锋滞影",
    "rarity": "purple",
    "description": (
        "沉心凝锋，专破敌军疾势。对一名敌人造成基于智力与防御的策略伤害"
        "（50%概率优先锁定敌方存活有效敏捷最高的门客）。若目标当前有效敏捷高于自身，"
        "按双方敏捷差占目标敏捷的比例提升本次伤害（目标敏捷按700封顶计算，最高+60%），"
        "且施加「迟缓」的概率由20%提升至50%：令目标有效敏捷降低30%，持续2回合"
        "（仅对门客生效，不可叠加，仅刷新持续回合；先手阶段与智力抗性照常修正）。"
    ),
    "base_power": 0,
    "base_probability": 0.0,
    "kind": "active",
    "status_effect": "",
    "status_probability": 0.0,
    "status_duration": 1,
    "damage_formula": {
        "base": 950,
        "ally": {"intellect": 8.6, "defense": 2.2, "luck": 0.4},
        "enemy": {"defense": 0.2, "intellect": 0.25},
    },
    "passive_config": {
        "active": {
            "target_priority": "highest_agility",
            "target_priority_chance": 0.5,
        },
        "agility_suppression": {
            "enemy_agility_cap": 700,
            "scale": 1.0,
            "max_bonus": 0.60,
            "base_slow_chance": 0.20,
            "fast_slow_chance": 0.50,
            "slow_duration": 2,
        },
    },
    "required_level": 48,
    "required_force": 0,
    "required_intellect": 200,
    "required_defense": 65,
    "required_agility": 0,
    "targets": 1,
}

BOOK_DEFAULTS: dict[str, Any] = {
    "name": "《凝锋滞影》秘术",
    "description": "记载凝锋破疾、滞影制敌之法的谋略秘卷，可供门客研习「凝锋滞影」。",
    "effect_type": "skill_book",
    "category": "guest_growth",
    "subcategory": "skill_book",
    "effect_payload": {"skill_key": SKILL_KEY, "skill_name": "凝锋滞影"},
    "icon": "",
    "rarity": "purple",
    "tradeable": True,
    "default_bound": False,
    "price": 550000,
    "storage_space": 100,
    "is_usable": False,
}


def apply_ningfeng_zhiying_skill_and_book(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    Skill = apps.get_model("guests", "Skill")
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")

    with transaction.atomic(using=database):
        Skill.objects.using(database).update_or_create(
            key=SKILL_KEY,
            defaults=deepcopy(SKILL_DEFAULTS),
        )

        reference_image = "items/skill3.webp"
        for ref_key in ("book_yiyi_dailao", "book_comrade_command", "book_five_thunder_descent"):
            reference = ItemTemplate.objects.using(database).filter(key=ref_key).only("image").first()
            if reference is not None and reference.image and reference.image.name:
                reference_image = str(reference.image.name)
                break

        book_defaults = deepcopy(BOOK_DEFAULTS)
        book_defaults["image"] = reference_image
        ItemTemplate.objects.using(database).update_or_create(
            key=BOOK_KEY,
            defaults=book_defaults,
        )
        transaction.on_commit(lambda: cache.delete("battle:guest_templates"), using=database, robust=True)


def revert_ningfeng_zhiying_skill_and_book(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    Skill = apps.get_model("guests", "Skill")
    GuestSkill = apps.get_model("guests", "GuestSkill")
    GuestTemplate = apps.get_model("guests", "GuestTemplate")
    SkillBook = apps.get_model("guests", "SkillBook")
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    InventoryItem = apps.get_model("gameplay", "InventoryItem")

    with transaction.atomic(using=database):
        if not InventoryItem.objects.using(database).filter(template__key=BOOK_KEY).exists():
            ItemTemplate.objects.using(database).filter(key=BOOK_KEY).delete()
        if not GuestSkill.objects.using(database).filter(skill__key=SKILL_KEY).exists():
            skill_qs = Skill.objects.using(database).filter(key=SKILL_KEY)
            skill_ids = list(skill_qs.values_list("pk", flat=True))
            if skill_ids and not SkillBook.objects.using(database).filter(skill_id__in=skill_ids).exists():
                initial_skills_through = GuestTemplate._meta.get_field("initial_skills").remote_field.through
                initial_skills_through.objects.using(database).filter(skill_id__in=skill_ids).delete()
                # Avoid Django 5.2 cross-state Collector class mismatch during multi-app backwards migrations.
                skill_qs._raw_delete(database)
        transaction.on_commit(lambda: cache.delete("battle:guest_templates"), using=database, robust=True)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0390_sync_deduplicated_item_images"),
        ("guests", "0125_nerf_nie_xiaoqian_bailing_damage"),
    ]

    operations = [
        migrations.RunPython(
            apply_ningfeng_zhiying_skill_and_book,
            revert_ningfeng_zhiying_skill_and_book,
            atomic=True,
        ),
    ]
