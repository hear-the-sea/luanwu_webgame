"""为吴刚新增不可遗忘专属被动技能「伐桂」（无法释放/学习主动技能，普通攻击伤害×2）。"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml
from django.conf import settings
from django.core.cache import cache
from django.db import migrations, transaction

WU_GANG_TEMPLATE_KEY = "myth_moon_wu_gang"
WU_GANG_SKILL_KEY = "wu_gang_axe_cleave"
RARITY_CONVERSION_PREFIX = "guest_rarity_conversion_"


def _load_yaml(filename: str) -> dict[str, Any]:
    path = Path(settings.BASE_DIR) / "data" / filename
    with path.open("r", encoding="utf-8") as handle:
        return yaml.safe_load(handle) or {}


def _build_skill_defaults(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": str(entry["name"]),
        "rarity": str(entry.get("rarity") or "blue"),
        "description": str(entry.get("description") or ""),
        "base_power": int(entry.get("base_power", 0)),
        "base_probability": float(entry.get("base_probability", 0.0)),
        "kind": str(entry.get("kind") or "passive"),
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


def apply_wugang_exclusive_passive_skill(apps: Any, schema_editor: Any) -> None:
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
    entry = skills_by_key[WU_GANG_SKILL_KEY]

    # 先无锁收集精确主键，避免 OR + 后缀模糊匹配触发 InnoDB 全表排他锁与乱序加锁。
    source_pk = (
        GuestTemplate.objects.using(database).filter(key=WU_GANG_TEMPLATE_KEY).values_list("pk", flat=True).first()
    )
    target_pks: list[int] = []
    if source_pk is not None:
        source_pk_int = int(source_pk)
        source_pk_suffix = str(source_pk_int)
        target_pks.append(source_pk_int)
        for conv_pk, conv_key in (
            GuestTemplate.objects.using(database)
            .filter(key__startswith=RARITY_CONVERSION_PREFIX)
            .values_list("pk", "key")
        ):
            if str(conv_key or "").rsplit("_", 1)[-1] == source_pk_suffix:
                target_pks.append(int(conv_pk))
        target_pks = sorted(set(target_pks))

    with transaction.atomic(using=database):
        skill_obj, _ = Skill.objects.using(database).update_or_create(
            key=WU_GANG_SKILL_KEY,
            defaults=_build_skill_defaults(entry),
        )

        templates = (
            list(GuestTemplate.objects.using(database).select_for_update().filter(pk__in=target_pks).order_by("pk"))
            if target_pks
            else []
        )
        for template in templates:
            template.initial_skills.set([skill_obj])

        template_ids = [int(template.pk) for template in templates]
        if template_ids:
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

        transaction.on_commit(lambda: cache.delete("battle:guest_templates"), using=database, robust=True)


class Migration(migrations.Migration):
    dependencies = [
        ("guests", "0112_liangzhu_avatar_and_exclusive_skills"),
    ]

    operations = [
        migrations.RunPython(
            apply_wugang_exclusive_passive_skill,
            migrations.RunPython.noop,
            atomic=True,
        ),
    ]
