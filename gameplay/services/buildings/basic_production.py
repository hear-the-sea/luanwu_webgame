"""Shared engine for timer-backed basic building productions (ranch / stable / smithy)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Callable, Dict, List

from django.db import transaction
from django.utils import timezone

from core.exceptions import InsufficientResourceError, MessageError, ProductionStartError
from core.utils.celery import safe_apply_async
from core.utils.db_locks import self_lock_targets
from core.utils.imports import is_missing_target_import
from core.utils.infrastructure import (
    DATABASE_INFRASTRUCTURE_EXCEPTIONS,
    NOTIFICATION_INFRASTRUCTURE_EXCEPTIONS,
    InfrastructureExceptions,
    combine_infrastructure_exceptions,
)
from core.utils.time_scale import scale_duration

from ...models import ItemTemplate, Manor, Message
from .production_queue import get_production_queue_capacity

PRODUCTION_MESSAGE_BEST_EFFORT_EXCEPTIONS: InfrastructureExceptions = combine_infrastructure_exceptions(
    MessageError,
    infrastructure_exceptions=DATABASE_INFRASTRUCTURE_EXCEPTIONS,
)


def normalize_production_item_key(raw_key: Any, *, domain: str) -> str:
    if not isinstance(raw_key, str) or not raw_key.strip():
        raise AssertionError(f"invalid {domain} production item key: {raw_key!r}")
    return raw_key.strip()


def normalize_production_non_empty_string(raw_value: Any, *, domain: str, field_name: str) -> str:
    if not isinstance(raw_value, str) or not raw_value.strip():
        raise AssertionError(f"invalid {domain} production {field_name}: {raw_value!r}")
    return raw_value.strip()


def normalize_production_positive_int(raw_value: Any, *, domain: str, field_name: str) -> int:
    if raw_value is None or isinstance(raw_value, bool):
        raise AssertionError(f"invalid {domain} production {field_name}: {raw_value!r}")
    try:
        value = int(raw_value)
    except (TypeError, ValueError) as exc:
        raise AssertionError(f"invalid {domain} production {field_name}: {raw_value!r}") from exc
    if value <= 0:
        raise AssertionError(f"invalid {domain} production {field_name}: {raw_value!r}")
    return value


def normalize_grain_production_config(raw: Any, *, domain: str, required_tech_field: str) -> Dict[str, Dict[str, Any]]:
    root = raw
    if isinstance(raw, dict) and "production" in raw:
        root = raw.get("production")
    if not isinstance(root, dict):
        raise AssertionError(f"invalid {domain} production config root: {raw!r}")

    config: Dict[str, Dict[str, Any]] = {}
    for raw_key, raw_item in root.items():
        item_key = normalize_production_item_key(raw_key, domain=domain)
        if not isinstance(raw_item, dict):
            raise AssertionError(f"invalid {domain} production item payload: {raw_item!r}")
        config[item_key] = {
            "grain_cost": normalize_production_positive_int(
                raw_item.get("grain_cost"), domain=domain, field_name="grain_cost"
            ),
            "base_duration": normalize_production_positive_int(
                raw_item.get("base_duration"), domain=domain, field_name="base_duration"
            ),
            required_tech_field: normalize_production_positive_int(
                raw_item.get(required_tech_field),
                domain=domain,
                field_name=required_tech_field,
            ),
        }
    return config


def normalize_grain_runtime_config_entry(
    raw_config: object,
    *,
    domain: str,
    required_tech_field: str,
    contract_name: str,
) -> Dict[str, int]:
    if not isinstance(raw_config, dict):
        raise AssertionError(f"invalid {contract_name}: {raw_config!r}")
    return {
        "grain_cost": normalize_production_positive_int(
            raw_config.get("grain_cost"), domain=domain, field_name="grain_cost"
        ),
        "base_duration": normalize_production_positive_int(
            raw_config.get("base_duration"), domain=domain, field_name="base_duration"
        ),
        required_tech_field: normalize_production_positive_int(
            raw_config.get(required_tech_field),
            domain=domain,
            field_name=required_tech_field,
        ),
    }


def get_item_name_map(keys: set[str]) -> Dict[str, str]:
    if not keys:
        return {}
    return {tpl.key: tpl.name for tpl in ItemTemplate.objects.filter(key__in=keys).only("key", "name")}


def calculate_building_speed_bonus(
    manor: Manor,
    *,
    building_key: str,
    guild_tech_key: str,
    guild_tech_level: int | None = None,
) -> float:
    from ..technology import combine_guild_production_speed_bonus, get_guild_production_technology_level

    level = manor.get_building_level(building_key)
    building_time_reduction = level * 0.05
    if guild_tech_level is None:
        guild_tech_level = get_guild_production_technology_level(manor, guild_tech_key)
    return combine_guild_production_speed_bonus(building_time_reduction, guild_tech_level)


def calculate_tech_max_quantity(
    manor: Manor,
    *,
    player_tech_key: str,
    guild_tech_key: str,
    per_level_quantity: int,
    guild_tech_level: int | None = None,
) -> int:
    from ..technology import (
        apply_guild_production_quantity_bonus,
        get_guild_production_technology_level,
        get_player_technology_level,
    )

    tech_level = get_player_technology_level(manor, player_tech_key)
    if guild_tech_level is None:
        guild_tech_level = get_guild_production_technology_level(manor, guild_tech_key)
    base_quantity = max(1, tech_level * per_level_quantity)
    return apply_guild_production_quantity_bonus(base_quantity, guild_tech_level)


def calculate_scaled_production_duration(base_duration: int, speed_bonus: float) -> int:
    duration = max(1, int(base_duration * (1 - speed_bonus)))
    return scale_duration(duration, minimum=1)


@dataclass(frozen=True)
class GrainProductionSpec:
    domain: str
    building_key: str
    building_label: str
    model_cls: Any
    related_attr: str
    item_key_attr: str
    item_name_attr: str
    required_tech_field: str
    player_tech_key: str
    player_tech_label: str
    guild_tech_key: str
    per_level_quantity: int
    unknown_item_name: str
    invalid_item_error: str
    action_verb: str
    quantity_unit: str
    task_name: str
    log_prefix: str
    grant_output_locked: Callable[[Manor, Any], None]


def get_grain_production_options(
    spec: GrainProductionSpec,
    manor: Manor,
    *,
    config_map: Dict[str, Dict[str, Any]],
    calculate_duration_fn: Callable[..., int],
    guild_tech_level: int | None = None,
) -> List[Dict[str, Any]]:
    from ..inventory.core import get_warehouse_grain_quantity
    from ..technology import (
        apply_guild_production_cost_discount,
        get_guild_production_technology_level,
        get_player_technology_level,
    )

    tech_level = get_player_technology_level(manor, spec.player_tech_key)
    if guild_tech_level is None:
        guild_tech_level = get_guild_production_technology_level(manor, spec.guild_tech_key)
    max_quantity = calculate_tech_max_quantity(
        manor,
        player_tech_key=spec.player_tech_key,
        guild_tech_key=spec.guild_tech_key,
        per_level_quantity=spec.per_level_quantity,
        guild_tech_level=guild_tech_level,
    )
    active_productions = get_active_basic_productions(manor, related_attr=spec.related_attr, model_cls=spec.model_cls)
    is_producing = bool(active_productions)
    queue_full = len(active_productions) >= get_production_queue_capacity(manor, spec.building_key)
    warehouse_grain_quantity = get_warehouse_grain_quantity(manor)
    templates = {
        template.key: template
        for template in ItemTemplate.objects.filter(key__in=config_map.keys()).only("key", "name", "image")
    }
    name_map = {key: template.name for key, template in templates.items()}

    options = []
    for item_key, raw_config in config_map.items():
        config = normalize_grain_runtime_config_entry(
            raw_config,
            domain=spec.domain,
            required_tech_field=spec.required_tech_field,
            contract_name=f"{spec.domain} runtime production config {item_key}",
        )
        actual_duration = calculate_duration_fn(config["base_duration"], manor, guild_tech_level=guild_tech_level)
        required_level = config[spec.required_tech_field]
        is_unlocked = tech_level >= required_level
        item_name = name_map.get(item_key, spec.unknown_item_name)
        item_template = templates.get(item_key)
        image_url = item_template.image.url if item_template and item_template.image else ""
        discounted_grain_cost = apply_guild_production_cost_discount(config["grain_cost"], guild_tech_level)
        options.append(
            {
                "key": item_key,
                "name": item_name,
                "image_url": image_url,
                "grain_cost": config["grain_cost"],
                "base_duration": config["base_duration"],
                "actual_duration": actual_duration,
                "can_afford": warehouse_grain_quantity >= discounted_grain_cost,
                "effective_grain_cost": discounted_grain_cost,
                "cost_discount_percent": min(15, guild_tech_level * 5),
                spec.required_tech_field: required_level,
                "is_unlocked": is_unlocked,
                "max_quantity": max_quantity,
                "is_producing": is_producing,
                "is_queue_full": queue_full,
            }
        )
    return options


def start_grain_production(
    spec: GrainProductionSpec,
    manor: Manor,
    item_key: str,
    quantity: int = 1,
    *,
    config_map: Dict[str, Dict[str, Any]],
    calculate_duration_fn: Callable[..., int],
    schedule_completion_fn: Callable[[Any, int], None],
) -> Any:
    if item_key not in config_map:
        raise ProductionStartError(spec.invalid_item_error)

    config = normalize_grain_runtime_config_entry(
        config_map[item_key],
        domain=spec.domain,
        required_tech_field=spec.required_tech_field,
        contract_name=f"{spec.domain} runtime production config {item_key}",
    )
    required_level = config[spec.required_tech_field]
    item_name = get_item_name_map({item_key}).get(item_key, spec.unknown_item_name)

    from ..technology import (
        apply_guild_production_cost_discount,
        get_guild_production_technology_level,
        get_player_technology_level,
    )

    tech_level = get_player_technology_level(manor, spec.player_tech_key)
    guild_tech_level = get_guild_production_technology_level(manor, spec.guild_tech_key)
    if tech_level < required_level:
        raise ProductionStartError(f"需要{spec.player_tech_label}{required_level}级才能{spec.action_verb}{item_name}")

    max_quantity = calculate_tech_max_quantity(
        manor,
        player_tech_key=spec.player_tech_key,
        guild_tech_key=spec.guild_tech_key,
        per_level_quantity=spec.per_level_quantity,
        guild_tech_level=guild_tech_level,
    )
    if quantity < 1:
        raise ProductionStartError(f"{spec.action_verb}数量至少为1")
    if quantity > max_quantity:
        raise ProductionStartError(
            f"受当前{spec.player_tech_label}与帮会科技加成限制，单次最多{spec.action_verb}{max_quantity}{spec.quantity_unit}"
        )

    total_grain_cost = apply_guild_production_cost_discount(config["grain_cost"] * quantity, guild_tech_level)

    with transaction.atomic():
        from ...models import ResourceEvent
        from ..resources import spend_resources_locked

        locked_manor = Manor.objects.select_for_update().get(pk=manor.pk)
        queue_capacity = get_production_queue_capacity(locked_manor, spec.building_key)
        active_queue_count = (
            getattr(locked_manor, spec.related_attr).filter(status=spec.model_cls.Status.PRODUCING).count()
        )
        if active_queue_count >= queue_capacity:
            raise ProductionStartError(
                f"{spec.building_label}{spec.action_verb}队列已满，当前最多同时{spec.action_verb}{queue_capacity}项"
            )
        try:
            spend_resources_locked(
                locked_manor,
                {"grain": total_grain_cost},
                note=f"{spec.action_verb}{item_name}×{quantity}",
                reason=ResourceEvent.Reason.UPGRADE_COST,
            )
        except InsufficientResourceError as exc:
            raise InsufficientResourceError(
                "grain",
                total_grain_cost,
                int(locked_manor.grain),
                message=f"粮食不足，需要 {total_grain_cost:,}（当前拥有 {int(locked_manor.grain):,}）",
            ) from exc

        unit_duration = calculate_duration_fn(config["base_duration"], locked_manor, guild_tech_level=guild_tech_level)
        actual_duration = unit_duration * quantity

        production = spec.model_cls.objects.create(
            manor=locked_manor,
            **{
                spec.item_key_attr: item_key,
                spec.item_name_attr: item_name,
            },
            quantity=quantity,
            grain_cost=total_grain_cost,
            base_duration=config["base_duration"],
            actual_duration=actual_duration,
            complete_at=timezone.now() + timedelta(seconds=actual_duration),
        )
        schedule_completion_fn(production, actual_duration)

    return production


def schedule_production_completion(
    production: Any,
    eta_seconds: int,
    *,
    task_name: str,
    logger: logging.Logger,
) -> None:
    countdown = max(0, int(eta_seconds))
    try:
        import gameplay.tasks as gameplay_tasks

        task_func = getattr(gameplay_tasks, task_name)
    except (ImportError, AttributeError) as exc:
        if isinstance(exc, ImportError) and not is_missing_target_import(exc, "gameplay.tasks"):
            raise
        logger.warning("Unable to import %s task; skip scheduling", task_name, exc_info=True)
        return

    def _dispatch_completion() -> None:
        dispatched = safe_apply_async(
            task_func,
            args=[production.id],
            countdown=countdown,
            defer_long_eta=True,
            logger=logger,
            log_message=f"{task_name} dispatch failed",
        )
        if not dispatched:
            logger.error(
                "%s dispatch returned False; production may remain pending",
                task_name,
                extra={
                    "task_name": task_name,
                    "production_id": getattr(production, "id", None),
                    "manor_id": getattr(production, "manor_id", None),
                },
            )

    transaction.on_commit(_dispatch_completion)


def finalize_basic_production(
    production: Any,
    *,
    model_cls: Any,
    item_key_attr: str,
    item_name_attr: str,
    grant_output_locked: Callable[[Manor, Any], None],
    action_verb: str,
    log_prefix: str,
    send_notification: bool,
    notify_user_fn: Callable[..., Any],
    logger: logging.Logger,
) -> bool:
    if production.complete_at > timezone.now():
        return False

    completed_production = production
    with transaction.atomic():
        # 统一锁序 Manor -> production，确保容量检查和并发 worker 都可串行化；
        # 重新读取生产记录后只有一个 worker 能看到 PRODUCING 并发货。
        locked_manor = Manor.objects.select_for_update().get(pk=production.manor_id)
        locked_production = (
            model_cls.objects.select_for_update(of=self_lock_targets()).select_related("manor").get(pk=production.pk)
        )
        if locked_production.status != model_cls.Status.PRODUCING:
            production.status = locked_production.status
            production.finished_at = locked_production.finished_at
            return False
        if locked_production.complete_at > timezone.now():
            return False

        grant_output_locked(locked_manor, locked_production)

        finished_at = timezone.now()
        locked_production.status = model_cls.Status.COMPLETED
        locked_production.finished_at = finished_at
        locked_production.save(update_fields=["status", "finished_at"])
        production.status = locked_production.status
        production.finished_at = finished_at
        completed_production = locked_production

    if send_notification:
        from ..utils.messages import create_message

        item_name = getattr(completed_production, item_name_attr)
        quantity_text = f"×{completed_production.quantity}" if completed_production.quantity > 1 else ""
        try:
            create_message(
                manor=completed_production.manor,
                kind=Message.Kind.SYSTEM,
                title=f"{item_name}{quantity_text} {action_verb}完成",
                body=f"你的{item_name}{quantity_text}已{action_verb}完成，请到仓库查收。",
            )
        except PRODUCTION_MESSAGE_BEST_EFFORT_EXCEPTIONS as exc:
            logger.warning(
                "%s message creation failed: production_id=%s manor_id=%s error=%s",
                log_prefix,
                completed_production.id,
                completed_production.manor_id,
                exc,
                exc_info=True,
            )
            return True

        try:
            notify_user_fn(
                completed_production.manor.user_id,
                {
                    "kind": "system",
                    "title": f"{item_name}{quantity_text}{action_verb}完成",
                    item_key_attr: getattr(completed_production, item_key_attr, None),
                    "quantity": getattr(completed_production, "quantity", None),
                },
                log_context=f"{log_prefix} notification",
            )
        except NOTIFICATION_INFRASTRUCTURE_EXCEPTIONS as exc:
            logger.warning(
                "%s notification failed: production_id=%s manor_id=%s error=%s",
                log_prefix,
                completed_production.id,
                completed_production.manor_id,
                exc,
                exc_info=True,
            )

    return True


def refresh_basic_productions(
    manor: Manor,
    *,
    related_attr: str,
    model_cls: Any,
    finalize_fn: Callable[..., bool],
) -> int:
    completed = 0
    producing = getattr(manor, related_attr).filter(status=model_cls.Status.PRODUCING, complete_at__lte=timezone.now())
    for production in producing:
        if finalize_fn(production, send_notification=True):
            completed += 1
    return completed


def get_active_basic_productions(manor: Manor, *, related_attr: str, model_cls: Any) -> List[Any]:
    return list(getattr(manor, related_attr).filter(status=model_cls.Status.PRODUCING).order_by("complete_at"))
