from __future__ import annotations

from typing import Any

from django.db.models import BigIntegerField, Case, F, IntegerField, QuerySet, Value, When
from django.db.models.expressions import CombinedExpression
from django.db.models.functions import Cast, Greatest
from django.utils import timezone

from core.config import GUEST

from .rarity import GUEST_RARITY_ORDER

GUEST_ROSTER_SORT_OPTIONS: tuple[tuple[str, str], ...] = (
    ("rarity", "稀有度"),
    ("force", "武力"),
    ("intellect", "智力"),
    ("defense", "防御"),
    ("agility", "敏捷"),
    ("created_at", "获得时间"),
)
VALID_GUEST_ROSTER_SORTS: frozenset[str] = frozenset(key for key, _label in GUEST_ROSTER_SORT_OPTIONS)
DEFAULT_GUEST_ROSTER_SORT = "rarity"
DEFAULT_GUEST_ROSTER_ORDER = "desc"

_GUEST_ROSTER_ORDER_BY: dict[tuple[str, str], tuple[str, ...]] = {
    ("rarity", "desc"): ("-_template_rarity_rank", "-level", "id"),
    ("rarity", "asc"): ("_template_rarity_rank", "level", "id"),
    ("force", "desc"): ("-force", "-_template_rarity_rank", "-level", "id"),
    ("force", "asc"): ("force", "_template_rarity_rank", "level", "id"),
    ("intellect", "desc"): ("-intellect", "-_template_rarity_rank", "-level", "id"),
    ("intellect", "asc"): ("intellect", "_template_rarity_rank", "level", "id"),
    ("defense", "desc"): ("-defense_stat", "-_template_rarity_rank", "-level", "id"),
    ("defense", "asc"): ("defense_stat", "_template_rarity_rank", "level", "id"),
    ("agility", "desc"): ("-agility", "-_template_rarity_rank", "-level", "id"),
    ("agility", "asc"): ("agility", "_template_rarity_rank", "level", "id"),
    ("created_at", "desc"): ("-created_at", "-id"),
    ("created_at", "asc"): ("created_at", "id"),
}


def normalize_guest_roster_sort(sort_by: str | None, sort_order: str | None = None) -> tuple[str, str]:
    """校验并归一化门客名册排序字段与方向，非法参数安全回退默认值。"""
    normalized_sort = str(sort_by or "").strip().lower()
    if normalized_sort not in VALID_GUEST_ROSTER_SORTS:
        normalized_sort = DEFAULT_GUEST_ROSTER_SORT
    normalized_order = str(sort_order or "").strip().lower()
    if normalized_order not in {"desc", "asc"}:
        normalized_order = DEFAULT_GUEST_ROSTER_ORDER
    return normalized_sort, normalized_order


def apply_guest_roster_sort(
    queryset: QuerySet[Any],
    *,
    sort_by: str | None = DEFAULT_GUEST_ROSTER_SORT,
    sort_order: str | None = DEFAULT_GUEST_ROSTER_ORDER,
) -> QuerySet[Any]:
    """按门客名册排序规则稳定排序，复用统一稀有度排序注解。"""
    resolved_sort, resolved_order = normalize_guest_roster_sort(sort_by, sort_order)
    order_fields = _GUEST_ROSTER_ORDER_BY[(resolved_sort, resolved_order)]
    if any("_template_rarity_rank" in field for field in order_fields):
        queryset = queryset.annotate(_template_rarity_rank=guest_template_rarity_rank_case("template__rarity"))
    return queryset.order_by(*order_fields)


def build_guest_roster_sort_options(sort_by: str, sort_order: str) -> list[dict[str, Any]]:
    """构造门客名册排序切换条选项（重复点击当前排序维度可切换升/降序）。"""
    resolved_sort, resolved_order = normalize_guest_roster_sort(sort_by, sort_order)
    options: list[dict[str, Any]] = []
    for key, label in GUEST_ROSTER_SORT_OPTIONS:
        is_active = key == resolved_sort
        next_order = ("asc" if resolved_order == "desc" else "desc") if is_active else "desc"
        options.append(
            {
                "key": key,
                "label": label,
                "active": is_active,
                "next_order": next_order,
                "url": f"?sort={key}&order={next_order}",
            }
        )
    return options


def format_guest_roster_sort_metric(guest: Any, sort_by: str) -> str:
    """按当前排序维度生成行内辅助数值标签（默认按稀有度排序时不额外占用空间）。"""
    resolved_sort, _ = normalize_guest_roster_sort(sort_by)
    if resolved_sort == "force":
        return f"武力 {int(getattr(guest, 'force', 0) or 0)}"
    if resolved_sort == "intellect":
        return f"智力 {int(getattr(guest, 'intellect', 0) or 0)}"
    if resolved_sort == "defense":
        return f"防御 {int(getattr(guest, 'defense_stat', 0) or 0)}"
    if resolved_sort == "agility":
        return f"敏捷 {int(getattr(guest, 'agility', 0) or 0)}"
    if resolved_sort == "created_at":
        created_at = getattr(guest, "created_at", None)
        if created_at is None:
            return ""
        display_dt = timezone.localtime(created_at) if timezone.is_aware(created_at) else created_at
        return f"获得 {display_dt.strftime('%Y-%m-%d')}"
    return ""


def guest_max_hp_expression() -> CombinedExpression:
    """与 Guest.max_hp 一致，供自动回血和用药筛选共用。"""
    base_hp = Greatest(
        Value(GUEST.MIN_HP_FLOOR),
        Cast(F("template__base_hp"), BigIntegerField())
        + F("hp_bonus")
        + Cast(F("defense_stat"), BigIntegerField()) * GUEST.DEFENSE_TO_HP_MULTIPLIER,
        output_field=BigIntegerField(),
    )
    level_hp_gain = Case(
        When(template__archetype="civil", then=Value(GUEST.CIVIL_LEVEL_HP_GAIN)),
        When(template__archetype="military", then=Value(GUEST.MILITARY_LEVEL_HP_GAIN)),
        default=Value(GUEST.LEVEL_HP_GAIN),
        output_field=BigIntegerField(),
    )
    level_hp = (
        Greatest(
            Cast(F("level"), BigIntegerField()) - Value(1),
            Value(0),
            output_field=BigIntegerField(),
        )
        * level_hp_gain
    )
    return base_hp + level_hp


def guest_template_rarity_rank_case(field_name: str = "template__rarity") -> Case:
    """
    返回可用于 annotate 的稀有度排序表达式（值越大表示稀有度越高）。
    """
    whens = [When(**{field_name: rarity}, then=Value(rank)) for rank, rarity in enumerate(GUEST_RARITY_ORDER)]
    return Case(
        *whens,
        default=Value(-1),
        output_field=IntegerField(),
    )
