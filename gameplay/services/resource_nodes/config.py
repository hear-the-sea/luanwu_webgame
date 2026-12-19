"""大地图野外资源点 YAML 配置加载与校验。"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping

import yaml
from django.conf import settings

from common.constants.resources import ResourceType

DEFAULT_CONFIG_PATH = Path(settings.BASE_DIR) / "data" / "map_resource_nodes.yaml"
VALID_RESOURCE_KEYS = frozenset(ResourceType.values)
VALID_TIERS = (1, 2, 3, 4, 5, 6, 7, 8)


@dataclass(frozen=True, slots=True)
class ResourceNodeRules:
    base_travel_time_seconds: int
    pool_base_hours: float
    max_hold_seconds: int
    node_lifetime_seconds: int
    max_concurrent_active: int
    action_points_cost: int
    daily_full_rate_seconds: int
    daily_overflow_efficiency: float
    capture_protection_seconds: int
    capture_recall_lock_seconds: int
    early_recall_keep_ratio: float
    robbery_ratio: float
    daily_robbery_limit: int
    protected_max_open_tier: int
    rate_precision: int


@dataclass(frozen=True, slots=True)
class GatheringMultiplierConfig:
    base: float
    per_guest: float
    max_guest_bonus: float
    per_100_troops: float
    max_troop_bonus: float
    max_multiplier: float


@dataclass(frozen=True, slots=True)
class TierLimitSpec:
    min_count: int
    max_count: int
    min_when_total_gte: int = 0


@dataclass(frozen=True, slots=True)
class SpawningConfig:
    active_days: int
    min_effective_humans: int
    ratio: float
    offset: float
    min_total: int
    max_total: int
    tier_weights: Mapping[int, float]
    tier_limits: Mapping[int, TierLimitSpec]


@dataclass(frozen=True, slots=True)
class HermitConfig:
    max_active_global: int
    global_cooldown_seconds: int
    pity_boost_after_seconds: int
    pity_boost_multiplier: float
    personal_cooldown_days: int
    mail_expire_days: int
    tick_interval_seconds: int
    max_ticks_per_node: int
    fallback_gift: Mapping[str, Mapping[str, int]]
    pools: Mapping[str, tuple[str, ...]]
    spawn_chance_by_tier: Mapping[int, float]
    tick_chance_by_tier: Mapping[int, float]
    deplete_chance_by_tier: Mapping[int, float]
    pool_weights_by_tier: Mapping[int, Mapping[str, int]]


@dataclass(frozen=True, slots=True)
class GarrisonSpec:
    tier: int
    label: str
    first_clear_silver: int
    enemy_guests: tuple[dict[str, Any], ...]
    enemy_troops: Mapping[str, int]
    enemy_technology: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class ItemPoolRateSpec:
    key: str
    label: str
    rate_per_hour: float
    items: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ResourceNodeTemplateSpec:
    key: str
    name: str
    tier: int
    node_kind: str
    weight: int
    description: str
    hourly_resources: Mapping[str, float]
    hourly_items: Mapping[str, float]
    hourly_item_pools: tuple[ItemPoolRateSpec, ...]

    def to_base_hourly_yield_payload(self) -> dict[str, Any]:
        return {
            "resources": {k: float(v) for k, v in self.hourly_resources.items() if float(v) > 0},
            "items": {k: float(v) for k, v in self.hourly_items.items() if float(v) > 0},
            "item_pools": [
                {
                    "key": pool.key,
                    "label": pool.label,
                    "rate_per_hour": float(pool.rate_per_hour),
                    "items": list(pool.items),
                }
                for pool in self.hourly_item_pools
                if pool.rate_per_hour > 0 and pool.items
            ],
        }


@dataclass(frozen=True, slots=True)
class ResourceNodeConfig:
    rules: ResourceNodeRules
    gathering_multiplier: GatheringMultiplierConfig
    spawning: SpawningConfig
    hermit: HermitConfig
    garrisons: Mapping[int, GarrisonSpec]
    templates: tuple[ResourceNodeTemplateSpec, ...]
    templates_by_key: Mapping[str, ResourceNodeTemplateSpec]
    templates_by_tier: Mapping[int, tuple[ResourceNodeTemplateSpec, ...]]


def _parse_int_tier_map(raw: Mapping[Any, Any], value_fn) -> dict[int, Any]:
    result: dict[int, Any] = {}
    for raw_tier, raw_val in raw.items():
        tier = int(raw_tier)
        if tier not in VALID_TIERS:
            raise ValueError(f"Unsupported resource node tier: {tier}")
        result[tier] = value_fn(raw_val)
    return result


def load_resource_node_config(path: Path | None = None) -> ResourceNodeConfig:
    config_path = path or DEFAULT_CONFIG_PATH
    with config_path.open("r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}

    raw_rules = raw.get("rules") or {}
    rules = ResourceNodeRules(
        base_travel_time_seconds=max(60, int(raw_rules.get("base_travel_time_seconds", 1800))),
        pool_base_hours=max(0.5, float(raw_rules.get("pool_base_hours", 9.0))),
        max_hold_seconds=max(60, int(raw_rules.get("max_hold_seconds", 43200))),
        node_lifetime_seconds=max(300, int(raw_rules.get("node_lifetime_seconds", 86400))),
        max_concurrent_active=max(1, int(raw_rules.get("max_concurrent_active", 1))),
        action_points_cost=max(1, int(raw_rules.get("action_points_cost", 10))),
        daily_full_rate_seconds=max(60, int(raw_rules.get("daily_full_rate_seconds", 43200))),
        daily_overflow_efficiency=max(0.0, min(1.0, float(raw_rules.get("daily_overflow_efficiency", 0.30)))),
        capture_protection_seconds=max(0, int(raw_rules.get("capture_protection_seconds", 900))),
        capture_recall_lock_seconds=max(0, int(raw_rules.get("capture_recall_lock_seconds", 0))),
        early_recall_keep_ratio=max(0.0, min(1.0, float(raw_rules.get("early_recall_keep_ratio", 0.80)))),
        robbery_ratio=max(0.0, min(1.0, float(raw_rules.get("robbery_ratio", 0.70)))),
        daily_robbery_limit=max(0, int(raw_rules.get("daily_robbery_limit", 3))),
        protected_max_open_tier=max(0, int(raw_rules.get("protected_max_open_tier", 2))),
        rate_precision=max(100, int(raw_rules.get("rate_precision", 10000))),
    )

    raw_mult = raw.get("gathering_multiplier") or {}
    gathering_multiplier = GatheringMultiplierConfig(
        base=float(raw_mult.get("base", 0.60)),
        per_guest=float(raw_mult.get("per_guest", 0.045)),
        max_guest_bonus=float(raw_mult.get("max_guest_bonus", 0.90)),
        per_100_troops=float(raw_mult.get("per_100_troops", 0.025)),
        max_troop_bonus=float(raw_mult.get("max_troop_bonus", 1.00)),
        max_multiplier=float(raw_mult.get("max_multiplier", 2.50)),
    )

    raw_spawn = raw.get("spawning") or {}
    tier_weights = _parse_int_tier_map(raw_spawn.get("tier_weights") or {}, float)
    tier_limits = _parse_int_tier_map(
        raw_spawn.get("tier_limits") or {},
        lambda item: TierLimitSpec(
            min_count=int(item.get("min", 0)),
            max_count=int(item.get("max", 30)),
            min_when_total_gte=int(item.get("min_when_total_gte", 0)),
        ),
    )
    spawning = SpawningConfig(
        active_days=max(1, int(raw_spawn.get("active_days", 7))),
        min_effective_humans=max(1, int(raw_spawn.get("min_effective_humans", 5))),
        ratio=float(raw_spawn.get("ratio", 0.35)),
        offset=float(raw_spawn.get("offset", 2)),
        min_total=max(1, int(raw_spawn.get("min_total", 4))),
        max_total=max(1, int(raw_spawn.get("max_total", 30))),
        tier_weights=tier_weights,
        tier_limits=tier_limits,
    )

    raw_hermit = raw.get("hermit") or {}
    raw_fallback = raw_hermit.get("fallback_gift") or {}
    fallback_gift = {
        "resources": {str(k): int(v) for k, v in (raw_fallback.get("resources") or {}).items() if int(v) > 0},
        "items": {str(k): int(v) for k, v in (raw_fallback.get("items") or {}).items() if int(v) > 0},
    }
    pools = {
        str(pool_name): tuple(str(key).strip() for key in (keys or []) if str(key).strip())
        for pool_name, keys in (raw_hermit.get("pools") or {}).items()
    }
    pool_weights_by_tier = _parse_int_tier_map(
        raw_hermit.get("pool_weights_by_tier") or {},
        lambda mapping: {str(k): max(0, int(v)) for k, v in (mapping or {}).items()},
    )
    hermit = HermitConfig(
        max_active_global=max(1, int(raw_hermit.get("max_active_global", 1))),
        global_cooldown_seconds=max(0, int(raw_hermit.get("global_cooldown_seconds", 172800))),
        pity_boost_after_seconds=max(0, int(raw_hermit.get("pity_boost_after_seconds", 259200))),
        pity_boost_multiplier=max(1.0, float(raw_hermit.get("pity_boost_multiplier", 1.5))),
        personal_cooldown_days=max(0, int(raw_hermit.get("personal_cooldown_days", 21))),
        mail_expire_days=max(1, int(raw_hermit.get("mail_expire_days", 7))),
        tick_interval_seconds=max(60, int(raw_hermit.get("tick_interval_seconds", 600))),
        max_ticks_per_node=max(0, int(raw_hermit.get("max_ticks_per_node", 36))),
        fallback_gift=fallback_gift,
        pools=pools,
        spawn_chance_by_tier=_parse_int_tier_map(raw_hermit.get("spawn_chance_by_tier") or {}, float),
        tick_chance_by_tier=_parse_int_tier_map(raw_hermit.get("tick_chance_by_tier") or {}, float),
        deplete_chance_by_tier=_parse_int_tier_map(
            raw_hermit.get("deplete_chance_by_tier") or raw_hermit.get("encounter_chance_by_tier") or {},
            float,
        ),
        pool_weights_by_tier=pool_weights_by_tier,
    )

    garrisons: dict[int, GarrisonSpec] = {}
    for raw_tier, entry in (raw.get("garrisons") or {}).items():
        tier = int(raw_tier)
        if tier not in VALID_TIERS:
            raise ValueError(f"Unsupported garrison tier: {tier}")
        guests_list: list[dict[str, Any]] = []
        for g_entry in entry.get("enemy_guests") or []:
            if isinstance(g_entry, str):
                guests_list.append({"key": g_entry})
            elif isinstance(g_entry, dict) and g_entry.get("key"):
                guests_list.append(dict(g_entry))
        garrisons[tier] = GarrisonSpec(
            tier=tier,
            label=str(entry.get("label") or f"{tier}级驻军"),
            first_clear_silver=max(0, int(entry.get("first_clear_silver", 0))),
            enemy_guests=tuple(guests_list),
            enemy_troops={str(k): int(v) for k, v in (entry.get("enemy_troops") or {}).items() if int(v) > 0},
            enemy_technology=dict(entry.get("enemy_technology") or {}),
        )

    templates_list: list[ResourceNodeTemplateSpec] = []
    by_key: dict[str, ResourceNodeTemplateSpec] = {}
    by_tier_mut: dict[int, list[ResourceNodeTemplateSpec]] = {t: [] for t in VALID_TIERS}
    for entry in raw.get("templates") or []:
        key = str(entry["key"]).strip()
        tier = int(entry["tier"])
        if tier not in VALID_TIERS:
            raise ValueError(f"Unsupported template tier {tier} for {key}")
        if key in by_key:
            raise ValueError(f"Duplicate resource node template key: {key}")
        hourly_resources: dict[str, float] = {}
        for res_key, res_rate in (entry.get("hourly_resources") or {}).items():
            if res_key not in VALID_RESOURCE_KEYS:
                raise ValueError(f"Invalid resource key {res_key!r} in template {key}")
            if float(res_rate) > 0:
                hourly_resources[str(res_key)] = float(res_rate)
        hourly_items = {
            str(item_key): float(item_rate)
            for item_key, item_rate in (entry.get("hourly_items") or {}).items()
            if float(item_rate) > 0
        }
        pool_specs = tuple(
            ItemPoolRateSpec(
                key=str(pool_entry["key"]),
                label=str(pool_entry.get("label") or pool_entry["key"]),
                rate_per_hour=float(pool_entry.get("rate_per_hour", 0)),
                items=tuple(str(ik) for ik in (pool_entry.get("items") or []) if str(ik).strip()),
            )
            for pool_entry in (entry.get("hourly_item_pools") or [])
        )
        spec = ResourceNodeTemplateSpec(
            key=key,
            name=str(entry["name"]).strip(),
            tier=tier,
            node_kind=str(entry.get("node_kind") or "mixed"),
            weight=max(1, int(entry.get("weight", 10))),
            description=str(entry.get("description") or "").strip(),
            hourly_resources=hourly_resources,
            hourly_items=hourly_items,
            hourly_item_pools=pool_specs,
        )
        templates_list.append(spec)
        by_key[key] = spec
        by_tier_mut[tier].append(spec)

    for tier in VALID_TIERS:
        if tier not in garrisons:
            raise ValueError(f"Missing garrison spec for tier {tier}")
        if not by_tier_mut[tier]:
            raise ValueError(f"Missing resource node templates for tier {tier}")

    return ResourceNodeConfig(
        rules=rules,
        gathering_multiplier=gathering_multiplier,
        spawning=spawning,
        hermit=hermit,
        garrisons=garrisons,
        templates=tuple(templates_list),
        templates_by_key=by_key,
        templates_by_tier={t: tuple(specs) for t, specs in by_tier_mut.items()},
    )


@lru_cache(maxsize=2)
def get_resource_node_config() -> ResourceNodeConfig:
    return load_resource_node_config()


def clear_resource_node_config_cache() -> None:
    get_resource_node_config.cache_clear()
