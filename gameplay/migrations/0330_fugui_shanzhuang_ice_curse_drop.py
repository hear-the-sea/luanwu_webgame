"""互换并上调富贵山庄与瓦岗寨宝箱（v3）的技能书掉落：富贵山庄改为《寒冰咒》50%，瓦岗寨改为《静水筹谋》30%。"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from django.db import migrations, transaction


def _single_book_group(item_key: str, chance: float) -> dict[str, Any]:
    return {
        "label": item_key,
        "chance": chance,
        "min_quantity": 1,
        "max_quantity": 1,
        "choices": [{"item_key": item_key, "weight": 1}],
    }


CHEST_UPDATES: dict[str, dict[str, Any]] = {
    "mission_chest_v3_fugui_shanzhuang": {
        "before_label": "fugui_equipment_pool",
        "prev_group": _single_book_group("book_steadfast_planning", 0.05),
        "new_group": _single_book_group("book_ice_curse", 0.5),
    },
    "mission_chest_v3_wagangzhai": {
        "before_label": "wagang_equipment_pool",
        "prev_group": _single_book_group("book_ice_curse", 0.05),
        "new_group": _single_book_group("book_steadfast_planning", 0.3),
        "prev_reward_theme": "绿装成型：绿衣甲、重武、战马与寒冰秘术",
        "new_reward_theme": "绿装成型：绿衣甲、重武、战马与筹谋秘术",
    },
}


def _replace_book_group(
    groups: list[dict[str, Any]],
    target_group: dict[str, Any],
    *,
    target_labels: frozenset[str],
    before_label: str,
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    inserted = False
    for group in groups:
        label = str(group.get("label") or "")
        if label in target_labels:
            if not inserted:
                result.append(deepcopy(target_group))
                inserted = True
            continue
        if not inserted and label == before_label:
            result.append(deepcopy(target_group))
            inserted = True
        result.append(deepcopy(group))
    if not inserted:
        result.insert(0, deepcopy(target_group))
    return result


def _sync_junior_chest_books(apps: Any, schema_editor: Any, *, reverse: bool = False) -> None:
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")

    with transaction.atomic(using=database):
        # 仅同步个人任务 v3 富贵山庄与瓦岗寨宝箱的技能书随机组及主题文案，不改动历史 v2 宝箱、既有图标与装备池。
        for chest_key, spec in CHEST_UPDATES.items():
            chest = ItemTemplate.objects.using(database).filter(key=chest_key).first()
            if chest is None or not isinstance(chest.effect_payload, dict):
                continue
            payload = deepcopy(chest.effect_payload)
            raw_groups = payload.get("random_item_groups")
            if not isinstance(raw_groups, list):
                continue
            target_group = spec["prev_group"] if reverse else spec["new_group"]
            target_labels = frozenset({spec["prev_group"]["label"], spec["new_group"]["label"]})
            payload["random_item_groups"] = _replace_book_group(
                raw_groups,
                target_group,
                target_labels=target_labels,
                before_label=spec["before_label"],
            )
            theme_key = "prev_reward_theme" if reverse else "new_reward_theme"
            if theme_key in spec and "reward_theme" in payload:
                payload["reward_theme"] = spec[theme_key]
            if payload != chest.effect_payload:
                chest.effect_payload = payload
                chest.save(using=database, update_fields=["effect_payload"])


def apply_junior_chest_books(apps: Any, schema_editor: Any) -> None:
    _sync_junior_chest_books(apps, schema_editor, reverse=False)


def revert_junior_chest_books(apps: Any, schema_editor: Any) -> None:
    _sync_junior_chest_books(apps, schema_editor, reverse=True)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0329_lower_guest_scroll_prices_and_boost_storage_curve"),
    ]

    operations = [
        migrations.RunPython(apply_junior_chest_books, revert_junior_chest_books, atomic=True),
    ]
