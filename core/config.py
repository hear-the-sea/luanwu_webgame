"""
游戏核心配置

集中管理游戏中的各类常量配置，便于统一调整和维护。

使用示例:
    from core.config import GuestConfig, BattleConfig

    max_level = GuestConfig.MAX_LEVEL
    hp_per_defense = GuestConfig.DEFENSE_TO_HP_MULTIPLIER
    max_rounds = BattleConfig.MAX_ROUNDS
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, FrozenSet

# ============ 门客配置 ============


@dataclass(frozen=True)
class GuestConfig:
    """门客系统配置"""

    # 等级限制
    MAX_LEVEL: int = 100

    # 技能槽位
    MAX_SKILL_SLOTS: int = 3

    # 属性计算
    DEFENSE_TO_HP_MULTIPLIER: int = 50  # 每点防御提供的额外HP
    MIN_HP_FLOOR: int = 200  # 最低HP下限
    LEVEL_HP_GAIN: int = 60  # 默认每次升级固定增加的生命上限
    MILITARY_LEVEL_HP_GAIN: int = 70  # 武门客每次升级固定增加的生命上限
    CIVIL_LEVEL_HP_GAIN: int = 50  # 文门客每次升级固定增加的生命上限

    # 带兵容量
    BASE_TROOP_CAPACITY: int = 200  # 基础带兵数量
    BONUS_TROOP_CAPACITY: int = 50  # 满级额外带兵
    TROOP_CAPACITY_LEVEL_THRESHOLD: int = 70  # 获得额外带兵的等级门槛

    # 战斗属性权重（全门客统一 0.85 武力 + 0.15 智力，配合版本 11 的 13x PvP 普攻倍率拉开武/文普攻差距）
    CIVIL_FORCE_WEIGHT: float = 0.85  # 文官武力权重
    CIVIL_INTELLECT_WEIGHT: float = 0.15  # 文官智力权重
    MILITARY_FORCE_WEIGHT: float = 0.85  # 武将武力权重
    MILITARY_INTELLECT_WEIGHT: float = 0.15  # 武将智力权重
    AGILITY_TO_ARENA_POWER_WEIGHT: float = 1.0  # 敏捷对竞技场阵容战力的 1:1 权重

    # 重伤恢复阈值
    INJURY_RECOVERY_HP_PERCENT: float = 0.2  # 20% HP 解除重伤


# ============ 庄园配置 ============


@dataclass(frozen=True)
class ManorConfig:
    """庄园系统配置"""

    # 门客容量
    GUEST_CAPACITY_BASE: int = 5
    GUEST_CAPACITY_PER_LEVEL: int = 1

    # 家丁容量
    RETAINER_CAPACITY_BASE: int = 50
    RETAINER_CAPACITY_PER_LEVEL: int = 100

    # 出战上限
    SQUAD_SIZE_BASE: int = 5
    SQUAD_SIZE_PER_LEVEL: int = 1
    SQUAD_SIZE_MAX: int = 20

    # 训练速度（练功场2级起每级约+5.56%，满级10级+50%）
    TRAINING_SPEED_BONUS_PER_LEVEL: float = 0.5 / 9

    # 初始资源
    INITIAL_GRAIN: int = 1200
    INITIAL_SILVER: int = 500
    INITIAL_STORAGE_CAPACITY: int = 20000


# ============ 战斗配置 ============


@dataclass(frozen=True)
class BattleConfig:
    """战斗系统配置"""

    # 战斗限制
    MAX_SQUAD: int = 5
    MAX_ROUNDS: int = 32
    DEFAULT_BATTLE_TYPE: str = "skirmish"

    # 伤害计算
    COUNTER_DAMAGE_MULTIPLIER: float = 0.5  # 反击伤害倍率
    GUEST_VS_GUEST_DEFENSE_CONSTANT: float = 300.0  # 门客对门客防御常数

    # 暴击
    BASE_CRIT_CHANCE: float = 0.05  # 基础暴击率
    CRIT_DAMAGE_MULTIPLIER: float = 1.5  # 暴击伤害倍率


# ============ 建筑配置 ============


@dataclass(frozen=True)
class BuildingKeys:
    """建筑类型标识"""

    JUXIAN_ZHUANG: str = "juxianzhuang"  # 聚贤庄
    XIAOYAO_SHANZHUANG: str = "xiaoyao_shanzhuang"  # 逍遥山庄
    JIADING_FANG: str = "jiadingfang"  # 家丁房
    YOUXIA_BAOTA: str = "youxibaota"  # 悠嘻宝塔
    LIANGGONG_CHANG: str = "lianggongchang"  # 练功场
    TREASURY: str = "treasury"  # 藏宝阁
    BATHHOUSE: str = "bathhouse"  # 澡堂
    LATRINE: str = "latrine"  # 茅厕
    SILVER_VAULT: str = "silver_vault"  # 银库
    GRANARY: str = "granary"  # 粮仓
    RANCH: str = "ranch"  # 畜牧场
    SMITHY: str = "smithy"  # 冶炼坊
    STABLE: str = "stable"  # 马房
    TAVERN: str = "tavern"  # 酒馆
    FORGE: str = "forge"  # 铁匠铺
    CITANG: str = "citang"  # 祠堂
    JAIL: str = "jail"  # 监牢
    OATH_GROVE: str = "oath_grove"  # 结义林
    WALL: str = "wall"  # 城墙
    ARROW_TOWER: str = "arrow_tower"  # 箭塔


# ============ 稀有度配置 ============


# 稀有度全局唯一业务顺序（从低到高）与排序权重
RARITY_ORDER: tuple[str, ...] = ("black", "gray", "green", "red", "blue", "purple", "orange")
RARITY_RANK: Dict[str, int] = {rarity: rank for rank, rarity in enumerate(RARITY_ORDER)}


# ============ 招募配置 ============


@dataclass(frozen=True)
class RecruitmentConfig:
    """招募系统配置"""

    # 核心卡池
    CORE_POOL_TIERS: tuple = ("cunmu", "xiangshi", "huishi", "dianshi")

    # 候选过期时间
    CANDIDATE_EXPIRE_HOURS: int = 24

    # 每个卡池每日招募次数上限（按庄园独立统计）
    DAILY_POOL_DRAW_LIMIT: int = 3
    PURPLE_PITY_LIMIT: int = 5000


# ============ 仓库配置 ============


@dataclass(frozen=True)
class WarehouseConfig:
    """仓库/道具相关配置"""

    # 门客升阶道具可使用的来源门客模板 key
    RARITY_UPGRADE_SOURCE_TEMPLATE_KEYS: FrozenSet[str] = frozenset(
        {
            "hist_sljnbc_0589",
            "hist_sljnbc_0590",
            "hist_sljnbc_0589_blue",
            "hist_sljnbc_0590_blue",
        }
    )


# ============ 门客忠诚度配置 ============


@dataclass(frozen=True)
class GuestLoyaltyConfig:
    """门客忠诚度系统配置"""

    # 叛逃相关
    DEFECTION_PROBABILITY: float = 0.3  # 低忠诚度门客每日叛逃概率 (30%)
    DEFECTION_BATCH_SIZE: int = 500  # 叛逃批量处理大小
    DEFECTION_QUERY_CHUNK_SIZE: int = 2000  # 叛逃候选查询分块大小


# ============ 安全配置 ============


@dataclass(frozen=True)
class SecurityConfig:
    """安全相关配置"""

    # 登录限制
    LOGIN_ATTEMPT_LIMIT: int = 5  # 单账号最大尝试次数
    LOGIN_IP_ATTEMPT_LIMIT: int = 50  # 共享网络出口的最大尝试次数
    LOGIN_ATTEMPT_WINDOW: int = 300  # 时间窗口（秒）
    LOGIN_LOCKOUT_DURATION: int = 900  # 锁定时长（秒）

    # 注册限制
    REGISTRATION_IP_LIMIT: int = 5
    REGISTRATION_EMAIL_LIMIT: int = 3
    REGISTRATION_RATE_WINDOW: int = 3600


# ============ 消息配置 ============


@dataclass(frozen=True)
class MessageConfig:
    """消息系统配置"""

    RETENTION_DAYS: int = 7  # 消息保留天数


# ============ 交易配置 ============


@dataclass(frozen=True)
class TradeConfig:
    """交易系统配置"""

    AUCTION_MIN_PRESTIGE: int = 2000  # 进入拍卖行的最低声望

    # 市场交易
    MARKET_MIN_PRESTIGE: int = 2000  # 进入集市、购买和上架的最低声望（与拍卖行一致）
    TRADE_MIN_ACCOUNT_AGE_DAYS: int = 3  # 进入集市与拍卖行所需的最短账号注册天数
    TRANSACTION_TAX_RATE: float = 0.10  # 交易税率 10%
    MIN_PRICE_MULTIPLIER: float = 0.7  # 最低单价为有效参考价的0.7倍
    MAX_PRICE_MULTIPLIER: float = 3.0  # 最高单价为有效参考价的3.0倍
    MAX_PRICE: int = 10000000  # 全局绝对单价上限1000万银两
    MAX_TOTAL_PRICE: int = 2000000000  # 最高总价20亿（防止整数溢出）

    # 商店
    BUY_PRICE_MULTIPLIER: float = 1.5  # 购买价 = 基准价 * 1.5


# ============ 防小号配置 ============


@dataclass(frozen=True)
class AntiAltConfig:
    """防小号多维监控与自动阶梯处罚默认配置"""

    MAX_ALLOWED_ACCOUNTS: int = 2  # 每人最多允许 2 个活跃账号（1 大号 + 1 合规小号）
    ACTIVE_WINDOW_DAYS: int = 30  # 活跃账号判定窗口（天）
    EVENT_RETENTION_DAYS: int = 35  # 原始访问事件保留天数
    MAIN_BAN_DURATION_DAYS: int = 3  # 再犯时大号临时封禁天数
    REPEAT_OFFENSE_GRACE_HOURS: int = 24  # 首次警告后老号停用宽限期（小时）
    DEVICE_COOKIE_NAME: str = "wg_did"
    DEVICE_COOKIE_MAX_AGE_SECONDS: int = 365 * 86400
    ACTIVE_SLICE_THROTTLE_SECONDS: int = 300  # 同用户同设备同 IP 活跃切片最小写库间隔
    SHARED_IP_MAX_DISTINCT_DEVICES: int = 6  # 同 IP 独立设备数达此阈值视为公共出口并降权
    SHARED_IP_MAX_DISTINCT_USERS: int = 8  # 同 IP 活跃用户数达此阈值视为公共出口并降权
    COMMON_FINGERPRINT_MAX_USERS: int = 8  # 全服指纹撞车人数达此阈值自动降权（防 iPhone 等误杀）
    CLUSTER_EDGE_MIN_SCORE: int = 70  # 进入团伙图的最低边分
    AUTO_ENFORCE_MIN_CONFIDENCE: int = 90  # 触发自动处罚所需的最低置信度门槛
    PUBLIC_IP_CONCURRENT_MIN_PAIRS: int = 2  # 公共出口并发证据最少配对数
    PUBLIC_IP_CONCURRENT_MIN_USERS: int = 4  # 公共出口并发证据最少人数
    PUBLIC_IP_CONCURRENT_MIN_BUCKETS: int = 3  # 公共出口并发证据最少时间桶数
    CLUSTER_TRIO_MIN_EDGE_DENSITY: float = 1.0  # 三人团伙最低边密度
    CLUSTER_MULTI_MIN_EDGE_DENSITY: float = 0.67  # 多人团伙最低边密度
    CLUSTER_MIN_NODE_DEGREE: int = 2  # 多人团伙节点最小度
    MAX_ENFORCED_CLUSTERS_PER_SCAN: int = 20  # 单轮自动处置团伙上限（熔断阈值）
    MAX_BANS_PER_SCAN: int = 40  # 单轮自动封禁账号上限（熔断阈值）
    MAX_ENFORCED_USER_RATIO: float = 0.05  # 单轮自动封禁占活跃真人的最高比例（熔断阈值）
    CIRCUIT_BREAKER_MIN_POPULATION: int = 40  # 启用比例熔断所需的最低活跃真人数
    ALT_FIRST_FREEZE_HOURS: int = 48  # Tier 3 首犯超额小号冷静冻结小时数
    SOFT_ISOLATE_DAYS: int = 7  # Tier 2 经济软隔离默认天数
    WARNING_DECAY_DAYS: int = 90  # 警告有效滚动窗口天数
    MAIN_REPEAT_BAN_LADDER_DAYS: tuple[int, ...] = (3, 7, 30)  # Tier 4 再犯主号临封阶梯（天）
    APPEAL_IP_LIMIT: int = 10  # 申诉提交单 IP 限流次数
    APPEAL_IP_WINDOW_SECONDS: int = 3600  # 申诉提交单 IP 限流窗口秒数
    TIERED_ENFORCEMENT_ENABLED: bool = True  # 启用分级自动处置状态机
    RISK_CHALLENGE_ENABLED: bool = False  # 风险验证挑战开关（供 Phase 3 启用）


# ============ 单例实例 ============

# 提供全局访问的配置实例
GUEST = GuestConfig()
MANOR = ManorConfig()
BATTLE = BattleConfig()
BUILDING_KEYS = BuildingKeys()
RECRUITMENT = RecruitmentConfig()
WAREHOUSE = WarehouseConfig()
GUEST_LOYALTY = GuestLoyaltyConfig()
SECURITY = SecurityConfig()
MESSAGE = MessageConfig()
TRADE = TradeConfig()
ANTI_ALT = AntiAltConfig()
