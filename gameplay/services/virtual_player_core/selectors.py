from __future__ import annotations

from datetime import timedelta
from typing import Any

from django.conf import settings
from django.db.models import Exists, OuterRef, Q

from common.constants.virtual_players import VIRTUAL_PLAYER_MANAGED_STOCK_EFFECT_TYPES
from gameplay.constants import VIRTUAL_PLAYER_REGION_KEYS
from gameplay.models import BotExternalStrengthReconciliation, BotProfile, ItemTemplate, Manor
from gameplay.services.technology_catalog import build_technology_index
from gameplay.services.virtual_player_core.config import load_virtual_player_config
from gameplay.services.virtual_player_state_policy import VIRTUAL_PROFILE_MAINTAINED_STATES

ALL_TEMPLATE_SENTINEL = "__all__"
ALL_TRADEABLE_TEMPLATE_SENTINEL = "__all_tradeable__"


def virtual_guest_owner_expression() -> Exists:
    """Correlate a Guest query to virtual ownership without extra read queries."""
    return Exists(BotProfile.objects.filter(manor_id=OuterRef("manor_id")))


def auto_training_excluded_virtual_guest_expression() -> Exists:
    """识别不应启动自动修炼的虚拟玩家门客（排位宿敌与休眠/失效档案）。"""
    return Exists(
        BotProfile.objects.filter(manor_id=OuterRef("manor_id")).filter(
            Q(is_ladder_dedicated=True) | ~Q(state__in=VIRTUAL_PROFILE_MAINTAINED_STATES)
        )
    )


def configured_keys(config: dict[str, Any], field: str) -> list[str]:
    projection = config.get("projection") or {}
    raw = projection.get(field) or []
    if isinstance(raw, str):
        return [raw] if raw else []
    return [str(item) for item in raw if item]


def configured_model_keys(
    config: dict[str, Any],
    field: str,
    model,
) -> list[str]:
    keys = configured_keys(config, field)
    if ALL_TEMPLATE_SENTINEL not in keys:
        return keys
    queryset = model.objects.all()
    return list(queryset.order_by("key").values_list("key", flat=True))


def configured_item_keys(config: dict[str, Any], field: str) -> list[str]:
    keys = configured_keys(config, field)
    if ALL_TEMPLATE_SENTINEL not in keys and ALL_TRADEABLE_TEMPLATE_SENTINEL not in keys:
        return keys
    return list(ItemTemplate.objects.filter(tradeable=True).order_by("key").values_list("key", flat=True))


def configured_technology_keys(config: dict[str, Any]) -> list[str]:
    keys = configured_keys(config, "technology_keys")
    if ALL_TEMPLATE_SENTINEL not in keys:
        return keys
    return sorted(build_technology_index().keys())


def regions() -> list[str]:
    return list(VIRTUAL_PLAYER_REGION_KEYS)


def prestige_bands(config: dict[str, Any]) -> dict[str, tuple[int, int | None]]:
    bands: dict[str, tuple[int, int | None]] = {}
    for key, raw_range in (config.get("prestige_bands") or {}).items():
        if not isinstance(raw_range, (list, tuple)) or len(raw_range) != 2:
            continue
        low = max(0, int(raw_range[0] or 0))
        high = None if raw_range[1] is None else max(low, int(raw_range[1]))
        bands[str(key)] = (low, high)
    return bands


def band_filter_kwargs(low: int, high: int | None, *, prefix: str = "") -> dict[str, Any]:
    kwargs: dict[str, Any] = {f"{prefix}prestige__gte": low}
    if high is not None:
        kwargs[f"{prefix}prestige__lt"] = high
    return kwargs


def prestige_band_for_value(prestige: int, config: dict[str, Any]) -> str | None:
    for band_name, (low, high) in prestige_bands(config).items():
        if int(prestige) >= low and (high is None or int(prestige) < high):
            return band_name
    return None


def profile_target_prestige_band(profile: BotProfile) -> str:
    return str(profile.target_prestige_band or profile.prestige_band)


def target_band_filter(prestige_band: str) -> Q:
    return Q(target_prestige_band=str(prestige_band)) | Q(
        target_prestige_band="",
        prestige_band=str(prestige_band),
    )


def population_cell_membership_filter(
    prestige_band: str,
    *,
    config: dict[str, Any],
    target_based: bool,
) -> Q:
    if target_based:
        return target_band_filter(prestige_band)
    low, high = prestige_bands(config)[prestige_band]
    return Q(**band_filter_kwargs(low, high, prefix="manor__"))


def active_real_player_count(now) -> int:
    config = load_virtual_player_config()
    active_days = max(1, int((config.get("population") or {}).get("active_window_days") or 7))
    active_after = now - timedelta(days=active_days)
    return Manor.objects.filter(
        bot_profile__isnull=True,
        user__is_staff=False,
        user__is_superuser=False,
        last_active_at__gte=active_after,
    ).count()


def maintained_bot_queryset():
    return BotProfile.objects.filter(state__in=VIRTUAL_PROFILE_MAINTAINED_STATES, is_ladder_dedicated=False)


def maintained_bot_count() -> int:
    return maintained_bot_queryset().count()


def without_unresolved_external_reconciliations(queryset):
    """Keep this read path side-effect free while excluding unsafe Bot profiles."""
    unresolved = BotExternalStrengthReconciliation.objects.filter(profile_id=OuterRef("pk")).exclude(
        status=BotExternalStrengthReconciliation.Status.APPLIED
    )
    return queryset.alias(_has_unresolved_external_reconciliation=Exists(unresolved)).filter(
        _has_unresolved_external_reconciliation=False
    )


def unresolved_external_reconciliation_profile_ids(
    profile_ids: list[int] | tuple[int, ...] | set[int],
) -> set[int]:
    normalized_ids = {int(profile_id) for profile_id in profile_ids}
    if not normalized_ids:
        return set()
    return set(
        BotExternalStrengthReconciliation.objects.filter(profile_id__in=normalized_ids)
        .exclude(status=BotExternalStrengthReconciliation.Status.APPLIED)
        .values_list("profile_id", flat=True)
        .distinct()
    )


def configured_population_value(
    population: dict[str, Any],
    field: str,
    *,
    legacy_field: str,
    default: int,
) -> int:
    runtime = getattr(settings, "VIRTUAL_PLAYER_CONFIG", None) or {}
    runtime_population = runtime.get("population") if isinstance(runtime, dict) else None
    if isinstance(runtime_population, dict):
        if field in runtime_population:
            return int(runtime_population[field] or 0)
        if legacy_field in runtime_population:
            return int(runtime_population[legacy_field] or 0)
    return int(population.get(field, population.get(legacy_field, default)) or 0)


def uses_regional_population_planning() -> bool:
    runtime = getattr(settings, "VIRTUAL_PLAYER_CONFIG", None) or {}
    runtime_population = runtime.get("population") if isinstance(runtime, dict) else None
    if not isinstance(runtime_population, dict) or not runtime_population:
        return True
    regional_fields = {
        "region_floor",
        "region_active_multiplier",
        "global_floor",
        "global_active_multiplier",
    }
    if regional_fields.intersection(runtime_population):
        return True
    legacy_planning_fields = {
        "active_player_multiplier",
        "cell_floor",
        "cell_active_multiplier",
        "min_per_region",
    }
    return not bool(legacy_planning_fields.intersection(runtime_population))


def population_config_int(population: dict[str, Any], field: str, default: int) -> int:
    value = population.get(field, default)
    return int(default if value is None else value)


def is_bot_manor(manor: Manor) -> bool:
    return hasattr(manor, "bot_profile")


def is_bot_manor_id(manor_id: int | None) -> bool:
    if not manor_id:
        return False
    return BotProfile.objects.filter(manor_id=int(manor_id)).exists()


def count_dedicated_ladder_bot_profiles() -> int:
    return BotProfile.objects.filter(is_ladder_dedicated=True).count()


def count_dedicated_ladder_bot_profiles_by_tier(*, rookie_quantile_threshold: float = 0.50) -> tuple[int, int]:
    """返回排位专属宿敌的 (常驻新秀数量, 动态中高段宿敌数量)。"""
    base_qs = BotProfile.objects.filter(is_ladder_dedicated=True)
    rookie_count = base_qs.filter(ladder_target_quantile__lt=float(rookie_quantile_threshold)).count()
    high_count = base_qs.filter(ladder_target_quantile__gte=float(rookie_quantile_threshold)).count()
    return int(rookie_count), int(high_count)


_LADDER_ORDINARY_BAND_TIERS: tuple[tuple[tuple[str, ...], float], ...] = (
    # 40% 新手/前期（newbie/junior）：托底游侠段位，确保新玩家在开服中后期仍能稳定匹配到实力相近对手
    (("newbie", "junior"), 0.40),
    # 35% 中坚（middle/senior/veteran）：平滑承接游侠高分至校尉/诸侯
    (("middle", "senior", "veteran"), 0.35),
    # 25% 高阶（elite/legend/mythic）：协同排位专属宿敌支撑中高段位竞争
    (("elite", "legend", "mythic"), 0.25),
)


def list_active_ordinary_bot_manors_for_ladder(
    *,
    exclude_manor_ids: set[int],
    limit: int,
) -> list[tuple[Manor, str]]:
    """按全段位分层配额抽取普通活跃 Bot 入榜，避免全抽顶配号导致新手在游侠段位根本打不过。"""
    if limit <= 0:
        return []
    base_qs = (
        BotProfile.objects.filter(
            is_ladder_dedicated=False,
            state__in=[BotProfile.State.ACTIVE, BotProfile.State.SLOWING],
            arena_virtual_reserve__isnull=True,
        )
        .exclude(manor_id__in=exclude_manor_ids)
        .select_related("manor")
    )
    selected: list[tuple[Manor, str]] = []
    picked_ids: set[int] = set(exclude_manor_ids)

    # 先按三档声望梯度各自抽取配额（新手段与中坚段按声望升序确保低中段平滑衔接，高阶段按降序支撑头部竞争）
    for idx, (bands, ratio) in enumerate(_LADDER_ORDINARY_BAND_TIERS):
        remaining = limit - len(selected)
        if remaining <= 0:
            break
        quota = max(1, int(round(limit * ratio))) if limit >= len(_LADDER_ORDINARY_BAND_TIERS) else remaining
        quota = min(quota, remaining)
        order_fields = ("manor__prestige", "id") if idx <= 1 else ("-manor__prestige", "id")
        tier_rows = list(
            base_qs.filter(current_prestige_band__in=bands)
            .exclude(manor_id__in=picked_ids)
            .order_by(*order_fields)[:quota]
        )
        for profile in tier_rows:
            selected.append((profile.manor, str(profile.archetype)))
            picked_ids.add(int(profile.manor_id))

    # 若某一档位活跃人数不足配额，按声望从低到高优先从其余活跃池补齐，进一步保护低段位生态
    if len(selected) < limit:
        fallback_rows = list(
            base_qs.exclude(manor_id__in=picked_ids).order_by("manor__prestige", "id")[: limit - len(selected)]
        )
        for profile in fallback_rows:
            selected.append((profile.manor, str(profile.archetype)))
            picked_ids.add(int(profile.manor_id))

    return selected


def list_active_ordinary_bot_manor_ids(manor_ids: list[int]) -> set[int]:
    """返回给定庄园集合中仍处于活跃/减速状态且未被演武场储备池独占的普通虚拟玩家庄园 ID。"""
    if not manor_ids:
        return set()
    return {
        int(mid)
        for mid in BotProfile.objects.filter(
            manor_id__in=manor_ids,
            is_ladder_dedicated=False,
            state__in=[BotProfile.State.ACTIVE, BotProfile.State.SLOWING],
            arena_virtual_reserve__isnull=True,
        ).values_list("manor_id", flat=True)
    }


def list_dedicated_ladder_bot_manors(
    *,
    limit: int,
    rookie_limit: int | None = None,
    high_limit: int | None = None,
    rookie_quantile_threshold: float = 0.50,
) -> list[tuple[Manor, str, float]]:
    if rookie_limit is not None or high_limit is not None:
        base_qs = BotProfile.objects.filter(is_ladder_dedicated=True).select_related("manor").order_by("id")
        rows: list[BotProfile] = []
        if rookie_limit is not None and rookie_limit > 0:
            rows.extend(base_qs.filter(ladder_target_quantile__lt=float(rookie_quantile_threshold))[:rookie_limit])
        if high_limit is not None and high_limit > 0:
            rows.extend(base_qs.filter(ladder_target_quantile__gte=float(rookie_quantile_threshold))[:high_limit])
        return [
            (profile.manor, str(profile.archetype), float(profile.ladder_target_quantile or 0.70)) for profile in rows
        ]
    if limit <= 0:
        return []
    profiles = BotProfile.objects.filter(is_ladder_dedicated=True).select_related("manor").order_by("id")[:limit]
    return [
        (profile.manor, str(profile.archetype), float(profile.ladder_target_quantile or 0.70)) for profile in profiles
    ]


def get_ladder_bot_meta_by_manor_ids(manor_ids: list[int]) -> dict[int, tuple[bool, str, float]]:
    if not manor_ids:
        return {}
    rows = BotProfile.objects.filter(manor_id__in=manor_ids).values_list(
        "manor_id",
        "is_ladder_dedicated",
        "archetype",
        "ladder_target_quantile",
    )
    return {
        int(mid): (bool(is_dedicated), str(archetype), float(quantile or 0.70))
        for mid, is_dedicated, archetype, quantile in rows
    }


def list_active_real_manor_ids_for_ladder(
    *,
    min_prestige: int,
    active_after,
    exclude_manor_ids: list[int],
    limit: int,
) -> list[int]:
    if limit <= 0:
        return []
    return [
        int(mid)
        for mid in Manor.objects.filter(
            bot_profile__isnull=True,
            user__is_staff=False,
            user__is_superuser=False,
            prestige__gte=int(min_prestige),
            last_active_at__gte=active_after,
        )
        .exclude(id__in=exclude_manor_ids)
        .order_by("-prestige")
        .values_list("id", flat=True)[:limit]
    ]


def managed_stock_effect_types() -> frozenset[str]:
    return frozenset(VIRTUAL_PLAYER_MANAGED_STOCK_EFFECT_TYPES)


__all__ = [
    "active_real_player_count",
    "auto_training_excluded_virtual_guest_expression",
    "band_filter_kwargs",
    "configured_item_keys",
    "configured_keys",
    "configured_model_keys",
    "configured_population_value",
    "configured_technology_keys",
    "count_dedicated_ladder_bot_profiles",
    "count_dedicated_ladder_bot_profiles_by_tier",
    "get_ladder_bot_meta_by_manor_ids",
    "is_bot_manor",
    "is_bot_manor_id",
    "list_active_ordinary_bot_manors_for_ladder",
    "list_active_real_manor_ids_for_ladder",
    "list_dedicated_ladder_bot_manors",
    "maintained_bot_count",
    "maintained_bot_queryset",
    "managed_stock_effect_types",
    "population_cell_membership_filter",
    "population_config_int",
    "prestige_band_for_value",
    "prestige_bands",
    "profile_target_prestige_band",
    "regions",
    "target_band_filter",
    "uses_regional_population_planning",
    "unresolved_external_reconciliation_profile_ids",
    "without_unresolved_external_reconciliations",
]
