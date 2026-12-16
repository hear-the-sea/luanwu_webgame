"""
拍卖行配置加载服务

提供 YAML 配置文件的加载、缓存、专场主题轮换与落槌时间计算。
"""

from __future__ import annotations

import logging
import random
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from datetime import timezone as dt_timezone
from functools import lru_cache
from typing import Any, List, Optional, Sequence

from django.conf import settings
from django.utils import timezone

from core.utils import safe_float, safe_int
from core.utils.yaml_loader import ensure_list, ensure_mapping, load_yaml_data

AUCTION_CONFIG_PATH = settings.BASE_DIR / "data" / "auction_items.yaml"
VALID_AUCTION_TIERS = frozenset({"headline", "featured", "standard"})
THEME_PREFERRED_WEIGHT_MULTIPLIER = 3
logger = logging.getLogger(__name__)


@dataclass
class AuctionSettings:
    """拍卖行全局设置"""

    cycle_days: int  # 拍卖周期（天）
    min_increment_ratio: float  # 最小加价幅度比例
    default_min_increment: int  # 默认最小加价幅度
    close_hour: int | None = None  # 本地时区固定落槌小时（0~23，None 表示不对齐）
    close_minute: int = 0  # 本地时区固定落槌分钟（0~59）


@dataclass
class AuctionItemConfig:
    """拍卖商品配置"""

    item_key: str
    slots: int  # 拆分成多少个独立拍卖位
    quantity_per_slot: int  # 每个拍卖位的中标名额数
    starting_price: int  # 起拍价（金条）
    min_increment: int  # 最小加价幅度（金条）
    enabled: bool  # 是否启用
    bundle_quantity: int = 1  # 每位中标者获得的单份数量
    tier: str = "standard"  # 拍位档次：headline / featured / standard
    slot_label: str = ""  # 展示标签（如“压轴神匣”“整包捡漏”）
    pool: str = ""  # 所属轮换池（为空表示每轮常驻必出）
    weight: int = 1  # 轮换池内抽取权重


@dataclass(frozen=True)
class AuctionPoolConfig:
    """轮换池配置"""

    key: str
    pick_count: int


@dataclass(frozen=True)
class AuctionThemeConfig:
    """专场主题配置"""

    key: str
    name: str
    subtitle: str = ""
    preferred_item_keys: tuple[str, ...] = ()
    pool_picks: dict[str, int] = field(default_factory=dict)


@dataclass
class AuctionConfig:
    """拍卖行完整配置"""

    settings: AuctionSettings
    items: List[AuctionItemConfig]
    pools: dict[str, AuctionPoolConfig] = field(default_factory=dict)
    themes: List[AuctionThemeConfig] = field(default_factory=list)


def _coerce_bool(value: Any, *, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
        return default
    if isinstance(value, (int, float)):
        return value != 0
    return default


def _parse_optional_close_hour(raw_value: Any) -> int | None:
    if raw_value is None or raw_value == "" or isinstance(raw_value, bool):
        return None
    hour = safe_int(raw_value, default=-1)
    if 0 <= hour <= 23:
        return hour
    return None


def _normalize_tier(raw_value: Any) -> str:
    tier = str(raw_value or "standard").strip().lower()
    return tier if tier in VALID_AUCTION_TIERS else "standard"


def load_auction_config() -> AuctionConfig:
    """加载拍卖行配置"""
    data = load_yaml_data(
        AUCTION_CONFIG_PATH,
        logger=logger,
        context="auction config",
        default={},
    )
    payload = ensure_mapping(data, logger=logger, context="auction config root")

    # 解析全局设置
    settings_data = ensure_mapping(payload.get("settings"), logger=logger, context="auction config settings")
    close_minute = safe_int(settings_data.get("close_minute"), default=0, min_val=0)
    if close_minute > 59:
        close_minute = 0
    auction_settings = AuctionSettings(
        cycle_days=safe_int(settings_data.get("cycle_days"), default=2, min_val=1),
        min_increment_ratio=safe_float(settings_data.get("min_increment_ratio"), default=0.1, min_val=0.0),
        default_min_increment=safe_int(settings_data.get("default_min_increment"), default=1, min_val=1),
        close_hour=_parse_optional_close_hour(settings_data.get("close_hour")),
        close_minute=close_minute,
    )

    # 解析轮换池
    pools: dict[str, AuctionPoolConfig] = {}
    pools_data = ensure_mapping(payload.get("pools"), logger=logger, context="auction config pools")
    for raw_key, raw_pool in pools_data.items():
        pool_key = str(raw_key or "").strip()
        pool_mapping = ensure_mapping(raw_pool, logger=logger, context=f"auction pool {pool_key}")
        if not pool_key or not pool_mapping:
            continue
        pick_count = safe_int(pool_mapping.get("pick_count"), default=1, min_val=1)
        pools[pool_key] = AuctionPoolConfig(key=pool_key, pick_count=pick_count)

    # 解析专场主题
    themes: List[AuctionThemeConfig] = []
    themes_data = ensure_list(payload.get("themes"), logger=logger, context="auction config themes")
    for raw_theme in themes_data:
        theme = ensure_mapping(raw_theme, logger=logger, context="auction config theme")
        theme_key = str(theme.get("key") or "").strip()[:64]
        theme_name = str(theme.get("name") or "").strip()[:64]
        if not theme_key or not theme_name:
            continue
        preferred = tuple(
            str(key).strip()
            for key in ensure_list(theme.get("preferred_item_keys"), logger=logger, context="theme preferred_item_keys")
            if str(key or "").strip()
        )
        raw_picks = ensure_mapping(theme.get("pool_picks"), logger=logger, context="theme pool_picks")
        pool_picks = {
            str(k).strip(): safe_int(v, default=1, min_val=0) for k, v in raw_picks.items() if str(k or "").strip()
        }
        themes.append(
            AuctionThemeConfig(
                key=theme_key,
                name=theme_name,
                subtitle=str(theme.get("subtitle") or "").strip()[:160],
                preferred_item_keys=preferred,
                pool_picks=pool_picks,
            )
        )

    # 解析商品列表
    items_data = ensure_list(payload.get("items"), logger=logger, context="auction config items")
    items: List[AuctionItemConfig] = []

    for raw_item in items_data:
        item = ensure_mapping(raw_item, logger=logger, context="auction config item")
        if not item:
            continue
        item_key = str(item.get("item_key") or "").strip()
        if not item_key:
            continue

        items.append(
            AuctionItemConfig(
                item_key=item_key,
                slots=safe_int(item.get("slots"), default=1, min_val=1),
                quantity_per_slot=safe_int(item.get("quantity_per_slot"), default=1, min_val=1),
                starting_price=safe_int(item.get("starting_price"), default=1, min_val=1),
                min_increment=safe_int(
                    item.get("min_increment"),
                    default=auction_settings.default_min_increment,
                    min_val=1,
                ),
                enabled=_coerce_bool(item.get("enabled"), default=True),
                bundle_quantity=safe_int(item.get("bundle_quantity"), default=1, min_val=1),
                tier=_normalize_tier(item.get("tier")),
                slot_label=str(item.get("slot_label") or "").strip()[:32],
                pool=str(item.get("pool") or "").strip()[:64],
                weight=safe_int(item.get("weight"), default=1, min_val=1),
            )
        )

    return AuctionConfig(settings=auction_settings, items=items, pools=pools, themes=themes)


def compute_round_end_at(start_at: datetime, auction_settings: AuctionSettings) -> datetime:
    """计算本轮拍卖的落槌时间；配置了 close_hour 时对齐本地时区固定时刻避免漂移。"""
    cycle_days = max(1, safe_int(getattr(auction_settings, "cycle_days", 2), default=2, min_val=1))
    close_hour = getattr(auction_settings, "close_hour", None)
    if close_hour is None:
        return start_at + timedelta(days=cycle_days)

    close_minute = max(0, min(59, safe_int(getattr(auction_settings, "close_minute", 0), default=0, min_val=0)))
    current_tz = timezone.get_current_timezone()
    local_start = timezone.localtime(start_at, current_tz) if timezone.is_aware(start_at) else start_at
    target_date = local_start.date() + timedelta(days=cycle_days)
    naive_end = datetime.combine(target_date, time(hour=int(close_hour), minute=close_minute))
    if timezone.is_aware(start_at):
        local_end = timezone.make_aware(naive_end, current_tz)
        if local_end <= local_start:
            local_end = timezone.make_aware(
                datetime.combine(target_date + timedelta(days=1), time(hour=int(close_hour), minute=close_minute)),
                current_tz,
            )
        return local_end.astimezone(dt_timezone.utc)
    if naive_end <= local_start:
        naive_end += timedelta(days=1)
    return naive_end


def _weighted_sample_without_replacement(
    candidates: Sequence[AuctionItemConfig],
    weights: Sequence[int],
    pick_count: int,
    rng: random.Random,
) -> List[AuctionItemConfig]:
    if pick_count <= 0 or not candidates:
        return []
    if pick_count >= len(candidates):
        return list(candidates)

    remaining = list(zip(candidates, weights, strict=True))
    chosen: List[AuctionItemConfig] = []
    for _ in range(pick_count):
        total_weight = sum(max(1, int(weight)) for _, weight in remaining)
        threshold = rng.uniform(0, total_weight)
        cumulative = 0.0
        selected_idx = len(remaining) - 1
        for idx, (_item, weight) in enumerate(remaining):
            cumulative += max(1, int(weight))
            if threshold <= cumulative:
                selected_idx = idx
                break
        chosen_item, _ = remaining.pop(selected_idx)
        chosen.append(chosen_item)
    return chosen


def select_round_lineup(
    enabled_items: Sequence[AuctionItemConfig],
    *,
    pools: dict[str, AuctionPoolConfig] | None = None,
    themes: Sequence[AuctionThemeConfig] | None = None,
    round_number: int = 1,
    rng: random.Random | None = None,
) -> tuple[Optional[AuctionThemeConfig], List[AuctionItemConfig]]:
    """按轮次挑选专场主题，并从常驻项与各轮换池中抽取本轮拍品阵容。"""
    active_themes = list(themes or ())
    theme: Optional[AuctionThemeConfig] = None
    if active_themes:
        theme = active_themes[max(0, int(round_number) - 1) % len(active_themes)]

    pinned_items: List[AuctionItemConfig] = []
    pool_buckets: dict[str, List[AuctionItemConfig]] = {}
    for item in enabled_items:
        pool_key = str(getattr(item, "pool", "") or "").strip()
        if not pool_key:
            pinned_items.append(item)
        else:
            pool_buckets.setdefault(pool_key, []).append(item)

    if not pool_buckets:
        return theme, pinned_items

    sampler = rng or random.Random()
    pool_configs = pools or {}
    preferred_keys = set(theme.preferred_item_keys) if theme else set()
    theme_picks = theme.pool_picks if theme else {}
    selected: List[AuctionItemConfig] = list(pinned_items)

    # 先按 pools 配置声明顺序抽取，再补充仅在物品上声明的未登记池（保持确定顺序）。
    ordered_pool_keys = list(pool_configs.keys()) + [key for key in pool_buckets if key not in pool_configs]
    for pool_key in ordered_pool_keys:
        candidates = pool_buckets.get(pool_key, [])
        if not candidates:
            continue
        default_pick = pool_configs[pool_key].pick_count if pool_key in pool_configs else len(candidates)
        pick_count = max(0, int(theme_picks.get(pool_key, default_pick)))
        weights = [
            max(1, int(getattr(item, "weight", 1) or 1))
            * (THEME_PREFERRED_WEIGHT_MULTIPLIER if item.item_key in preferred_keys else 1)
            for item in candidates
        ]
        selected.extend(_weighted_sample_without_replacement(candidates, weights, pick_count, sampler))

    return theme, selected


@lru_cache(maxsize=1)
def _load_auction_config_cached() -> AuctionConfig:
    """缓存版本的配置加载"""
    return load_auction_config()


def get_auction_config() -> AuctionConfig:
    """获取拍卖行配置（带缓存）"""
    return _load_auction_config_cached()


def reload_auction_config() -> None:
    """重新加载配置（清除缓存）"""
    _load_auction_config_cached.cache_clear()


def get_auction_settings() -> AuctionSettings:
    """获取拍卖行全局设置"""
    return get_auction_config().settings


def get_enabled_auction_items() -> List[AuctionItemConfig]:
    """获取启用的拍卖商品列表"""
    return [item for item in get_auction_config().items if item.enabled]


def get_auction_pools() -> dict[str, AuctionPoolConfig]:
    """获取拍卖行轮换池配置"""
    return dict(get_auction_config().pools)


def get_auction_themes() -> List[AuctionThemeConfig]:
    """获取拍卖行专场主题配置"""
    return list(get_auction_config().themes)


def get_auction_item_config(item_key: str) -> Optional[AuctionItemConfig]:
    """获取单个拍卖商品配置"""
    for item in get_auction_config().items:
        if item.item_key == item_key:
            return item
    return None
