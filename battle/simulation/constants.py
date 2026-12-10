"""
战斗模拟常数配置
"""

from typing import Dict

# ============ 目标选择配置 ============

# 优先目标权重：60% 概率选择优先目标，40% 保留随机性
# 这个权重经过平衡性考虑：既能遏制炮灰策略，又保留足够的不确定性
PRIORITY_TARGET_WEIGHT = 0.60

# 护院原本选中门客，且门客一方仍有护院时，改攻护院的概率。
TROOP_SCREENING_CHANCE = 0.75

# 版本 12 保守锁敌加权参数：
# 护院作为目标时的相对吸引权重为 (min(1, troop_strength / ref_strength)) ** V12_TROOP_TARGET_WEIGHT_EXPONENT，
# 其中 ref_strength = max(V12_TROOP_TARGET_REFERENCE_FLOOR, 对手阵营最大存活护院兵力)。
# 五行克制优先概率亦按克制系存活总兵力相对 ref_strength 做同幂次温和衰减。
V12_TROOP_TARGET_WEIGHT_EXPONENT = 0.40
V12_TROOP_TARGET_REFERENCE_FLOOR = 100

# 同一种护院每满 1000 名，当前行动增加一次分队攻击。
TROOP_EXTRA_ATTACK_INTERVAL = 1000
# 历史分队伤害加成；战斗引擎版本 10 起不再使用，仅保留旧战报回放。
TROOP_GROUP_DAMAGE_MULTIPLIER = 1.2
# 弓系护院近战基础伤害倍率；版本 10-13 为 0.5，版本 14 起回调至 0.8，科技加成在此之上叠乘。
GONG_MELEE_BASE_DAMAGE_RATIO = 0.5
V14_GONG_MELEE_BASE_DAMAGE_RATIO = 0.8

# ============ 五行相克配置 ============

# 五行相克关系：护院攻击时优先选择克制兵种
# 克制关系：刀→剑→拳→弓→枪→刀
TROOP_COUNTERS: Dict[str, str] = {
    "dao": "jian",  # 刀克剑
    "jian": "quan",  # 剑克拳
    "quan": "gong",  # 拳克弓
    "gong": "qiang",  # 弓克枪
    "qiang": "dao",  # 枪克刀
}

# 克制伤害倍率：攻击被克制目标时的额外伤害
COUNTER_DAMAGE_MULTIPLIER = 1.5

# ============ 防御减伤常数配置 ============

# 标准防御常数（用于小兵战斗）
# 公式：damage_reduction = defense / (defense + constant)
# 值越大，相同防御下减伤越低
DEFAULT_DEFENSE_CONSTANT = 120

# 门客对门客防御常数（软上限公式）
# 公式：base = defense / (defense + 600)，超过50%后收益减半，上限75%
# 设计理由：
# - 常数600让防御属性更有价值（313防御34%减伤，803防御54%减伤）
# - 防御收益从+1.2回合提升到+2.2回合，装备有意义
# - 配合15x普通攻击倍率，维持门客对门客的基础伤害
GUEST_VS_GUEST_DEFENSE_CONSTANT = 600
V11_GUEST_VS_GUEST_DEFENSE_CONSTANT = 900.0

# 小兵对门客防御常数（软上限公式的基础常数）
# 公式：base = defense / (defense + 200)，超过50%后收益减半，上限75%
# 效果：低防御有效，高防御收益递减，装备提升不会导致极端减伤
TROOP_VS_GUEST_DEFENSE_CONSTANT = 200
V11_TROOP_VS_GUEST_DEFENSE_CONSTANT = 300.0

# 软上限阈值：超过此值后，额外减伤收益减半
SOFTCAP_THRESHOLD = 0.50

# 硬上限：减伤不会超过此值（适用于小兵打门客、小兵打小兵）
HARDCAP = 0.75

# 门客对门客额外伤害倍率
# 设计理由：
# - 配合常数600的软上限公式（34-54%减伤）
# - 15x普通攻击倍率配合2x技能额外伤害倍率，区分普通攻击与技能爆发
# - 防御软上限保持高防御收益递减，避免防御属性失去价值
GUEST_VS_GUEST_DAMAGE_MULTIPLIER = 15.0
V11_GUEST_VS_GUEST_DAMAGE_MULTIPLIER = 13.0

# 门客对门客的技能额外伤害倍率
# 普通攻击与技能额外伤害分开结算：历史版本 15N + 2B，版本 11 起 13N + 1.6B
GUEST_SKILL_VS_GUEST_MULTIPLIER = 2.0
V11_GUEST_SKILL_VS_GUEST_MULTIPLIER = 1.60

# ============ 战斗数值常数 ============

# 基础暴击率（敏捷不再影响暴击）
BASE_CRIT_CHANCE = 0.05

# 暴击伤害倍率
CRIT_DAMAGE_MULTIPLIER = 1.5

# 先手伤害衰减比例（门客先手时的伤害降低；历史版本全程 0.8，版本 11-12 全程 0.7，版本 13 起仅先攻回合 0.8）
PREEMPTIVE_DAMAGE_REDUCTION = 0.8
V11_PREEMPTIVE_DAMAGE_REDUCTION = 0.7

# 版本 11：门客先攻回合的状态施加概率折减，防止高速控制队开局零互动锁死对手
PREEMPTIVE_STATUS_CHANCE_MULTIPLIER = 0.7

# 版本 11：智力「策防」——减免门客受到的主动技能额外伤害：min(0.32, intellect / (intellect + 1200))（约 565 智封顶）
INTELLECT_SKILL_DR_CONSTANT = 1200.0
INTELLECT_SKILL_DR_HARDCAP = 0.32

# 版本 11：智力「抗控」——降低门客被技能施加负面状态的概率：min(0.30, intellect / (intellect + 1600))（约 686 智封顶）
INTELLECT_STATUS_RESIST_CONSTANT = 1600.0
INTELLECT_STATUS_RESIST_HARDCAP = 0.30

# 伤害随机波动范围
DAMAGE_VARIANCE_MIN = 0.9
DAMAGE_VARIANCE_MAX = 1.1

# 门客对小兵的防御减伤常量（渐进公式）
# 公式：reduction = defense / (defense + GUEST_VS_TROOP_DEFENSE_CONSTANT)
# K=50 设计效果（中等强度）：
#   - 防御4: 7.4% 减伤
#   - 防御6: 10.7% 减伤
#   - 防御10: 16.7% 减伤
#   - 防御13: 20.6% 减伤
# 高防兵种（枪系）有明显战略价值，低防兵种差距也不会太大
GUEST_VS_TROOP_DEFENSE_CONSTANT = 50

# 门客技能打护院的额外伤害倍率（普攻屠戮倍率独立计算）
# 仅放大技能增量，不对整次技能伤害再次乘算；历史版本保持 2 倍。
GUEST_SKILL_VS_TROOP_MULTIPLIER = 3.0
V11_GUEST_SKILL_VS_TROOP_MULTIPLIER = 1.4
LEGACY_GUEST_SKILL_VS_TROOP_MULTIPLIER = 2.0

# ============ 城防伤害倍率 ============

GUEST_VS_CITY_DEFENSE_DAMAGE_MULTIPLIER = 3.0
TROOP_VS_CITY_DEFENSE_DAMAGE_MULTIPLIER = 0.5
ARROW_TOWER_VS_GUEST_DAMAGE_MULTIPLIER = 3.0
ARROW_TOWER_VS_TROOP_DAMAGE_MULTIPLIER = 2.0

# 版本 16：城墙独立防御减伤常数（满级 300 防减伤由 60.7% 降至 42.9%，历史版本沿用默认常数 120）
V16_WALL_DEFENSE_CONSTANT = 400.0

# ============ 优先级阶段配置 ============

# 允许的最小优先级值（防止配置错误导致无限循环）
MIN_ALLOWED_PRIORITY = -10

# 允许的最大优先级值
MAX_ALLOWED_PRIORITY = 10
