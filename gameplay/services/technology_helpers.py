from __future__ import annotations

from typing import Any, Callable, Dict, Iterable, Sequence

from battle.simulation.constants import V14_GONG_MELEE_BASE_DAMAGE_RATIO
from core.exceptions import MessageError
from core.utils.imports import is_missing_target_import
from core.utils.infrastructure import (
    DATABASE_INFRASTRUCTURE_EXCEPTIONS,
    NOTIFICATION_INFRASTRUCTURE_EXCEPTIONS,
    InfrastructureExceptions,
    combine_infrastructure_exceptions,
)

from ..constants import PVPConstants
from .scout_intel_rules import get_scout_intel_progress
from .technology_rules import calculate_upgrade_duration

MARTIAL_TECH_GROUP_ORDER = ("dao", "qiang", "jian", "quan", "gong")
TECHNOLOGY_MESSAGE_BEST_EFFORT_EXCEPTIONS: InfrastructureExceptions = combine_infrastructure_exceptions(
    MessageError,
    infrastructure_exceptions=DATABASE_INFRASTRUCTURE_EXCEPTIONS,
)


def _format_percent_number(value: float) -> str:
    rounded = round(value, 1)
    if rounded == int(rounded):
        return str(int(rounded))
    return f"{rounded:.1f}"


def format_technology_effect_label(tech: Dict[str, Any], level: int) -> str:
    """按个人科技真实生效公式格式化指定等级的效果说明。"""
    normalized_level = max(0, int(level or 0))
    effect_type = str(tech.get("effect_type") or "")
    per_level = float(tech.get("effect_per_level") or 0.0)
    pct_str = _format_percent_number(normalized_level * per_level * 100.0)

    if effect_type == "scout_bonus":
        rate_per_level = round(PVPConstants.SCOUT_TECH_RATE_PER_LEVEL * 100.0, 2)
        return f"侦察/反侦察成功率修正 ±{_format_percent_number(normalized_level * rate_per_level)}%"

    if effect_type == "march_speed":
        bonus = normalized_level * per_level
        if bonus <= 0:
            return "行军速度 +0%"
        duration_pct = round(100.0 / (1.0 + bonus))
        return f"行军速度 +{pct_str}%（耗时约 {duration_pct}%）"

    if effect_type == "building_cost_reduction":
        return f"建筑升级费用 -{pct_str}%"

    if effect_type == "resource_production":
        return f"农田粮食产量 +{pct_str}%"

    batch_limit_templates = {
        "horse_production_limit": ("单次驯马上限", "匹"),
        "livestock_production_limit": ("单次养殖上限", "只"),
        "smelting_production_limit": ("单次冶炼上限", "个"),
        "recruit_limit": ("单次募兵上限", "人"),
    }
    if effect_type in batch_limit_templates:
        label, unit = batch_limit_templates[effect_type]
        if normalized_level <= 0:
            return "未解锁"
        return f"{label} {int(normalized_level * per_level)} {unit}"

    if effect_type == "forging_unlock":
        if normalized_level <= 0:
            return "未解锁"
        return f"单次普通锻造上限 {int(normalized_level * per_level)} 件（可用 ≤{normalized_level} 级配方）"

    stat_labels = {
        "troop_attack": "攻击力",
        "troop_defense": "防御力",
        "troop_agility": "敏捷",
        "troop_hp": "生命值",
    }
    if effect_type in stat_labels:
        return f"{stat_labels[effect_type]} +{pct_str}%"

    if effect_type == "double_strike_chance":
        return f"双倍伤害概率 {pct_str}%"

    if effect_type == "sword_damage_bonus":
        ignore_per_level = float(tech.get("defense_ignore_per_level") or 0.0)
        ignore_pct = _format_percent_number(normalized_level * ignore_per_level * 100.0)
        return f"无视防御 {ignore_pct}%，对剑系增伤 +{pct_str}%"

    if effect_type == "siege_damage":
        return f"攻城伤害 +{pct_str}%"

    if effect_type == "counter_attack_chance":
        return f"近战反击概率 {pct_str}%"

    if effect_type == "damage_reflect":
        if normalized_level <= 0:
            return "近战反伤 0%"
        total_reflect = _format_percent_number(10.0 + normalized_level * per_level * 100.0)
        return f"近战反伤 {total_reflect}%"

    if effect_type == "preemptive_strike":
        if normalized_level <= 0:
            return "未解锁先攻回合"
        total_preempt = _format_percent_number(50.0 + normalized_level * per_level * 100.0)
        return f"先攻回合伤害 {total_preempt}%"

    if effect_type == "ranged_defense":
        ranged_dr = 30 if normalized_level >= 10 else 20 if normalized_level >= 5 else 10
        return f"远程防御 +{pct_str}%，远程减伤 {ranged_dr}%"

    if effect_type == "battle_heal_chance":
        return f"行动前回血概率 {pct_str}%"

    if effect_type == "extra_range":
        if normalized_level <= 0:
            return "未解锁额外远程回合"
        total_range = _format_percent_number(35.0 + normalized_level * per_level * 100.0)
        return f"额外远程回合伤害 {total_range}%"

    if effect_type == "melee_attack":
        effective_pct = _format_percent_number(
            V14_GONG_MELEE_BASE_DAMAGE_RATIO * 100.0 * (1.0 + normalized_level * per_level)
        )
        return f"普通回合近战伤害 {effective_pct}%"

    if effect_type:
        return f"+{pct_str}%"
    return ""


def build_technology_display_entry(
    *,
    tech: Dict[str, Any],
    player_tech: Any,
    calculate_upgrade_cost: Callable[[str, int], int],
    scale_duration: Callable[..., int],
) -> Dict[str, Any]:
    tech_key = tech["key"]
    level = player_tech.level if player_tech else 0
    max_level = tech.get("max_level", 10)

    upgrade_cost = calculate_upgrade_cost(tech_key, level) if level < max_level else None
    if level < max_level:
        upgrade_duration = calculate_upgrade_duration(
            tech,
            level,
            scale_duration_func=scale_duration,
        )
    else:
        upgrade_duration = None

    is_upgrading = player_tech.is_upgrading if player_tech else False
    upgrade_complete_at = player_tech.upgrade_complete_at if player_tech else None
    time_remaining = player_tech.time_remaining if player_tech else 0

    effect_per_level = tech.get("effect_per_level", 0.10)
    current_effect = level * effect_per_level * 100
    next_effect = (level + 1) * effect_per_level * 100 if level < max_level else None
    current_effect_label = format_technology_effect_label(tech, level)
    next_effect_label = format_technology_effect_label(tech, level + 1) if level < max_level else None

    entry = {
        "key": tech_key,
        "icon_key": tech.get("icon_key", tech_key),
        "name": tech["name"],
        "description": tech.get("description", ""),
        "category": tech.get("category"),
        "troop_class": tech.get("troop_class"),
        "effect_type": tech.get("effect_type"),
        "level": level,
        "max_level": max_level,
        "upgrade_cost": upgrade_cost,
        "upgrade_duration": upgrade_duration,
        "current_effect": current_effect,
        "next_effect": next_effect,
        "current_effect_label": current_effect_label,
        "next_effect_label": next_effect_label,
        "effect_per_level": effect_per_level,
        "can_upgrade": level < max_level and not is_upgrading,
        "is_upgrading": is_upgrading,
        "upgrade_complete_at": upgrade_complete_at,
        "time_remaining": time_remaining,
    }
    if tech_key == "scout_art":
        entry["scout_intel_progress"] = get_scout_intel_progress(level)
    return entry


def group_martial_technology_entries(
    technologies: Iterable[Dict[str, Any]],
    troop_classes: Dict[str, Any],
    *,
    order: Sequence[str] = MARTIAL_TECH_GROUP_ORDER,
) -> list[Dict[str, Any]]:
    grouped: dict[str, Dict[str, Any]] = {}
    for tech in technologies:
        troop_class = str(tech.get("troop_class") or "")
        if troop_class not in grouped:
            class_info = troop_classes.get(troop_class, {})
            grouped[troop_class] = {
                "class_key": troop_class,
                "class_name": class_info.get("name", "其他"),
                "technologies": [],
            }
        grouped[troop_class]["technologies"].append(tech)

    return [grouped[class_key] for class_key in order if class_key in grouped]


def schedule_technology_completion_task(
    tech: Any,
    eta_seconds: int,
    *,
    logger: Any,
    transaction_module: Any,
    safe_apply_async_func: Callable[..., Any],
) -> None:
    countdown = max(0, int(eta_seconds))
    try:
        from gameplay.tasks import complete_technology_upgrade
    except ImportError as exc:
        if not is_missing_target_import(exc, "gameplay.tasks"):
            raise
        logger.warning("Unable to import complete_technology_upgrade task; skip scheduling", exc_info=True)
        return

    def _dispatch_completion_task() -> None:
        safe_apply_async_func(
            complete_technology_upgrade,
            args=[tech.id],
            countdown=countdown,
            defer_long_eta=True,
            logger=logger,
            log_message="complete_technology_upgrade dispatch failed",
            log_extra={
                "tech_id": getattr(tech, "id", None),
                "manor_id": getattr(tech, "manor_id", None),
                "tech_key": getattr(tech, "tech_key", None),
                "countdown": countdown,
            },
        )

    transaction_module.on_commit(_dispatch_completion_task)


def build_technology_upgrade_response(*, template_name: str, duration: int) -> Dict[str, Any]:
    from gameplay.selectors.recruitment import _format_duration_cn

    return {
        "success": True,
        "message": f"{template_name} 开始升级，预计 {_format_duration_cn(duration)} 后完成",
        "duration": duration,
    }


def resolve_technology_name(template: Dict[str, Any] | None, tech_key: str) -> str:
    return str(template.get("name") or "未知科技") if template else "未知科技"


def send_technology_completion_notification(
    *,
    tech: Any,
    tech_name: str,
    logger: Any,
    notify_user_func: Callable[..., Any],
) -> None:
    from ..models import Message
    from .utils.messages import create_message

    try:
        create_message(
            manor=tech.manor,
            kind=Message.Kind.SYSTEM,
            title=f"{tech_name} 研究完成",
            body=f"当前等级 {tech.level}",
        )
    except TECHNOLOGY_MESSAGE_BEST_EFFORT_EXCEPTIONS as exc:
        logger.warning(
            "technology upgrade message creation failed: tech_id=%s manor_id=%s tech_key=%s error=%s",
            getattr(tech, "id", None),
            getattr(tech, "manor_id", None),
            getattr(tech, "tech_key", None),
            exc,
            exc_info=True,
        )
        return

    try:
        notify_user_func(
            tech.manor.user_id,
            {
                "kind": "system",
                "title": f"{tech_name} 研究完成",
                "tech_key": tech.tech_key,
                "level": tech.level,
            },
            log_context="technology upgrade notification",
        )
    except NOTIFICATION_INFRASTRUCTURE_EXCEPTIONS as exc:
        logger.warning(
            "technology upgrade notification failed: tech_id=%s manor_id=%s tech_key=%s error=%s",
            getattr(tech, "id", None),
            getattr(tech, "manor_id", None),
            getattr(tech, "tech_key", None),
            exc,
            exc_info=True,
        )
