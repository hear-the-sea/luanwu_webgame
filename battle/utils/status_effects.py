"""
状态效果工具模块

管理战斗中的状态效果（如眩晕、中毒等）及其生命周期。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict, List

if TYPE_CHECKING:
    from ..combatants_pkg.core import Combatant


# 状态效果定义
STATUS_DEFINITIONS: Dict[str, Dict[str, Any]] = {
    "armor_broken": {
        "label": "破甲",
        "message": "护甲受损，防御降低25%",
        "skip_action": False,
        "defense_multiplier": 0.75,
    },
    "bound": {"label": "束缚", "message": "被束缚，无法行动", "skip_action": True},
    "stunned": {
        "label": "眩晕",
        "message": "陷入眩晕，无法行动",
        "skip_action": True,
    },
    "weakened": {
        "label": "虚弱",
        "message": "虚弱，伤害降低30%",
        "skip_action": False,
        "damage_reduction": 0.3,  # 伤害降低30%
    },
    "slowed": {
        "label": "迟缓",
        "message": "身法迟滞，敏捷降低30%",
        "skip_action": False,
        "agility_multiplier": 0.70,
    },
    "silenced": {
        "label": "气急败坏",
        "message": "气急败坏，忘掉招式只能普攻",
        "skip_action": False,
    },
}


# 控制类状态列表（对小兵转换为削弱效果）
CONTROL_STATUS_EFFECTS = {"stunned", "bound"}


def get_defense_multiplier(unit: "Combatant") -> float:
    """破甲只调整有效防御，不改写角色的原始属性。"""
    multiplier = 1.0
    for status, payload in unit.status_effects.items():
        if payload.get("active", 0) > 0:
            multiplier *= float(STATUS_DEFINITIONS.get(status, {}).get("defense_multiplier", 1.0))
    return multiplier


def get_agility_multiplier(unit: "Combatant") -> float:
    """迟缓等状态只调整有效敏捷，不改写角色的原始属性。"""
    statuses = getattr(unit, "status_effects", None)
    if not isinstance(statuses, dict):
        return 1.0
    multiplier = 1.0
    for status, payload in statuses.items():
        if isinstance(payload, dict) and payload.get("active", 0) > 0:
            multiplier *= float(STATUS_DEFINITIONS.get(status, {}).get("agility_multiplier", 1.0))
    return multiplier


def is_unit_silenced(unit: Any, *, include_pending: bool = False) -> bool:
    """判断单位是否处于「气急败坏」（沉默：禁止主动技能、强制普攻）状态。"""
    statuses = getattr(unit, "status_effects", None)
    if not isinstance(statuses, dict):
        return False
    payload = statuses.get("silenced")
    if not isinstance(payload, dict):
        return False
    if int(payload.get("active", 0) or 0) > 0:
        return True
    return include_pending and int(payload.get("pending", 0) or 0) > 0


def cleanup_status_effects(combatant: "Combatant") -> None:
    """
    清理无效的状态效果。

    如果active和pending计数器都归零，则移除该状态。

    Args:
        combatant: 战斗单位
    """
    for status in list(combatant.status_effects.keys()):
        payload = combatant.status_effects.get(status) or {}
        active = max(0, int(payload.get("active", 0)))
        pending = max(0, int(payload.get("pending", 0)))
        if active <= 0 and pending <= 0:
            combatant.status_effects.pop(status, None)
        else:
            combatant.status_effects[status] = {"active": active, "pending": pending}


def apply_status_effect(target: "Combatant", status: str, duration: int, defer: bool) -> bool:
    """
    对目标施加状态效果。

    Args:
        target: 目标单位
        status: 状态key
        duration: 持续回合数
        defer: 是否延迟生效（如果目标本回合已行动，则存入pending）
    """
    if not status or duration <= 0:
        return False
    from ..support_effects import is_unit_immune_to_debuffs

    if is_unit_immune_to_debuffs(target):
        return False
    payload = target.status_effects.setdefault(status, {"active": 0, "pending": 0})
    if defer:
        payload["pending"] = max(payload.get("pending", 0), duration)
    else:
        payload["active"] = max(payload.get("active", 0), duration)
    cleanup_status_effects(target)
    return True


def get_status_label(status: str) -> str:
    """获取状态的显示名称"""
    definition = STATUS_DEFINITIONS.get(status, {})
    return definition.get("label", "异常状态")


def get_status_message(status: str) -> str:
    """获取状态生效时的提示文本"""
    definition = STATUS_DEFINITIONS.get(status, {})
    return definition.get("message", "受异常状态影响")


def get_damage_penalty(actor: "Combatant") -> float:
    """
    获取状态效果导致的伤害惩罚比例。

    Args:
        actor: 攻击单位

    Returns:
        伤害降低比例（0.0 ~ 1.0），0表示无惩罚，0.3表示降低30%
    """
    total_penalty = 0.0
    for status, payload in actor.status_effects.items():
        active = payload.get("active", 0)
        if active <= 0:
            continue
        definition = STATUS_DEFINITIONS.get(status, {})
        penalty = definition.get("damage_reduction", 0)
        if penalty > 0:
            total_penalty += penalty
    return min(0.9, total_penalty)  # 最多降低90%


def capture_active_status_effects(actor: "Combatant") -> Dict[str, int]:
    """Capture statuses that were active when an action opportunity began."""

    captured: Dict[str, int] = {}
    for status, payload in actor.status_effects.items():
        active = max(0, int((payload or {}).get("active", 0)))
        if active > 0:
            captured[status] = active
    return captured


def consume_active_status_effects(actor: "Combatant", active_at_start: Dict[str, int]) -> None:
    """Consume each status active at action start exactly once."""

    state = getattr(actor, "battle_state", None)
    if state is not None:
        state.pop("qn_free", None)
        if "bound" in active_at_start:
            state["qn_free"] = True
    for status in list(active_at_start):
        payload = actor.status_effects.get(status)
        if not payload:
            continue
        payload["active"] = max(0, int(payload.get("active", 0)) - 1)
    active_at_start.clear()
    cleanup_status_effects(actor)


def handle_pre_action_status(actor: "Combatant", events: List[Dict[str, Any]]) -> bool:
    """
    处理行动前的状态效果（如眩晕跳过回合）。

    Args:
        actor: 行动单位
        events: 战斗事件列表（用于记录状态生效日志）

    Returns:
        如果行动被阻止返回 True，否则返回 False
    """
    for status, payload in list(actor.status_effects.items()):
        active = payload.get("active", 0)
        if active <= 0:
            continue
        definition = STATUS_DEFINITIONS.get(status)
        if not definition or not definition.get("skip_action"):
            continue

        actor.has_acted_this_round = True
        actor.last_round_acted = actor.current_round

        events.append(
            {
                "actor": actor.name,
                "side": actor.side,
                "status": status,
                "message": get_status_message(status),
                "order": len(events) + 1,
                "kind": actor.kind,
                "priority": actor.priority,
            }
        )
        return True
    return False
