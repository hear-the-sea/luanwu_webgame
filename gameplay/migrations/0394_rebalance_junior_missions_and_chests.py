"""重平衡 4 个初级个人任务难度（锚定 D1 1绿4黑 Lv8），移除景阳冈宝箱木甲犀图纸，秋夕断鹊桥宝箱新增放大镜与招募加速卡掉落。"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from django.db import migrations, transaction

MISSION_UPDATES: dict[str, dict[str, Any]] = {
    "jingyanggang": {
        "enemy_technology": {"level": 2, "guest_level": 36, "guest_bonus": 0.0},
    },
    "huashan_lunjian": {
        "enemy_technology": {"level": 3, "guest_level": 30, "guest_bonus": 0.12},
    },
    "fugui_shanzhuang": {
        "enemy_technology": {"level": 4, "guest_level": 62, "guest_bonus": 0.2},
    },
    "yingxiong_jiumei": {
        "enemy_troops": {"dao_ke": 180},
        "enemy_technology": {"level": 3, "guest_level": 24, "guest_bonus": 0.1},
    },
}

PREVIOUS_MISSION_UPDATES: dict[str, dict[str, Any]] = {
    "jingyanggang": {
        "enemy_technology": {"level": 2, "guest_level": 15, "guest_bonus": 0.0},
    },
    "huashan_lunjian": {
        "enemy_technology": {"level": 2, "guest_level": 20, "guest_bonus": 0.08},
    },
    "fugui_shanzhuang": {
        "enemy_technology": {"level": 3, "guest_level": 40, "guest_bonus": 0.05},
    },
    "yingxiong_jiumei": {
        "enemy_troops": {"dao_ke": 100},
        "enemy_technology": {"level": 3, "guest_level": 20, "guest_bonus": 0.05},
    },
}

JINGYANG_REMOVED_BLUEPRINT_GROUP: dict[str, Any] = {
    "label": "木甲犀图纸",
    "chance": 0.25,
    "min_quantity": 1,
    "max_quantity": 1,
    "choices": [{"item_key": "blueprint_mujiaxi", "weight": 1}],
}

QIUXI_ADDED_GROUPS: tuple[dict[str, Any], ...] = (
    {
        "label": "fangdajing",
        "chance": 0.2,
        "min_quantity": 1,
        "max_quantity": 2,
        "choices": [{"item_key": "fangdajing", "weight": 1}],
    },
    {
        "label": "recruitment_speedup_card",
        "chance": 0.1,
        "min_quantity": 1,
        "max_quantity": 1,
        "choices": [{"item_key": "recruitment_speedup_card", "weight": 1}],
    },
)


def _is_group_for_item(group: dict[str, Any], item_key: str, *, labels: frozenset[str]) -> bool:
    label = str(group.get("label") or "")
    if label in labels:
        return True
    choices = group.get("choices")
    return (
        isinstance(choices, list)
        and len(choices) == 1
        and isinstance(choices[0], dict)
        and str(choices[0].get("item_key") or "") == item_key
    )


def _sync_chest_payload(chest: Any, new_groups: list[dict[str, Any]], *, database: str) -> None:
    payload = deepcopy(chest.effect_payload)
    payload["random_item_groups"] = new_groups
    if payload != chest.effect_payload:
        chest.effect_payload = payload
        chest.save(using=database, update_fields=["effect_payload"])


def _sync_junior_missions_and_chests(apps: Any, schema_editor: Any, *, reverse: bool = False) -> None:
    database = schema_editor.connection.alias
    MissionTemplate = apps.get_model("gameplay", "MissionTemplate")
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")

    mission_map = PREVIOUS_MISSION_UPDATES if reverse else MISSION_UPDATES
    with transaction.atomic(using=database):
        for key, fields in mission_map.items():
            MissionTemplate.objects.using(database).filter(key=key).update(**deepcopy(fields))

        jingyang_chest = ItemTemplate.objects.using(database).filter(key="mission_chest_v3_jingyanggang").first()
        if jingyang_chest is not None and isinstance(jingyang_chest.effect_payload, dict):
            raw_groups = jingyang_chest.effect_payload.get("random_item_groups")
            if isinstance(raw_groups, list):
                filtered = [
                    deepcopy(group)
                    for group in raw_groups
                    if not (
                        isinstance(group, dict)
                        and _is_group_for_item(
                            group,
                            "blueprint_mujiaxi",
                            labels=frozenset({"木甲犀图纸", "blueprint_mujiaxi"}),
                        )
                    )
                ]
                if reverse:
                    filtered.append(deepcopy(JINGYANG_REMOVED_BLUEPRINT_GROUP))
                _sync_chest_payload(jingyang_chest, filtered, database=database)

        qiuxi_chest = ItemTemplate.objects.using(database).filter(key="mission_chest_v3_qiuxi_duan_queqiao").first()
        if qiuxi_chest is not None and isinstance(qiuxi_chest.effect_payload, dict):
            raw_groups = qiuxi_chest.effect_payload.get("random_item_groups")
            if isinstance(raw_groups, list):
                target_keys = {entry["label"] for entry in QIUXI_ADDED_GROUPS}
                filtered = [
                    deepcopy(group)
                    for group in raw_groups
                    if not (
                        isinstance(group, dict)
                        and any(
                            _is_group_for_item(group, item_key, labels=frozenset({item_key}))
                            for item_key in target_keys
                        )
                    )
                ]
                if not reverse:
                    filtered.extend(deepcopy(group) for group in QIUXI_ADDED_GROUPS)
                _sync_chest_payload(qiuxi_chest, filtered, database=database)


def apply_junior_missions_and_chests(apps: Any, schema_editor: Any) -> None:
    _sync_junior_missions_and_chests(apps, schema_editor, reverse=False)


def revert_junior_missions_and_chests(apps: Any, schema_editor: Any) -> None:
    _sync_junior_missions_and_chests(apps, schema_editor, reverse=True)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0393_device_bonuses_and_gladiator_blueprints"),
    ]

    operations = [
        migrations.RunPython(
            apply_junior_missions_and_chests,
            revert_junior_missions_and_chests,
            atomic=True,
        ),
    ]
