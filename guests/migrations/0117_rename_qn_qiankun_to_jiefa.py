"""将燕赤霞专属主动技能 qn_qiankun 由「乾坤正法」更名为「乾坤借法」并同步描述文案。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from django.conf import settings
from django.core.cache import cache
from django.db import migrations, transaction

SKILL_KEY = "qn_qiankun"


def _load_skill_entry() -> dict[str, Any]:
    path = Path(settings.BASE_DIR) / "data" / "guest_skills.yaml"
    rows = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("skills") or []
    for row in rows:
        if isinstance(row, dict) and str(row.get("key") or "") == SKILL_KEY:
            return row
    raise KeyError(f"missing skill entry in guest_skills.yaml: {SKILL_KEY}")


def apply_rename_qn_qiankun(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    Skill = apps.get_model("guests", "Skill")
    entry = _load_skill_entry()
    with transaction.atomic(using=database):
        Skill.objects.using(database).filter(key=SKILL_KEY).update(
            name=str(entry["name"]),
            description=str(entry.get("description") or ""),
        )
        transaction.on_commit(lambda: cache.delete("battle:guest_templates"), using=database, robust=True)


class Migration(migrations.Migration):
    dependencies = [
        ("guests", "0116_sun_aniu_xiaomei_exclusive_skills"),
    ]

    operations = [
        migrations.RunPython(
            apply_rename_qn_qiankun,
            migrations.RunPython.noop,
            atomic=True,
        ),
    ]
