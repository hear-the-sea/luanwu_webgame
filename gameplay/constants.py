"""
游戏玩法相关常量
"""

from typing import Any

from django.conf import settings

from common.constants.resources import ResourceType, ResourceTypes  # noqa: F401
from common.constants.time import TimeConstants  # noqa: F401
from core.config import BUILDING_KEYS

# 为了向后兼容，重新导出 BuildingKeys
BuildingKeys = BUILDING_KEYS

# 新建或补建时的特殊初始等级；其他建筑仍从1级开始。
BUILDING_INITIAL_LEVELS = {
    BuildingKeys.JUXIAN_ZHUANG: 0,
    BuildingKeys.YOUXIA_BAOTA: 0,
    BuildingKeys.XIAOYAO_SHANZHUANG: 0,
}

# 建筑最高等级限制（未配置则无限制）
BUILDING_MAX_LEVELS = {
    # 特殊建筑
    BuildingKeys.CITANG: 5,  # 祠堂：避免缩时达到100%
    BuildingKeys.YOUXIA_BAOTA: 15,  # 悠嘻宝塔：出战上限在15级封顶（SQUAD_SIZE_MAX=20）
    BuildingKeys.TREASURY: 20,  # 藏宝阁：容量函数按20级封顶（平衡时间消耗）
    BuildingKeys.JAIL: 5,  # 监牢：满级5人
    BuildingKeys.OATH_GROVE: 5,  # 结义林：满级5人
    BuildingKeys.XIAOYAO_SHANZHUANG: 10,  # 逍遥山庄：满级可归闲10位门客
    BuildingKeys.WALL: 10,  # 城墙：满级30000血
    BuildingKeys.ARROW_TOWER: 10,  # 箭塔：满级15000血，最多同时攻击3个目标
    # 仓储设施
    BuildingKeys.SILVER_VAULT: 30,  # 银库：满级4000万两
    BuildingKeys.GRANARY: 20,  # 粮仓：满级4000万石
    # 资源产出建筑
    BuildingKeys.BATHHOUSE: 20,  # 澡堂：满级基础每小时产银约11992两+门客回血200%
    BuildingKeys.LATRINE: 20,  # 茅厕：满级基础每小时产粮约13390+产银约13390两
    BuildingKeys.TAVERN: 10,  # 酒馆：满级每小时产银1000两+候选人数+10
    "farm": 50,  # 农田：满级50级
    "tax_office": 30,  # 税务司：满级30级
    # 人员管理建筑
    BuildingKeys.JUXIAN_ZHUANG: 15,  # 聚贤庄：满级容量20位门客
    BuildingKeys.JIADING_FANG: 30,  # 家丁房：满级容量3050个位置
    BuildingKeys.LIANGGONG_CHANG: 10,  # 练功场：满级护院训练速度提升50%
    # 生产加工建筑
    BuildingKeys.RANCH: 10,  # 畜牧场：满级家畜制造速度提升50%
    BuildingKeys.SMITHY: 10,  # 冶炼坊：满级物资制造速度提升50%
    BuildingKeys.STABLE: 10,  # 马房：满级马匹制造速度提升50%
    # 战斗相关建筑
    BuildingKeys.FORGE: 10,  # 铁匠铺：满级装备锻造速度提升50%
}

# 同时升级限制
# 注意：当前系统允许建筑/科技分别并行升级，此处限制为“同类队列”的并发上限。
MAX_CONCURRENT_BUILDING_UPGRADES = 3
MAX_CONCURRENT_TECH_UPGRADES = 3

# 个人出征部队并发上限（个人任务、个人踢馆、个人侦察共享，防守任务不占名额）
MAX_CONCURRENT_PERSONAL_EXPEDITIONS = 5


# 资源类型
# 游戏平衡参数
class GameBalance:
    """游戏平衡参数"""

    # 基础资源产量
    BASE_GRAIN_PRODUCTION = 100  # 每小时
    BASE_SILVER_PRODUCTION = 50

    # 初始资源
    INITIAL_GRAIN = 1200
    INITIAL_SILVER = 500


# ============ 地区系统常量 ============

REGION_CHOICES = [
    ("north", "北俱芦洲"),
    ("east", "东胜神洲"),
    ("west", "西牛贺洲"),
    ("south", "南赡部洲"),
    ("overseas", "化外之地"),
]

REGION_DICT = dict(REGION_CHOICES)
# All playable regions are valid virtual-player population cells.  ``overseas``
# is a real manor region, not a special no-bot area; keeping it out of this
# list makes arena and map shortages depend on the human player's location.
VIRTUAL_PLAYER_REGION_KEYS = tuple(key for key, _label in REGION_CHOICES)


# ============ PVP 系统常量 ============


class PVPConstants:
    """PVP系统常量"""

    # 坐标范围
    COORDINATE_MIN = 1
    COORDINATE_MAX = 999

    # 保护时间
    NEWBIE_PROTECTION_DAYS = 7  # 新手保护7天
    RELOCATION_COOLDOWN_DAYS = 7  # 迁移冷却7天

    # 侦察系统
    SCOUT_BASE_SUCCESS_RATE = 0.5  # 基础成功率50%
    SCOUT_TECH_RATE_PER_LEVEL = 0.01  # 每级侦察术差修正1个百分点
    SCOUT_TRAVEL_TIME_PER_DISTANCE = 1  # 每单位距离1秒
    SCOUT_BASE_TRAVEL_TIME = 30  # 基础侦察时间30秒
    SCOUT_COOLDOWN_MINUTES = 10  # 同一目标冷却10分钟
    SCOUT_TROOP_KEY = "scout"  # 探子兵种key
    SCOUT_MIN_SUCCESS_RATE = 0.01  # 最低成功率1%
    SCOUT_MAX_SUCCESS_RATE = 0.95  # 最高成功率95%

    # 踢馆系统
    RAID_PRESTIGE_DYNAMIC_RANGES = (
        (5_000, 1_000),  # 双方较低声望 < 5000：允许差值 ±1000
        (10_000, 2_000),  # 双方较低声望 < 10000：允许差值 ±2000
        (15_000, 3_000),  # 双方较低声望 < 15000：允许差值 ±3000
        (20_000, 4_000),  # 双方较低声望 < 20000：允许差值 ±4000
    )
    RAID_PRESTIGE_PROTECTION_CUTOFF = 20000  # 双方声望均达到该值后，不再受声望差保护
    RAID_MAX_CONCURRENT = (
        MAX_CONCURRENT_PERSONAL_EXPEDITIONS  # 个人任务、踢馆、侦察与野外资源点共享同时最多5支部队（防守任务不占名额）
    )
    RAID_BASE_TRAVEL_TIME = 30 * 60  # 基础单程行军时间30分钟
    RAID_TRAVEL_TIME_PER_DISTANCE = 15  # 每单位距离增加15秒
    RAID_CROSS_REGION_MULTIPLIER = 1.5  # 跨区系数
    RAID_REPEAT_DEFENSE_WINDOW_SECONDS = 6 * 60 * 60  # 6小时内第2场起开战前回满防守血量
    RAID_REPEAT_LOOT_COOLDOWN_SECONDS = 60 * 60  # 真人防守方战败被掠夺后60分钟免掠冷却
    RAID_REPEAT_LOOT_DECAY_WINDOW_SECONDS = 24 * 60 * 60  # 24小时内连续被掠夺递减窗口
    RAID_REPEAT_LOOT_MULTIPLIERS = (1.0, 0.5, 0.0)  # 24小时内第1/2/3+次被掠夺倍率

    # 俘获/监牢
    RAID_ATTACKER_DEFEAT_CAPTURE_RATE = 0.1  # 进攻失败时被防守方俘获的概率（单场最多1名）
    RAID_DEFENDER_DEFEAT_CAPTURE_RATE = 0.1  # 防守失败时被进攻方俘获的概率（单场最多1名）
    RAID_THIRD_PARTY_PRISONER_STEAL_RATE = 0.1  # 进攻获胜时独立夺取敌方监牢第三方俘虏的概率
    # 兼容未区分失败方的旧调用，默认沿用防守失败概率。
    RAID_CAPTURE_GUEST_RATE = RAID_DEFENDER_DEFEAT_CAPTURE_RATE
    JAIL_MAX_HOLD_DAYS = 30  # 俘虏门客最多关押30天，期满自动释放销毁（不归还原主）
    JAIL_RETURN_ATTACHMENT_HOLD_HOURS = 24  # 归还门客暂存邮件附件的最长保留时长（小时）
    VIRTUAL_JAIL_MAX_HOLD_HOURS = 48  # 虚拟玩家监牢保留营救窗口（小时），超时直接销毁
    JAIL_LOYALTY_DAILY_DECAY = 5  # 被俘期间每日忠诚度衰减值
    JAIL_LOYALTY_DECAY_FLOOR = 35  # 被俘期间每日自然衰减下限（略高于普通收编线30）
    JAIL_RECRUIT_LOYALTY_THRESHOLD = 30  # 忠诚度<=该值可招募
    JAIL_RECRUIT_GOLD_BAR_COST = 1  # 招募俘虏消耗金条数量（gold_bar）
    JAIL_PERSUADE_GOLD_BAR_COST = 1  # 劝降消耗金条数量
    JAIL_PERSUADE_LOYALTY_MIN = 5  # 劝降最小忠诚度减少
    JAIL_PERSUADE_LOYALTY_MAX = 10  # 劝降最大忠诚度减少
    JAIL_PERSUASION_DAILY_ACTIONS_BY_LEVEL = {1: 1, 2: 1, 3: 2, 4: 2, 5: 3}
    JAIL_KINDNESS_SILVER_COST = 80_000
    JAIL_KINDNESS_GRAIN_COST = 5_000
    JAIL_KINDNESS_HEART_DELTA = 4
    JAIL_KINDNESS_AFFINITY_DELTA = 12
    JAIL_BRIBE_HEART_DELTA = 10
    JAIL_BRIBE_AFFINITY_DELTA = 5
    JAIL_NEGOTIATED_AFFINITY_THRESHOLD = 60
    JAIL_HEARTFELT_AFFINITY_THRESHOLD = 100

    # 战利品
    LOOT_RESOURCE_MIN_PERCENT = 0.10  # 最低掠夺10%
    LOOT_RESOURCE_MAX_PERCENT = 0.30  # 最高掠夺30%
    LOOT_RESOURCE_MAX_PER_TYPE = 2_000_000  # 单次每种资源最高掠夺量
    LOOT_SILVER_FLOOR_MIN = 50_000  # 个人银两最低不可掠夺保底
    LOOT_SILVER_FLOOR_CAPACITY_RATIO = 0.10  # 个人银两按银库容量比例保留的安全底仓
    LOOT_ITEM_CAPACITY_MAX = 30000  # 单次物品战利品最高携带容量
    LOOT_FULL_GUEST_COUNT = 12  # 掠夺收益满额人数阈值
    LOOT_FULL_TROOP_COUNT = 2400  # 满编出征护院数
    LOOT_GUEST_WEIGHT = 0.40  # 出征运力中门客规模权重
    LOOT_TROOP_WEIGHT = 0.60  # 出征运力中护院规模权重
    LOOT_MIN_CAP_RATIO = 0.15  # 低配出征最低搬运上限比例
    LOOT_SURVIVAL_BASE_RATIO = 0.35  # 战损后最低可带回比例
    LOOT_SURVIVAL_SCALING_RATIO = 0.65  # 护院存活率影响的可带回比例
    # 帮会白名单掠夺与个人粮食补填共享 20% 比例上限。
    LOOT_ITEM_MAX_QUANTITY_PERCENT = 0.20
    # 个人踢馆分层物品掠夺参数（所有仓库未绑定可交易物品均可参与，按价值分档与单种限额防垫仓和抄底）。
    LOOT_BASIC_MIN_PERCENT = 0.10
    LOOT_BASIC_MAX_PERCENT = 0.20
    LOOT_BASIC_SMALL_STOCK_UNIT_CHANCE = 0.15
    LOOT_BASIC_SINGLE_ITEM_CAPACITY_RATIO = 0.25
    LOOT_MEDIUM_MIN_PERCENT = 0.08
    LOOT_MEDIUM_MAX_PERCENT = 0.12
    LOOT_MEDIUM_SMALL_STOCK_THRESHOLD = 5
    LOOT_MEDIUM_SINGLE_DROP_CHANCE = 0.10
    LOOT_MEDIUM_STACK_MAX_QTY = 5
    LOOT_PREMIUM_MIN_PERCENT = 0.03
    LOOT_PREMIUM_MAX_PERCENT = 0.05
    LOOT_PREMIUM_SMALL_STOCK_THRESHOLD = 10
    LOOT_PREMIUM_SINGLE_UNIT_CHANCE = 0.05
    LOOT_PREMIUM_SMALL_STOCK_MAX_CHANCE = 0.20
    LOOT_PREMIUM_UNIQUE_DROP_CHANCE = 0.06
    LOOT_SINGLE_RAID_UNIQUE_ITEM_MAX_TOTAL = 2
    LOOT_PREMIUM_DEFAULT_STACK_MAX_QTY = 3
    LOOT_PREMIUM_ITEM_MAX_QTY = {
        "gold_bar": 1,
        "xisuidan": 1,
        "chunqiu_coin": 2,
        "yijinjing": 3,
    }

    # 装备回收
    EQUIPMENT_RECOVERY_CHANCE = 0.20  # 装备回收概率20%

    # 声望变化（踢馆仅胜方加声望，败方不扣声望）
    RAID_ATTACKER_WIN_PRESTIGE = 50  # 进攻胜利+50
    RAID_ATTACKER_LOSE_PRESTIGE = 0  # 进攻失败不扣声望
    RAID_DEFENDER_WIN_PRESTIGE = 30  # 防守胜利+30
    RAID_DEFENDER_LOSE_PRESTIGE = 0  # 防守失败不扣声望

    # 真人踢馆反互刷与门客防过户规则
    RAID_PAIR_REWARD_WINDOW_SECONDS = 24 * 3600  # 同一对真人庄园收益统计窗口（24小时）
    RAID_PAIR_DAILY_REWARD_LIMIT = 2  # 同一对真人庄园24小时内最多触发2场PVP声望/回收/奇遇/俘虏收益
    RAID_CAPTURE_SAME_ORIGIN_COOLDOWN_DAYS = 30  # 同一原主门客30天内最多被同一真人玩家俘虏1次
    RAID_CAPTURE_SHARED_GUILD_COOLDOWN_DAYS = 7  # 当前同帮或7天内曾同帮的真人之间禁止触发俘虏

    # 资产等级划分（用于侦察报告和迁移费用）
    ASSET_LEVEL_POOR = 10000  # 匮乏 < 10,000
    ASSET_LEVEL_NORMAL = 50000  # 一般 10,000 ~ 50,000
    ASSET_LEVEL_RICH = 200000  # 充裕 50,000 ~ 200,000
    # 富足 > 200,000

    # 迁移费用（金条）
    RELOCATION_COST_POOR = 1  # 匮乏
    RELOCATION_COST_NORMAL = 3  # 一般
    RELOCATION_COST_RICH = 6  # 充裕
    RELOCATION_COST_WEALTHY = 10  # 富足

    # 经验果稀有度系数
    RARITY_EXP_MULTIPLIER = {
        "black": 0.5,
        "gray": 0.8,
        "green": 1.0,
        "red": 1.5,
        "blue": 2.0,
        "purple": 3.0,
        "orange": 5.0,
    }


def _clamp_raid_capture_guest_rate(raw_value: Any, fallback: float) -> float:
    try:
        capture_rate = float(raw_value)
    except (TypeError, ValueError):
        capture_rate = float(fallback)
    return max(0.0, min(1.0, capture_rate))


def get_raid_capture_guest_rate(*, losing_side: str | None = None) -> float:
    """Return the capture chance for the losing side of a PVP raid.

    ``losing_side`` is either ``"attacker"`` or ``"defender"``.  Calls that
    omit it retain the legacy single-rate behavior for older UI/read paths.
    """
    if losing_side == "attacker":
        return _clamp_raid_capture_guest_rate(
            getattr(settings, "RAID_ATTACKER_DEFEAT_CAPTURE_RATE", PVPConstants.RAID_ATTACKER_DEFEAT_CAPTURE_RATE),
            PVPConstants.RAID_ATTACKER_DEFEAT_CAPTURE_RATE,
        )
    if losing_side == "defender":
        return _clamp_raid_capture_guest_rate(
            getattr(settings, "RAID_DEFENDER_DEFEAT_CAPTURE_RATE", PVPConstants.RAID_DEFENDER_DEFEAT_CAPTURE_RATE),
            PVPConstants.RAID_DEFENDER_DEFEAT_CAPTURE_RATE,
        )

    return _clamp_raid_capture_guest_rate(
        getattr(settings, "RAID_CAPTURE_GUEST_RATE", PVPConstants.RAID_CAPTURE_GUEST_RATE),
        PVPConstants.RAID_CAPTURE_GUEST_RATE,
    )


def get_raid_third_party_steal_rate() -> float:
    """Return the independent chance to steal a third-party prisoner from enemy jail on attacker victory."""
    return _clamp_raid_capture_guest_rate(
        getattr(
            settings,
            "RAID_THIRD_PARTY_PRISONER_STEAL_RATE",
            PVPConstants.RAID_THIRD_PARTY_PRISONER_STEAL_RATE,
        ),
        PVPConstants.RAID_THIRD_PARTY_PRISONER_STEAL_RATE,
    )


# ============ UI/分页常量 ============


class UIConstants:
    """UI显示相关常量"""

    # 分页设置
    MESSAGES_PER_PAGE = 5  # 消息列表每页显示数量
    FORGE_ITEMS_PER_PAGE = 6  # 锻造页面每页显示数量，适配3列网格
    FORGE_BLUEPRINTS_PER_PAGE = 6  # 图纸合成每页显示数量，适配3列网格
    FORGE_DECOMPOSE_ITEMS_PER_PAGE = 6  # 装备分解每页显示数量，适配3列网格
    FORGE_REFORGE_ITEMS_PER_PAGE = 6  # 装备前缀重铸每页显示数量，适配3列网格
    PRODUCTION_ITEMS_PER_PAGE = 6  # 生产页面每页显示数量，适配3列网格
    SMITHY_MEDICINE_ITEMS_PER_PAGE = 8  # 冶炼坊药品每页显示数量
    RECRUITMENT_ITEMS_PER_PAGE = 6  # 护院招募页面每页显示数量
    MAP_SEARCH_PAGE_SIZE = 5  # 地图搜索每页数量
    MAP_SEARCH_NAME_LIMIT = 50  # 按名称搜索最大结果数
    RANKING_DEFAULT_LIMIT = 10  # 声望排行榜最多显示数量
    HISTORY_DEFAULT_LIMIT = 20  # 历史记录默认显示数量

    # 列表显示限制
    RECRUIT_RECORDS_DISPLAY = 6  # 招募记录显示数量
    ACTIVE_RUNS_DISPLAY = 5  # 进行中任务显示数量


# ============ 庄园名称验证常量 ============


class ManorNameConstants:
    """庄园名称验证相关常量"""

    MIN_LENGTH = 2  # 最小长度
    MAX_LENGTH = 12  # 最大长度

    # 敏感词列表（可扩展，支持中英文）
    BANNED_WORDS = frozenset(
        [
            "admin",
            "gm",
            "管理员",
            "客服",
            "官方",
            "system",
            "系统",
            "test",
            "测试",
        ]
    )

    # 任务扫描批量大小
    SCAN_BATCH_SIZE = 200  # Celery任务扫描批量大小

    # 坐标生成最大尝试次数
    COORDINATE_MAX_ATTEMPTS = 100
