"""Raid input validation helpers extracted from raid run orchestration."""

from __future__ import annotations

from typing import Dict, List

from core.exceptions import RaidStartError
from guests.models import Guest, GuestStatus

from ....models import Manor
from ...expedition_limits import format_personal_expedition_limit_message, get_active_personal_expedition_count
from .config import PVPConstants
from .travel import get_active_raid_count


def _get_active_raid_count(attacker: Manor) -> int:
    """Prefer the runs-module alias so existing monkeypatch sites keep working."""
    from . import runs as combat_runs

    active_count_fn = getattr(combat_runs, "get_active_raid_count", get_active_raid_count)
    if active_count_fn is not get_active_raid_count:
        return int(active_count_fn(attacker))
    return get_active_personal_expedition_count(attacker)


def _validate_and_normalize_raid_inputs(
    attacker: Manor,
    defender: Manor,
    guest_ids: List[int],
    troop_loadout: Dict[str, int] | None,
) -> tuple[List[int], Dict[str, int]]:
    from ..utils import can_attack_target

    can_attack, reason = can_attack_target(attacker, defender, use_cached_recent_attacks=False)
    if not can_attack:
        raise RaidStartError(reason)

    active_count = _get_active_raid_count(attacker)
    if active_count >= PVPConstants.RAID_MAX_CONCURRENT:
        raise RaidStartError(format_personal_expedition_limit_message(PVPConstants.RAID_MAX_CONCURRENT))

    if not guest_ids:
        raise RaidStartError("请选择至少一名门客")
    if not isinstance(guest_ids, list):
        raise RaidStartError("门客参数无效")
    normalized_guest_ids: List[int] = []
    for gid in guest_ids:
        if isinstance(gid, bool):
            raise RaidStartError("门客参数无效")
        try:
            parsed_gid = int(gid)
        except (TypeError, ValueError):
            raise RaidStartError("门客参数无效")
        if parsed_gid <= 0:
            raise RaidStartError("门客参数无效")
        normalized_guest_ids.append(parsed_gid)

    raw_troop_loadout = {} if troop_loadout is None else troop_loadout
    if not isinstance(raw_troop_loadout, dict):
        raise RaidStartError("护院配置无效")
    normalized_troop_loadout: Dict[str, int] = {}
    for raw_key, raw_count in raw_troop_loadout.items():
        if not isinstance(raw_key, str) or not raw_key.strip():
            raise RaidStartError("护院配置无效")
        if isinstance(raw_count, bool) or isinstance(raw_count, float):
            raise RaidStartError("护院配置无效")
        if raw_count is None or raw_count == "":
            continue
        if isinstance(raw_count, int):
            parsed_count = raw_count
        elif isinstance(raw_count, str):
            stripped = raw_count.strip()
            if not stripped:
                continue
            try:
                parsed_count = int(stripped)
            except ValueError:
                raise RaidStartError("护院配置无效")
        else:
            raise RaidStartError("护院配置无效")
        if parsed_count < 0:
            raise RaidStartError("护院配置无效")
        if parsed_count > 0:
            normalized_troop_loadout[raw_key.strip()] = parsed_count
    return normalized_guest_ids, normalized_troop_loadout


def _load_and_validate_attacker_guests(attacker: Manor, guest_ids: List[int]) -> list[Guest]:
    from core.utils.db_locks import self_lock_targets

    guests = list(
        attacker.guests.select_for_update(of=self_lock_targets())
        .filter(id__in=guest_ids)
        .select_related("template")
        .prefetch_related("skills")
        .order_by("id")
    )

    if len(guests) != len(set(guest_ids)):
        raise RaidStartError("部分门客不可用或已离开庄园")

    max_squad_size = getattr(attacker, "max_squad_size", None) or 0
    if max_squad_size and len(guests) > max_squad_size:
        raise RaidStartError(f"最多只能派出 {max_squad_size} 名门客出征")

    for guest in guests:
        if guest.status != GuestStatus.IDLE:
            raise RaidStartError(f"门客「{guest.display_name}」当前处于{guest.get_status_display()}状态，无法出征")
    from guests.services.status import active_raid_guest_ids

    occupied = active_raid_guest_ids(guest.pk for guest in guests)
    if occupied:
        raise RaidStartError("所选门客仍在踢馆队伍中，请等待归队")
    return guests


def _normalize_and_validate_raid_loadout(guests: list[Guest], troop_loadout: Dict[str, int]) -> Dict[str, int]:
    from battle.combatants_pkg import normalize_troop_loadout
    from battle.services import validate_troop_capacity

    loadout = normalize_troop_loadout(troop_loadout, default_if_empty=False)
    loadout = {key: count for key, count in loadout.items() if count > 0}
    validate_troop_capacity(guests, loadout)
    return loadout
