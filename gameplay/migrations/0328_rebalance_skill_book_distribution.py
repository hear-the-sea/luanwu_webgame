"""理顺技能书分布与定价：区分常规紫书与毕业紫书，收紧帮会高阶箱与低门槛高级关的毕业书产出。"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from django.core.cache import cache
from django.db import migrations, transaction

BOOK_PRICE_UPDATES: dict[str, tuple[int, int]] = {
    # item_key: (previous_price, new_price)
    "book_taiyi_wind": (200000, 80000),
    "book_tangseng_sermon": (550000, 300000),
    "book_thunder_nine_heavens": (600000, 320000),
    "book_meteor_pierce_moon": (240000, 660000),
}

PREV_BLUE_BOX_CHOICES: list[dict[str, Any]] = [
    {"item_key": "book_flower_rain", "weight": 18},
    {"item_key": "book_soul_erode", "weight": 18},
    {"item_key": "book_red_lotus_dance", "weight": 16},
    {"item_key": "book_fatal_chain_sword", "weight": 15},
    {"item_key": "book_meteor_pierce_moon", "weight": 15},
    {"item_key": "book_last_chance_revival", "weight": 12},
    {"item_key": "book_draw_enemy_blades", "weight": 12},
]

NEW_BLUE_BOX_CHOICES: list[dict[str, Any]] = [
    {"item_key": "book_flower_rain", "weight": 18},
    {"item_key": "book_soul_erode", "weight": 18},
    {"item_key": "book_red_lotus_dance", "weight": 16},
    {"item_key": "book_fatal_chain_sword", "weight": 15},
    {"item_key": "book_last_chance_revival", "weight": 12},
    {"item_key": "book_draw_enemy_blades", "weight": 12},
    {"item_key": "book_tangseng_sermon", "weight": 10},
    {"item_key": "book_thunder_nine_heavens", "weight": 10},
]

PREV_PURPLE_BOX_CHOICES: list[dict[str, Any]] = [
    {"item_key": "book_five_thunder_descent", "weight": 18},
    {"item_key": "book_brahma_true_fire", "weight": 16},
    {"item_key": "book_hell_instant_formation", "weight": 15},
    {"item_key": "book_prison_break_blade", "weight": 15},
    {"item_key": "book_comrade_command", "weight": 12},
    {"item_key": "book_desperate_beast", "weight": 12},
    {"item_key": "book_bloodthirsty_fury", "weight": 10},
]

NEW_PURPLE_BOX_CHOICES: list[dict[str, Any]] = [
    {"item_key": "book_five_thunder_descent", "weight": 20},
    {"item_key": "book_prison_break_blade", "weight": 20},
    {"item_key": "book_hell_instant_formation", "weight": 16},
    {"item_key": "book_meteor_pierce_moon", "weight": 16},
    {"item_key": "book_desperate_beast", "weight": 14},
    {"item_key": "book_comrade_command", "weight": 14},
]

PREV_REFINED_BOX_CHOICES: list[dict[str, Any]] = [
    {"item_key": "book_five_thunder_descent", "weight": 22},
    {"item_key": "book_brahma_true_fire", "weight": 22},
    {"item_key": "book_hell_instant_formation", "weight": 18},
    {"item_key": "book_city_felling_strike", "weight": 18},
    {"item_key": "book_comrade_command", "weight": 16},
    {"item_key": "book_desperate_beast", "weight": 16},
    {"item_key": "book_bloodthirsty_fury", "weight": 14},
]

NEW_REFINED_BOX_CHOICES: list[dict[str, Any]] = [
    {"item_key": "book_five_thunder_descent", "weight": 16},
    {"item_key": "book_prison_break_blade", "weight": 16},
    {"item_key": "book_hell_instant_formation", "weight": 14},
    {"item_key": "book_meteor_pierce_moon", "weight": 14},
    {"item_key": "book_desperate_beast", "weight": 13},
    {"item_key": "book_comrade_command", "weight": 13},
    {"item_key": "book_brahma_true_fire", "weight": 5},
    {"item_key": "book_city_felling_strike", "weight": 5},
    {"item_key": "book_bloodthirsty_fury", "weight": 4},
]

PREV_MASTER_BOX_CHOICES: list[dict[str, Any]] = [
    {"item_key": "book_five_thunder_descent", "weight": 22},
    {"item_key": "book_brahma_true_fire", "weight": 22},
    {"item_key": "book_stratagem_burst", "weight": 20},
    {"item_key": "book_city_felling_strike", "weight": 18},
    {"item_key": "book_hell_instant_formation", "weight": 18},
    {"item_key": "book_comrade_command", "weight": 16},
    {"item_key": "book_desperate_beast", "weight": 16},
    {"item_key": "book_bloodthirsty_fury", "weight": 14},
]

NEW_MASTER_BOX_CHOICES: list[dict[str, Any]] = [
    {"item_key": "book_five_thunder_descent", "weight": 15},
    {"item_key": "book_prison_break_blade", "weight": 15},
    {"item_key": "book_hell_instant_formation", "weight": 12},
    {"item_key": "book_meteor_pierce_moon", "weight": 12},
    {"item_key": "book_desperate_beast", "weight": 12},
    {"item_key": "book_comrade_command", "weight": 12},
    {"item_key": "book_brahma_true_fire", "weight": 6},
    {"item_key": "book_city_felling_strike", "weight": 6},
    {"item_key": "book_stratagem_burst", "weight": 5},
    {"item_key": "book_bloodthirsty_fury", "weight": 5},
]


def _build_guild_box_payload(choices: list[dict[str, Any]], extra_draws: int = 0) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "skill_book_chance": 1,
        "skill_book_choices": deepcopy(choices),
    }
    if extra_draws > 0:
        payload["random_item_groups"] = [
            {"chance": 1, "min_quantity": 1, "max_quantity": 1, "choices": deepcopy(choices)}
            for _ in range(extra_draws)
        ]
    return payload


GUILD_BOX_UPDATES: dict[str, dict[str, Any]] = {
    "guild_skill_book_box_blue": {
        "description": "帮会藏书阁整理的进阶书箱，必得1本蓝色技能书。",
        "effect_payload": _build_guild_box_payload(NEW_BLUE_BOX_CHOICES),
    },
    "guild_skill_book_box_purple": {
        "description": "必得1本常规紫色技能书，不再开出蓝色技能书。",
        "effect_payload": _build_guild_box_payload(NEW_PURPLE_BOX_CHOICES),
    },
    "guild_skill_book_box_refined": {
        "description": "精研秘籍，独立抽取2本紫色技能书，含少量高阶秘籍，可能重复。",
        "effect_payload": _build_guild_box_payload(NEW_REFINED_BOX_CHOICES, extra_draws=1),
    },
    "guild_skill_book_box_master": {
        "description": "宗师秘藏，独立抽取3本紫色技能书，有机会获得梵天真火、倾城一击、奇策突袭等高阶秘籍，可能重复。",
        "effect_payload": _build_guild_box_payload(NEW_MASTER_BOX_CHOICES, extra_draws=2),
    },
}

PREVIOUS_GUILD_BOX_UPDATES: dict[str, dict[str, Any]] = {
    "guild_skill_book_box_blue": {
        "description": "帮会藏书阁整理的进阶书箱，必得1本蓝色或紫色技能书，紫色概率约14.15%。",
        "effect_payload": _build_guild_box_payload(PREV_BLUE_BOX_CHOICES),
    },
    "guild_skill_book_box_purple": {
        "description": "必得1本紫色技能书，不再开出蓝色技能书。",
        "effect_payload": _build_guild_box_payload(PREV_PURPLE_BOX_CHOICES),
    },
    "guild_skill_book_box_refined": {
        "description": "精研秘籍，独立抽取2本紫色技能书，每本均为紫色，可能重复。",
        "effect_payload": _build_guild_box_payload(PREV_REFINED_BOX_CHOICES, extra_draws=1),
    },
    "guild_skill_book_box_master": {
        "description": "宗师秘藏，独立抽取3本紫色技能书，含五雷降世、奇策突袭等高阶秘籍，可能重复。",
        "effect_payload": _build_guild_box_payload(PREV_MASTER_BOX_CHOICES, extra_draws=2),
    },
}

PREV_WORK_CHEST_LARGE_BOOK_KEYS: list[str] = [
    "book_thunder_nine_heavens",
    "book_tangseng_sermon",
    "book_red_lotus_dance",
    "book_fatal_chain_sword",
    "book_soul_erode",
    "book_five_thunder_descent",
    "book_dragon_break_curse",
    "book_endless_chatter",
    "book_steadfast_planning",
    "book_iron_wall_heart",
    "book_last_chance_revival",
    "book_draw_enemy_blades",
]

NEW_WORK_CHEST_LARGE_BOOK_CHOICES: list[dict[str, Any]] = [
    {"item_key": "book_flower_rain", "weight": 12},
    {"item_key": "book_soul_erode", "weight": 12},
    {"item_key": "book_red_lotus_dance", "weight": 12},
    {"item_key": "book_fatal_chain_sword", "weight": 12},
    {"item_key": "book_tangseng_sermon", "weight": 12},
    {"item_key": "book_thunder_nine_heavens", "weight": 12},
    {"item_key": "book_last_chance_revival", "weight": 12},
    {"item_key": "book_draw_enemy_blades", "weight": 12},
    {"item_key": "book_five_thunder_descent", "weight": 2},
    {"item_key": "book_prison_break_blade", "weight": 2},
]

PREV_MOONCAKE_BLUE_BOOKS: list[str] = [
    "book_meteor_pierce_moon",
    "book_flower_rain",
    "book_soul_erode",
    "book_red_lotus_dance",
    "book_fatal_chain_sword",
]

NEW_MOONCAKE_BLUE_BOOKS: list[str] = [
    "book_flower_rain",
    "book_soul_erode",
    "book_red_lotus_dance",
    "book_fatal_chain_sword",
    "book_tangseng_sermon",
    "book_thunder_nine_heavens",
]


def _single_book_group(item_key: str, chance: float) -> dict[str, Any]:
    return {
        "label": item_key,
        "chance": chance,
        "min_quantity": 1,
        "max_quantity": 1,
        "choices": [{"item_key": item_key, "weight": 1}],
    }


def _upsert_group(
    groups: list[dict[str, Any]],
    new_group: dict[str, Any],
    *,
    replace_labels: set[str] | None = None,
    before_label: str | None = None,
    after_label: str | None = None,
) -> list[dict[str, Any]]:
    targets = set(replace_labels or set()) | {str(new_group.get("label") or "")}
    result: list[dict[str, Any]] = []
    inserted = False
    for group in groups:
        label = str(group.get("label") or "")
        if label in targets:
            if not inserted:
                result.append(deepcopy(new_group))
                inserted = True
            continue
        if not inserted and before_label is not None and label == before_label:
            result.append(deepcopy(new_group))
            inserted = True
        result.append(deepcopy(group))
        if not inserted and after_label is not None and label == after_label:
            result.append(deepcopy(new_group))
            inserted = True
    if not inserted:
        result.append(deepcopy(new_group))
    return result


def _remove_groups(groups: list[dict[str, Any]], labels: set[str]) -> list[dict[str, Any]]:
    return [deepcopy(group) for group in groups if str(group.get("label") or "") not in labels]


def _transform_mission_chest_groups(
    chest_key: str, groups: list[dict[str, Any]], *, reverse: bool
) -> list[dict[str, Any]]:
    if chest_key == "mission_chest_v3_jiguanshou_chuxian":
        if reverse:
            return _remove_groups(groups, {"book_iron_wall_heart"})
        return _upsert_group(groups, _single_book_group("book_iron_wall_heart", 0.05), before_label="机关入门")

    if chest_key == "mission_chest_v3_taozi_fenban":
        if reverse:
            return _remove_groups(groups, {"book_taiyi_wind"})
        return _upsert_group(groups, _single_book_group("book_taiyi_wind", 0.05), after_label="道观补给")

    if chest_key == "mission_chest_v3_xisui_yougu":
        choices = (
            [row for row in PREV_BLUE_BOX_CHOICES if row["item_key"] != "book_meteor_pierce_moon"]
            if reverse
            else NEW_BLUE_BOX_CHOICES
        )
        return _upsert_group(
            groups,
            {"label": "中级技能书", "chance": 0.05, "min_quantity": 1, "max_quantity": 1, "choices": choices},
        )

    if chest_key == "mission_chest_v3_yijin_mijing":
        choices = PREV_PURPLE_BOX_CHOICES if reverse else NEW_PURPLE_BOX_CHOICES
        return _upsert_group(
            groups,
            {"label": "高级技能书", "chance": 0.08, "min_quantity": 1, "max_quantity": 1, "choices": choices},
        )

    if chest_key == "mission_chest_v3_simian_chuge":
        if reverse:
            keys = [
                "book_last_chance_revival",
                "book_draw_enemy_blades",
                "book_desperate_beast",
                "book_bloodthirsty_fury",
            ]
            chance = 0.1
        else:
            keys = ["book_last_chance_revival", "book_draw_enemy_blades", "book_desperate_beast"]
            chance = 0.09
        return _upsert_group(
            groups,
            {
                "label": "被动秘术",
                "chance": chance,
                "min_quantity": 1,
                "max_quantity": 1,
                "choices": [{"item_key": k, "weight": 1} for k in keys],
            },
            before_label="霸王名驹",
        )

    if chest_key == "mission_chest_v3_zhuiji_manzu":
        updated = _upsert_group(
            groups,
            _single_book_group("book_dragon_roar", 0.025 if reverse else 0.012),
            after_label="experience_pineapple",
        )
        if reverse:
            civil_group = {
                "label": "高阶文系秘术",
                "chance": 0.06,
                "min_quantity": 1,
                "max_quantity": 1,
                "choices": [
                    {"item_key": "book_five_thunder_descent", "weight": 1},
                    {"item_key": "book_brahma_true_fire", "weight": 1},
                ],
            }
            return _upsert_group(
                updated,
                civil_group,
                replace_labels={"book_five_thunder_descent", "高阶文系秘术"},
                before_label="塞外玄武",
            )
        return _upsert_group(
            updated,
            _single_book_group("book_five_thunder_descent", 0.04),
            replace_labels={"高阶文系秘术", "book_five_thunder_descent"},
            before_label="塞外玄武",
        )

    if chest_key == "mission_chest_v3_sishui_huaxiong_chengwei":
        if reverse:
            return _remove_groups(groups, {"book_comrade_command"})
        return _upsert_group(groups, _single_book_group("book_comrade_command", 0.04), before_label="关前紫备")

    if chest_key == "mission_chest_v3_guandu_zhizhan":
        if reverse:
            return _remove_groups(groups, {"book_brahma_true_fire"})
        return _upsert_group(groups, _single_book_group("book_brahma_true_fire", 0.03), before_label="官渡橙色军备")

    if chest_key == "mission_chest_v3_fengbang_tianmen":
        if reverse:
            return _upsert_group(
                groups,
                _single_book_group("book_five_thunder_descent", 0.05),
                replace_labels={"book_brahma_true_fire", "book_five_thunder_descent"},
                before_label="仙门锻材",
            )
        return _upsert_group(
            groups,
            _single_book_group("book_brahma_true_fire", 0.04),
            replace_labels={"book_five_thunder_descent", "book_brahma_true_fire"},
            before_label="仙门锻材",
        )

    return groups


MISSION_CHEST_KEYS: tuple[str, ...] = (
    "mission_chest_v3_jiguanshou_chuxian",
    "mission_chest_v3_taozi_fenban",
    "mission_chest_v3_xisui_yougu",
    "mission_chest_v3_yijin_mijing",
    "mission_chest_v3_simian_chuge",
    "mission_chest_v3_zhuiji_manzu",
    "mission_chest_v3_sishui_huaxiong_chengwei",
    "mission_chest_v3_guandu_zhizhan",
    "mission_chest_v3_fengbang_tianmen",
)


def _save_if_changed(obj: Any, database: str, updates: dict[str, Any]) -> None:
    changed: list[str] = []
    for field_name, value in updates.items():
        if getattr(obj, field_name) != value:
            setattr(obj, field_name, value)
            changed.append(field_name)
    if changed:
        obj.save(using=database, update_fields=changed)


def _sync_skill_book_distribution(apps: Any, schema_editor: Any, *, reverse: bool = False) -> None:
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    Skill = apps.get_model("guests", "Skill")
    price_idx = 0 if reverse else 1
    guild_box_map = PREVIOUS_GUILD_BOX_UPDATES if reverse else GUILD_BOX_UPDATES

    with transaction.atomic(using=database):
        # 1. 修正 4 本技能书定价倒挂
        for key, prices in BOOK_PRICE_UPDATES.items():
            obj = ItemTemplate.objects.using(database).filter(key=key).first()
            if obj is not None:
                _save_if_changed(obj, database, {"price": prices[price_idx]})

        # 2. 更新 4 档帮会技能书箱（保留既有图标与库存）
        for key, fields in guild_box_map.items():
            obj = ItemTemplate.objects.using(database).filter(key=key).first()
            if obj is not None:
                _save_if_changed(obj, database, deepcopy(fields))

        # 3. 更新高级打工宝箱技能书池（保留银两、装备与锻材随机组）
        large_box = ItemTemplate.objects.using(database).filter(key="work_chest_large").first()
        if large_box is not None and isinstance(large_box.effect_payload, dict):
            payload = deepcopy(large_box.effect_payload)
            if reverse:
                payload.pop("skill_book_choices", None)
                payload["skill_book_keys"] = deepcopy(PREV_WORK_CHEST_LARGE_BOOK_KEYS)
            else:
                payload.pop("skill_book_keys", None)
                payload["skill_book_choices"] = deepcopy(NEW_WORK_CHEST_LARGE_BOOK_CHOICES)
            _save_if_changed(large_box, database, {"effect_payload": payload})

        # 4. 更新月饼 2% 蓝书池（移出错放紫书《流星贯月》，补齐《唐僧说禅》《雷动九天》）
        mooncake = ItemTemplate.objects.using(database).filter(key="mid_autumn_mooncake").first()
        if mooncake is not None and isinstance(mooncake.effect_payload, dict):
            payload = deepcopy(mooncake.effect_payload)
            groups = payload.get("random_item_groups")
            if isinstance(groups, list):
                target_keys = PREV_MOONCAKE_BLUE_BOOKS if reverse else NEW_MOONCAKE_BLUE_BOOKS
                match_sets = {frozenset(PREV_MOONCAKE_BLUE_BOOKS), frozenset(NEW_MOONCAKE_BLUE_BOOKS)}
                for group in groups:
                    if not isinstance(group, dict) or group.get("chance") != 0.02:
                        continue
                    existing_keys = frozenset(
                        str(c.get("item_key") or "") for c in (group.get("choices") or []) if isinstance(c, dict)
                    )
                    if existing_keys in match_sets:
                        group["choices"] = [{"item_key": k, "weight": 1} for k in target_keys]
                _save_if_changed(mooncake, database, {"effect_payload": payload})

        # 5. 更新 9 个个人任务 v3 宝箱的技能书随机组（不改动历史 v2 宝箱与既有图标）
        for chest_key in MISSION_CHEST_KEYS:
            obj = ItemTemplate.objects.using(database).filter(key=chest_key).first()
            if obj is None or not isinstance(obj.effect_payload, dict):
                continue
            payload = deepcopy(obj.effect_payload)
            raw_groups = payload.get("random_item_groups")
            if not isinstance(raw_groups, list):
                continue
            payload["random_item_groups"] = _transform_mission_chest_groups(chest_key, raw_groups, reverse=reverse)
            _save_if_changed(obj, database, {"effect_payload": payload})

        # 6. 确保龙吟破阵显式标记为主动技能
        if not reverse:
            dragon = Skill.objects.using(database).filter(key="dragon_roar").first()
            if dragon is not None and getattr(dragon, "kind", None) != "active":
                dragon.kind = "active"
                dragon.save(using=database, update_fields=["kind"])
                transaction.on_commit(lambda: cache.delete("battle:guest_templates"), using=database, robust=True)


def apply_skill_book_distribution(apps: Any, schema_editor: Any) -> None:
    _sync_skill_book_distribution(apps, schema_editor, reverse=False)


def revert_skill_book_distribution(apps: Any, schema_editor: Any) -> None:
    _sync_skill_book_distribution(apps, schema_editor, reverse=True)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0327_rebalance_manzu_missions_and_pubayi_card"),
    ]

    operations = [
        migrations.RunPython(apply_skill_book_distribution, revert_skill_book_distribution, atomic=True),
    ]
