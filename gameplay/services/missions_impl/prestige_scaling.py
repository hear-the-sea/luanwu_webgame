"""通用任务声望分级缩放与出征快照辅助逻辑。"""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Dict, List


def resolve_mission_prestige_tier(mission: Any, prestige: int) -> dict[str, Any] | None:
    """根据庄园声望命中任务 prestige_scaling.tiers 中对应的档位配置。"""
    raw = getattr(mission, "prestige_scaling", None)
    if not isinstance(raw, dict):
        return None
    tiers = raw.get("tiers")
    if not isinstance(tiers, list) or not tiers:
        return None

    normalized_prestige = max(0, int(prestige or 0))
    for tier in tiers:
        if not isinstance(tier, dict):
            continue
        min_raw = tier.get("min_prestige", 0)
        max_raw = tier.get("max_prestige")
        min_val = int(min_raw or 0)
        max_val = int(max_raw) if max_raw is not None else None
        if normalized_prestige < min_val:
            continue
        if max_val is not None and normalized_prestige > max_val:
            continue
        return tier

    last = tiers[-1]
    return last if isinstance(last, dict) else None


def build_mission_scaling_snapshot(mission: Any, manor: Any) -> dict[str, Any]:
    """在出征事务内锁定当前声望命中的敌方阵容、科技与掉落快照。"""
    prestige = max(0, int(getattr(manor, "prestige", 0) or 0))
    tier = resolve_mission_prestige_tier(mission, prestige)
    if tier is None:
        return {}
    return {
        "tier_key": str(tier.get("key") or ""),
        "tier_label": str(tier.get("label") or ""),
        "prestige": prestige,
        "enemy_guests": deepcopy(tier.get("enemy_guests") or []),
        "enemy_troops": deepcopy(tier.get("enemy_troops") or {}),
        "enemy_technology": deepcopy(tier.get("enemy_technology") or {}),
        "drop_table": deepcopy(tier.get("drop_table") or {}),
        "bell_range": str(tier.get("bell_range") or ""),
    }


def apply_scaling_snapshot_to_setup(
    defender_setup: dict[str, Any],
    drop_table: Dict[str, object],
    scaling_snapshot: Any,
    *,
    normalize_guest_configs,
    normalize_mapping,
) -> tuple[dict[str, Any], Dict[str, object]]:
    """当出征记录包含声望档位快照时，使用快照覆盖敌方与掉落表。"""
    if not isinstance(scaling_snapshot, dict) or not scaling_snapshot.get("tier_key"):
        return defender_setup, drop_table

    updated_setup = dict(defender_setup)
    if "enemy_guests" in scaling_snapshot:
        updated_setup["guest_keys"] = normalize_guest_configs(scaling_snapshot.get("enemy_guests") or [])
    if "enemy_troops" in scaling_snapshot:
        updated_setup["troop_loadout"] = normalize_mapping(scaling_snapshot.get("enemy_troops") or {})
    if "enemy_technology" in scaling_snapshot:
        updated_setup["technology"] = normalize_mapping(scaling_snapshot.get("enemy_technology") or {})

    updated_drops = (
        normalize_mapping(scaling_snapshot.get("drop_table") or {}) if "drop_table" in scaling_snapshot else drop_table
    )
    return updated_setup, updated_drops


def build_mission_scaling_preview(mission: Any, manor: Any) -> dict[str, Any] | None:
    """为任务详情弹窗构造当前庄园命中的声望档位预览及全部档位说明。"""
    raw = getattr(mission, "prestige_scaling", None)
    if not isinstance(raw, dict):
        return None
    tiers = raw.get("tiers")
    if not isinstance(tiers, list) or not tiers:
        return None

    prestige = max(0, int(getattr(manor, "prestige", 0) or 0))
    active_tier = resolve_mission_prestige_tier(mission, prestige)
    if active_tier is None:
        return None

    summary_rows: List[dict[str, Any]] = []
    for tier in tiers:
        if not isinstance(tier, dict):
            continue
        min_val = int(tier.get("min_prestige", 0) or 0)
        max_raw = tier.get("max_prestige")
        if max_raw is None:
            range_label = f"声望 ≥ {min_val:,}"
        else:
            range_label = f"声望 {min_val:,} ~ {int(max_raw):,}"
        tech = tier.get("enemy_technology") or {}
        summary_rows.append(
            {
                "key": str(tier.get("key") or ""),
                "label": str(tier.get("label") or ""),
                "range_label": range_label,
                "bell_range": str(tier.get("bell_range") or ""),
                "guest_level": int(tech.get("guest_level", 0) or 0),
                "tech_level": int(tech.get("level", 0) or 0),
                "is_current": tier.get("key") == active_tier.get("key"),
            }
        )

    return {
        "prestige": prestige,
        "current": active_tier,
        "current_key": str(active_tier.get("key") or ""),
        "current_label": str(active_tier.get("label") or ""),
        "current_bell_range": str(active_tier.get("bell_range") or ""),
        "tiers": summary_rows,
    }
