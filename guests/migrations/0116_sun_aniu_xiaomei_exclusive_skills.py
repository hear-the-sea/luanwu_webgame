"""为孙阿牛新增专属主动技能「蛮牛冲撞」、为小美新增专属主动技能「弱点攻势」，并幂等补授存量门客。"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml
from django.conf import settings
from django.core.cache import cache
from django.db import migrations, transaction

SUN_ANIU_TEMPLATE_KEY = "orig_sun_aniu"
XIAOMEI_TEMPLATE_KEY = "orig_xiaomei"
SUN_ANIU_SKILL_KEY = "sun_aniu_bull_charge"
XIAOMEI_SKILL_KEY = "xiaomei_weak_point_assault"
RARITY_CONVERSION_PREFIX = "guest_rarity_conversion_"

TEMPLATE_SKILL_PAIRS = (
    (SUN_ANIU_TEMPLATE_KEY, SUN_ANIU_SKILL_KEY),
    (XIAOMEI_TEMPLATE_KEY, XIAOMEI_SKILL_KEY),
)


def _load_yaml(filename: str) -> dict[str, Any]:
    path = Path(settings.BASE_DIR) / "data" / filename
    with path.open("r", encoding="utf-8") as handle:
        return yaml.safe_load(handle) or {}


def _build_skill_defaults(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": str(entry["name"]),
        "rarity": str(entry.get("rarity") or "blue"),
        "description": str(entry.get("description") or ""),
        "base_power": int(entry.get("base_power", 100)),
        "base_probability": float(entry.get("base_probability", 0.75)),
        "kind": str(entry.get("kind") or "active"),
        "status_effect": str(entry.get("status_effect") or ""),
        "status_probability": float(entry.get("status_probability", 0.0)),
        "status_duration": int(entry.get("status_duration", 1)),
        "damage_formula": deepcopy(entry.get("damage_formula") or {}),
        "passive_config": deepcopy(entry.get("passive_config") or {}),
        "required_level": int(entry.get("required_level", 0)),
        "required_force": int(entry.get("required_force", 0)),
        "required_intellect": int(entry.get("required_intellect", 0)),
        "required_defense": int(entry.get("required_defense", 0)),
        "required_agility": int(entry.get("required_agility", 0)),
        "targets": int(entry.get("targets", 1)),
    }


def apply_sun_aniu_xiaomei_exclusive_skills(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    Guest = apps.get_model("guests", "Guest")
    GuestSkill = apps.get_model("guests", "GuestSkill")
    GuestTemplate = apps.get_model("guests", "GuestTemplate")
    Skill = apps.get_model("guests", "Skill")

    skills_by_key = {
        str(row["key"]): row
        for row in (_load_yaml("guest_skills.yaml").get("skills") or [])
        if isinstance(row, dict) and row.get("key")
    }

    # 先无锁收集精确主键（含品阶转换模板），避免全表排他锁与乱序加锁。
    source_rows = dict(
        GuestTemplate.objects.using(database)
        .filter(key__in=[tpl_key for tpl_key, _ in TEMPLATE_SKILL_PAIRS])
        .values_list("key", "pk")
    )
    skill_key_by_source_suffix: dict[str, str] = {}
    skill_key_by_template_pk: dict[int, str] = {}
    for tpl_key, skill_key in TEMPLATE_SKILL_PAIRS:
        source_pk = source_rows.get(tpl_key)
        if source_pk is None:
            continue
        source_pk_int = int(source_pk)
        skill_key_by_template_pk[source_pk_int] = skill_key
        skill_key_by_source_suffix[str(source_pk_int)] = skill_key

    if skill_key_by_source_suffix:
        for conv_pk, conv_key in (
            GuestTemplate.objects.using(database)
            .filter(key__startswith=RARITY_CONVERSION_PREFIX)
            .values_list("pk", "key")
        ):
            suffix = str(conv_key or "").rsplit("_", 1)[-1]
            matched_skill = skill_key_by_source_suffix.get(suffix)
            if matched_skill is not None:
                skill_key_by_template_pk[int(conv_pk)] = matched_skill

    target_pks = sorted(skill_key_by_template_pk)

    # 第一阶段短事务：更新技能与模板配置后即刻释放 GuestTemplate 排他锁，避免全表回填期间阻塞线上招募。
    with transaction.atomic(using=database):
        skill_objs: dict[str, Any] = {}
        for _, skill_key in TEMPLATE_SKILL_PAIRS:
            entry = skills_by_key[skill_key]
            skill_obj, _ = Skill.objects.using(database).update_or_create(
                key=skill_key,
                defaults=_build_skill_defaults(entry),
            )
            skill_objs[skill_key] = skill_obj

        locked_templates = (
            list(GuestTemplate.objects.using(database).select_for_update().filter(pk__in=target_pks).order_by("pk"))
            if target_pks
            else []
        )
        template_ids_by_skill: dict[str, list[int]] = {}
        for template in locked_templates:
            skill_key = skill_key_by_template_pk[int(template.pk)]
            skill_obj = skill_objs[skill_key]
            template.initial_skills.set([skill_obj])
            template_ids_by_skill.setdefault(skill_key, []).append(int(template.pk))

        transaction.on_commit(lambda: cache.delete("battle:guest_templates"), using=database, robust=True)

    # 第二阶段分批短事务：存量门客按主键分页幂等补授专属技能，不覆盖玩家已学技能书。
    for skill_key, template_ids in template_ids_by_skill.items():
        skill_obj = skill_objs[skill_key]
        last_pk = 0
        while True:
            batch_guest_ids = list(
                Guest.objects.using(database)
                .filter(template_id__in=template_ids, pk__gt=last_pk)
                .order_by("pk")
                .values_list("id", flat=True)[:500]
            )
            if not batch_guest_ids:
                break
            last_pk = int(batch_guest_ids[-1])
            with transaction.atomic(using=database):
                existing_guest_ids = set(
                    GuestSkill.objects.using(database)
                    .filter(guest_id__in=batch_guest_ids, skill_id=skill_obj.pk)
                    .values_list("guest_id", flat=True)
                )
                missing_rows = [
                    GuestSkill(guest_id=guest_id, skill_id=skill_obj.pk, source="template")
                    for guest_id in batch_guest_ids
                    if guest_id not in existing_guest_ids
                ]
                if missing_rows:
                    GuestSkill.objects.using(database).bulk_create(missing_rows, batch_size=500, ignore_conflicts=True)


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("guests", "0115_increase_defense_hp_multiplier_to_50"),
    ]

    operations = [
        migrations.RunPython(
            apply_sun_aniu_xiaomei_exclusive_skills,
            migrations.RunPython.noop,
            atomic=False,
        ),
    ]
