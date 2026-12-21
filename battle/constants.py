from typing import Dict

from core.config import BATTLE

# 从 core.config 导入配置，保持向后兼容
MAX_SQUAD = BATTLE.MAX_SQUAD
MAX_ROUNDS = BATTLE.MAX_ROUNDS
DEFAULT_BATTLE_TYPE = BATTLE.DEFAULT_BATTLE_TYPE

BATTLE_TYPES: Dict[str, dict] = {
    DEFAULT_BATTLE_TYPE: {
        "name": "乱军试炼",
        "description": "与乱军短兵相接，侦察敌情并掠夺补给",
        "loot_pool": {
            # Use literal resource keys to avoid importing gameplay at import-time (reduces app coupling).
            "grain": 300,
            "silver": 200,
        },
    },
    "task1": {
        "name": "任务战斗",
        "description": "江湖任务触发的对决",
        "loot_pool": {},
    },
    "arena": {
        "name": "竞技场对战",
        "description": "玩家间竞技场比武",
        "loot_pool": {},
    },
    "arena_coop": {
        "name": "围攻光明顶",
        "description": "五人共斗，围攻光明顶上的明教群雄",
        "loot_pool": {},
        "max_rounds": 24,
    },
    "arena_trial": {
        "name": "演武秘境",
        "description": "单人多队接力演武试炼，零兵损零伤势",
        "loot_pool": {},
        "max_rounds": 32,
    },
    "arena_ladder": {
        "name": "群雄逐鹿",
        "description": "双队车轮排位对决，零兵损零伤势",
        "loot_pool": {},
        "max_rounds": 48,
    },
    "guild_boss": {
        "name": "帮会周常讨伐",
        "description": "全帮合力迎战三阶段首领的讨伐战",
        "loot_pool": {},
        "max_rounds": 24,
    },
    "wild_resource": {
        "name": "野外资源点争夺",
        "description": "大地图野外资源点争夺战，门客与护院满状态参战且零折损，不产经验果与装备回收",
        "loot_pool": {},
    },
}


def get_battle_config(battle_type: str) -> dict:
    return BATTLE_TYPES.get(battle_type, BATTLE_TYPES[DEFAULT_BATTLE_TYPE])
