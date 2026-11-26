from __future__ import annotations

from collections.abc import Iterable, Mapping
from math import isfinite
from types import SimpleNamespace
from typing import Any

from django.utils import timezone

from battle.combatants_pkg.guest_builder import resolve_guest_set_combat_effects
from battle.combatants_pkg.troop_device_bonuses import (
    ALLOWED_STATS,
    ALLOWED_TROOP_CLASSES,
    build_troop_device_bonus_sources_by_guest,
    build_troop_device_bonuses_from_sources,
)
from core.exceptions import InvalidBattleSnapshotError
from guests.avatar import has_guest_avatar_override, resolve_guest_avatar_url
from guests.constants import SUPER_GUEST_DISGUISE_AVATAR_KEY
from guests.guest_combat_stats import has_custom_guest_low_loyalty_penalty, resolve_guest_combat_stats
from guests.guest_rules import compute_guest_troop_capacity
from guests.models import Guest

LEGACY_BATTLE_GUEST_SNAPSHOT_VERSION = 1
CURRENT_BATTLE_GUEST_SNAPSHOT_VERSION = 2
SUPPORTED_BATTLE_GUEST_SNAPSHOT_VERSIONS = frozenset(
    {LEGACY_BATTLE_GUEST_SNAPSHOT_VERSION, CURRENT_BATTLE_GUEST_SNAPSHOT_VERSION}
)


class _EmptySkillSet:
    @staticmethod
    def all() -> list:
        return []


def _invalid_guest_snapshot(field_name: str) -> InvalidBattleSnapshotError:
    return InvalidBattleSnapshotError(
        "门客战斗快照数据无效",
        field_name=field_name,
    )


def _invalid_troop_loadout() -> InvalidBattleSnapshotError:
    return InvalidBattleSnapshotError(
        "护院编队快照数据无效",
        snapshot_kind="troop_loadout",
        field_name="troop_loadout",
    )


def _resolve_snapshot_version(snapshot: dict[str, Any]) -> int:
    raw_version = snapshot.get("snapshot_version", LEGACY_BATTLE_GUEST_SNAPSHOT_VERSION)
    if (
        not isinstance(raw_version, int)
        or isinstance(raw_version, bool)
        or raw_version not in SUPPORTED_BATTLE_GUEST_SNAPSHOT_VERSIONS
    ):
        raise _invalid_guest_snapshot("snapshot_version")
    return raw_version


def _resolve_snapshot_text_field(raw: Any, *, field_name: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise _invalid_guest_snapshot(field_name)
    return raw.strip()


def _resolve_snapshot_identity_int(raw: Any, *, field_name: str, required: bool) -> int | None:
    if raw is None:
        if required:
            raise _invalid_guest_snapshot(field_name)
        return None
    if isinstance(raw, bool):
        raise _invalid_guest_snapshot(field_name)
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise _invalid_guest_snapshot(field_name) from exc
    if value <= 0:
        raise _invalid_guest_snapshot(field_name)
    return value


def _resolve_snapshot_stat_int(raw: Any, *, field_name: str, minimum: int = 0) -> int:
    if raw is None or isinstance(raw, bool):
        raise _invalid_guest_snapshot(field_name)
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise _invalid_guest_snapshot(field_name) from exc
    if value < minimum:
        raise _invalid_guest_snapshot(field_name)
    return value


def _resolve_snapshot_nonnegative_number(raw: Any, *, field_name: str) -> int | float:
    if raw is None or isinstance(raw, bool):
        raise _invalid_guest_snapshot(field_name)
    try:
        value = float(raw)
    except (OverflowError, TypeError, ValueError) as exc:
        raise _invalid_guest_snapshot(field_name) from exc
    if not isfinite(value) or value < 0:
        raise _invalid_guest_snapshot(field_name)
    return int(value) if value.is_integer() else value


def _resolve_snapshot_template_key(snapshot: dict[str, Any]) -> str:
    raw_key = snapshot.get("template_key")
    if not isinstance(raw_key, str) or not raw_key.strip():
        raise _invalid_guest_snapshot("template_key")
    return raw_key.strip()


def _normalize_snapshot_set_combat_effects(snapshot: dict[str, Any]) -> list[dict[str, Any]] | None:
    if "set_combat_effects" not in snapshot:
        return None
    raw_effects = snapshot.get("set_combat_effects")
    if not isinstance(raw_effects, list):
        raise _invalid_guest_snapshot("set_combat_effects")
    normalized: list[dict[str, Any]] = []
    for entry in raw_effects:
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("key"), str)
            or not isinstance(entry.get("passive_config"), dict)
        ):
            raise _invalid_guest_snapshot("set_combat_effects")
        normalized.append(dict(entry))
    return normalized


def _normalize_snapshot_skill_keys(snapshot: dict[str, Any]) -> list[str]:
    raw_skill_keys = snapshot.get("skill_keys")
    if raw_skill_keys is None:
        return []
    if not isinstance(raw_skill_keys, (list, tuple, set)):
        raise _invalid_guest_snapshot("skill_keys")
    normalized: list[str] = []
    for key in raw_skill_keys:
        if not isinstance(key, str) or not key.strip():
            raise _invalid_guest_snapshot("skill_keys")
        normalized.append(key.strip())
    return normalized


def _normalize_snapshot_troop_device_bonus_mapping(
    raw_bonuses: Any,
    *,
    field_name: str,
) -> dict[str, dict[str, dict[str, int | float]]]:
    if raw_bonuses is None:
        return {}
    if not isinstance(raw_bonuses, Mapping):
        raise _invalid_guest_snapshot(field_name)

    normalized: dict[str, dict[str, dict[str, int | float]]] = {}
    for troop_class, raw_stats in raw_bonuses.items():
        if troop_class not in ALLOWED_TROOP_CLASSES or not isinstance(raw_stats, Mapping):
            raise _invalid_guest_snapshot(field_name)

        for stat, raw_bonus in raw_stats.items():
            if stat not in ALLOWED_STATS or not isinstance(raw_bonus, Mapping):
                raise _invalid_guest_snapshot(field_name)
            if any(key not in {"flat", "pct"} for key in raw_bonus):
                raise _invalid_guest_snapshot(field_name)

            flat_value = _resolve_snapshot_nonnegative_number(
                raw_bonus.get("flat", 0),
                field_name=field_name,
            )
            pct_value = _resolve_snapshot_nonnegative_number(
                raw_bonus.get("pct", 0),
                field_name=field_name,
            )
            if flat_value <= 0 and pct_value <= 0:
                continue
            normalized.setdefault(troop_class, {})[stat] = {
                "flat": flat_value,
                "pct": pct_value,
            }
    return normalized


def _normalize_snapshot_troop_device_bonuses(snapshot: dict[str, Any]) -> dict[str, dict[str, dict[str, int | float]]]:
    return _normalize_snapshot_troop_device_bonus_mapping(
        snapshot.get("troop_device_bonuses"),
        field_name="troop_device_bonuses",
    )


def _normalize_snapshot_troop_device_bonus_sources(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    if "troop_device_bonus_sources" not in snapshot:
        return []
    raw_sources = snapshot.get("troop_device_bonus_sources")
    if not isinstance(raw_sources, list):
        raise _invalid_guest_snapshot("troop_device_bonus_sources")

    normalized: list[dict[str, Any]] = []
    for raw_source in raw_sources:
        if not isinstance(raw_source, Mapping):
            raise _invalid_guest_snapshot("troop_device_bonus_sources")
        if any(key not in {"template_key", "template_name", "bonuses"} for key in raw_source):
            raise _invalid_guest_snapshot("troop_device_bonus_sources")
        template_key = raw_source.get("template_key")
        template_name = raw_source.get("template_name")
        if not isinstance(template_key, str) or not template_key.strip():
            raise _invalid_guest_snapshot("troop_device_bonus_sources")
        if not isinstance(template_name, str) or not template_name.strip():
            raise _invalid_guest_snapshot("troop_device_bonus_sources")
        bonuses = _normalize_snapshot_troop_device_bonus_mapping(
            raw_source.get("bonuses"),
            field_name="troop_device_bonus_sources",
        )
        if not bonuses:
            raise _invalid_guest_snapshot("troop_device_bonus_sources")
        normalized.append(
            {
                "template_key": template_key.strip(),
                "template_name": template_name.strip(),
                "bonuses": bonuses,
            }
        )
    return normalized


def _normalize_serialized_skill_keys(raw_skill_keys: Any, *, field_name: str) -> list[str]:
    if raw_skill_keys is None:
        return []
    if isinstance(raw_skill_keys, (str, bytes)) or not isinstance(raw_skill_keys, Iterable):
        raise AssertionError(f"invalid battle guest {field_name}: {raw_skill_keys!r}")
    normalized: list[str] = []
    for key in raw_skill_keys:
        if not isinstance(key, str) or not key.strip():
            raise AssertionError(f"invalid battle guest {field_name} entry: {key!r}")
        normalized.append(key.strip())
    return normalized


def _resolve_live_snapshot_identity(guest: Any, *, field_name: str) -> int:
    raw = getattr(guest, field_name, None)
    if raw is None or isinstance(raw, bool):
        raise AssertionError(f"invalid battle guest {field_name}: {raw!r}")
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise AssertionError(f"invalid battle guest {field_name}: {raw!r}") from exc
    if value <= 0:
        raise AssertionError(f"invalid battle guest {field_name}: {raw!r}")
    return value


def _resolve_live_snapshot_template_key(guest: Any) -> str:
    raw = getattr(getattr(guest, "template", None), "key", None)
    if not isinstance(raw, str) or not raw.strip():
        raise AssertionError(f"invalid battle guest template.key: {raw!r}")
    return raw.strip()


def _resolve_live_snapshot_text_field(guest: Any, *, field_name: str) -> str:
    raw = getattr(guest, field_name, None)
    if not isinstance(raw, str) or not raw.strip():
        raise AssertionError(f"invalid battle guest {field_name}: {raw!r}")
    return raw.strip()


def _resolve_live_snapshot_stat_int(guest: Any, *, field_name: str, minimum: int = 0) -> int:
    raw = getattr(guest, field_name, None)
    if raw is None or isinstance(raw, bool):
        raise AssertionError(f"invalid battle guest {field_name}: {raw!r}")
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise AssertionError(f"invalid battle guest {field_name}: {raw!r}") from exc
    if value < minimum:
        raise AssertionError(f"invalid battle guest {field_name}: {raw!r}")
    return value


def _resolve_live_computed_stat_int(raw: Any, *, field_name: str, minimum: int = 0) -> int:
    if raw is None or isinstance(raw, bool):
        raise AssertionError(f"invalid battle guest {field_name}: {raw!r}")
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise AssertionError(f"invalid battle guest {field_name}: {raw!r}") from exc
    if value < minimum:
        raise AssertionError(f"invalid battle guest {field_name}: {raw!r}")
    return value


class BattleGuestSnapshotProxy:
    """门客战斗快照，只保留 battle 构建链路需要的显式字段。"""

    def __init__(self, snapshot: dict[str, Any], *, include_guest_identity: bool = False):
        now = timezone.now()
        self.snapshot_version = _resolve_snapshot_version(snapshot)
        guest_id = (
            _resolve_snapshot_identity_int(snapshot.get("guest_id"), field_name="guest_id", required=True)
            if include_guest_identity
            else None
        )
        guest_manor_id = (
            _resolve_snapshot_identity_int(snapshot.get("manor_id"), field_name="manor_id", required=False)
            if include_guest_identity
            else None
        )
        self.pk = guest_id
        self.id = guest_id
        self.manor_id = guest_manor_id
        self.is_battle_snapshot_proxy = True
        self.template = SimpleNamespace(
            key=_resolve_snapshot_template_key(snapshot),
            initial_skills=_EmptySkillSet(),
        )
        penalty = snapshot.get("low_loyalty_penalty", False)
        if not isinstance(penalty, bool):
            raise _invalid_guest_snapshot("low_loyalty_penalty")
        self.low_loyalty_penalty = penalty
        if penalty:
            self.archetype = _resolve_snapshot_text_field(snapshot.get("archetype"), field_name="archetype")
        self._display_name = _resolve_snapshot_text_field(snapshot.get("display_name"), field_name="display_name")
        self._rarity = _resolve_snapshot_text_field(snapshot.get("rarity"), field_name="rarity")
        self.level = _resolve_snapshot_stat_int(snapshot.get("level"), field_name="level", minimum=1)
        self.force = _resolve_snapshot_stat_int(snapshot.get("force"), field_name="force", minimum=0)
        self.intellect = _resolve_snapshot_stat_int(snapshot.get("intellect"), field_name="intellect", minimum=0)
        self.defense_stat = _resolve_snapshot_stat_int(
            snapshot.get("defense_stat"), field_name="defense_stat", minimum=0
        )
        self.agility = _resolve_snapshot_stat_int(snapshot.get("agility"), field_name="agility", minimum=0)
        self.luck = _resolve_snapshot_stat_int(snapshot.get("luck"), field_name="luck", minimum=0)
        self.current_hp = _resolve_snapshot_stat_int(snapshot.get("current_hp"), field_name="current_hp", minimum=1)
        self.status = _resolve_snapshot_text_field(snapshot.get("status"), field_name="status")
        self.last_hp_recovery_at = now
        self.created_at = now
        self.attack = _resolve_snapshot_stat_int(snapshot.get("attack"), field_name="attack", minimum=1)
        self.defense = _resolve_snapshot_stat_int(snapshot.get("defense"), field_name="defense", minimum=1)
        self.max_hp = _resolve_snapshot_stat_int(snapshot.get("max_hp"), field_name="max_hp", minimum=1)
        self.troop_capacity = _resolve_snapshot_stat_int(
            snapshot.get("troop_capacity"), field_name="troop_capacity", minimum=0
        )
        self.troop_device_bonuses = _normalize_snapshot_troop_device_bonuses(snapshot)
        self.has_troop_device_bonus_sources = "troop_device_bonus_sources" in snapshot
        if self.snapshot_version >= CURRENT_BATTLE_GUEST_SNAPSHOT_VERSION and not self.has_troop_device_bonus_sources:
            raise _invalid_guest_snapshot("troop_device_bonus_sources")
        self.troop_device_bonus_sources = _normalize_snapshot_troop_device_bonus_sources(snapshot)
        if self.has_troop_device_bonus_sources and (
            build_troop_device_bonuses_from_sources(self.troop_device_bonus_sources) != self.troop_device_bonuses
        ):
            raise _invalid_guest_snapshot("troop_device_bonus_sources")
        self.manor = None
        self._override_skills = _normalize_snapshot_skill_keys(snapshot)
        self._set_combat_effects = _normalize_snapshot_set_combat_effects(snapshot)
        raw_avatar_url = snapshot.get("avatar_url")
        if raw_avatar_url is None:
            self.avatar_url = ""
        elif not isinstance(raw_avatar_url, str) or not raw_avatar_url.strip():
            raise _invalid_guest_snapshot("avatar_url")
        else:
            self.avatar_url = raw_avatar_url.strip()
        self.avatar_override_key = SUPER_GUEST_DISGUISE_AVATAR_KEY if self.avatar_url else ""

    @property
    def display_name(self) -> str:
        return self._display_name

    @property
    def rarity(self) -> str:
        return self._rarity


def _serialize_guest_skill_keys(guest: Any) -> list[str]:
    prefetched = getattr(guest, "_prefetched_objects_cache", None) or {}
    if "skills" in prefetched:
        return _normalize_serialized_skill_keys(
            [skill.key for skill in guest.skills.all()],
            field_name="skill_keys",
        )
    skills = getattr(guest, "skills", None)
    values_list = getattr(skills, "values_list", None)
    if callable(values_list):
        return _normalize_serialized_skill_keys(values_list("key", flat=True), field_name="skill_keys")
    return _normalize_serialized_skill_keys(getattr(guest, "_override_skills", None), field_name="override skill_keys")


def build_guest_battle_snapshot(
    guest: Any,
    *,
    include_identity: bool = True,
    troop_device_bonuses: Mapping[str, Any] | None = None,
    troop_device_bonus_sources: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    stats = resolve_guest_combat_stats(guest)
    attack = _resolve_live_computed_stat_int(stats.attack, field_name="attack", minimum=1)
    defense = _resolve_live_computed_stat_int(stats.defense, field_name="defense", minimum=1)
    max_hp = _resolve_live_computed_stat_int(stats.max_hp, field_name="max_hp", minimum=1)
    troop_capacity_raw = compute_guest_troop_capacity(guest) if isinstance(guest, Guest) else stats.troop_capacity
    troop_capacity = _resolve_live_computed_stat_int(troop_capacity_raw, field_name="troop_capacity", minimum=0)
    current_hp = _resolve_live_snapshot_stat_int(guest, field_name="current_hp", minimum=1)
    current_hp = min(max_hp, current_hp)
    if troop_device_bonus_sources is None:
        troop_device_bonus_sources = build_troop_device_bonus_sources_by_guest([guest])[0]
    if troop_device_bonuses is None:
        troop_device_bonuses = build_troop_device_bonuses_from_sources(troop_device_bonus_sources)
    payload: dict[str, Any] = {
        "snapshot_version": CURRENT_BATTLE_GUEST_SNAPSHOT_VERSION,
        "display_name": _resolve_live_snapshot_text_field(guest, field_name="display_name"),
        "rarity": _resolve_live_snapshot_text_field(guest, field_name="rarity"),
        "status": _resolve_live_snapshot_text_field(guest, field_name="status"),
        "template_key": _resolve_live_snapshot_template_key(guest),
        "level": _resolve_live_snapshot_stat_int(guest, field_name="level", minimum=1),
        "force": _resolve_live_snapshot_stat_int(guest, field_name="force", minimum=0),
        "intellect": _resolve_live_snapshot_stat_int(guest, field_name="intellect", minimum=0),
        "defense_stat": _resolve_live_snapshot_stat_int(guest, field_name="defense_stat", minimum=0),
        "agility": _resolve_live_snapshot_stat_int(guest, field_name="agility", minimum=0),
        "luck": _resolve_live_snapshot_stat_int(guest, field_name="luck", minimum=0),
        "attack": attack,
        "defense": defense,
        "max_hp": max_hp,
        "current_hp": current_hp,
        "troop_capacity": troop_capacity,
        "troop_device_bonuses": dict(troop_device_bonuses),
        "troop_device_bonus_sources": list(troop_device_bonus_sources),
        "skill_keys": _serialize_guest_skill_keys(guest),
    }
    payload["set_combat_effects"] = resolve_guest_set_combat_effects(guest)
    archetype = getattr(guest, "archetype", "")
    if isinstance(archetype, str) and archetype.strip():
        payload["archetype"] = archetype.strip()
    if has_custom_guest_low_loyalty_penalty(guest):
        payload["low_loyalty_penalty"] = True
    if has_guest_avatar_override(guest):
        avatar_url = resolve_guest_avatar_url(guest)
    elif not isinstance(guest, Guest):
        raw_avatar_url = getattr(guest, "avatar_url", "")
        avatar_url = raw_avatar_url.strip() if isinstance(raw_avatar_url, str) else ""
    else:
        avatar_url = ""
    if avatar_url:
        payload["avatar_url"] = avatar_url
    if include_identity:
        payload["guest_id"] = _resolve_live_snapshot_identity(guest, field_name="id")
        payload["manor_id"] = _resolve_live_snapshot_identity(guest, field_name="manor_id")
    return payload


def build_guest_battle_snapshots(
    guests: Iterable[Guest],
    *,
    include_identity: bool = True,
) -> list[dict[str, Any]]:
    guest_list = list(guests)
    device_sources_by_guest = build_troop_device_bonus_sources_by_guest(guest_list)
    device_bonuses_by_guest = [build_troop_device_bonuses_from_sources(sources) for sources in device_sources_by_guest]
    return [
        build_guest_battle_snapshot(
            guest,
            include_identity=include_identity,
            troop_device_bonuses=device_bonuses_by_guest[index],
            troop_device_bonus_sources=device_sources_by_guest[index],
        )
        for index, guest in enumerate(guest_list)
    ]


def build_guest_snapshot_proxies(
    snapshots: Any,
    *,
    include_guest_identity: bool = False,
) -> list[BattleGuestSnapshotProxy]:
    if not isinstance(snapshots, list):
        raise _invalid_guest_snapshot("guest_snapshots")
    proxies: list[BattleGuestSnapshotProxy] = []
    for snapshot in snapshots:
        if not isinstance(snapshot, dict) or not snapshot:
            raise _invalid_guest_snapshot("guest_snapshots")
        payload = dict(snapshot)
        proxies.append(BattleGuestSnapshotProxy(payload, include_guest_identity=include_guest_identity))
    return proxies


def build_full_hp_guest_snapshot_proxies(
    guests: Iterable[Any],
    *,
    include_guest_identity: bool = True,
) -> list[BattleGuestSnapshotProxy]:
    """构建满血只读门客战斗快照，确保零兵损/零伤势玩法不扣减门客真实血量。"""

    snapshots = build_guest_battle_snapshots(guests, include_identity=include_guest_identity)
    for snapshot in snapshots:
        snapshot["current_hp"] = int(snapshot["max_hp"])
        snapshot["status"] = "idle"
    return build_guest_snapshot_proxies(snapshots, include_guest_identity=include_guest_identity)


def validate_battle_troop_loadout(raw: Any) -> dict[str, int]:
    """Validate a persisted troop loadout without silently discarding corrupt entries."""

    if not isinstance(raw, dict):
        raise _invalid_troop_loadout()

    normalized: dict[str, int] = {}
    for raw_key, raw_value in raw.items():
        if not isinstance(raw_key, str) or not raw_key.strip():
            raise _invalid_troop_loadout()
        key = raw_key.strip()
        if key in normalized:
            raise _invalid_troop_loadout()
        if raw_value is None or isinstance(raw_value, bool):
            raise _invalid_troop_loadout()
        try:
            value = int(raw_value)
        except (TypeError, ValueError) as exc:
            raise _invalid_troop_loadout() from exc
        if value <= 0:
            raise _invalid_troop_loadout()
        normalized[key] = value
    return normalized
