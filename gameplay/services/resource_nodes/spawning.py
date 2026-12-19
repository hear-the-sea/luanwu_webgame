"""按活跃真人玩家数量动态生成与轮换野外资源点（全服最多1处隐士点）。"""

from __future__ import annotations

import logging
import random
from datetime import datetime, timedelta
from typing import Mapping

from django.db import transaction
from django.utils import timezone

from gameplay.constants import REGION_CHOICES, PVPConstants
from gameplay.models import Manor, MapResourceNode, ResourceNodeOccupation, ResourceNodeSpawnState
from gameplay.models.resource_nodes import POOL_PROGRESS_SCALE

from .config import VALID_TIERS, ResourceNodeConfig, ResourceNodeTemplateSpec, SpawningConfig, get_resource_node_config
from .yield_math import build_initial_pool_from_hourly_yield, empty_yield_dict, normalize_yield_dict, yield_has_assets

logger = logging.getLogger(__name__)
ACTIVE_NODE_STATUSES = (MapResourceNode.Status.OPEN, MapResourceNode.Status.OCCUPIED)
ACTIVE_OCCUPATION_PROTECTED_STATUSES = (
    ResourceNodeOccupation.Status.MARCHING,
    ResourceNodeOccupation.Status.OCCUPYING,
)
REGION_KEYS = tuple(key for key, _label in REGION_CHOICES)
# 与 config/settings/celery_conf.py 中 sync-map-resource-nodes 的 crontab(hour=12, minute=0) 保持一致
RESOURCE_NODE_DAILY_REFRESH_HOUR = 12
RESOURCE_NODE_DAILY_REFRESH_MINUTE = 0
_MIN_MANUAL_REFRESH_LIFETIME = timedelta(hours=1)


def _compute_node_expires_at(
    current_time: datetime,
    *,
    refresh_hour: int = RESOURCE_NODE_DAILY_REFRESH_HOUR,
    refresh_minute: int = RESOURCE_NODE_DAILY_REFRESH_MINUTE,
) -> datetime:
    """对齐到下一个业务时区每日 12:00:00（距当前不足 1 小时则顺延至次日，消除跨天秒级漂移与短命点位）。"""
    local_now = timezone.localtime(current_time)
    candidate = local_now.replace(hour=refresh_hour, minute=refresh_minute, second=0, microsecond=0)
    if candidate <= local_now or (candidate - local_now) < _MIN_MANUAL_REFRESH_LIFETIME:
        candidate += timedelta(days=1)
    return candidate


def count_active_human_manors(*, now: datetime | None = None, active_days: int = 7) -> int:
    """统计最近 N 天活跃的真实人类庄园数量（严格排除虚拟玩家 BotProfile）。"""
    current_time = now or timezone.now()
    cutoff = current_time - timedelta(days=max(1, int(active_days)))
    return int(
        Manor.objects.filter(
            bot_profile__isnull=True,
            last_active_at__gte=cutoff,
        ).count()
    )


def compute_target_tier_counts(active_humans: int, spawning_cfg: SpawningConfig) -> dict[int, int]:
    """按强稀缺公式与最大余数法计算 1~8 级各自的目标点位数。"""
    effective_humans = max(int(spawning_cfg.min_effective_humans), int(active_humans))
    raw_total = int(round(effective_humans * spawning_cfg.ratio + spawning_cfg.offset))
    target_total = max(int(spawning_cfg.min_total), min(int(spawning_cfg.max_total), raw_total))

    counts: dict[int, int] = {tier: 0 for tier in VALID_TIERS}
    mins: dict[int, int] = {}
    maxs: dict[int, int] = {}
    for tier in VALID_TIERS:
        limit = spawning_cfg.tier_limits[tier]
        required_min = limit.min_count if target_total >= limit.min_when_total_gte else 0
        mins[tier] = max(0, required_min)
        maxs[tier] = max(mins[tier], limit.max_count)

    # 先按权重 + 最大余数分配，再在上下限内修整总和精确等于 target_total。
    weight_sum = sum(float(spawning_cfg.tier_weights.get(t, 0.0)) for t in VALID_TIERS) or 1.0
    exact = {t: target_total * float(spawning_cfg.tier_weights.get(t, 0.0)) / weight_sum for t in VALID_TIERS}
    for tier in VALID_TIERS:
        counts[tier] = max(mins[tier], min(maxs[tier], int(exact[tier])))

    while sum(counts.values()) < target_total:
        candidates = [t for t in VALID_TIERS if counts[t] < maxs[t]]
        if not candidates:
            break
        candidates.sort(key=lambda t: (exact[t] - counts[t], -t), reverse=True)
        counts[candidates[0]] += 1

    while sum(counts.values()) > target_total:
        candidates = [t for t in VALID_TIERS if counts[t] > mins[t]]
        if not candidates:
            break
        candidates.sort(key=lambda t: (counts[t] - exact[t], t), reverse=True)
        counts[candidates[0]] -= 1

    return counts


def _pick_weighted_template(
    templates: tuple[ResourceNodeTemplateSpec, ...],
    rng: random.Random,
) -> ResourceNodeTemplateSpec:
    weights = [max(1, spec.weight) for spec in templates]
    return rng.choices(list(templates), weights=weights, k=1)[0]


def _pick_free_coordinates(
    occupied_coords: set[tuple[str, int, int]],
    rng: random.Random,
) -> tuple[str, int, int]:
    for _ in range(40):
        region = rng.choice(REGION_KEYS)
        x = rng.randint(PVPConstants.COORDINATE_MIN, PVPConstants.COORDINATE_MAX)
        y = rng.randint(PVPConstants.COORDINATE_MIN, PVPConstants.COORDINATE_MAX)
        if (region, x, y) not in occupied_coords:
            occupied_coords.add((region, x, y))
            return region, x, y
    region = rng.choice(REGION_KEYS)
    x = rng.randint(PVPConstants.COORDINATE_MIN, PVPConstants.COORDINATE_MAX)
    y = rng.randint(PVPConstants.COORDINATE_MIN, PVPConstants.COORDINATE_MAX)
    return region, x, y


def _should_spawn_hermit(
    *,
    tier: int,
    active_hermit_count: int,
    next_hermit_spawn_after: datetime | None,
    now: datetime,
    config: ResourceNodeConfig,
    rng: random.Random,
) -> bool:
    hermit_cfg = config.hermit
    if active_hermit_count >= hermit_cfg.max_active_global:
        return False
    if next_hermit_spawn_after is not None and next_hermit_spawn_after > now:
        return False
    base_chance = float(hermit_cfg.spawn_chance_by_tier.get(tier, 0.0))
    if base_chance <= 0.0:
        return False
    if next_hermit_spawn_after is not None and hermit_cfg.pity_boost_after_seconds > 0:
        overdue_seconds = (now - next_hermit_spawn_after).total_seconds()
        if overdue_seconds >= hermit_cfg.pity_boost_after_seconds:
            base_chance = min(1.0, base_chance * hermit_cfg.pity_boost_multiplier)
    return rng.random() < base_chance


def sync_map_resource_nodes(
    *,
    now: datetime | None = None,
    rng: random.Random | None = None,
    config: ResourceNodeConfig | None = None,
) -> dict[str, int]:
    """按活跃真人玩家数动态同步资源点：淘汰过期无主点并补刷缺失等级点位。"""
    current_time = now or timezone.now()
    resolved_config = config or get_resource_node_config()
    random_gen = rng or random.Random()

    active_humans = count_active_human_manors(now=current_time, active_days=resolved_config.spawning.active_days)
    target_by_tier = compute_target_tier_counts(active_humans, resolved_config.spawning)

    with transaction.atomic():
        state, _ = ResourceNodeSpawnState.objects.select_for_update().get_or_create(singleton_key="default")

        # 1) 淘汰已超 24 小时寿命的无主点（按主键升序加锁，绝不强拆正在占领中的点位）
        expired_rows = list(
            MapResourceNode.objects.select_for_update()
            .filter(
                status=MapResourceNode.Status.OPEN,
                expires_at__lte=current_time,
            )
            .order_by("pk")
            .values_list("pk", "has_hermit", "hermit_resolved")
        )
        expired_ids = [int(pk) for pk, _has_h, _resolved in expired_rows]
        expired_had_hermit = any(bool(has_h) and not bool(resolved) for _pk, has_h, resolved in expired_rows)
        expired_count = (
            MapResourceNode.objects.filter(pk__in=expired_ids).update(
                status=MapResourceNode.Status.EXPIRED,
                dropped_loot=empty_yield_dict(),
            )
            if expired_ids
            else 0
        )
        if expired_had_hermit:
            state.next_hermit_spawn_after = current_time + timedelta(
                seconds=resolved_config.hermit.global_cooldown_seconds
            )

        # 2) 统计当前各等级活跃点位与尚未结算的隐士点数量
        active_nodes = list(
            MapResourceNode.objects.filter(status__in=ACTIVE_NODE_STATUSES).values(
                "id", "tier", "has_hermit", "hermit_resolved", "region", "coordinate_x", "coordinate_y"
            )
        )
        current_by_tier: dict[int, int] = {t: 0 for t in VALID_TIERS}
        active_hermit_count = 0
        occupied_coords: set[tuple[str, int, int]] = set()
        for row in active_nodes:
            tier = int(row["tier"])
            if tier in current_by_tier:
                current_by_tier[tier] += 1
            if row["has_hermit"] and not row["hermit_resolved"]:
                active_hermit_count += 1
            occupied_coords.add((str(row["region"]), int(row["coordinate_x"]), int(row["coordinate_y"])))

        # 2.5) 若配置下调或活跃真人下降导致某等级点位溢出，安全裁减多余的空闲无主点：
        # 严禁动任何已被占领、存在在途行军、携带遗留战利品或带活跃隐士标记的点位；
        # 严格遵循 MapResourceNode(pk ASC) -> ResourceNodeOccupation 行锁序，避免并发出征竞态。
        trimmed_count = 0
        surplus_tiers = [t for t in VALID_TIERS if current_by_tier[t] > target_by_tier[t]]
        if surplus_tiers:
            locked_open_nodes = list(
                MapResourceNode.objects.select_for_update()
                .filter(tier__in=surplus_tiers, status=MapResourceNode.Status.OPEN)
                .order_by("pk")
            )
            candidate_ids = [int(node.pk) for node in locked_open_nodes]
            busy_node_ids = (
                set(
                    ResourceNodeOccupation.objects.select_for_update()
                    .filter(
                        node_id__in=candidate_ids,
                        status__in=ACTIVE_OCCUPATION_PROTECTED_STATUSES,
                    )
                    .order_by("pk")
                    .values_list("node_id", flat=True)
                )
                if candidate_ids
                else set()
            )
            by_tier_candidates: dict[int, list[MapResourceNode]] = {t: [] for t in surplus_tiers}
            for node in locked_open_nodes:
                if int(node.pk) in busy_node_ids:
                    continue
                if node.is_active_hermit:
                    continue
                if yield_has_assets(node.dropped_loot):
                    continue
                by_tier_candidates[int(node.tier)].append(node)

            trim_ids: list[int] = []
            for tier in surplus_tiers:
                surplus = current_by_tier[tier] - target_by_tier[tier]
                if surplus <= 0:
                    continue
                # 优先下架尚未被动过且最早过期的空闲无主点
                candidates = sorted(
                    by_tier_candidates[tier],
                    key=lambda n: (
                        0 if int(n.pool_units_remaining) >= int(n.pool_units_total or POOL_PROGRESS_SCALE) else 1,
                        n.expires_at,
                        int(n.pk),
                    ),
                )
                chosen = candidates[:surplus]
                for node in chosen:
                    trim_ids.append(int(node.pk))
                    current_by_tier[tier] -= 1
                    occupied_coords.discard((str(node.region), int(node.coordinate_x), int(node.coordinate_y)))

            if trim_ids:
                trimmed_count = MapResourceNode.objects.filter(pk__in=trim_ids).update(
                    status=MapResourceNode.Status.EXPIRED,
                )

        # 3) 从高等级向低等级补刷缺口（优先让高阶点获得隐士抽签机会，同时保持全局 <= 1 隐士点）
        created_nodes: list[MapResourceNode] = []
        expires_at = _compute_node_expires_at(current_time)
        for tier in reversed(VALID_TIERS):
            deficit = max(0, target_by_tier[tier] - current_by_tier[tier])
            if deficit <= 0:
                continue
            tier_templates = resolved_config.templates_by_tier[tier]
            garrison = resolved_config.garrisons[tier]
            first_clear_reward = (
                {"resources": {"silver": int(garrison.first_clear_silver)}, "items": {}}
                if garrison.first_clear_silver > 0
                else {"resources": {}, "items": {}}
            )
            for _ in range(deficit):
                spec = _pick_weighted_template(tier_templates, random_gen)
                region, x, y = _pick_free_coordinates(occupied_coords, random_gen)
                has_hermit = _should_spawn_hermit(
                    tier=tier,
                    active_hermit_count=active_hermit_count,
                    next_hermit_spawn_after=state.next_hermit_spawn_after,
                    now=current_time,
                    config=resolved_config,
                    rng=random_gen,
                )
                if has_hermit:
                    active_hermit_count += 1
                base_hourly = spec.to_base_hourly_yield_payload()
                initial_pool = build_initial_pool_from_hourly_yield(
                    base_hourly,
                    pool_base_hours=resolved_config.rules.pool_base_hours,
                    rng=random_gen,
                )
                created_nodes.append(
                    MapResourceNode(
                        template_key=spec.key,
                        name=spec.name,
                        description=spec.description,
                        tier=spec.tier,
                        node_kind=spec.node_kind,
                        region=region,
                        coordinate_x=x,
                        coordinate_y=y,
                        status=MapResourceNode.Status.OPEN,
                        base_hourly_yield=base_hourly,
                        initial_pool=initial_pool,
                        remaining_pool=normalize_yield_dict(initial_pool),
                        pool_units_total=POOL_PROGRESS_SCALE,
                        pool_units_remaining=POOL_PROGRESS_SCALE,
                        first_clear_reward=first_clear_reward,
                        has_hermit=has_hermit,
                        expires_at=expires_at,
                    )
                )

        if created_nodes:
            MapResourceNode.objects.bulk_create(created_nodes)

        state.active_human_count = active_humans
        state.last_synced_at = current_time
        state.save(update_fields=["active_human_count", "last_synced_at", "next_hermit_spawn_after", "updated_at"])

    return {
        "active_humans": active_humans,
        "target_total": sum(target_by_tier.values()),
        "expired_count": expired_count,
        "trimmed_count": trimmed_count,
        "created_count": len(created_nodes),
        "active_hermit_count": active_hermit_count,
    }


def summarize_target_tiers(active_humans: int, config: ResourceNodeConfig | None = None) -> Mapping[int, int]:
    resolved = config or get_resource_node_config()
    return compute_target_tier_counts(active_humans, resolved.spawning)
