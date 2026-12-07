"""调整蛮族入侵为中级偏强防守任务、追击蛮族高级掉落与蒲巴乙门客卡掉率/招募权重。"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from django.db import migrations, transaction

MISSION_UPDATES: dict[str, dict[str, Any]] = {
    "manzu_ruqin": {
        "difficulty": "intermediate",
        "enemy_technology": {"level": 8, "guest_level": 80, "guest_bonus": 0.28},
        "enemy_troops": {"qiang_wang": 1100, "arrow_god": 850, "bloodthirsty_cavalry": 850},
        "drop_table": {"silver": 50000, "mission_chest_v3_manzu_ruqin": 1},
    },
    "zhuiji_manzu": {
        "drop_table": {"silver": 65000, "mission_chest_v3_zhuiji_manzu": 1},
    },
}

PREVIOUS_MISSION_UPDATES: dict[str, dict[str, Any]] = {
    "manzu_ruqin": {
        "difficulty": "advanced",
        "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 0.95},
        "enemy_troops": {"qiang_wang": 2500, "arrow_god": 2000, "bloodthirsty_cavalry": 2000},
        "drop_table": {"silver": 85000, "mission_chest_v3_manzu_ruqin": 1},
    },
    "zhuiji_manzu": {
        "drop_table": {"silver": 55000, "mission_chest_v3_zhuiji_manzu": 1},
    },
}

ITEM_UPDATES: dict[str, dict[str, Any]] = {
    "pubayi_guest_card": {
        "effect_payload": {
            "action": "summon_guest",
            "choices": [
                {"template_key": "pubayi_blue", "weight": 40},
                {"template_key": "pubayi_green", "weight": 60},
            ],
        },
    },
    "mission_chest_v3_manzu_ruqin": {
        "rarity": "blue",
        "effect_payload": {
            "mission_reward_version": 1,
            "mission_key": "manzu_ruqin",
            "reward_theme": "中阶守庄压轴：蓝阶文系秘术、经验菠萝与蒲巴乙门客卡",
            "item_rewards": [
                {"item_key": "buxuedan", "min_quantity": 2, "max_quantity": 2},
                {"item_key": "tong", "min_quantity": 8, "max_quantity": 8},
                {"item_key": "xi", "min_quantity": 5, "max_quantity": 5},
                {"item_key": "tie", "min_quantity": 3, "max_quantity": 3},
            ],
            "random_item_groups": [
                {
                    "label": "experience_pineapple",
                    "chance": 0.45,
                    "min_quantity": 5,
                    "max_quantity": 5,
                    "choices": [{"item_key": "experience_pineapple", "weight": 1}],
                },
                {
                    "label": "蓝阶文系秘术",
                    "chance": 0.12,
                    "min_quantity": 1,
                    "max_quantity": 1,
                    "choices": [
                        {"item_key": "book_flower_rain", "weight": 1},
                        {"item_key": "book_soul_erode", "weight": 1},
                        {"item_key": "book_red_lotus_dance", "weight": 1},
                        {"item_key": "book_thunder_nine_heavens", "weight": 1},
                        {"item_key": "book_tangseng_sermon", "weight": 1},
                    ],
                },
                {
                    "label": "pubayi_guest_card",
                    "chance": 0.15,
                    "min_quantity": 1,
                    "max_quantity": 1,
                    "choices": [{"item_key": "pubayi_guest_card", "weight": 1}],
                },
            ],
            "reward_balance_version": 3,
            "blueprint_material_support": {},
            "blueprint_forging_requirements": {},
            "experience_fruit_source": "battle_salvage",
        },
    },
    "mission_chest_v3_zhuiji_manzu": {
        "rarity": "purple",
        "effect_payload": {
            "mission_reward_version": 1,
            "mission_key": "zhuiji_manzu",
            "reward_theme": "高阶追击：塞外玄武套装、高阶秘术与蒲巴乙门客卡",
            "item_rewards": [
                {"item_key": "buxuedan", "min_quantity": 4, "max_quantity": 4},
                {"item_key": "tong", "min_quantity": 12, "max_quantity": 12},
                {"item_key": "xi", "min_quantity": 8, "max_quantity": 8},
                {"item_key": "tie", "min_quantity": 5, "max_quantity": 5},
            ],
            "random_item_groups": [
                {
                    "label": "experience_pineapple",
                    "chance": 0.8,
                    "min_quantity": 12,
                    "max_quantity": 12,
                    "choices": [{"item_key": "experience_pineapple", "weight": 1}],
                },
                {
                    "label": "book_dragon_roar",
                    "chance": 0.025,
                    "min_quantity": 1,
                    "max_quantity": 1,
                    "choices": [{"item_key": "book_dragon_roar", "weight": 1}],
                },
                {
                    "label": "高阶文系秘术",
                    "chance": 0.06,
                    "min_quantity": 1,
                    "max_quantity": 1,
                    "choices": [
                        {"item_key": "book_five_thunder_descent", "weight": 1},
                        {"item_key": "book_brahma_true_fire", "weight": 1},
                    ],
                },
                {
                    "label": "塞外玄武",
                    "chance": 0.24,
                    "min_quantity": 1,
                    "max_quantity": 1,
                    "choices": [
                        {"item_key": "equip_xuanwukui", "weight": 1},
                        {"item_key": "equip_xuanwujia", "weight": 1},
                        {"item_key": "equip_xuanwuxue", "weight": 1},
                        {"item_key": "equip_xuanwuchui", "weight": 1},
                        {"item_key": "equip_tiancanbaoyi", "weight": 1},
                    ],
                },
                {
                    "label": "pubayi_guest_card",
                    "chance": 0.25,
                    "min_quantity": 1,
                    "max_quantity": 1,
                    "choices": [{"item_key": "pubayi_guest_card", "weight": 1}],
                },
            ],
            "reward_balance_version": 3,
            "blueprint_material_support": {},
            "blueprint_forging_requirements": {},
            "experience_fruit_source": "battle_salvage",
        },
    },
}

PREVIOUS_ITEM_UPDATES: dict[str, dict[str, Any]] = {
    "pubayi_guest_card": {
        "effect_payload": {
            "action": "summon_guest",
            "choices": [
                {"template_key": "pubayi_blue", "weight": 10},
                {"template_key": "pubayi_green", "weight": 90},
            ],
        },
    },
    "mission_chest_v3_manzu_ruqin": {
        "rarity": "purple",
        "effect_payload": {
            "mission_reward_version": 1,
            "mission_key": "manzu_ruqin",
            "reward_theme": "后期守庄与文客招募：文系秘术、蒲巴乙召唤卡",
            "item_rewards": [
                {"item_key": "buxuedan", "min_quantity": 4, "max_quantity": 4},
                {"item_key": "tong", "min_quantity": 12, "max_quantity": 12},
                {"item_key": "xi", "min_quantity": 8, "max_quantity": 8},
                {"item_key": "tie", "min_quantity": 5, "max_quantity": 5},
            ],
            "random_item_groups": [
                {
                    "label": "experience_watermelon",
                    "chance": 0.6,
                    "min_quantity": 3,
                    "max_quantity": 3,
                    "choices": [{"item_key": "experience_watermelon", "weight": 1}],
                },
                {
                    "label": "civil_skill_book_box",
                    "chance": 0.18,
                    "min_quantity": 1,
                    "max_quantity": 1,
                    "choices": [
                        {"item_key": "book_flower_rain", "weight": 1},
                        {"item_key": "book_soul_erode", "weight": 1},
                        {"item_key": "book_red_lotus_dance", "weight": 1},
                        {"item_key": "book_thunder_nine_heavens", "weight": 1},
                        {"item_key": "book_tangseng_sermon", "weight": 1},
                        {"item_key": "book_five_thunder_descent", "weight": 1},
                        {"item_key": "book_brahma_true_fire", "weight": 1},
                    ],
                },
                {
                    "label": "pubayi_guest_card",
                    "chance": 0.1,
                    "min_quantity": 1,
                    "max_quantity": 1,
                    "choices": [{"item_key": "pubayi_guest_card", "weight": 1}],
                },
            ],
            "reward_balance_version": 3,
            "blueprint_material_support": {},
            "blueprint_forging_requirements": {},
            "experience_fruit_source": "battle_salvage",
        },
    },
    "mission_chest_v3_zhuiji_manzu": {
        "rarity": "purple",
        "effect_payload": {
            "mission_reward_version": 1,
            "mission_key": "zhuiji_manzu",
            "reward_theme": "高阶军备：塞外玄武四件套成品与龙吟秘术",
            "item_rewards": [
                {"item_key": "buxuedan", "min_quantity": 4, "max_quantity": 4},
                {"item_key": "tong", "min_quantity": 12, "max_quantity": 12},
                {"item_key": "xi", "min_quantity": 8, "max_quantity": 8},
                {"item_key": "tie", "min_quantity": 5, "max_quantity": 5},
            ],
            "random_item_groups": [
                {
                    "label": "experience_pineapple",
                    "chance": 0.8,
                    "min_quantity": 12,
                    "max_quantity": 12,
                    "choices": [{"item_key": "experience_pineapple", "weight": 1}],
                },
                {
                    "label": "book_dragon_roar",
                    "chance": 0.025,
                    "min_quantity": 1,
                    "max_quantity": 1,
                    "choices": [{"item_key": "book_dragon_roar", "weight": 1}],
                },
                {
                    "label": "塞外玄武",
                    "chance": 0.24,
                    "min_quantity": 1,
                    "max_quantity": 1,
                    "choices": [
                        {"item_key": "equip_xuanwukui", "weight": 1},
                        {"item_key": "equip_xuanwujia", "weight": 1},
                        {"item_key": "equip_xuanwuxue", "weight": 1},
                        {"item_key": "equip_xuanwuchui", "weight": 1},
                        {"item_key": "equip_tiancanbaoyi", "weight": 1},
                    ],
                },
            ],
            "reward_balance_version": 3,
            "blueprint_material_support": {},
            "blueprint_forging_requirements": {},
            "experience_fruit_source": "battle_salvage",
        },
    },
}


def _apply_updates_by_key(model: Any, database: str, updates: dict[str, dict[str, Any]]) -> None:
    for key, fields in updates.items():
        obj = model.objects.using(database).filter(key=key).first()
        if obj is None:
            continue
        changed_fields: list[str] = []
        for field_name, raw_value in fields.items():
            value = deepcopy(raw_value)
            if getattr(obj, field_name) != value:
                setattr(obj, field_name, value)
                changed_fields.append(field_name)
        if changed_fields:
            obj.save(using=database, update_fields=changed_fields)


def _sync_manzu_rebalance(apps: Any, schema_editor: Any, *, reverse: bool = False) -> None:
    database = schema_editor.connection.alias
    MissionTemplate = apps.get_model("gameplay", "MissionTemplate")
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    mission_updates = PREVIOUS_MISSION_UPDATES if reverse else MISSION_UPDATES
    item_updates = PREVIOUS_ITEM_UPDATES if reverse else ITEM_UPDATES

    with transaction.atomic(using=database):
        # 仅同步蛮族双关与蒲巴乙门客卡的数值字段，保留线上图标路径、文案与玩家库存。
        _apply_updates_by_key(MissionTemplate, database, mission_updates)
        _apply_updates_by_key(ItemTemplate, database, item_updates)


def apply_manzu_rebalance(apps: Any, schema_editor: Any) -> None:
    _sync_manzu_rebalance(apps, schema_editor, reverse=False)


def revert_manzu_rebalance(apps: Any, schema_editor: Any) -> None:
    _sync_manzu_rebalance(apps, schema_editor, reverse=True)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0326_rebalance_mission_chest_drop_rates"),
    ]

    operations = [
        migrations.RunPython(apply_manzu_rebalance, revert_manzu_rebalance, atomic=True),
    ]
