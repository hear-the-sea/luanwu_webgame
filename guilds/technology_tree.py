"""帮会科技树节点、依赖关系与默认成本。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from core.game_data.cavalry import CAVALRY_BERSERK_MAX_LEVEL, CAVALRY_STAT_TECHS


def _node(
    key: str,
    name: str,
    description: str,
    max_level: int,
    icon_index: int,
    *,
    requires: tuple[str, ...] = (),
    cost: dict[str, int],
    curve: str = "research_3",
    effect: str = "",
    effect_per_level: int = 0,
    production: bool = False,
    production_interval_days: int = 1,
    production_interval_days_by_level: Mapping[int, int] | None = None,
    enabled: bool = True,
) -> dict[str, Any]:
    normalized_intervals = (
        {int(level): max(1, int(days)) for level, days in production_interval_days_by_level.items()}
        if production_interval_days_by_level
        else {}
    )
    return {
        "key": key,
        "name": name,
        "description": description,
        "max_level": max_level,
        "icon_index": icon_index,
        "requires": requires,
        "cost": cost,
        "curve": curve,
        "effect": effect,
        "effect_per_level": effect_per_level,
        "production": production,
        "production_interval_days": max(1, int(production_interval_days)),
        "production_interval_days_by_level": normalized_intervals,
        "enabled": enabled,
    }


def _cavalry_stat_node(key: str, label: str, icon_index: int) -> dict[str, Any]:
    _stat, per_level, max_level = CAVALRY_STAT_TECHS[key]
    percent = round(per_level * 100)
    return _node(
        key,
        f"嗜血铁骑·{label}",
        f"提高嗜血铁骑{label}，每级提升 {percent}%，最高 {max_level} 级。",
        max_level,
        icon_index,
        requires=("wolf_bloodthirsty_cavalry",),
        cost={"silver": 1200000, "grain": 1400000, "gold_bar": 1},
        curve="cavalry_10",
        effect=f"嗜血铁骑{label}加成",
        effect_per_level=percent,
    )


TECHNOLOGY_ROUTES: tuple[dict[str, Any], ...] = (
    {
        "key": "hero",
        "title": "英雄系",
        "description": "研习门客成长、转生与技能，逐步解锁珍稀培养道具。",
        "nodes": (
            _node(
                "hero_fruit_blueprint",
                "经验果图纸",
                "每日产出经验果与合成图纸。1级：经验果500、桃子图纸20；2级：经验果1000、桃子图纸20、菠萝图纸20；3级：经验果1500、桃子图纸20、菠萝图纸20、西瓜图纸20。",
                3,
                0,
                cost={"silver": 4000000, "grain": 3000000, "gold_bar": 2},
                effect="每日产出经验果与经验水果合成图纸",
                production=True,
            ),
            _node(
                "hero_skill_books",
                "门客技能书",
                "1级每日产出帮会中级技能书箱×2（蓝书85%、常规紫书15%）；2级追加帮会精研技能书箱×1（常规紫书90%、毕业紫书10%）；3级追加帮会宗师技能秘匣×1（常规紫书75%、毕业紫书25%）。",
                3,
                6,
                requires=("hero_fruit_blueprint",),
                cost={"silver": 18000000, "grain": 15000000, "gold_bar": 40, "red_ruby": 120},
                curve="research_3",
                effect="每日产出随机门客技能书箱",
                production=True,
            ),
            _node(
                "hero_rebirth_card",
                "生产重生卡",
                "每日产出门客重生卡，等级提升增加每日产量。",
                3,
                3,
                requires=("hero_fruit_blueprint",),
                cost={"silver": 6000000, "grain": 5000000, "gold_bar": 4},
                effect="每日产出门客重生卡",
                production=True,
            ),
            _node(
                "hero_green_blue_pill",
                "门客转生丸·绿转蓝",
                "每日产出绿色门客转生为蓝色门客所需的转生丸。",
                3,
                1,
                requires=("hero_rebirth_card",),
                cost={"silver": 10000000, "grain": 8000000, "gold_bar": 10, "red_ruby": 28},
                effect="每日产出绿转蓝转生丸",
                production=True,
            ),
            _node(
                "hero_blue_purple_pill",
                "门客转生丸·蓝转紫",
                "每 7 天产出 1 个蓝色门客转生为紫色门客所需的转生丸。",
                1,
                2,
                requires=("hero_green_blue_pill",),
                cost={"silver": 65000000, "grain": 50000000, "gold_bar": 120, "red_ruby": 240},
                effect="每 7 天产出 1 个蓝转紫转生丸",
                production=True,
                production_interval_days=7,
            ),
            _node(
                "hero_reset_card",
                "生产洗点卡",
                "每日产出门客洗点卡，等级提升增加每日产量。",
                3,
                4,
                requires=("hero_rebirth_card",),
                cost={"silver": 6000000, "grain": 5000000, "gold_bar": 4},
                effect="每日产出门客洗点卡",
                production=True,
            ),
            _node(
                "hero_marrow_pill",
                "洗髓丹",
                "每日产出洗髓丹，等级提升增加每日产量。",
                3,
                5,
                requires=("hero_reset_card",),
                cost={"silver": 20000000, "grain": 18000000, "gold_bar": 20, "red_ruby": 130},
                effect="每日产出洗髓丹",
                production=True,
            ),
        ),
    },
    {
        "key": "wolf",
        "title": "狼系",
        "description": "训练嗜血铁骑，研究骑战强化，并解锁草原珍稀坐骑。",
        "nodes": (
            _node(
                "wolf_bloodthirsty_cavalry",
                "训练嗜血铁骑",
                "披甲执锐的帮会精骑，行动迅捷，可在先攻回合出击。研习铁骑冲阵后，有机会同时攻击两名敌人。研究后，帮主和管理员可在此训练铁骑，完成后计入帮会资产，供成员使用贡献兑换。",
                1,
                7,
                cost={"silver": 40000000, "grain": 50000000, "gold_bar": 50, "red_ruby": 100},
                effect="解锁嗜血铁骑",
            ),
            _node(
                "wolf_berserk",
                "铁骑冲阵",
                "攻击时有机会发动铁骑冲阵，每级增加10个百分点的触发概率，满级为50%。触发时攻击两名不同敌人，各造成普通攻击70%的伤害；场上仅剩一名敌人时，造成普通攻击120%的伤害。",
                CAVALRY_BERSERK_MAX_LEVEL,
                8,
                requires=("wolf_bloodthirsty_cavalry",),
                cost={"silver": 4000000, "grain": 5000000, "gold_bar": 6, "red_ruby": 15},
                curve="research_5",
                effect="铁骑冲阵触发率提高",
                effect_per_level=10,
            ),
            _cavalry_stat_node("wolf_force", "攻击", 12),
            _cavalry_stat_node("wolf_defense", "防御", 9),
            _cavalry_stat_node("wolf_agility", "敏捷", 10),
            _cavalry_stat_node("wolf_hp", "生命", 11),
            _node(
                "wolf_plunder_card",
                "生产抢夺卡",
                "1／2／3级每日分别产出抢夺卡3／5／7张，与锻造系产出累加；随机取得目标庄园一件未绑定且可交易的蓝色及以上物品。",
                3,
                27,
                requires=("wolf_bloodthirsty_cavalry",),
                cost={"silver": 8000000, "grain": 6000000, "gold_bar": 10, "red_ruby": 28},
                effect="每日产出抢夺卡",
                production=True,
            ),
            _node(
                "wolf_lightning_horse",
                "驯养闪电虬龙驹",
                "解锁并驯养闪电虬龙驹：1级每3天产出1匹，2级每2天产出1匹，3级每日产出1匹。",
                3,
                14,
                requires=("wolf_bloodthirsty_cavalry",),
                cost={"silver": 14000000, "grain": 12000000, "gold_bar": 15, "red_ruby": 45},
                effect="周期驯养闪电虬龙驹（3天/2天/每日1匹）",
                production=True,
                production_interval_days=3,
                production_interval_days_by_level={1: 3, 2: 2, 3: 1},
            ),
            _node(
                "wolf_golden_white_horse",
                "驯养金睛白龙驹",
                "解锁并驯养金睛白龙驹：1级每3天产出1匹，2级每2天产出1匹，3级每日产出1匹。",
                3,
                15,
                requires=("wolf_lightning_horse",),
                cost={"silver": 22000000, "grain": 20000000, "gold_bar": 22, "red_ruby": 105},
                effect="周期驯养金睛白龙驹（3天/2天/每日1匹）",
                production=True,
                production_interval_days=3,
                production_interval_days_by_level={1: 3, 2: 2, 3: 1},
            ),
            _node(
                "wolf_soul_container",
                "灵魂容器",
                "每日产出灵魂容器，等级提升增加每日产量。",
                3,
                16,
                requires=("wolf_bloodthirsty_cavalry",),
                cost={"silver": 25000000, "grain": 25000000, "gold_bar": 26, "red_ruby": 145},
                effect="每日产出灵魂容器",
                production=True,
            ),
        ),
    },
    {
        "key": "sheep",
        "title": "羊系",
        "description": "发展庄园生产、改良冶炼驯养，并掌握资源平分卡与羊的愤怒。",
        "nodes": (
            _node(
                "sheep_farmland",
                "屯田",
                "帮会全体成员的庄园粮食产出速度提高，每级增加 5%。",
                3,
                17,
                cost={"silver": 8000000, "grain": 8000000, "gold_bar": 3},
                effect="全体成员庄园粮食产出加成",
                effect_per_level=5,
            ),
            _node(
                "sheep_silver_mine",
                "开采银矿",
                "帮会全体成员的庄园银两产出速度提高，每级增加 5%。",
                3,
                18,
                cost={"silver": 8000000, "grain": 8000000, "gold_bar": 3},
                effect="全体成员庄园银两产出加成",
                effect_per_level=5,
            ),
            _node(
                "sheep_grain_card",
                "生产均粮卡",
                "1／2／3级每日分别产出均粮卡3／5／7张；将使用者与目标庄园现有粮食相加后平分，向下取整，超出使用者粮仓上限的部分丢弃。",
                3,
                19,
                requires=("sheep_farmland",),
                cost={"silver": 8000000, "grain": 10000000, "gold_bar": 3, "red_ruby": 28},
                effect="每日产出均粮卡（双方粮食平分，我方超限丢弃）",
                production=True,
            ),
            _node(
                "sheep_silver_card",
                "生产均贫卡",
                "1／2／3级每日分别产出均贫卡3／5／7张；将使用者与目标庄园现有银两相加后平分，向下取整，超出使用者银库上限的部分丢弃。",
                3,
                20,
                requires=("sheep_silver_mine",),
                cost={"silver": 10000000, "grain": 8000000, "gold_bar": 3, "red_ruby": 28},
                effect="每日产出均贫卡（双方银两平分，我方超限丢弃）",
                production=True,
            ),
            _node(
                "sheep_metallurgy",
                "冶炼研究",
                "提升庄园冶炼速度与单次处理上限，并降低材料消耗。",
                3,
                21,
                requires=("sheep_silver_mine",),
                cost={"silver": 12000000, "grain": 12000000, "gold_bar": 4, "red_ruby": 28},
                effect="冶炼速度与上限提高、消耗降低",
                effect_per_level=10,
            ),
            _node(
                "sheep_breeding",
                "养殖术研究",
                "提升庄园牲畜驯养速度与单次上限，并降低消耗。",
                3,
                23,
                requires=("sheep_farmland",),
                cost={"silver": 12000000, "grain": 12000000, "gold_bar": 4, "red_ruby": 28},
                effect="养殖速度与上限提高、消耗降低",
                effect_per_level=10,
            ),
            _node(
                "sheep_horsemanship",
                "驯马术研究",
                "提升庄园马匹驯养速度与单次上限，并降低消耗。",
                3,
                22,
                requires=("sheep_breeding",),
                cost={"silver": 12000000, "grain": 12000000, "gold_bar": 4, "red_ruby": 28},
                effect="驯马速度与上限提高、消耗降低",
                effect_per_level=10,
            ),
            _node(
                "sheep_wrath",
                "羊的愤怒",
                "每5天产出1个羊的愤怒；使用时消耗1根金条（同一目标1小时冷却），清空目标庄园的银两、粮食及庄园内全部护院（不含钱庄）。",
                1,
                24,
                requires=("sheep_grain_card", "sheep_silver_card"),
                cost={"silver": 65000000, "grain": 65000000, "gold_bar": 60, "red_ruby": 300},
                effect="每 5 天产出 1 个羊的愤怒",
                production=True,
                production_interval_days=5,
            ),
        ),
    },
    {
        "key": "forging",
        "title": "锻造系",
        "description": "锻造装备、制作机关兽图纸与战术卡牌，逐级解锁珍稀装备与道具。",
        "nodes": (
            _node(
                "forging_equipment_forge",
                "装备锻造",
                "1级每日产出帮会蓝装箱×2（蓝装85%、紫装15%）；2级追加帮会精铸装备箱×1（紫装95%、帮会橙装5%）；3级追加帮会宗师秘匣×1（紫装85%、帮会橙装15%）。",
                3,
                21,
                cost={"silver": 24000000, "grain": 20000000, "gold_bar": 45, "red_ruby": 140},
                curve="research_3",
                effect="每日产出高阶帮会装备箱",
                production=True,
            ),
            _node(
                "forging_mechanism_blueprint",
                "机关兽合成图纸",
                "每日产出机关兽图纸宝箱，成员可使用贡献兑换并开启；升级逐步提高蓝、紫、橙色图纸的获取机会。",
                5,
                25,
                requires=("forging_equipment_forge",),
                cost={"silver": 7000000, "grain": 6000000, "gold_bar": 10, "red_ruby": 36},
                curve="research_5",
                effect="每日产出机关兽图纸宝箱",
                production=True,
            ),
            _node(
                "forging_slave_card",
                "奴隶卡",
                "1／2／3级每日分别产出奴隶卡3／5／7张；使用后随机使目标庄园一名空闲门客打工 1 小时。",
                3,
                26,
                requires=("forging_equipment_forge",),
                cost={"silver": 8000000, "grain": 6000000, "gold_bar": 5, "red_ruby": 28},
                effect="每日产出奴隶卡",
                production=True,
            ),
            _node(
                "forging_theft_card",
                "抢夺卡",
                "1／2／3级每日分别产出抢夺卡3／5／7张，与狼系产出累加；随机取得目标庄园一件未绑定且可交易的蓝色及以上物品。",
                3,
                27,
                requires=("forging_equipment_forge",),
                cost={"silver": 12000000, "grain": 10000000, "gold_bar": 12, "red_ruby": 48},
                effect="每日产出抢夺卡",
                production=True,
            ),
            _node(
                "forging_injury_card",
                "重伤卡",
                "1／2／3级每日分别产出重伤卡3／5／7张；随机使目标庄园一名门客重伤并降至 1 点生命。",
                3,
                28,
                requires=("forging_equipment_forge",),
                cost={"silver": 8000000, "grain": 6000000, "gold_bar": 6, "red_ruby": 28},
                effect="每日产出重伤卡",
                production=True,
            ),
        ),
    },
)

PUBLIC_TECHNOLOGIES: tuple[dict[str, Any], ...] = (
    _node(
        "guild_lineup_capacity",
        "出战位扩容",
        "提高帮会出战名单的门客容量（基础20名，每级+1名，满级40名），适用于帮会任务与帮会PVP。",
        20,
        29,
        cost={"silver": 400000, "grain": 400000, "red_ruby": 7},
        curve="capacity_20",
        effect="提高帮会出战名单门客上限",
    ),
    _node(
        "guild_dispatch_capacity",
        "出征位扩容",
        "提高帮会任务及帮会PVP单次可派出的门客人数（基础5名，每级+1名，满级25名）。",
        20,
        30,
        cost={"silver": 400000, "grain": 400000, "gold_bar": 1},
        curve="capacity_20",
        effect="提高帮会任务与PVP派遣上限",
    ),
    _node(
        "troop_tactics",
        "强兵战术",
        "按等级同步增强帮会任务与帮会PVP中护院的个人兵种科技（含特殊技）。",
        10,
        31,
        cost={"silver": 2200000, "grain": 2200000, "gold_bar": 1, "red_ruby": 3},
        curve="standard_10",
        effect="增强帮会任务与PVP中的护院科技",
    ),
    _node(
        "march_speed",
        "行军速度",
        "缩短帮会踢馆（帮会PVP）的行军时间，每级减少5%，满级减少25%。",
        5,
        32,
        cost={"silver": 1600000, "grain": 1600000, "gold_bar": 2},
        curve="welfare_5",
        effect="缩短帮会PVP行军时间",
    ),
)

ALL_TECHNOLOGY_NODES: tuple[dict[str, Any], ...] = (
    tuple(node for route in TECHNOLOGY_ROUTES for node in route["nodes"]) + PUBLIC_TECHNOLOGIES
)
TECHNOLOGY_NODE_BY_KEY = {node["key"]: node for node in ALL_TECHNOLOGY_NODES}
GUILD_TECHNOLOGY_CONFIGS: tuple[tuple[str, str, int], ...] = tuple(
    (
        node["key"],
        next((route["key"] for route in TECHNOLOGY_ROUTES if node in route["nodes"]), "public"),
        node["max_level"],
    )
    for node in ALL_TECHNOLOGY_NODES
)
TECHNOLOGY_DEFAULT_NAMES = {node["key"]: node["name"] for node in ALL_TECHNOLOGY_NODES}
TECHNOLOGY_DEFAULT_DESCRIPTIONS = {node["key"]: node["description"] for node in ALL_TECHNOLOGY_NODES}
TECHNOLOGY_DEFAULT_COSTS = {node["key"]: dict(node["cost"]) for node in ALL_TECHNOLOGY_NODES}
TECHNOLOGY_DEFAULT_CURVE_BY_KEY = {node["key"]: node["curve"] for node in ALL_TECHNOLOGY_NODES}
PRODUCTION_TECH_KEYS = tuple(node["key"] for node in ALL_TECHNOLOGY_NODES if node["production"] and node["enabled"])


def resolve_node_production_interval_days(node: Mapping[str, Any] | None, level: int = 1) -> int:
    """从单个科技节点定义按等级解析产出间隔天数（未配置分级周期时回退节点默认周期）。"""
    if not node:
        return 1
    by_level = node.get("production_interval_days_by_level") or {}
    if by_level:
        normalized_level = max(1, int(level or 1))
        if normalized_level in by_level:
            return max(1, int(by_level[normalized_level]))
        defined_levels = sorted(by_level)
        if normalized_level < defined_levels[0]:
            return max(1, int(by_level[defined_levels[0]]))
        return max(1, int(by_level[defined_levels[-1]]))
    return max(1, int(node.get("production_interval_days", 1) or 1))


def get_technology_production_interval_days(tech_key: str, level: int = 1) -> int:
    """按科技与等级解析产出间隔天数（未配置分级周期时回退节点默认周期）。"""
    return resolve_node_production_interval_days(TECHNOLOGY_NODE_BY_KEY.get(tech_key), level)


def is_technology_route_complete(route: dict[str, Any], levels: Mapping[str, int]) -> bool:
    """暂未开放的节点不计入路线完成条件。"""
    return all(levels.get(node["key"], 0) >= node["max_level"] for node in route["nodes"] if node["enabled"])
