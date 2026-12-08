from __future__ import annotations

from collections.abc import Iterable
from types import SimpleNamespace
from typing import Any

from battle.combatants_pkg.guest_builder import resolve_guest_set_combat_effects
from core.exceptions import InvalidBattleSnapshotError
from guests.avatar import has_guest_avatar_override, resolve_guest_avatar_url
from guests.guest_combat_stats import has_custom_guest_low_loyalty_penalty, resolve_guest_combat_stats
from guests.guest_rules import compute_guest_attack_attribute_component


class _EmptySkillSet:
    @staticmethod
    def all() -> list:
        return []


def _invalid_snapshot(field_name: str, _raw: Any) -> InvalidBattleSnapshotError:
    return InvalidBattleSnapshotError(
        "竞技场门客快照数据无效",
        snapshot_kind="arena_guest_snapshot",
        field_name=field_name,
    )


def _snapshot_text(snapshot: dict[str, Any], field_name: str, *, default: str | None = None) -> str:
    if field_name not in snapshot:
        if default is not None:
            return default
        raise _invalid_snapshot(field_name, None)
    raw = snapshot[field_name]
    if not isinstance(raw, str) or not raw.strip():
        raise _invalid_snapshot(field_name, raw)
    return raw.strip()


def _snapshot_int(
    snapshot: dict[str, Any],
    field_name: str,
    *,
    minimum: int,
    default: int | None = None,
) -> int:
    if field_name not in snapshot:
        if default is not None:
            return default
        raise _invalid_snapshot(field_name, None)
    raw = snapshot[field_name]
    if raw is None or isinstance(raw, bool):
        raise _invalid_snapshot(field_name, raw)
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise _invalid_snapshot(field_name, raw) from exc
    if value < minimum:
        raise _invalid_snapshot(field_name, raw)
    return value


def _snapshot_skill_keys(snapshot: dict[str, Any]) -> list[str]:
    raw = snapshot.get("skill_keys")
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        raise _invalid_snapshot("skill_keys", raw)

    normalized: list[str] = []
    for key in raw:
        if not isinstance(key, str):
            raise _invalid_snapshot("skill_keys", key)
        if key.strip():
            normalized.append(key.strip())
    return normalized


def normalize_entry_guest_snapshot(snapshot: Any) -> dict[str, Any]:
    """Validate a persisted arena snapshot without inventing combat stats."""

    if not isinstance(snapshot, dict) or not snapshot:
        raise _invalid_snapshot("snapshot", snapshot)

    normalized = dict(snapshot)
    normalized["display_name"] = _snapshot_text(snapshot, "display_name")
    normalized["rarity"] = _snapshot_text(snapshot, "rarity", default="gray")
    normalized["template_key"] = _snapshot_text(snapshot, "template_key")
    normalized["archetype"] = _snapshot_text(snapshot, "archetype", default="military")
    normalized["level"] = _snapshot_int(snapshot, "level", minimum=1, default=1)
    normalized["force"] = _snapshot_int(snapshot, "force", minimum=0, default=0)
    normalized["intellect"] = _snapshot_int(snapshot, "intellect", minimum=0, default=0)
    normalized["defense_stat"] = _snapshot_int(snapshot, "defense_stat", minimum=0, default=0)
    normalized["agility"] = _snapshot_int(snapshot, "agility", minimum=0, default=0)
    if "agility" not in snapshot:
        normalized["arena_power_snapshot_semantics"] = "legacy_missing_agility"
    normalized["luck"] = _snapshot_int(snapshot, "luck", minimum=0, default=0)
    normalized["troop_capacity"] = _snapshot_int(snapshot, "troop_capacity", minimum=0, default=0)
    normalized["attack"] = _snapshot_int(snapshot, "attack", minimum=1)
    normalized["defense"] = _snapshot_int(snapshot, "defense", minimum=1)
    normalized["max_hp"] = _snapshot_int(snapshot, "max_hp", minimum=1)
    normalized["current_hp"] = _snapshot_int(snapshot, "current_hp", minimum=1, default=1)
    normalized["skill_keys"] = _snapshot_skill_keys(snapshot)
    if "low_loyalty_penalty" in snapshot and not isinstance(snapshot["low_loyalty_penalty"], bool):
        raise _invalid_snapshot("low_loyalty_penalty", snapshot["low_loyalty_penalty"])
    attack_attribute_component = snapshot.get("attack_attribute_component")
    normalized["attack_attribute_component"] = (
        _snapshot_int(snapshot, "attack_attribute_component", minimum=0)
        if attack_attribute_component is not None
        else None
    )
    if "avatar_url" in snapshot:
        raw_avatar_url = snapshot["avatar_url"]
        if not isinstance(raw_avatar_url, str) or not raw_avatar_url.strip():
            raise _invalid_snapshot("avatar_url", raw_avatar_url)
        normalized["avatar_url"] = raw_avatar_url.strip()
    if "set_combat_effects" in snapshot:
        raw_effects = snapshot["set_combat_effects"]
        if not isinstance(raw_effects, list) or any(
            not isinstance(entry, dict)
            or not isinstance(entry.get("key"), str)
            or not isinstance(entry.get("passive_config"), dict)
            for entry in raw_effects
        ):
            raise _invalid_snapshot("set_combat_effects", raw_effects)
        normalized["set_combat_effects"] = [dict(entry) for entry in raw_effects]
    return normalized


class ArenaGuestSnapshotProxy:
    """竞技场报名快照，只保留战斗构建所需显式字段。"""

    def __init__(self, snapshot: dict[str, Any]):
        snapshot = normalize_entry_guest_snapshot(snapshot)
        self.pk = None
        self.id = None
        self.is_battle_snapshot_proxy = True
        self._owner_entry_id: int | None = None
        self._combatant_slot: int | None = None
        self.template = SimpleNamespace(
            key=snapshot["template_key"],
            initial_skills=_EmptySkillSet(),
        )
        self.archetype = snapshot["archetype"]
        self.low_loyalty_penalty = snapshot.get("low_loyalty_penalty", False)
        self._display_name = snapshot["display_name"]
        self._rarity = snapshot["rarity"]
        self.level = snapshot["level"]
        self.force = snapshot["force"]
        self.intellect = snapshot["intellect"]
        self.defense_stat = snapshot["defense_stat"]
        self.agility = snapshot["agility"]
        self.luck = snapshot["luck"]
        self.current_hp = snapshot["current_hp"]
        self.attack = snapshot["attack"]
        self.attack_attribute_component = snapshot["attack_attribute_component"]
        if self.attack_attribute_component is None:
            self.attack_attribute_component = compute_guest_attack_attribute_component(self)
        self.defense = snapshot["defense"]
        self.max_hp = snapshot["max_hp"]
        self._override_skills = snapshot["skill_keys"]
        self._set_combat_effects = snapshot.get("set_combat_effects")
        self.avatar_url = snapshot.get("avatar_url", "")

    @property
    def display_name(self) -> str:
        return self._display_name

    @property
    def rarity(self) -> str:
        return self._rarity


def _sorted_prefetched_skills(skills: Iterable[Any]) -> list[Any]:
    return sorted(skills, key=lambda skill: (int(getattr(skill, "id", 0) or 0), str(getattr(skill, "key", ""))))


def serialize_guest_skill_keys(guest, *, use_prefetched_skills: bool = False) -> list[str]:
    skills = getattr(guest, "skills", None)
    values_list = getattr(skills, "values_list", None)
    if callable(values_list):
        prefetched = getattr(guest, "_arena_snapshot_skills", None)
        # Zero or one key has a unique order. Multi-skill queries have no
        # ORDER BY contract, so keep their original database lookup order unless
        # the caller explicitly opts into prefetched skills.
        if isinstance(prefetched, list) and (use_prefetched_skills or len(prefetched) <= 1):
            ordered = (
                _sorted_prefetched_skills(prefetched) if use_prefetched_skills and len(prefetched) > 1 else prefetched
            )
            return [str(skill.key).strip() for skill in ordered if str(skill.key).strip()]
        if use_prefetched_skills and skills is not None:
            prefetched_cache = getattr(guest, "_prefetched_objects_cache", None) or {}
            if "skills" in prefetched_cache:
                ordered = _sorted_prefetched_skills(skills.all())
                return [str(skill.key).strip() for skill in ordered if str(skill.key).strip()]
        return [str(key).strip() for key in values_list("key", flat=True) if str(key).strip()]
    return [str(key).strip() for key in (getattr(guest, "_override_skills", None) or []) if str(key).strip()]


def build_entry_guest_snapshot(guest, *, use_prefetched_skills: bool = False) -> dict[str, Any]:
    stats = resolve_guest_combat_stats(guest)
    current_hp = int(getattr(guest, "current_hp", 0) or 0)
    current_hp = min(stats.max_hp, max(1, current_hp if current_hp > 0 else stats.max_hp))
    payload = {
        "snapshot_version": 1,
        "display_name": guest.display_name,
        "rarity": guest.rarity,
        "template_key": guest.template.key,
        "archetype": guest.archetype,
        "level": int(guest.level),
        "force": int(guest.force),
        "intellect": int(guest.intellect),
        "defense_stat": int(guest.defense_stat),
        "agility": int(guest.agility),
        "luck": int(guest.luck),
        "troop_capacity": int(getattr(guest, "troop_capacity", 0) or 0),
        "attack": stats.attack,
        "attack_attribute_component": compute_guest_attack_attribute_component(guest),
        "defense": stats.defense,
        "max_hp": stats.max_hp,
        "current_hp": current_hp,
        "skill_keys": (
            serialize_guest_skill_keys(guest, use_prefetched_skills=True)
            if use_prefetched_skills
            else serialize_guest_skill_keys(guest)
        ),
    }
    payload["set_combat_effects"] = resolve_guest_set_combat_effects(guest)
    if has_custom_guest_low_loyalty_penalty(guest):
        payload["low_loyalty_penalty"] = True
    if has_guest_avatar_override(guest):
        avatar_url = resolve_guest_avatar_url(guest)
        if avatar_url:
            payload["avatar_url"] = avatar_url
    return normalize_entry_guest_snapshot(payload)


def load_entry_guests(entry, *, max_guests_per_entry: int = 10) -> list[ArenaGuestSnapshotProxy]:
    proxies: list[ArenaGuestSnapshotProxy] = []
    links = list(entry.entry_guests.order_by("created_at", "id")[: max(1, int(max_guests_per_entry))])
    for link in links:
        raw_snapshot = link.snapshot
        if raw_snapshot is None:
            snapshot: Any = {}
        elif isinstance(raw_snapshot, dict):
            snapshot = dict(raw_snapshot)
        else:
            raise _invalid_snapshot("snapshot", raw_snapshot)
        if not snapshot and getattr(link, "guest", None):
            snapshot = build_entry_guest_snapshot(link.guest)
        if not snapshot:
            continue
        proxies.append(ArenaGuestSnapshotProxy(snapshot))
    return proxies
