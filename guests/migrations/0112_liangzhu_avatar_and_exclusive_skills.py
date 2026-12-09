"""修正梁山伯头像为 40-05_梁山伯.png，新增梁山伯「十八相送」与祝英台「化蝶」专属技能并同步既有门客。"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml
from django.conf import settings
from django.core.cache import cache
from django.core.files.storage import default_storage
from django.db import migrations, transaction

from core.utils.image_utils import (
    compress_and_resize_image,
    is_deterministic_webp_asset_fresh,
    resolve_image_source_path,
    save_deterministic_webp_asset,
)
from guests.avatar import get_guest_avatar_asset_name

LIANG_TEMPLATE_KEY = "orig_liang_shanbo"
ZHU_TEMPLATE_KEY = "orig_zhu_yingtai"
LIANG_SKILL_KEY = "liang_shanbo_pavilion_escort"
ZHU_SKILL_KEY = "zhu_yingtai_butterfly_transcendence"
LIANG_AVATAR_SOURCE = "40-05_梁山伯.png"


def _load_yaml(relative_path: str) -> dict[str, Any]:
    yaml_path = Path(settings.BASE_DIR) / "data" / relative_path
    return yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}


def _ensure_guest_webp(relative_source: str) -> str:
    source_dir = Path(settings.BASE_DIR) / "data" / "images" / "guests"
    source = resolve_image_source_path(source_dir, relative_source)
    if source is None:
        raise FileNotFoundError(f"梁山伯头像源文件不存在：{source_dir / relative_source}")
    target_name = get_guest_avatar_asset_name(relative_source)
    if is_deterministic_webp_asset_fresh(default_storage, target_name, source):
        return target_name
    content, _ = compress_and_resize_image(source, max_size=(400, 400), quality=85, convert_to_webp=True)
    return save_deterministic_webp_asset(default_storage, target_name, content, overwrite=True)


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


def apply_liangzhu_avatar_and_exclusive_skills(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    Skill = apps.get_model("guests", "Skill")
    GuestTemplate = apps.get_model("guests", "GuestTemplate")
    Guest = apps.get_model("guests", "Guest")
    GuestSkill = apps.get_model("guests", "GuestSkill")

    skills_by_key = {
        str(row["key"]): row
        for row in (_load_yaml("guest_skills.yaml").get("skills") or [])
        if isinstance(row, dict) and row.get("key")
    }
    liang_avatar_path = _ensure_guest_webp(LIANG_AVATAR_SOURCE)

    with transaction.atomic(using=database):
        skill_objs: dict[str, Any] = {}
        for skill_key in (LIANG_SKILL_KEY, ZHU_SKILL_KEY):
            entry = skills_by_key[skill_key]
            skill_obj, _ = Skill.objects.using(database).update_or_create(
                key=skill_key,
                defaults=_build_skill_defaults(entry),
            )
            skill_objs[skill_key] = skill_obj

        skill_key_by_template = {
            LIANG_TEMPLATE_KEY: LIANG_SKILL_KEY,
            ZHU_TEMPLATE_KEY: ZHU_SKILL_KEY,
        }
        locked_templates = list(
            GuestTemplate.objects.using(database)
            .select_for_update()
            .filter(key__in=tuple(skill_key_by_template))
            .order_by("pk")
        )
        for template in locked_templates:
            template_key = str(template.key or "")
            skill_key = skill_key_by_template[template_key]
            if (
                template_key == LIANG_TEMPLATE_KEY
                and (template.avatar.name if template.avatar else "") != liang_avatar_path
            ):
                template.avatar = liang_avatar_path
                template.save(using=database, update_fields=["avatar"])
            skill_obj = skill_objs[skill_key]
            template.initial_skills.set([skill_obj])

            # 存量梁山伯与祝英台按主键分页幂等补授专属技能，不覆盖玩家已学技能书（允许满槽门客额外保留专属技能）。
            last_pk = 0
            while True:
                batch_guest_ids = list(
                    Guest.objects.using(database)
                    .filter(template_id=template.pk, pk__gt=last_pk)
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
        ("guests", "0111_sync_conversion_template_avatars"),
    ]

    operations = [
        migrations.RunPython(
            apply_liangzhu_avatar_and_exclusive_skills,
            migrations.RunPython.noop,
            atomic=True,
        ),
    ]
