"""物品展示与检索分类体系（单一数据源）。

将面向玩家的“展示分类（category / subcategory）”与底层执行语义（effect_type）解耦，
统一供应给仓库、藏宝阁、商店、集市、拍卖行以及 YAML 校验与管理后台。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from django.db.models import Case, IntegerField, Q, When


@dataclass(frozen=True)
class SubcategorySpec:
    key: str
    label: str
    category: str
    rank: int


@dataclass(frozen=True)
class CategorySpec:
    key: str
    label: str
    rank: int
    subcategories: tuple[SubcategorySpec, ...]


class ItemCategoryKey:
    CHEST_SUPPLY = "chest_supply"
    EQUIPMENT = "equipment"
    GUEST_GROWTH = "guest_growth"
    BLUEPRINT_FRAGMENT = "blueprint_fragment"
    UTILITY_ITEM = "utility_item"
    MATERIAL_TOKEN = "material_token"


class ItemSubcategoryKey:
    # 宝箱补给
    MISSION_CHEST = "mission_chest"
    GUILD_WORK_CHEST = "guild_work_chest"
    RESOURCE_PACK = "resource_pack"
    # 装备
    EQUIP_WEAPON = "equip_weapon"
    EQUIP_ORNAMENT = "equip_ornament"
    EQUIP_ARMOR = "equip_armor"
    EQUIP_HELMET = "equip_helmet"
    EQUIP_SHOES = "equip_shoes"
    EQUIP_MOUNT = "equip_mount"
    EQUIP_DEVICE = "equip_device"
    # 门客养成
    GUEST_SUMMON = "guest_summon"
    SKILL_BOOK = "skill_book"
    GUEST_CULTIVATION = "guest_cultivation"
    MEDICINE_EXP = "medicine_exp"
    # 图纸碎片
    FORGE_BLUEPRINT = "forge_blueprint"
    EQUIP_FRAGMENT = "equip_fragment"
    SYNTHESIS_RECIPE = "synthesis_recipe"
    # 功能道具
    MANOR_UTILITY = "manor_utility"
    PVP_STRATEGY = "pvp_strategy"
    # 材料凭证
    CURRENCY_SUPPLY = "currency_supply"
    CRAFTING_MATERIAL = "crafting_material"
    RANCH_PRODUCE = "ranch_produce"
    QUEST_TOKEN = "quest_token"


def _build_category_specs() -> tuple[CategorySpec, ...]:
    raw_specs: tuple[tuple[str, str, tuple[tuple[str, str], ...]], ...] = (
        (
            ItemCategoryKey.CHEST_SUPPLY,
            "宝箱补给",
            (
                (ItemSubcategoryKey.MISSION_CHEST, "任务宝箱"),
                (ItemSubcategoryKey.GUILD_WORK_CHEST, "帮会打工箱"),
                (ItemSubcategoryKey.RESOURCE_PACK, "资源补给包"),
            ),
        ),
        (
            ItemCategoryKey.EQUIPMENT,
            "装备",
            (
                (ItemSubcategoryKey.EQUIP_WEAPON, "武器"),
                (ItemSubcategoryKey.EQUIP_ARMOR, "衣服"),
                (ItemSubcategoryKey.EQUIP_HELMET, "头盔"),
                (ItemSubcategoryKey.EQUIP_SHOES, "鞋子"),
                (ItemSubcategoryKey.EQUIP_ORNAMENT, "饰品"),
                (ItemSubcategoryKey.EQUIP_MOUNT, "坐骑"),
                (ItemSubcategoryKey.EQUIP_DEVICE, "器械"),
            ),
        ),
        (
            ItemCategoryKey.GUEST_GROWTH,
            "门客养成",
            (
                (ItemSubcategoryKey.GUEST_SUMMON, "召唤信物"),
                (ItemSubcategoryKey.SKILL_BOOK, "技能书"),
                (ItemSubcategoryKey.GUEST_CULTIVATION, "升阶洗炼"),
                (ItemSubcategoryKey.MEDICINE_EXP, "药品经验"),
            ),
        ),
        (
            ItemCategoryKey.BLUEPRINT_FRAGMENT,
            "图纸碎片",
            (
                (ItemSubcategoryKey.FORGE_BLUEPRINT, "锻造图纸"),
                (ItemSubcategoryKey.EQUIP_FRAGMENT, "神兵碎片"),
                (ItemSubcategoryKey.SYNTHESIS_RECIPE, "合成配方"),
            ),
        ),
        (
            ItemCategoryKey.UTILITY_ITEM,
            "功能道具",
            (
                (ItemSubcategoryKey.MANOR_UTILITY, "庄园日常"),
                (ItemSubcategoryKey.PVP_STRATEGY, "谋略对抗"),
            ),
        ),
        (
            ItemCategoryKey.MATERIAL_TOKEN,
            "材料凭证",
            (
                (ItemSubcategoryKey.CURRENCY_SUPPLY, "通货物资"),
                (ItemSubcategoryKey.CRAFTING_MATERIAL, "锻造材料"),
                (ItemSubcategoryKey.RANCH_PRODUCE, "牧场特产"),
                (ItemSubcategoryKey.QUEST_TOKEN, "任务凭证"),
            ),
        ),
    )

    specs: list[CategorySpec] = []
    sub_rank = 0
    for cat_rank, (cat_key, cat_label, raw_subs) in enumerate(raw_specs):
        subs: list[SubcategorySpec] = []
        for sub_key, sub_label in raw_subs:
            subs.append(SubcategorySpec(key=sub_key, label=sub_label, category=cat_key, rank=sub_rank))
            sub_rank += 1
        specs.append(CategorySpec(key=cat_key, label=cat_label, rank=cat_rank, subcategories=tuple(subs)))
    return tuple(specs)


ITEM_CATEGORY_SPECS: tuple[CategorySpec, ...] = _build_category_specs()
ITEM_CATEGORY_BY_KEY: dict[str, CategorySpec] = {spec.key: spec for spec in ITEM_CATEGORY_SPECS}
ITEM_SUBCATEGORY_BY_KEY: dict[str, SubcategorySpec] = {
    sub.key: sub for spec in ITEM_CATEGORY_SPECS for sub in spec.subcategories
}

ITEM_CATEGORY_CHOICES: tuple[tuple[str, str], ...] = tuple((spec.key, spec.label) for spec in ITEM_CATEGORY_SPECS)
ITEM_SUBCATEGORY_CHOICES: tuple[tuple[str, str], ...] = tuple(
    (sub.key, sub.label) for spec in ITEM_CATEGORY_SPECS for sub in spec.subcategories
)

VALID_ITEM_CATEGORIES: frozenset[str] = frozenset(ITEM_CATEGORY_BY_KEY)
VALID_ITEM_SUBCATEGORIES: frozenset[str] = frozenset(ITEM_SUBCATEGORY_BY_KEY)
SUBCATEGORY_TO_CATEGORY: dict[str, str] = {sub_key: sub.category for sub_key, sub in ITEM_SUBCATEGORY_BY_KEY.items()}

CATEGORY_RANK: dict[str, int] = {spec.key: spec.rank for spec in ITEM_CATEGORY_SPECS}
SUBCATEGORY_RANK: dict[str, int] = {sub_key: sub.rank for sub_key, sub in ITEM_SUBCATEGORY_BY_KEY.items()}

# 兼容旧 URL / 历史书签参数到新版 (category, subcategory) 的映射
LEGACY_CATEGORY_PARAM_ALIASES: dict[str, tuple[str, str]] = {
    "tool": (ItemCategoryKey.UTILITY_ITEM, "all"),
    "tools": (ItemCategoryKey.UTILITY_ITEM, "all"),
    "magnifying_glass": (ItemCategoryKey.UTILITY_ITEM, ItemSubcategoryKey.MANOR_UTILITY),
    "peace_shield": (ItemCategoryKey.UTILITY_ITEM, ItemSubcategoryKey.MANOR_UTILITY),
    "manor_rename": (ItemCategoryKey.UTILITY_ITEM, ItemSubcategoryKey.MANOR_UTILITY),
    "loot_box": (ItemCategoryKey.CHEST_SUPPLY, "all"),
    "resource": (ItemCategoryKey.MATERIAL_TOKEN, "all"),
    "medicine": (ItemCategoryKey.GUEST_GROWTH, ItemSubcategoryKey.MEDICINE_EXP),
    "experience_items": (ItemCategoryKey.GUEST_GROWTH, ItemSubcategoryKey.MEDICINE_EXP),
    "other": (ItemCategoryKey.UTILITY_ITEM, "all"),
}

# 用于缺少显式分类的动态模板/测试数据自动推导
LEGACY_MISSION_CHEST_ITEM_KEYS: frozenset[str] = frozenset(
    {
        "mid_autumn_mooncake",
        "passive_skill_book_box",
        "civil_skill_book_box",
        "saiwai_equipment_box",
        "fengshen_equipment_box",
        "huashan_wulin_chest",
        "arena_trial_relic_chest",
        "guild_boss_relic_chest",
        "auction_ancient_relic_chest",
    }
)
GUEST_SUMMON_TOKEN_KEYS: frozenset[str] = frozenset({"mingjiao_holy_fire_token", "mingjiao_fire_seed", "haorenka"})
CURRENCY_SUPPLY_KEYS: frozenset[str] = frozenset({"grain", "gold_bar", "chunqiu_coin", "red_ruby"})
RANCH_PRODUCE_KEYS: frozenset[str] = frozenset({"ji", "ya", "e", "zhu", "niu"})
QUEST_TOKEN_KEYS: frozenset[str] = frozenset(
    {
        "wanyin_flag_fragment",
        "yuxu_broken_seal",
        "zhanlong_white_horse_token",
        "zhanlong_changban_guard_token",
        "zhanlong_dangyang_valor_letter",
        "sishui_battle_report",
        "hulao_war_banner",
        "baimenlou_fate_seal",
    }
)

_EQUIP_EFFECT_TO_SUBCATEGORY: dict[str, str] = {
    "equip_weapon": ItemSubcategoryKey.EQUIP_WEAPON,
    "equip_armor": ItemSubcategoryKey.EQUIP_ARMOR,
    "equip_helmet": ItemSubcategoryKey.EQUIP_HELMET,
    "equip_shoes": ItemSubcategoryKey.EQUIP_SHOES,
    "equip_ornament": ItemSubcategoryKey.EQUIP_ORNAMENT,
    "equip_mount": ItemSubcategoryKey.EQUIP_MOUNT,
    "equip_device": ItemSubcategoryKey.EQUIP_DEVICE,
}

_GUEST_SUMMON_ACTIONS: frozenset[str] = frozenset(
    {"summon_guest", "summon_unobtained_orange_guest", "create_custom_guest"}
)
_GUEST_CULTIVATION_ACTIONS: frozenset[str] = frozenset(
    {
        "rebirth_guest",
        "upgrade_guest_rarity",
        "reroll_growth",
        "reset_allocation",
        "soul_fusion",
        "disguise_guest",
        "disguise_guest_avatar",
        "advance_custom_guest",
        "reset_custom_guest_weights",
        "custom_guest_devour",
    }
)
_PVP_STRATEGY_ACTIONS: frozenset[str] = frozenset(
    {
        "occupy_target_guest",
        "steal_target_item",
        "injure_target_guest",
        "transfer_target_grain",
        "transfer_target_silver",
        "sheep_wrath_target",
    }
)

ITEM_RARITY_RANK: dict[str, int] = {
    "orange": 6,
    "purple": 5,
    "blue": 4,
    "red": 3,
    "green": 2,
    "gray": 1,
    "black": 0,
}

ITEM_RARITY_FILTER_OPTIONS: tuple[dict[str, str], ...] = (
    {"key": "all", "label": "全部品质"},
    {"key": "orange", "label": "橙色"},
    {"key": "purple", "label": "紫色"},
    {"key": "blue", "label": "蓝色"},
    {"key": "green", "label": "绿色"},
    {"key": "common", "label": "普通"},
)


def infer_item_taxonomy(
    *,
    key: str = "",
    effect_type: str | None = None,
    effect_payload: Mapping[str, Any] | None = None,
) -> tuple[str, str]:
    """根据模板字段推导 (category, subcategory)，用于动态生成的模板或兼容缺省值。"""
    normalized_key = str(key or "").strip()
    normalized_et = str(effect_type or "").strip()
    payload = effect_payload if isinstance(effect_payload, Mapping) else {}
    action = str(payload.get("action") or "").strip()

    if normalized_et in _EQUIP_EFFECT_TO_SUBCATEGORY:
        return ItemCategoryKey.EQUIPMENT, _EQUIP_EFFECT_TO_SUBCATEGORY[normalized_et]
    if normalized_et.startswith("equip_"):
        return ItemCategoryKey.EQUIPMENT, ItemSubcategoryKey.EQUIP_ORNAMENT

    if normalized_et == "loot_box":
        if normalized_key.startswith("mission_chest_") or normalized_key in LEGACY_MISSION_CHEST_ITEM_KEYS:
            return ItemCategoryKey.CHEST_SUPPLY, ItemSubcategoryKey.MISSION_CHEST
        return ItemCategoryKey.CHEST_SUPPLY, ItemSubcategoryKey.GUILD_WORK_CHEST

    if normalized_et == "resource_pack":
        return ItemCategoryKey.CHEST_SUPPLY, ItemSubcategoryKey.RESOURCE_PACK

    if normalized_et == "skill_book":
        return ItemCategoryKey.GUEST_GROWTH, ItemSubcategoryKey.SKILL_BOOK

    if normalized_et in {"medicine", "experience_items"}:
        return ItemCategoryKey.GUEST_GROWTH, ItemSubcategoryKey.MEDICINE_EXP

    if normalized_et == "resource":
        if normalized_key in GUEST_SUMMON_TOKEN_KEYS:
            return ItemCategoryKey.GUEST_GROWTH, ItemSubcategoryKey.GUEST_SUMMON
        if normalized_key in CURRENCY_SUPPLY_KEYS:
            return ItemCategoryKey.MATERIAL_TOKEN, ItemSubcategoryKey.CURRENCY_SUPPLY
        if normalized_key in RANCH_PRODUCE_KEYS:
            return ItemCategoryKey.MATERIAL_TOKEN, ItemSubcategoryKey.RANCH_PRODUCE
        if normalized_key in QUEST_TOKEN_KEYS:
            return ItemCategoryKey.MATERIAL_TOKEN, ItemSubcategoryKey.QUEST_TOKEN
        return ItemCategoryKey.MATERIAL_TOKEN, ItemSubcategoryKey.CRAFTING_MATERIAL

    # tool 及旧工具类型
    if normalized_key.startswith("blueprint_"):
        return ItemCategoryKey.BLUEPRINT_FRAGMENT, ItemSubcategoryKey.FORGE_BLUEPRINT
    if normalized_key.endswith("_recipe"):
        return ItemCategoryKey.BLUEPRINT_FRAGMENT, ItemSubcategoryKey.SYNTHESIS_RECIPE
    if action == "synthesize_item":
        return ItemCategoryKey.BLUEPRINT_FRAGMENT, ItemSubcategoryKey.EQUIP_FRAGMENT
    if action in _GUEST_SUMMON_ACTIONS or normalized_key in GUEST_SUMMON_TOKEN_KEYS:
        return ItemCategoryKey.GUEST_GROWTH, ItemSubcategoryKey.GUEST_SUMMON
    if action in _GUEST_CULTIVATION_ACTIONS:
        return ItemCategoryKey.GUEST_GROWTH, ItemSubcategoryKey.GUEST_CULTIVATION
    if action == "heal_all_guests":
        return ItemCategoryKey.GUEST_GROWTH, ItemSubcategoryKey.MEDICINE_EXP
    if action in _PVP_STRATEGY_ACTIONS:
        return ItemCategoryKey.UTILITY_ITEM, ItemSubcategoryKey.PVP_STRATEGY
    return ItemCategoryKey.UTILITY_ITEM, ItemSubcategoryKey.MANOR_UTILITY


def resolve_item_taxonomy(
    *,
    category: str | None = None,
    subcategory: str | None = None,
    key: str = "",
    effect_type: str | None = None,
    effect_payload: Mapping[str, Any] | None = None,
) -> tuple[str, str]:
    """优先采用显式配置的合法 (category, subcategory)，缺失时安全回退到推导规则。"""
    raw_cat = str(category or "").strip()
    raw_sub = str(subcategory or "").strip()

    if raw_sub in ITEM_SUBCATEGORY_BY_KEY:
        expected_cat = SUBCATEGORY_TO_CATEGORY[raw_sub]
        if not raw_cat or raw_cat == expected_cat:
            return expected_cat, raw_sub

    inferred_cat, inferred_sub = infer_item_taxonomy(
        key=key,
        effect_type=effect_type,
        effect_payload=effect_payload,
    )
    if raw_cat in ITEM_CATEGORY_BY_KEY:
        if inferred_cat == raw_cat:
            return raw_cat, inferred_sub
        return raw_cat, ITEM_CATEGORY_BY_KEY[raw_cat].subcategories[0].key
    return inferred_cat, inferred_sub


def get_category_label(category_key: str | None) -> str:
    spec = ITEM_CATEGORY_BY_KEY.get(str(category_key or "").strip())
    return spec.label if spec else "其他"


def get_subcategory_label(subcategory_key: str | None) -> str:
    spec = ITEM_SUBCATEGORY_BY_KEY.get(str(subcategory_key or "").strip())
    return spec.label if spec else "其他"


def get_full_category_label(category_key: str | None, subcategory_key: str | None) -> str:
    cat_label = get_category_label(category_key)
    sub_label = get_subcategory_label(subcategory_key)
    if cat_label == "其他":
        return sub_label
    if sub_label == "其他" or sub_label == cat_label:
        return cat_label
    return f"{cat_label} · {sub_label}"


def normalize_category_filter(
    raw_category: str | None = "all",
    raw_subcategory: str | None = "all",
) -> tuple[str, str]:
    """将请求参数规范化为 (category, subcategory)，兼容所有旧版 category 键。"""
    cat = (str(raw_category or "all").strip()) or "all"
    sub = (str(raw_subcategory or "all").strip()) or "all"

    if cat == "all":
        if sub in ITEM_SUBCATEGORY_BY_KEY:
            return SUBCATEGORY_TO_CATEGORY[sub], sub
        return "all", "all"

    if cat in ITEM_CATEGORY_BY_KEY:
        if sub in ITEM_SUBCATEGORY_BY_KEY and SUBCATEGORY_TO_CATEGORY[sub] == cat:
            return cat, sub
        return cat, "all"

    if cat in ITEM_SUBCATEGORY_BY_KEY:
        return SUBCATEGORY_TO_CATEGORY[cat], cat

    if cat in LEGACY_CATEGORY_PARAM_ALIASES:
        mapped_cat, mapped_sub = LEGACY_CATEGORY_PARAM_ALIASES[cat]
        if sub in ITEM_SUBCATEGORY_BY_KEY and SUBCATEGORY_TO_CATEGORY[sub] == mapped_cat:
            return mapped_cat, sub
        return mapped_cat, mapped_sub

    return "all", "all"


def build_item_category_q(
    category: str = "all",
    subcategory: str = "all",
    *,
    prefix: str = "template__",
) -> Q:
    """构建标准化的 ORM 分类过滤 Q 对象。"""
    normalized_cat, normalized_sub = normalize_category_filter(category, subcategory)
    query = Q()
    if normalized_cat != "all":
        query &= Q(**{f"{prefix}category": normalized_cat})
    if normalized_sub != "all":
        query &= Q(**{f"{prefix}subcategory": normalized_sub})
    return query


def build_item_rarity_q(rarity: str | None = "all", *, prefix: str = "template__") -> Q:
    """构建品质过滤 Q 对象，支持 'common' 同时匹配 black 与 gray。"""
    normalized = str(rarity or "all").strip().lower() or "all"
    if normalized == "all":
        return Q()
    if normalized == "common":
        return Q(**{f"{prefix}rarity__in": ("black", "gray")})
    if normalized in ITEM_RARITY_RANK:
        return Q(**{f"{prefix}rarity": normalized})
    return Q()


def normalize_rarity_filter(raw_rarity: str | None) -> str:
    normalized = str(raw_rarity or "all").strip().lower() or "all"
    if normalized in {"all", "orange", "purple", "blue", "green", "common"}:
        return normalized
    if normalized in {"black", "gray"}:
        return "common"
    return "all"


def category_rank_case(field_name: str = "template__category") -> Case:
    return Case(
        *(When(**{field_name: key}, then=rank) for key, rank in CATEGORY_RANK.items()),
        default=len(CATEGORY_RANK),
        output_field=IntegerField(),
    )


def subcategory_rank_case(field_name: str = "template__subcategory") -> Case:
    return Case(
        *(When(**{field_name: key}, then=rank) for key, rank in SUBCATEGORY_RANK.items()),
        default=len(SUBCATEGORY_RANK),
        output_field=IntegerField(),
    )


def rarity_rank_case(field_name: str = "template__rarity") -> Case:
    return Case(
        *(When(**{field_name: key}, then=rank) for key, rank in ITEM_RARITY_RANK.items()),
        default=-1,
        output_field=IntegerField(),
    )


def primary_category_options(
    *,
    include_all: bool = True,
    counts: Mapping[str, int] | None = None,
    only_keys: set[str] | frozenset[str] | None = None,
    keep_selected: str | None = None,
) -> list[dict[str, Any]]:
    """生成规范顺序的一级大类选项列表，可选携带计数与空类过滤。"""
    options: list[dict[str, Any]] = []
    if include_all:
        entry: dict[str, Any] = {"key": "all", "label": "全部"}
        if counts is not None:
            entry["count"] = sum(counts.values())
        options.append(entry)

    for spec in ITEM_CATEGORY_SPECS:
        if only_keys is not None and spec.key not in only_keys and spec.key != keep_selected:
            continue
        item: dict[str, Any] = {"key": spec.key, "label": spec.label}
        if counts is not None:
            item["count"] = int(counts.get(spec.key, 0))
        options.append(item)
    return options


def subcategory_options(
    category_key: str | None,
    *,
    include_all: bool = True,
    counts: Mapping[str, int] | None = None,
    only_keys: set[str] | frozenset[str] | None = None,
    keep_selected: str | None = None,
) -> list[dict[str, Any]]:
    """生成指定一级大类下的二级分类选项列表。"""
    spec = ITEM_CATEGORY_BY_KEY.get(str(category_key or "").strip())
    if spec is None:
        return []

    options: list[dict[str, Any]] = []
    if include_all:
        entry: dict[str, Any] = {"key": "all", "label": f"全部{spec.label}"}
        if counts is not None:
            entry["count"] = sum(int(counts.get(sub.key, 0)) for sub in spec.subcategories)
        options.append(entry)

    for sub in spec.subcategories:
        if only_keys is not None and sub.key not in only_keys and sub.key != keep_selected:
            continue
        item: dict[str, Any] = {"key": sub.key, "label": sub.label}
        if counts is not None:
            item["count"] = int(counts.get(sub.key, 0))
        options.append(item)
    return options
