"""移除独立赛季玩法全部 10 个数据表，并同步已清理“赛季”字样的共享模板描述。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from django.conf import settings
from django.db import migrations, transaction

from core.game_data.item_catalog import load_item_templates_by_key

SYNC_ITEM_KEYS: tuple[str, ...] = ("march_order",)
SYNC_SKILL_KEYS: tuple[str, ...] = ("niulang_star_magpie", "qn_haoran")


def _load_skill_descriptions() -> dict[str, str]:
    yaml_path = Path(settings.BASE_DIR) / "data" / "guest_skills.yaml"
    payload = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
    descriptions: dict[str, str] = {}
    for row in payload.get("skills") or []:
        if isinstance(row, dict) and str(row.get("key") or "") in SYNC_SKILL_KEYS:
            descriptions[str(row["key"])] = str(row.get("description") or "")
    return descriptions


def sync_descriptions_without_season(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    Skill = apps.get_model("guests", "Skill")

    items_by_key = load_item_templates_by_key(Path(settings.BASE_DIR) / "data" / "item_templates.yaml")
    skill_descriptions = _load_skill_descriptions()

    with transaction.atomic(using=database):
        for item_key in SYNC_ITEM_KEYS:
            entry = items_by_key.get(item_key)
            if not isinstance(entry, dict):
                continue
            description = str(entry.get("description") or "")
            item = ItemTemplate.objects.using(database).select_for_update().filter(key=item_key).first()
            if item is not None and item.description != description:
                item.description = description
                item.save(using=database, update_fields=["description"])

        for skill_key in SYNC_SKILL_KEYS:
            skill_description = skill_descriptions.get(skill_key)
            if skill_description is None:
                continue
            skill = Skill.objects.using(database).select_for_update().filter(key=skill_key).first()
            if skill is not None and skill.description != skill_description:
                skill.description = skill_description
                skill.save(using=database, update_fields=["description"])


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0386_xiaoyao_card_item_and_description"),
        ("guests", "0123_diaochan_exclusive_passive_skill"),
    ]

    operations = [
        migrations.DeleteModel(name="SeasonExpedition"),
        migrations.DeleteModel(name="SeasonRally"),
        migrations.DeleteModel(name="SeasonIntel"),
        migrations.DeleteModel(name="SeasonAction"),
        migrations.DeleteModel(name="SeasonClaim"),
        migrations.DeleteModel(name="SeasonSite"),
        migrations.DeleteModel(name="SeasonFaction"),
        migrations.DeleteModel(name="SeasonWeek"),
        migrations.DeleteModel(name="SeasonMember"),
        migrations.DeleteModel(name="Season"),
        migrations.RunPython(
            sync_descriptions_without_season,
            migrations.RunPython.noop,
            atomic=True,
        ),
    ]
