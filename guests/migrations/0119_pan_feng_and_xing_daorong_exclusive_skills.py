"""为潘凤、邢道荣新增蓝/紫双阶专属主动技能「开山裂甲」「盛气凌人」，并幂等补授存量门客。"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml
from django.conf import settings
from django.core.cache import cache
from django.db import migrations, transaction

PAN_FENG_GREEN_TEMPLATE_KEY = "hist_sljnbc_0590"
PAN_FENG_BLUE_TEMPLATE_KEY = "hist_sljnbc_0590_blue"
PAN_FENG_PURPLE_TEMPLATE_KEY = "hist_sljnbc_0590_purple"
XING_DAORONG_GREEN_TEMPLATE_KEY = "hist_sljnbc_0589"
XING_DAORONG_BLUE_TEMPLATE_KEY = "hist_sljnbc_0589_blue"
XING_DAORONG_PURPLE_TEMPLATE_KEY = "hist_sljnbc_0589_purple"

PAN_FENG_BLUE_SKILL_KEY = "pan_feng_kaishan_liejia"
PAN_FENG_PURPLE_SKILL_KEY = "pan_feng_kaishan_liejia_purple"
XING_DAORONG_BLUE_SKILL_KEY = "xing_daorong_shengqi_lingren"
XING_DAORONG_PURPLE_SKILL_KEY = "xing_daorong_shengqi_lingren_purple"

RARITY_CONVERSION_PREFIX = "guest_rarity_conversion_"

ALL_SKILL_KEYS = (
    PAN_FENG_BLUE_SKILL_KEY,
    PAN_FENG_PURPLE_SKILL_KEY,
    XING_DAORONG_BLUE_SKILL_KEY,
    XING_DAORONG_PURPLE_SKILL_KEY,
)

TEMPLATE_SKILL_PAIRS = (
    (PAN_FENG_GREEN_TEMPLATE_KEY, PAN_FENG_BLUE_SKILL_KEY),
    (PAN_FENG_BLUE_TEMPLATE_KEY, PAN_FENG_BLUE_SKILL_KEY),
    (PAN_FENG_PURPLE_TEMPLATE_KEY, PAN_FENG_PURPLE_SKILL_KEY),
    (XING_DAORONG_GREEN_TEMPLATE_KEY, XING_DAORONG_BLUE_SKILL_KEY),
    (XING_DAORONG_BLUE_TEMPLATE_KEY, XING_DAORONG_BLUE_SKILL_KEY),
    (XING_DAORONG_PURPLE_TEMPLATE_KEY, XING_DAORONG_PURPLE_SKILL_KEY),
)

SUPERSEDED_SKILL_BY_TARGET: dict[str, str] = {
    PAN_FENG_PURPLE_SKILL_KEY: PAN_FENG_BLUE_SKILL_KEY,
    XING_DAORONG_PURPLE_SKILL_KEY: XING_DAORONG_BLUE_SKILL_KEY,
}

UPGRADE_TOKEN_ITEM_KEYS = (
    "peerless_general_upgrade_token",
    "peerless_general_upgrade_token_2",
)


def _load_yaml(relative_path: str) -> dict[str, Any]:
    path = Path(settings.BASE_DIR) / "data" / relative_path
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


def apply_pan_feng_and_xing_daorong_exclusive_skills(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    Guest = apps.get_model("guests", "Guest")
    GuestSkill = apps.get_model("guests", "GuestSkill")
    GuestTemplate = apps.get_model("guests", "GuestTemplate")
    Skill = apps.get_model("guests", "Skill")
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")

    skills_by_key = {
        str(row["key"]): row
        for row in (_load_yaml("guest_skills.yaml").get("skills") or [])
        if isinstance(row, dict) and row.get("key")
    }
    items_by_key = {
        str(row["key"]): row
        for row in (_load_yaml("items/tools_and_cards.yaml").get("items") or [])
        if isinstance(row, dict) and row.get("key")
    }

    # 先无锁收集精确主键（含可能存在的品阶转换模板），避免全表排他锁与乱序加锁。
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

    with transaction.atomic(using=database):
        skill_objs: dict[str, Any] = {}
        for skill_key in ALL_SKILL_KEYS:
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

        # 存量门客按主键分页幂等补授专属技能，不覆盖玩家已学技能书；紫阶模板顺带清理旧蓝阶专属技能避免重复。
        for skill_key, template_ids in template_ids_by_skill.items():
            skill_obj = skill_objs[skill_key]
            superseded_key = SUPERSEDED_SKILL_BY_TARGET.get(skill_key)
            superseded_obj = skill_objs.get(superseded_key) if superseded_key else None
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
                if superseded_obj is not None:
                    GuestSkill.objects.using(database).filter(
                        guest_id__in=batch_guest_ids,
                        skill_id=superseded_obj.pk,
                    ).delete()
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

        # 同步《上将的自我修养》残卷1/2 说明文案
        for item_key in UPGRADE_TOKEN_ITEM_KEYS:
            item_entry = items_by_key.get(item_key)
            if not item_entry:
                continue
            description = str(item_entry.get("description") or "")
            if description:
                ItemTemplate.objects.using(database).filter(key=item_key).update(description=description)

        transaction.on_commit(lambda: cache.delete("battle:guest_templates"), using=database, robust=True)


class Migration(migrations.Migration):
    dependencies = [
        ("guests", "0118_rebalance_guest_attribute_weights"),
        ("gameplay", "0372_rebalance_troop_gear_self_crafting_prices"),
    ]

    operations = [
        migrations.RunPython(
            apply_pan_feng_and_xing_daorong_exclusive_skills,
            migrations.RunPython.noop,
        ),
    ]
