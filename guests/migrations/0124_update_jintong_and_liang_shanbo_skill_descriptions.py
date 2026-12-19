"""同步金童「招财进宝」（+100% 固定银两）与梁山伯「十八相送」（常驻 15% 减伤）技能描述。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from django.conf import settings
from django.core.cache import cache
from django.db import migrations, transaction

SYNC_SKILL_KEYS: tuple[str, ...] = (
    "aladdin_jintong_work_silver",
    "liang_shanbo_pavilion_escort",
)


def _load_skill_descriptions() -> dict[str, str]:
    path = Path(settings.BASE_DIR) / "data" / "guest_skills.yaml"
    with path.open("r", encoding="utf-8") as handle:
        payload = yaml.safe_load(handle) or {}
    return {
        str(row["key"]): str(row.get("description") or "")
        for row in (payload.get("skills") or [])
        if isinstance(row, dict) and str(row.get("key") or "") in SYNC_SKILL_KEYS
    }


def sync_skill_descriptions(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    Skill = apps.get_model("guests", "Skill")
    descriptions = _load_skill_descriptions()

    with transaction.atomic(using=database):
        for skill_key in SYNC_SKILL_KEYS:
            description = descriptions.get(skill_key)
            if description:
                Skill.objects.using(database).filter(key=skill_key).update(description=description)
        transaction.on_commit(lambda: cache.delete("battle:guest_templates"), using=database, robust=True)


class Migration(migrations.Migration):
    dependencies = [
        ("guests", "0123_diaochan_exclusive_passive_skill"),
    ]

    operations = [
        migrations.RunPython(
            sync_skill_descriptions,
            migrations.RunPython.noop,
            atomic=True,
        ),
    ]
