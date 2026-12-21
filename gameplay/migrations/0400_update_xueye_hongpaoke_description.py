"""润色并丰富「雪夜红袍客」任务简介文案。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from django.conf import settings
from django.db import migrations, transaction

MISSION_KEY = "xueye_hongpaoke"

OLD_DESCRIPTION = (
    "大雪封山之夜，一名身披红袍、驾驯鹿雪橇的怪客误落庄园外松林，车上装满心愿的礼袋竟被漫天风雪惊扰。"
    "庄园主轻装点齐门客赴林间相助（无需护院），击退试探的红袍客一行，即可赢得「瑞雪铃铛」与绿色智力「圣诞礼装」礼匣。\n\n"
    "本任务随庄园声望自动匹配 5 档难度：声望越高，敌方越强、瑞雪铃铛与圣诞礼装掉落越丰厚。"
    "瑞雪铃铛可自由交易，也可在仓库直接兑换放大镜、招募卡、招募加速卡、洗点卡、绑定春秋币（每庄园限 10 枚）、"
    "瑞雪驯鹿橇图纸、鲁道夫（绿，限 1 位）与圣诞老人（紫，限 1 位）。\n"
)


def _load_yaml_description() -> str:
    yaml_path = Path(settings.BASE_DIR) / "data" / "mission_templates.yaml"
    payload = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
    for row in payload.get("missions") or []:
        if isinstance(row, dict) and row.get("key") == MISSION_KEY:
            return str(row.get("description") or "").strip()
    raise LookupError(f"mission template not found in YAML: {MISSION_KEY}")


def apply_description(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    MissionTemplate = apps.get_model("gameplay", "MissionTemplate")
    description = _load_yaml_description()
    with transaction.atomic(using=database):
        MissionTemplate.objects.using(database).filter(key=MISSION_KEY).update(description=description)


def revert_description(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    MissionTemplate = apps.get_model("gameplay", "MissionTemplate")
    with transaction.atomic(using=database):
        MissionTemplate.objects.using(database).filter(key=MISSION_KEY).update(description=OLD_DESCRIPTION)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0399_reorder_xueye_hongpaoke_display_order"),
    ]

    operations = [
        migrations.RunPython(apply_description, revert_description, atomic=True),
    ]
