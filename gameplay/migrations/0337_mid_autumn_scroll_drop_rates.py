"""上调广寒宫试炼宝箱（v3）玉兔/吴刚/嫦娥召唤卷轴掉率至 10% / 8% / 5%。"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from django.db import migrations, transaction

CHEST_KEY = "mission_chest_v3_mid_autumn_moon_palace_trial"

PREV_SCROLL_CHANCES: dict[str, float] = {
    "jade_rabbit_summon_scroll": 0.08,
    "wu_gang_summon_scroll": 0.05,
    "chang_e_summon_scroll": 0.03,
}

NEW_SCROLL_CHANCES: dict[str, float] = {
    "jade_rabbit_summon_scroll": 0.1,
    "wu_gang_summon_scroll": 0.08,
    "chang_e_summon_scroll": 0.05,
}


def _sync_mid_autumn_scroll_chances(apps: Any, schema_editor: Any, *, target_chances: dict[str, float]) -> None:
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")

    with transaction.atomic(using=database):
        chest = ItemTemplate.objects.using(database).filter(key=CHEST_KEY).first()
        if chest is None or not isinstance(chest.effect_payload, dict):
            return
        payload = deepcopy(chest.effect_payload)
        groups = payload.get("random_item_groups")
        if not isinstance(groups, list):
            return
        changed = False
        for group in groups:
            if not isinstance(group, dict):
                continue
            label = str(group.get("label") or "")
            if label in target_chances and group.get("chance") != target_chances[label]:
                group["chance"] = target_chances[label]
                changed = True
        if changed:
            chest.effect_payload = payload
            chest.save(using=database, update_fields=["effect_payload"])


def apply_mid_autumn_scroll_drop_rates(apps: Any, schema_editor: Any) -> None:
    _sync_mid_autumn_scroll_chances(apps, schema_editor, target_chances=NEW_SCROLL_CHANCES)


def revert_mid_autumn_scroll_drop_rates(apps: Any, schema_editor: Any) -> None:
    _sync_mid_autumn_scroll_chances(apps, schema_editor, target_chances=PREV_SCROLL_CHANCES)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0336_yingxiong_jiumei_mission"),
    ]

    operations = [
        migrations.RunPython(apply_mid_autumn_scroll_drop_rates, revert_mid_autumn_scroll_drop_rates, atomic=True),
    ]
