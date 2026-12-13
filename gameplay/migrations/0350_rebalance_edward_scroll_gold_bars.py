"""下调蓝/紫爱德华召唤卷轴的金条消耗至 30 / 80 根并同步说明与确认文案。"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from django.db import migrations, transaction

EDWARD_SCROLL_UPDATES: dict[str, dict[str, Any]] = {
    "edward_blue_guest_scroll": {
        "gold_bar": 30,
        "description": (
            "来自异域的炼金术卷轴，封存着战斗炼金术士爱德华的召唤印记。"
            "仓库中使用后消耗30根金条，可获得蓝色门客「爱德华」。"
        ),
        "confirm_text": "确认使用「蓝色爱德华召唤卷轴」？将消耗 30 根金条，并获得 1 名蓝色门客「爱德华」。",
    },
    "edward_purple_guest_scroll": {
        "gold_bar": 80,
        "description": (
            "以高阶炼金术刻印而成的珍贵卷轴，蕴含更强的召唤共鸣。"
            "仓库中使用后消耗80根金条，可获得紫色门客「爱德华」。"
        ),
        "confirm_text": "确认使用「紫色爱德华召唤卷轴」？将消耗 80 根金条，并获得 1 名紫色门客「爱德华」。",
    },
}

PREVIOUS_EDWARD_SCROLL_UPDATES: dict[str, dict[str, Any]] = {
    "edward_blue_guest_scroll": {
        "gold_bar": 50,
        "description": (
            "来自异域的炼金术卷轴，封存着战斗炼金术士爱德华的召唤印记。"
            "仓库中使用后消耗50根金条，可获得蓝色门客「爱德华」。"
        ),
        "confirm_text": "确认使用「蓝色爱德华召唤卷轴」？将消耗 50 根金条，并获得 1 名蓝色门客「爱德华」。",
    },
    "edward_purple_guest_scroll": {
        "gold_bar": 150,
        "description": (
            "以高阶炼金术刻印而成的珍贵卷轴，蕴含更强的召唤共鸣。"
            "仓库中使用后消耗150根金条，可获得紫色门客「爱德华」。"
        ),
        "confirm_text": "确认使用「紫色爱德华召唤卷轴」？将消耗 150 根金条，并获得 1 名紫色门客「爱德华」。",
    },
}


def _sync_edward_scroll_gold_bars(apps: Any, schema_editor: Any, *, reverse: bool = False) -> None:
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    updates = PREVIOUS_EDWARD_SCROLL_UPDATES if reverse else EDWARD_SCROLL_UPDATES

    with transaction.atomic(using=database):
        for item in ItemTemplate.objects.using(database).select_for_update().filter(key__in=updates).order_by("pk"):
            spec = updates[item.key]
            payload = deepcopy(item.effect_payload) if isinstance(item.effect_payload, dict) else {}
            raw_required = payload.get("required_items")
            required_items = dict(raw_required) if isinstance(raw_required, dict) else {}
            required_items["gold_bar"] = spec["gold_bar"]
            payload["required_items"] = required_items
            payload["confirm_text"] = spec["confirm_text"]

            changed_fields: list[str] = []
            if item.description != spec["description"]:
                item.description = spec["description"]
                changed_fields.append("description")
            if item.effect_payload != payload:
                item.effect_payload = payload
                changed_fields.append("effect_payload")
            if changed_fields:
                item.save(using=database, update_fields=changed_fields)


def apply_edward_scroll_gold_bars(apps: Any, schema_editor: Any) -> None:
    _sync_edward_scroll_gold_bars(apps, schema_editor, reverse=False)


def revert_edward_scroll_gold_bars(apps: Any, schema_editor: Any) -> None:
    _sync_edward_scroll_gold_bars(apps, schema_editor, reverse=True)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0349_rebalance_jingyanggang_difficulty"),
    ]

    operations = [
        migrations.RunPython(
            apply_edward_scroll_gold_bars,
            revert_edward_scroll_gold_bars,
            atomic=True,
        ),
    ]
