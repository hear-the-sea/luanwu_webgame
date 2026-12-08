"""战报回合数据落库瘦身与展示层按需还原。

在保持内存模拟结果 ``simulation.rounds`` 与既有战斗引擎测试协议完全不变的前提下，
仅在持久化写入 ``BattleReport.rounds`` 前裁剪默认零值/空值字段、落库后无人读取的
诊断字段以及可由 ``percent`` 推导的状态标签，并在战报详情展示层透明补齐，显著降低
``battle_battlereport`` 的行体积与 InnoDB off-page 存储压力。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from battle.simulation.report_state import _status_for_percent

# 仅用于内存模拟与战斗引擎单测校验，落库后所有业务统计与前端模板均不读取的诊断字段
_STORAGE_DROPPED_EVENT_KEYS = frozenset(
    {
        "raw_damage",
        "overkill_damage",
        "reflect_overkill_damage",
        "counter_overkill_damage",
        "target_hp_before",
        "target_hp_after",
        "target_strength_before",
        "target_strength_after",
        "agility",
        "index",
    }
)

# 缺省值等价于 0 / False / "" / [] / None 的事件字段（注意：applied_damage > 0 必须保留，
# 供赛季功勋与帮会周常/合战等即时统计读取）
_STORAGE_OMIT_IF_ZERO_KEYS = frozenset(
    {
        "applied_damage",
        "kills",
        "reflect_damage",
        "reflect_applied_damage",
        "reflect_kills",
        "counter_damage",
        "counter_applied_damage",
        "counter_kills",
    }
)

_STORAGE_OMIT_IF_FALSE_KEYS = frozenset(
    {
        "is_crit",
        "is_dodge",
        "is_double_strike",
        "target_is_boss",
        "target_defeated",
        "actor_defeated",
        "reflect_defeated",
        "counter_defeated",
        "current_target_bonus",
        "support_followup",
    }
)

_STORAGE_OMIT_IF_EMPTY_STR_KEYS = frozenset(
    {
        "reflect_effect",
        "counter_effect",
    }
)

_STORAGE_OMIT_IF_EMPTY_LIST_KEYS = frozenset(
    {
        "skills",
        "status_inflicted",
        "counter_status_inflicted",
        "additional_targets",
        "additional_attacks",
        "passive_events_before",
        "passive_events_after",
        "support_active_events_before",
    }
)

_STORAGE_OMIT_IF_NONE_KEYS = frozenset(
    {
        "actor_owner_entry_id",
        "target_owner_entry_id",
        "actor_combatant_slot",
        "target_combatant_slot",
    }
)

_NESTED_EVENT_LIST_KEYS = (
    "additional_targets",
    "additional_attacks",
    "passive_events_before",
    "passive_events_after",
    "support_active_events_before",
    "action_recovery_events_before",
)

_UNIT_STATE_KEYS = ("actor_state", "target_state", "unit_state")


def _compact_unit_state_for_storage(state: Any) -> Any:
    if not isinstance(state, Mapping):
        return state
    compacted: dict[str, Any] = {}
    for key, value in state.items():
        # status / status_label 可由 percent 通过 _status_for_percent() 无损还原
        if key in ("status", "status_label") and "percent" in state:
            continue
        compacted[key] = value
    return compacted


def _compact_event_for_storage(event: Any) -> Any:
    if not isinstance(event, Mapping):
        return event
    compacted: dict[str, Any] = {}
    for key, value in event.items():
        if key in _STORAGE_DROPPED_EVENT_KEYS:
            continue
        if key in _STORAGE_OMIT_IF_NONE_KEYS and value is None:
            continue
        if key in _STORAGE_OMIT_IF_ZERO_KEYS and value == 0 and not isinstance(value, bool):
            continue
        if key in _STORAGE_OMIT_IF_FALSE_KEYS and value is False:
            continue
        if key in _STORAGE_OMIT_IF_EMPTY_STR_KEYS and value == "":
            continue
        if key in _STORAGE_OMIT_IF_EMPTY_LIST_KEYS and isinstance(value, list) and not value:
            continue
        if key in _UNIT_STATE_KEYS:
            compacted[key] = _compact_unit_state_for_storage(value)
            continue
        if key in _NESTED_EVENT_LIST_KEYS and isinstance(value, list):
            compacted[key] = [_compact_event_for_storage(item) for item in value]
            continue
        compacted[key] = value
    return compacted


def _compact_lineup_side_for_storage(raw_side: Any) -> Any:
    if not isinstance(raw_side, Mapping):
        return raw_side
    compacted: dict[str, Any] = {}
    for key in ("guests", "city_defenses", "troops"):
        entries = raw_side.get(key)
        if not isinstance(entries, list) or not entries:
            continue
        if key == "guests":
            compacted[key] = [
                (
                    {
                        k: v
                        for k, v in guest.items()
                        if not (k == "avatar_url" and not v) and not (k == "guest_id" and v is None)
                    }
                    if isinstance(guest, Mapping)
                    else guest
                )
                for guest in entries
            ]
        else:
            compacted[key] = list(entries)
    return compacted


def compact_rounds_for_storage(rounds: Any) -> list[dict[str, Any]]:
    """返回适用于数据库持久化的紧凑回合列表，不修改原 ``rounds`` 内存对象。"""
    if not isinstance(rounds, list):
        return []
    compacted_rounds: list[dict[str, Any]] = []
    for raw_round in rounds:
        if not isinstance(raw_round, Mapping):
            continue
        row: dict[str, Any] = {}
        for key, value in raw_round.items():
            if key == "events" and isinstance(value, list):
                row[key] = [_compact_event_for_storage(event) for event in value]
            elif key == "lineups" and isinstance(value, Mapping):
                row[key] = {side: _compact_lineup_side_for_storage(side_data) for side, side_data in value.items()}
            else:
                row[key] = value
        compacted_rounds.append(row)
    return compacted_rounds


def hydrate_unit_state(state: Any) -> Any:
    """在战报展示层按需补齐紧凑存储时省略的 ``status`` 与 ``status_label``。"""
    if not isinstance(state, Mapping):
        return state
    if "status" in state and "status_label" in state:
        return state
    raw_percent = state.get("percent")
    if raw_percent is None or isinstance(raw_percent, bool):
        return state
    try:
        percent = max(0, min(100, int(raw_percent)))
    except (TypeError, ValueError):
        return state
    raw_current = state.get("current")
    if percent <= 0 and isinstance(raw_current, (int, float)) and not isinstance(raw_current, bool) and raw_current > 0:
        percent = 1
    status, status_label = _status_for_percent(percent)
    hydrated = dict(state)
    hydrated.setdefault("status", status)
    hydrated.setdefault("status_label", status_label)
    return hydrated


def hydrate_event_for_display(event: Any) -> Any:
    """递归还原战报事件中的单位状态展示字段，不修改原始 ORM JSON 对象。"""
    if not isinstance(event, Mapping):
        return event
    hydrated = dict(event)
    for key in _UNIT_STATE_KEYS:
        if key in hydrated:
            hydrated[key] = hydrate_unit_state(hydrated[key])
    for key in _NESTED_EVENT_LIST_KEYS:
        nested = hydrated.get(key)
        if isinstance(nested, list):
            hydrated[key] = [hydrate_event_for_display(item) for item in nested]
    return hydrated
