"""为蓝/紫爱德华新增不可遗忘专属被动技能「钢化炼甲」（蓝 45% / 紫 40% 单次承伤硬封顶），并幂等补授存量门客。"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml
from django.conf import settings
from django.core.cache import cache
from django.db import migrations, transaction

TEMPLATE_SKILL_PAIRS = (
    ("orig_edward_blue", "edward_tempered_alchemy_armor_blue"),
    ("orig_edward_purple", "edward_tempered_alchemy_armor_purple"),
)
RARITY_CONVERSION_PREFIX = "guest_rarity_conversion_"


def _load_yaml(filename: str) -> dict[str, Any]:
    path = Path(settings.BASE_DIR) / "data" / filename
    with path.open("r", encoding="utf-8") as handle:
        return yaml.safe_load(handle) or {}


def _build_skill_defaults(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": str(entry["name"]),
        "rarity": str(entry.get("rarity") or "purple"),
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


def _collect_target_template_pks(GuestTemplate: Any, database: str, template_key: str) -> list[int]:
    source_pk = GuestTemplate.objects.using(database).filter(key=template_key).values_list("pk", flat=True).first()
    if source_pk is None:
        return []
    source_pk_int = int(source_pk)
    source_pk_suffix = str(source_pk_int)
    target_pks = [source_pk_int]
    for conv_pk, conv_key in (
        GuestTemplate.objects.using(database).filter(key__startswith=RARITY_CONVERSION_PREFIX).values_list("pk", "key")
    ):
        if str(conv_key or "").rsplit("_", 1)[-1] == source_pk_suffix:
            target_pks.append(int(conv_pk))
    return sorted(set(target_pks))


def apply_edward_tempered_alchemy_armor_skills(apps: Any, schema_editor: Any) -> None:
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

    # 先无锁收集精确模板主键，避免全表排他锁与乱序加锁。
    plans = [
        (skill_key, _collect_target_template_pks(GuestTemplate, database, template_key))
        for template_key, skill_key in TEMPLATE_SKILL_PAIRS
    ]

    with transaction.atomic(using=database):
        for skill_key, target_pks in plans:
            entry = skills_by_key[skill_key]
            skill_obj, _ = Skill.objects.using(database).update_or_create(
                key=skill_key,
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
            if not template_ids:
                continue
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
        ("guests", "0132_shinchan_butt_hula_skill"),
    ]

    operations = [
        migrations.RunPython(
            apply_edward_tempered_alchemy_armor_skills,
            migrations.RunPython.noop,
            atomic=True,
        ),
    ]
