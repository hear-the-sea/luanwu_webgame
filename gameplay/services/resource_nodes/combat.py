"""野外资源点战斗执行：满状态开战、护院零折损、门客零扣血、不产经验果与装备回收。"""

from __future__ import annotations

import logging
import random
from typing import Any

from battle.combatants_pkg import build_ai_guests
from battle.models import BattleReport
from battle.services import simulate_report
from gameplay.models import MapResourceNode, ResourceNodeOccupation
from gameplay.services.battle_snapshots import build_guest_battle_snapshots, build_guest_snapshot_proxies
from guests.models import Guest, GuestTemplate

from .config import ResourceNodeConfig, get_resource_node_config

logger = logging.getLogger(__name__)
WILD_RESOURCE_BATTLE_TYPE = "wild_resource"


def build_full_hp_snapshots_for_occupation(guests: list[Any]) -> list[dict[str, Any]]:
    """固化出征时的满血门客战斗快照，确保每场野外资源点战斗均满状态开战。"""
    snapshots = build_guest_battle_snapshots(guests, include_identity=True)
    for snapshot in snapshots:
        snapshot["current_hp"] = int(snapshot["max_hp"])
        snapshot["status"] = "idle"
    return snapshots


def _build_full_hp_proxies(snapshots: list[dict[str, Any]]) -> list[Any]:
    normalized: list[dict[str, Any]] = []
    for snap in snapshots:
        entry = dict(snap)
        entry["current_hp"] = int(entry["max_hp"])
        entry["status"] = "idle"
        normalized.append(entry)
    return build_guest_snapshot_proxies(normalized, include_guest_identity=True)


def _extract_tech_levels(snapshot: dict[str, Any] | None) -> dict[str, int]:
    if not isinstance(snapshot, dict):
        return {}
    raw_levels = snapshot.get("levels")
    if not isinstance(raw_levels, dict):
        return {}
    return {str(k): int(v) for k, v in raw_levels.items() if isinstance(v, int) and not isinstance(v, bool)}


def _build_npc_defender_inputs(
    *,
    tier: int,
    config: ResourceNodeConfig,
    rng: random.Random,
) -> tuple[list[Any] | None, dict[str, Any]]:
    garrison = config.garrisons[tier]
    guest_entries = [dict(entry) for entry in garrison.enemy_guests]
    required_keys = {str(entry["key"]) for entry in guest_entries if entry.get("key")}
    existing_keys = set(GuestTemplate.objects.filter(key__in=required_keys).values_list("key", flat=True))

    if required_keys and required_keys.issubset(existing_keys):
        defender_setup: dict[str, Any] = {
            "guest_keys": guest_entries,
            "troop_loadout": dict(garrison.enemy_troops),
            "technology": dict(garrison.enemy_technology),
        }
        return None, defender_setup

    # 极简测试环境未导入全量任务门客模板时，优雅退回内存 AI 守军，确保可独立测试。
    logger.warning(
        "Missing NPC guest templates for resource node tier %s: %s; using fallback AI guests",
        tier,
        sorted(required_keys - existing_keys),
    )
    fallback_count = max(1, len(guest_entries))
    fallback_guests: list[Any] = build_ai_guests(rng)[:fallback_count]
    if not fallback_guests:
        guest_level = int(garrison.enemy_technology.get("guest_level", 20 * tier))
        fallback_tpl = GuestTemplate(
            key=f"wild_guard_t{tier}",
            name=f"{tier}级资源点守将",
            archetype="military",
            base_attack=20 * tier,
            base_intellect=10 * tier,
            base_defense=15 * tier,
            base_agility=12 * tier,
            base_hp=100 * tier,
        )
        dummy = Guest(
            template=fallback_tpl,
            level=guest_level,
            force=20 * tier * max(1, guest_level // 10),
            intellect=10 * tier * max(1, guest_level // 10),
            defense_stat=15 * tier * max(1, guest_level // 10),
            agility=12 * tier * max(1, guest_level // 10),
        )
        dummy.current_hp = dummy.max_hp
        fallback_guests = [dummy]
    defender_setup = {
        "troop_loadout": dict(garrison.enemy_troops),
        "technology": dict(garrison.enemy_technology),
    }
    return fallback_guests, defender_setup


def run_wild_resource_npc_battle(
    *,
    attacker_occ: ResourceNodeOccupation,
    node: MapResourceNode,
    config: ResourceNodeConfig | None = None,
    seed: int | None = None,
) -> BattleReport:
    """执行攻打无主野外资源点 NPC 驻军战斗（满血、零兵损、无经验果/装备回收）。"""
    resolved_config = config or get_resource_node_config()
    battle_seed = seed if seed is not None else random.SystemRandom().randint(1, 2**31 - 1)
    rng = random.Random(battle_seed)
    attacker_proxies = _build_full_hp_proxies(list(attacker_occ.guest_snapshots or []))
    defender_guests, defender_setup = _build_npc_defender_inputs(
        tier=int(node.tier),
        config=resolved_config,
        rng=rng,
    )
    garrison = resolved_config.garrisons[int(node.tier)]
    defender_max_squad = max(1, len(garrison.enemy_guests))

    return simulate_report(
        attacker_occ.manor,
        battle_type=WILD_RESOURCE_BATTLE_TYPE,
        seed=battle_seed,
        troop_loadout=dict(attacker_occ.initial_troops or {}),
        fill_default_troops=False,
        attacker_guests=attacker_proxies,
        defender_guests=defender_guests,
        defender_setup=defender_setup,
        defender_max_squad=defender_max_squad,
        drop_table={},
        opponent_name=f"{node.tier}级{node.name}·{garrison.label}"[:64],
        travel_seconds=int(attacker_occ.travel_time),
        auto_reward=False,
        drop_handler=None,
        send_message=False,
        max_squad=max(1, len(attacker_proxies)),
        apply_damage=False,
        apply_victory_loyalty=False,
        use_lock=False,
        attacker_tech_levels=_extract_tech_levels(attacker_occ.technology_snapshot),
        attacker_manor=None,
        defender_manor=None,
        validate_attacker_troop_capacity=False,
        attacker_troop_loss_rate=0.0,
        defender_troop_loss_rate=0.0,
    )


def run_wild_resource_pvp_battle(
    *,
    attacker_occ: ResourceNodeOccupation,
    defender_occ: ResourceNodeOccupation,
    node: MapResourceNode,
    seed: int | None = None,
) -> BattleReport:
    """执行抢夺他人占领资源点的野战 PvP（攻守双方满状态、零兵损、无城防、无打捞）。"""
    battle_seed = seed if seed is not None else random.SystemRandom().randint(1, 2**31 - 1)
    attacker_proxies = _build_full_hp_proxies(list(attacker_occ.guest_snapshots or []))
    defender_proxies = _build_full_hp_proxies(list(defender_occ.guest_snapshots or []))
    defender_setup: dict[str, Any] = {
        "troop_loadout": dict(defender_occ.initial_troops or {}),
        "technology": dict(defender_occ.technology_snapshot or {}),
    }

    return simulate_report(
        attacker_occ.manor,
        battle_type=WILD_RESOURCE_BATTLE_TYPE,
        seed=battle_seed,
        troop_loadout=dict(attacker_occ.initial_troops or {}),
        fill_default_troops=False,
        attacker_guests=attacker_proxies,
        defender_guests=defender_proxies,
        defender_setup=defender_setup,
        defender_max_squad=max(1, len(defender_proxies)),
        drop_table={},
        opponent_name=f"{defender_occ.manor.display_name}（{node.tier}级{node.name}）"[:64],
        travel_seconds=int(attacker_occ.travel_time),
        auto_reward=False,
        drop_handler=None,
        send_message=False,
        max_squad=max(1, len(attacker_proxies)),
        apply_damage=False,
        apply_victory_loyalty=False,
        use_lock=False,
        attacker_tech_levels=_extract_tech_levels(attacker_occ.technology_snapshot),
        attacker_manor=None,
        defender_manor=None,
        validate_attacker_troop_capacity=False,
        attacker_troop_loss_rate=0.0,
        defender_troop_loss_rate=0.0,
    )
