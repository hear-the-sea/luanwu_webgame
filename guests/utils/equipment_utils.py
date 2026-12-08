"""
装备工具模块

提供装备套装加成计算等功能。
"""

from __future__ import annotations

import copy
import threading
import time
from collections.abc import Iterable, Mapping
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Dict

from django.db import DEFAULT_DB_ALIAS

from ..models import GearSlot, GearTemplate
from .set_bonus_parser import iter_set_bonus_stat_pairs, parse_set_bonus_entries

if TYPE_CHECKING:
    pass

GearSetInfoEntry = tuple[str, str, Any]
GEAR_TEMPLATE_SET_INFO_CACHE_TTL_SECONDS = 300.0
_GEAR_TEMPLATE_SET_INFO_CACHE_LOCK = threading.RLock()
_GEAR_TEMPLATE_SET_INFO_CACHE: dict[str, tuple[float, Mapping[str, GearSetInfoEntry]]] = {}
_GEAR_TEMPLATE_SET_INFO_CACHE_GENERATION = 0

# 装备槽位映射
EQUIP_SLOT_MAP = {
    "equip_helmet": GearSlot.HELMET.value,
    "equip_armor": GearSlot.ARMOR.value,
    "equip_weapon": GearSlot.WEAPON.value,
    "equip_shoes": GearSlot.SHOES.value,
    "equip_mount": GearSlot.MOUNT.value,
    "equip_jewelry": GearSlot.ORNAMENT.value,
    "equip_ornament": GearSlot.ORNAMENT.value,
    "equip_special": GearSlot.DEVICE.value,
    "equip_device": GearSlot.DEVICE.value,
}

# 套装属性映射
SET_STAT_FIELD_MAP = {
    "attack": "attack_bonus",
    "defense": "defense_stat",
    "hp": "hp_bonus",
    "force": "force",
    "intellect": "intellect",
    "agility": "agility",
    "luck": "luck",
    "troop_capacity": "troop_capacity_bonus",
}


def _normalize_set_bonus_definitions(raw_bonus) -> list[tuple[int | None, dict]]:
    return iter_set_bonus_stat_pairs(raw_bonus)


def clear_gear_template_set_info_cache() -> None:
    """清理进程内装备模板套装元数据缓存。"""
    global _GEAR_TEMPLATE_SET_INFO_CACHE_GENERATION
    with _GEAR_TEMPLATE_SET_INFO_CACHE_LOCK:
        _GEAR_TEMPLATE_SET_INFO_CACHE_GENERATION += 1
        _GEAR_TEMPLATE_SET_INFO_CACHE.clear()


def get_gear_template_set_info_map(*, using: str = DEFAULT_DB_ALIAS) -> Mapping[str, GearSetInfoEntry]:
    """返回进程内缓存的 {key: (set_key, set_description, set_bonus)} 映射。

    仅保留带非空套装元数据的条目；非套装派生模板通过字典未命中直接返回 None，
    避免虚拟玩家规划与高频战斗/装备计算反复回源查询 guests_geartemplate。
    """
    now = time.monotonic()
    with _GEAR_TEMPLATE_SET_INFO_CACHE_LOCK:
        cached = _GEAR_TEMPLATE_SET_INFO_CACHE.get(using)
        if cached is not None and cached[0] > now:
            return cached[1]
        generation = _GEAR_TEMPLATE_SET_INFO_CACHE_GENERATION

    loaded: dict[str, GearSetInfoEntry] = {}
    for key, set_key, set_description, set_bonus in GearTemplate.objects.using(using).values_list(
        "key", "set_key", "set_description", "set_bonus"
    ):
        if set_key or set_description or set_bonus:
            loaded[str(key)] = (
                str(set_key or ""),
                str(set_description or ""),
                set_bonus,
            )

    frozen: Mapping[str, GearSetInfoEntry] = MappingProxyType(loaded)
    expires_at = time.monotonic() + GEAR_TEMPLATE_SET_INFO_CACHE_TTL_SECONDS
    with _GEAR_TEMPLATE_SET_INFO_CACHE_LOCK:
        if _GEAR_TEMPLATE_SET_INFO_CACHE_GENERATION == generation:
            _GEAR_TEMPLATE_SET_INFO_CACHE[using] = (expires_at, frozen)
    return frozen


def template_needs_base_set_lookup(tpl: Any) -> bool:
    """判断单个装备模板是否需要回查基础模板的套装定义。"""
    if tpl is None:
        return False
    base_key = getattr(tpl, "base_key", "") or ""
    set_key = getattr(tpl, "set_key", "") or ""
    set_bonus = getattr(tpl, "set_bonus", None)
    return bool(base_key and base_key != getattr(tpl, "key", "") and (not set_key or not set_bonus))


def resolve_gear_template_set_info_map(
    templates: Iterable[Any],
    *,
    using: str = DEFAULT_DB_ALIAS,
) -> Mapping[str, GearSetInfoEntry]:
    """仅当模板集合中存在需要回查基础套装定义的派生装备时加载进程内缓存。"""
    if any(template_needs_base_set_lookup(tpl) for tpl in templates):
        return get_gear_template_set_info_map(using=using)
    return {}


def template_has_set_info(
    tpl: Any,
    base_set_info: Mapping[str, GearSetInfoEntry],
) -> bool:
    """快速判断单个装备模板（含派生继承）是否可能参与套装加成计算。"""
    if tpl is None:
        return False
    if getattr(tpl, "set_key", "") or getattr(tpl, "set_bonus", None):
        return True
    base_key = getattr(tpl, "base_key", "") or ""
    if base_key and base_key != getattr(tpl, "key", ""):
        return base_key in base_set_info
    return False


def _collect_set_info(
    gear_items,
    *,
    base_set_info: Mapping[str, GearSetInfoEntry] | None = None,
) -> Dict[str, Dict[str, object]]:
    gear_items = list(gear_items)
    needs_base_lookup = any(template_needs_base_set_lookup(getattr(gear, "template", None)) for gear in gear_items)

    resolved_base_set_info: Mapping[str, GearSetInfoEntry]
    if base_set_info is not None:
        resolved_base_set_info = base_set_info
    elif needs_base_lookup:
        resolved_base_set_info = get_gear_template_set_info_map()
    else:
        resolved_base_set_info = {}

    sets: Dict[str, Dict[str, object]] = {}
    for gear in gear_items:
        tpl = getattr(gear, "template", None)
        if not tpl:
            continue
        set_key = getattr(tpl, "set_key", "") or ""
        set_description = getattr(tpl, "set_description", "") or ""
        raw_set_bonus = getattr(tpl, "set_bonus", None)
        base_key = getattr(tpl, "base_key", "") or ""
        inherited_set_info = resolved_base_set_info.get(base_key) if template_needs_base_set_lookup(tpl) else None
        if inherited_set_info:
            set_key = set_key or inherited_set_info[0]
            set_description = set_description or inherited_set_info[1]
            raw_set_bonus = raw_set_bonus or inherited_set_info[2]
        if not set_key:
            continue
        # _collect_set_info 仅做只读汇总与一致性校验，compute_set_combat_effects 输出时会独立 deepcopy。
        parsed_entries = parse_set_bonus_entries(raw_set_bonus, copy_combat_effects=False)
        bonus_definitions = [(entry.get("pieces"), entry["bonus"]) for entry in parsed_entries]
        if not bonus_definitions:
            continue

        info = sets.setdefault(
            set_key,
            {
                "count": 0,
                "description": set_description,
                "definitions": bonus_definitions,
                "entries": parsed_entries,
            },
        )
        if info.get("entries") != parsed_entries:
            raise AssertionError(f"inconsistent equipment set bonus definition: {set_key!r}")
        if not info.get("description") and set_description:
            info["description"] = set_description
        info["count"] = int(info.get("count") or 0) + 1  # type: ignore[arg-type, call-overload]
    return sets


def _accumulate_active_set_bonuses(sets: Dict[str, Dict[str, object]]) -> Dict[str, int]:
    bonuses_out: Dict[str, int] = {}
    for info in sets.values():
        count = int(info.get("count") or 0)  # type: ignore[arg-type, call-overload]
        definitions = info.get("definitions") or []
        if not isinstance(definitions, list):
            continue
        for pieces, bonus_map in definitions:
            required = int(pieces or count or 0)
            if count < required or not isinstance(bonus_map, dict):
                continue
            for stat, value in bonus_map.items():
                try:
                    bonuses_out[stat] = bonuses_out.get(stat, 0) + int(value)
                except (TypeError, ValueError):
                    continue
    return bonuses_out


def compute_set_bonus(
    gear_items,
    *,
    base_set_info: Mapping[str, GearSetInfoEntry] | None = None,
) -> Dict[str, int]:
    """
    计算装备列表提供的套装加成。

    Args:
        gear_items: 装备对象列表（需包含template属性）
        base_set_info: 可选的预加载基础装备套装元数据映射

    Returns:
        加成属性字典 {"attack": 10, "defense": 5}
    """
    sets = _collect_set_info(gear_items, base_set_info=base_set_info)
    return _accumulate_active_set_bonuses(sets)


def compute_set_combat_effects(
    gear_items,
    *,
    base_set_info: Mapping[str, GearSetInfoEntry] | None = None,
) -> list[dict[str, Any]]:
    """Return synthetic battle passive definitions for active set combat_effects tiers."""
    sets = _collect_set_info(gear_items, base_set_info=base_set_info)
    passives: list[dict[str, Any]] = []
    for set_key in sorted(sets):
        info = sets[set_key]
        count = int(info.get("count") or 0)  # type: ignore[arg-type, call-overload]
        set_description = str(info.get("description") or "").strip()
        entries = info.get("entries") or []
        if not isinstance(entries, list):
            continue
        for index, entry in enumerate(entries):
            if not isinstance(entry, dict):
                continue
            combat_effects = entry.get("combat_effects")
            if not isinstance(combat_effects, list) or not combat_effects:
                continue
            pieces = entry.get("pieces")
            required = int(pieces or count or 0)
            if count < required:
                continue
            passives.append(
                {
                    "key": f"set_bonus:{set_key}:{pieces or index + 1}",
                    "name": set_description or set_key,
                    "kind": "passive",
                    "passive_config": {
                        "triggers": [
                            {
                                "timing": "battle_start",
                                "effects": copy.deepcopy(combat_effects),
                            }
                        ]
                    },
                }
            )
    return passives
