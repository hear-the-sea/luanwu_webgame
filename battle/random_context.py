from __future__ import annotations

import hashlib
import random
import secrets
from dataclasses import dataclass
from typing import Any, cast

CURRENT_RNG_VERSION = 1
CURRENT_BATTLE_ENGINE_VERSION = "17"
# 保留既有版本 2 兼容入口；版本 3 的规则另按下面的版本集合启用。
PREVIOUS_BATTLE_ENGINE_VERSION = "2"
# 后续版本继续保留分队攻击、远程与攻城规则，以及版本 4 的护院优先行动。
GROUPED_ATTACK_ENGINE_VERSIONS = frozenset(
    {"3", "4", "5", "6", "7", "8", "9", "10", "11", "12", "13", "14", "15", "16", "17"}
)
TROOP_FIRST_ENGINE_VERSIONS = frozenset({"4", "5", "6", "7", "8", "9", "10", "11", "12", "13", "14", "15", "16", "17"})
# 版本 5 引入护院掩护与门客清兵 20/3，旧战报保留原规则和随机数消耗。
GUEST_TROOP_BALANCE_ENGINE_VERSIONS = frozenset(
    {"5", "6", "7", "8", "9", "10", "11", "12", "13", "14", "15", "16", "17"}
)
# 版本 6 的门客先结算技能增量，再独立选敌普攻，仍属于一次行动。
GUEST_BURST_ENGINE_VERSIONS = frozenset({"6", "7", "8", "9", "10", "11", "12", "13", "14", "15", "16", "17"})
# 版本 7 的枪王在攻击者行动结束后，每回合对同一战斗对象仅判定一次反击。
DEFERRED_QIANG_WANG_COUNTER_ENGINE_VERSIONS = frozenset({"7", "8", "9", "10", "11", "12", "13", "14", "15", "16", "17"})
# 版本 8 修复技能暴击标记、无技能追加伤害的被动次数及阵亡后普通回血。
GUEST_ACTION_CONSISTENCY_ENGINE_VERSIONS = frozenset({"8", "9", "10", "11", "12", "13", "14", "15", "16", "17"})
# 版本 9 将先锋比例调整为 20%；旧版本继续使用 25%。
VANGUARD_20_PERCENT_ENGINE_VERSIONS = frozenset({"9", "10", "11", "12", "13", "14", "15", "16", "17"})
# 版本 10 取消分队伤害的 1.2 倍加成；旧战报继续按原规则回放。
TROOP_GROUP_DAMAGE_BONUS_ENGINE_VERSIONS = frozenset({"3", "4", "5", "6", "7", "8", "9"})
# 版本 10 起，弓系护院近战基础伤害按 50% 计算（版本 14 起回调至 80%）；旧战报保持原倍率。
GONG_MELEE_BASE_RATIO_ENGINE_VERSIONS = frozenset({"10", "11", "12", "13", "14", "15", "16", "17"})
# 版本 11 起，智力提供门客技能减伤（策防）与抗控，同时门客先攻控制概率折减至 70%（版本 11-12 先攻伤害全程 70%）。
STAT_BALANCE_V11_ENGINE_VERSIONS = frozenset({"11", "12", "13", "14", "15", "16", "17"})
# 版本 12 起，锁敌、五行克制优先率与多目标扩展按护院兵力体量温和加权，遏制极少兵力炮灰过度吸伤；旧战报保持原规则。
TROOP_WEIGHTED_TARGETING_V12_ENGINE_VERSIONS = frozenset({"12", "13", "14", "15", "16", "17"})
# 版本 13 起，先攻门客仅在先攻回合（round_priority == -1）承受 0.8 倍伤害衰减，普通回合恢复全额；旧战报保持原规则。
PREEMPTIVE_PHASE_ONLY_DAMAGE_V13_ENGINE_VERSIONS = frozenset({"13", "14", "15", "16", "17"})
# 版本 14 起，护院【五气朝元】当前等效兵力超过 1000 后按双曲软上限递减（等效上限 2000 名）；旧战报保持原规则。
TROOP_BATTLE_HEAL_DECAY_V14_ENGINE_VERSIONS = frozenset({"14", "15", "16", "17"})
# 版本 14 起，弓系护院近战基础伤害倍率回调至 0.8（版本 10-13 保持 0.5，版本 9 及以前保持 1.0）。
GONG_MELEE_BASE_RATIO_V14_ENGINE_VERSIONS = frozenset({"14", "15", "16", "17"})
# 版本 15 起，启用辅助类主动技能（策印合击、奇正相生）与主动技能冷却机制；旧战报保持原规则。
SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS = frozenset({"15", "16", "17"})
# 版本 16 起，城墙采用独立防御减伤常数（400），降低满级城墙减伤比例；旧战报保持默认常数 120。
WALL_DEFENSE_CONSTANT_V16_ENGINE_VERSIONS = frozenset({"16", "17"})
# 版本 17 起，所有按回合持续的辅助效果统一按“施法者释放后至下一回合施法者行动开始前为 1 回合”结算；旧战报保持回合初递减。
CASTER_TURN_ROUND_DURATION_V17_ENGINE_VERSIONS = frozenset({"17"})
# 版本 17 起，护院攻击命中携带【策印】的目标时亦可引爆 1 层；v15/v16 历史战报保持仅门客可引爆。
CEYIN_TROOP_DETONATION_V17_ENGINE_VERSIONS = frozenset({"17"})
LEGACY_RNG_VERSION = 0
LEGACY_BATTLE_ENGINE_VERSION = "legacy"
MAX_PERSISTED_SEED = 2_147_483_647

RNG_STREAM_COMBAT = "combat"
RNG_STREAM_AI_GROWTH = "ai_growth"
RNG_STREAM_LOOT = "loot"
RNG_STREAM_CAPTURE = "capture"
RNG_STREAM_TIE_BREAK = "tie_break"
RNG_STREAM_RARE_DROP = "rare_drop"

KNOWN_RNG_STREAMS = {
    RNG_STREAM_COMBAT,
    RNG_STREAM_AI_GROWTH,
    RNG_STREAM_LOOT,
    RNG_STREAM_CAPTURE,
    RNG_STREAM_TIE_BREAK,
    RNG_STREAM_RARE_DROP,
}


def generate_base_seed() -> int:
    """Generate a server-controlled seed that fits existing persisted integer fields."""

    return secrets.randbelow(MAX_PERSISTED_SEED - 1) + 1


def normalize_base_seed(seed: object | None) -> int:
    if seed is None:
        return generate_base_seed()
    if isinstance(seed, bool):
        raise AssertionError(f"invalid battle base seed: {seed!r}")
    try:
        normalized = int(cast(Any, seed))
    except (TypeError, ValueError) as exc:
        raise AssertionError(f"invalid battle base seed: {seed!r}") from exc
    if not 0 <= normalized <= MAX_PERSISTED_SEED:
        raise AssertionError(f"invalid battle base seed: {seed!r}")
    return normalized


def derive_stream_seed(
    base_seed: int,
    stream: str,
    *,
    rng_version: int = CURRENT_RNG_VERSION,
    discriminator: object | None = None,
) -> int:
    normalized_stream = str(stream or "").strip()
    if normalized_stream not in KNOWN_RNG_STREAMS:
        raise AssertionError(f"unknown battle RNG stream: {stream!r}")
    normalized_version = int(rng_version)
    if normalized_version <= LEGACY_RNG_VERSION:
        raise AssertionError(f"unsupported battle RNG version: {rng_version!r}")
    discriminator_text = "" if discriminator is None else str(discriminator)
    payload = (f"battle-rng:{normalized_version}:{int(base_seed)}:{normalized_stream}:{discriminator_text}").encode(
        "utf-8"
    )
    return int.from_bytes(hashlib.sha256(payload).digest(), "big")


def derive_persisted_seed(
    base_seed: int,
    stream: str,
    *,
    rng_version: int = CURRENT_RNG_VERSION,
    discriminator: object | None = None,
) -> int:
    derived = derive_stream_seed(
        base_seed,
        stream,
        rng_version=rng_version,
        discriminator=discriminator,
    )
    return (derived % (MAX_PERSISTED_SEED - 1)) + 1


@dataclass(frozen=True, slots=True)
class BattleRandomContext:
    base_seed: int
    rng_version: int = CURRENT_RNG_VERSION

    @classmethod
    def create(
        cls,
        base_seed: object | None = None,
        *,
        rng_version: int = CURRENT_RNG_VERSION,
    ) -> "BattleRandomContext":
        return cls(base_seed=normalize_base_seed(base_seed), rng_version=int(rng_version))

    def rng(self, stream: str, *, discriminator: object | None = None) -> random.Random:
        return random.Random(
            derive_stream_seed(
                self.base_seed,
                stream,
                rng_version=self.rng_version,
                discriminator=discriminator,
            )
        )

    def persisted_seed(self, stream: str, *, discriminator: object | None = None) -> int:
        return derive_persisted_seed(
            self.base_seed,
            stream,
            rng_version=self.rng_version,
            discriminator=discriminator,
        )


def current_replay_metadata(base_seed: object | None = None) -> dict[str, int | str]:
    context = BattleRandomContext.create(base_seed, rng_version=CURRENT_RNG_VERSION)
    return {
        "base_seed": context.base_seed,
        "rng_version": context.rng_version,
        "battle_engine_version": CURRENT_BATTLE_ENGINE_VERSION,
    }
