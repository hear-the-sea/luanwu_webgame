"""
招募系统工具模块

提供门客招募相关的计算和工具函数，包括稀有度抽取、权重选择等。
"""

from __future__ import annotations

import logging
import random
from functools import lru_cache
from pathlib import Path
from typing import Any, List

from django.conf import settings

from common.utils.random_utils import cumulative_choice, weighted_random_choice
from core.utils.yaml_loader import ensure_mapping, load_yaml_data

from ..models import GuestRarity, RecruitmentPoolEntry
from ..rarity import GUEST_RARITY_ORDER

logger = logging.getLogger(__name__)

# 稀有度排序（从低到高）。
RARITY_ORDER = list(GUEST_RARITY_ORDER)

# 隐士类型标识（虽显示为黑色，但有独立抽取概率）
HERMIT_RARITY = "hermit"

RECRUITMENT_RARITY_WEIGHTS_PATH = Path(settings.BASE_DIR) / "data" / "recruitment_rarity_weights.yaml"

_DEFAULT_TOTAL_WEIGHT = 1_000_000
_DEFAULT_WEIGHT_MAP = {
    GuestRarity.ORANGE: 4000,
    HERMIT_RARITY: 6000,
    GuestRarity.PURPLE: 10000,
    GuestRarity.RED: 0,
    GuestRarity.BLUE: 20000,
    GuestRarity.GREEN: 200000,
    GuestRarity.GRAY: 50000,
}
_RARITY_WEIGHT_ORDER = (
    GuestRarity.ORANGE,
    HERMIT_RARITY,
    GuestRarity.PURPLE,
    GuestRarity.RED,
    GuestRarity.BLUE,
    GuestRarity.GREEN,
    GuestRarity.GRAY,
)


def _load_non_negative_int(raw_value, *, field_name: str, default: int | None = None) -> int:
    if raw_value is None:
        if default is None:
            raise AssertionError(f"invalid recruitment rarity weights {field_name}: {raw_value!r}")
        return default
    if isinstance(raw_value, bool):
        raise AssertionError(f"invalid recruitment rarity weights {field_name}: {raw_value!r}")
    try:
        value = int(raw_value)
    except (TypeError, ValueError) as exc:
        raise AssertionError(f"invalid recruitment rarity weights {field_name}: {raw_value!r}") from exc
    if value < 0:
        raise AssertionError(f"invalid recruitment rarity weights {field_name}: {raw_value!r}")
    return value


@lru_cache(maxsize=1)
def _load_rarity_distribution() -> tuple[int, tuple[tuple[str, int], ...], tuple[tuple[str, int], ...]]:
    raw = load_yaml_data(
        RECRUITMENT_RARITY_WEIGHTS_PATH,
        logger=logger,
        context="recruitment rarity weights config",
        default={},
    )
    payload = ensure_mapping(raw, logger=logger, context="recruitment rarity weights root")

    configured_total = _load_non_negative_int(
        payload.get("total_weight"),
        field_name="total_weight",
        default=_DEFAULT_TOTAL_WEIGHT,
    )
    if configured_total <= 0:
        raise AssertionError(f"invalid recruitment rarity weights total_weight: {payload.get('total_weight')!r}")

    weights_payload = ensure_mapping(
        payload.get("weights"),
        logger=logger,
        context="recruitment rarity weights root.weights",
    )
    weight_map: dict[str, int] = {}
    for rarity in _RARITY_WEIGHT_ORDER:
        weight_map[rarity] = _load_non_negative_int(
            weights_payload.get(rarity),
            field_name=f"weights.{rarity}",
            default=_DEFAULT_WEIGHT_MAP[rarity],
        )

    rarity_weights = tuple((rarity, weight_map[rarity]) for rarity in _RARITY_WEIGHT_ORDER)
    total_non_black_weight = sum(weight for _, weight in rarity_weights)
    total_weight = max(configured_total, total_non_black_weight)
    black_weight = total_weight - total_non_black_weight

    rarity_distribution = rarity_weights + ((GuestRarity.BLACK, black_weight),)
    return total_weight, rarity_weights, rarity_distribution


@lru_cache(maxsize=1)
def _load_orange_prestige_scaling() -> tuple[int, tuple[tuple[int, int], ...]] | None:
    raw = load_yaml_data(
        RECRUITMENT_RARITY_WEIGHTS_PATH,
        logger=logger,
        context="recruitment rarity weights config",
        default={},
    )
    payload = ensure_mapping(raw, logger=logger, context="recruitment rarity weights root")
    raw_scaling = payload.get("orange_prestige_scaling")
    if raw_scaling is None:
        return None
    scaling_payload = ensure_mapping(
        raw_scaling,
        logger=logger,
        context="recruitment rarity weights root.orange_prestige_scaling",
    )
    min_prestige = _load_non_negative_int(
        scaling_payload.get("min_prestige"),
        field_name="orange_prestige_scaling.min_prestige",
    )
    raw_points = scaling_payload.get("points")
    if not isinstance(raw_points, list) or not raw_points:
        raise AssertionError(
            "invalid recruitment rarity weights orange_prestige_scaling.points: expected non-empty list"
        )

    parsed_points: list[tuple[int, int]] = []
    prev_prestige: int | None = None
    prev_weight: int | None = None
    for idx, raw_point in enumerate(raw_points):
        point = ensure_mapping(
            raw_point,
            logger=logger,
            context=f"recruitment rarity weights orange_prestige_scaling.points[{idx}]",
        )
        point_prestige = _load_non_negative_int(
            point.get("prestige"),
            field_name=f"orange_prestige_scaling.points[{idx}].prestige",
        )
        point_weight = _load_non_negative_int(
            point.get("weight"),
            field_name=f"orange_prestige_scaling.points[{idx}].weight",
        )
        if idx == 0 and point_prestige < min_prestige:
            raise AssertionError(
                f"invalid orange_prestige_scaling.points[0].prestige: {point_prestige} < min_prestige ({min_prestige})"
            )
        if prev_prestige is not None and point_prestige <= prev_prestige:
            raise AssertionError(
                f"invalid orange_prestige_scaling.points[{idx}].prestige: {point_prestige} <= {prev_prestige}"
            )
        if prev_weight is not None and point_weight < prev_weight:
            raise AssertionError(
                f"invalid orange_prestige_scaling.points[{idx}].weight: {point_weight} < {prev_weight}"
            )
        parsed_points.append((point_prestige, point_weight))
        prev_prestige = point_prestige
        prev_weight = point_weight

    return min_prestige, tuple(parsed_points)


def _normalize_prestige_value(prestige: int) -> int:
    if isinstance(prestige, bool):
        raise AssertionError(f"invalid recruitment prestige: {prestige!r}")
    try:
        value = int(prestige)
    except (TypeError, ValueError) as exc:
        raise AssertionError(f"invalid recruitment prestige: {prestige!r}") from exc
    return max(0, value)


def get_orange_recruitment_min_prestige() -> int:
    """返回聚贤庄招募橙色门客所需的最低庄园声望门槛。"""
    scaling = _load_orange_prestige_scaling()
    if scaling is None:
        return 0
    return scaling[0]


def resolve_orange_weight_for_prestige(prestige: int, *, base_orange_weight: int | None = None) -> int:
    """按庄园声望计算聚贤庄橙色门客权重（分段线性平滑插值，低于门槛恒为 0）。"""
    normalized_prestige = _normalize_prestige_value(prestige)
    scaling = _load_orange_prestige_scaling()
    if scaling is None:
        if base_orange_weight is not None:
            return int(base_orange_weight)
        _total, rarity_weights, _distribution = _load_rarity_distribution()
        return int(dict(rarity_weights).get(GuestRarity.ORANGE, 0))

    min_prestige, points = scaling
    if normalized_prestige < min_prestige:
        return 0
    if normalized_prestige <= points[0][0]:
        return points[0][1]
    if normalized_prestige >= points[-1][0]:
        return points[-1][1]

    for idx in range(len(points) - 1):
        p0, w0 = points[idx]
        p1, w1 = points[idx + 1]
        if p0 <= normalized_prestige <= p1:
            return w0 + ((normalized_prestige - p0) * (w1 - w0)) // (p1 - p0)
    return points[-1][1]


def can_recruit_orange_with_prestige(prestige: int | None) -> bool:
    """判断指定声望是否允许通过聚贤庄招募橙色门客。"""
    if prestige is None:
        return True
    normalized_prestige = _normalize_prestige_value(prestige)
    if normalized_prestige < get_orange_recruitment_min_prestige():
        return False
    return resolve_orange_weight_for_prestige(normalized_prestige) > 0


def clear_recruitment_rarity_cache() -> None:
    _load_rarity_distribution.cache_clear()
    _load_orange_prestige_scaling.cache_clear()


def refresh_recruitment_rarity_constants() -> tuple[int, list[tuple[str, int]], list[tuple[str, int]]]:
    clear_recruitment_rarity_cache()
    total_weight, rarity_weights, rarity_distribution = get_recruitment_rarity_distribution()

    global TOTAL_WEIGHT, BLACK_WEIGHT
    TOTAL_WEIGHT = total_weight
    RARITY_WEIGHTS[:] = rarity_weights
    BLACK_WEIGHT = int(dict(rarity_distribution).get(GuestRarity.BLACK, 0))
    RARITY_DISTRIBUTION[:] = rarity_distribution
    return total_weight, rarity_weights, rarity_distribution


def get_recruitment_rarity_distribution(
    *,
    prestige: int | None = None,
) -> tuple[int, list[tuple[str, int]], list[tuple[str, int]]]:
    total_weight, rarity_weights, rarity_distribution = _load_rarity_distribution()
    if prestige is None:
        return total_weight, list(rarity_weights), list(rarity_distribution)

    base_orange_weight = int(dict(rarity_weights).get(GuestRarity.ORANGE, 0))
    resolved_orange_weight = resolve_orange_weight_for_prestige(
        prestige,
        base_orange_weight=base_orange_weight,
    )
    adjusted_weights = [
        (rarity, resolved_orange_weight if rarity == GuestRarity.ORANGE else weight)
        for rarity, weight in rarity_weights
    ]
    total_non_black_weight = sum(weight for _, weight in adjusted_weights)
    resolved_total_weight = max(total_weight, total_non_black_weight)
    black_weight = resolved_total_weight - total_non_black_weight
    adjusted_distribution = adjusted_weights + [(GuestRarity.BLACK, black_weight)]
    return resolved_total_weight, adjusted_weights, adjusted_distribution


TOTAL_WEIGHT, _RARITY_WEIGHTS_TUPLE, _RARITY_DISTRIBUTION_TUPLE = _load_rarity_distribution()
RARITY_WEIGHTS = list(_RARITY_WEIGHTS_TUPLE)
BLACK_WEIGHT = _RARITY_DISTRIBUTION_TUPLE[-1][1]
RARITY_DISTRIBUTION = list(_RARITY_DISTRIBUTION_TUPLE)


def choose_rarity(rng: random.Random, *, prestige: int | None = None) -> str:
    """
    根据权重随机选择一个稀有度。

    使用累计权重方式实现概率抽取，确保稀有度分布符合预设比例。

    Args:
        rng: 随机数生成器

    Returns:
        稀有度字符串（BLACK/GRAY/GREEN等）

    Examples:
        >>> import random
        >>> rng = random.Random(42)
        >>> rarity = choose_rarity(rng)
        >>> rarity in ['black', 'gray', 'green', 'blue', 'red', 'purple', 'orange']
        True
    """
    # 使用统一的累计权重选择函数
    total_weight, _rarity_weights, rarity_distribution = get_recruitment_rarity_distribution(prestige=prestige)
    return cumulative_choice(
        rarity_distribution,
        total_weight,
        rng,
        default=GuestRarity.BLACK,
    )


def entry_rarity(entry: RecruitmentPoolEntry) -> str | None:
    """
    获取招募池条目的稀有度。

    如果条目指定了具体模板，返回模板的稀有度；
    否则返回条目自身的稀有度配置。

    Args:
        entry: 招募池条目

    Returns:
        稀有度字符串，如果无法确定则返回 None
    """
    if entry.template_id:
        # When a template_id exists, template should be populated, but keep a
        # defensive guard for stubs/missing relations.
        if entry.template is None:
            raise AssertionError(f"invalid recruitment pool entry template: {entry.template_id!r}")
        return entry.template.rarity
    return entry.rarity


def filter_entries(entries: List[RecruitmentPoolEntry], rarity: str) -> List[RecruitmentPoolEntry]:
    """
    筛选出指定稀有度的招募池条目。

    Args:
        entries: 招募池条目列表
        rarity: 目标稀有度

    Returns:
        符合稀有度的条目列表
    """
    return [entry for entry in entries if entry_rarity(entry) == rarity]


def weighted_choice(entries: List[RecruitmentPoolEntry], rng: random.Random) -> RecruitmentPoolEntry:
    """
    根据权重从条目列表中随机选择一个。

    每个条目可配置权重（weight字段），权重越高被选中概率越大。
    如果未配置权重，默认权重为1。

    Args:
        entries: 招募池条目列表
        rng: 随机数生成器

    Returns:
        被选中的条目

    Raises:
        IndexError: 如果条目列表为空
    """
    # 使用统一的加权随机选择函数
    weights: list[int] = []
    for entry in entries:
        sentinel = object()
        raw_weight = getattr(entry, "weight", sentinel)
        if raw_weight is sentinel:
            weights.append(1)
            continue
        if raw_weight is None or isinstance(raw_weight, bool):
            raise AssertionError(f"invalid recruitment pool entry weight: {raw_weight!r}")
        raw_weight_for_int: Any = raw_weight
        try:
            weight = int(raw_weight_for_int)
        except (TypeError, ValueError) as exc:
            raise AssertionError(f"invalid recruitment pool entry weight: {raw_weight!r}") from exc
        if weight <= 0:
            raise AssertionError(f"invalid recruitment pool entry weight: {raw_weight!r}")
        weights.append(weight)
    return weighted_random_choice(entries, weights, rng)
