"""野外资源点隐士奇遇判定（每10分钟周期判定 + 采空终极判定）与可领取附件邮件构建。"""

from __future__ import annotations

import random
from datetime import datetime, timedelta
from typing import Any

from django.utils import timezone

from core.utils.time_scale import scale_duration
from gameplay.models import Manor, ManorResourceNodeState, MapResourceNode, Message, ResourceNodeOccupation
from gameplay.models.items import message_hermit_guest_is_expired, normalize_message_hermit_guest
from guests.models import GuestTemplate

from .config import HermitConfig, ResourceNodeConfig, get_resource_node_config


def _collect_unavailable_hermit_keys(manor: Manor, *, now: datetime) -> set[str]:
    """收集庄园已拥有及邮箱中未过期未领取的隐士模板 key。"""
    owned_keys = set(manor.guests.filter(template__is_hermit=True).values_list("template__key", flat=True))
    pending_mails = Message.objects.filter(
        manor=manor,
        kind=Message.Kind.REWARD,
        is_claimed=False,
        is_deletion_protected=True,
    ).values_list("attachments", flat=True)
    for attachments in pending_mails:
        entry = normalize_message_hermit_guest(attachments)
        if entry is None:
            continue
        if message_hermit_guest_is_expired(attachments, now=now):
            continue
        owned_keys.add(str(entry["template_key"]).strip())
    return owned_keys


def _draw_hermit_template(
    *,
    tier: int,
    excluded_keys: set[str],
    hermit_cfg: HermitConfig,
    rng: random.Random,
) -> GuestTemplate | None:
    """按点位等级权重从 4 个隐士子池中抽取 1 名尚未拥有的隐士（全 1~8 级均有机会出顶级天花板）。"""
    tier_weights = hermit_cfg.pool_weights_by_tier.get(tier) or {}
    all_configured_keys = [key for keys in hermit_cfg.pools.values() for key in keys if key not in excluded_keys]
    if not all_configured_keys:
        return None

    templates_by_key = {
        tpl.key: tpl for tpl in GuestTemplate.objects.filter(key__in=all_configured_keys, is_hermit=True)
    }
    if not templates_by_key:
        return None

    weighted_pools: list[tuple[list[GuestTemplate], int]] = []
    for pool_name, pool_keys in hermit_cfg.pools.items():
        weight = int(tier_weights.get(pool_name, 0))
        if weight <= 0:
            continue
        candidates = [templates_by_key[k] for k in pool_keys if k in templates_by_key]
        if candidates:
            weighted_pools.append((candidates, weight))

    if not weighted_pools:
        return rng.choice(list(templates_by_key.values()))

    chosen_pool = rng.choices(
        [entry[0] for entry in weighted_pools],
        weights=[entry[1] for entry in weighted_pools],
        k=1,
    )[0]
    return rng.choice(chosen_pool)


def build_hermit_claim_mail_payload(
    *,
    template: GuestTemplate,
    node_name: str,
    node_tier: int,
    expires_at: datetime,
    trigger_mode: str = "periodic",
) -> tuple[str, str, dict[str, Any]]:
    title = f"山野奇遇：隐士「{template.name}」愿入庄相助"
    scene = (
        f"你彻底采空 {node_tier}级野外资源点「{node_name}」之际，诚意动天，"
        if trigger_mode == "depletion"
        else f"你在 {node_tier}级野外资源点「{node_name}」驻守采集期间，机缘巧合，"
    )
    body = (
        f"{scene}偶遇隐居此地的世外高人「{template.name}」！\n"
        f"请于 {timezone.localtime(expires_at).strftime('%Y-%m-%d %H:%M')} 前通过下方附件迎接入聚贤庄，逾期未领将失效。"
    )
    attachments = {
        "hermit_guest": {
            "template_key": str(template.key),
            "guest_name": str(template.name),
            "rarity": str(template.rarity),
            "rarity_label": "隐士",
            "source": "map_resource_node",
            "expires_at": expires_at.isoformat(),
            "expired": False,
            "converted_to_gift": False,
        }
    }
    return title, body, attachments


def _build_hermit_award_outcome_locked(
    *,
    manor: Manor,
    node: MapResourceNode,
    manor_state: ManorResourceNodeState,
    now: datetime,
    hermit_cfg: HermitConfig,
    rng: random.Random,
    trigger_mode: str,
) -> dict[str, Any]:
    """已命中隐士判定后生成具体隐士或高士赠礼结果（并写入个人冷却）。"""
    if manor_state.hermit_cooldown_until and manor_state.hermit_cooldown_until > now:
        return {
            "triggered": True,
            "kind": "fallback_gift",
            "trigger_mode": trigger_mode,
            "reason": "personal_cooldown",
            "gift": {
                "resources": dict(hermit_cfg.fallback_gift.get("resources") or {}),
                "items": dict(hermit_cfg.fallback_gift.get("items") or {}),
            },
        }

    excluded_keys = _collect_unavailable_hermit_keys(manor, now=now)
    template = _draw_hermit_template(
        tier=int(node.tier),
        excluded_keys=excluded_keys,
        hermit_cfg=hermit_cfg,
        rng=rng,
    )
    if template is None:
        return {
            "triggered": True,
            "kind": "fallback_gift",
            "trigger_mode": trigger_mode,
            "reason": "all_owned",
            "gift": {
                "resources": dict(hermit_cfg.fallback_gift.get("resources") or {}),
                "items": dict(hermit_cfg.fallback_gift.get("items") or {}),
            },
        }

    manor_state.hermit_cooldown_until = now + timedelta(days=int(hermit_cfg.personal_cooldown_days))
    expires_at = now + timedelta(days=int(hermit_cfg.mail_expire_days))
    return {
        "triggered": True,
        "kind": "hermit",
        "trigger_mode": trigger_mode,
        "template_key": str(template.key),
        "guest_name": str(template.name),
        "rarity": str(template.rarity),
        "expires_at": expires_at.isoformat(),
    }


def resolve_hermit_periodic_ticks_locked(
    *,
    manor: Manor,
    node: MapResourceNode,
    occ: ResourceNodeOccupation,
    manor_state: ManorResourceNodeState,
    up_to: datetime,
    config: ResourceNodeConfig | None = None,
    rng: random.Random | None = None,
) -> tuple[dict[str, Any] | None, int]:
    """在已锁事务内推进带隐士点位已到期的 10 分钟周期判定（单矿总次数封顶 max_ticks_per_node）。

    Returns:
        (hit_outcome_or_none, ticks_consumed)
    """
    resolved_config = config or get_resource_node_config()
    hermit_cfg = resolved_config.hermit
    if not node.has_hermit or node.hermit_resolved:
        return None, 0

    anchor = occ.last_hermit_tick_at or occ.occupied_at
    if anchor is None or up_to <= anchor:
        return None, 0

    max_ticks = int(hermit_cfg.max_ticks_per_node)
    remaining_ticks = max(0, max_ticks - int(node.hermit_ticks_used))
    if remaining_ticks <= 0:
        return None, 0

    interval_seconds = scale_duration(int(hermit_cfg.tick_interval_seconds), minimum=1)
    due_ticks = min(remaining_ticks, int((up_to - anchor).total_seconds() // interval_seconds))
    if due_ticks <= 0:
        return None, 0

    random_gen = rng or random.Random()
    chance = float(hermit_cfg.tick_chance_by_tier.get(int(node.tier), 0.0))
    ticks_consumed = 0
    current_tick_at = anchor
    for _ in range(due_ticks):
        ticks_consumed += 1
        node.hermit_ticks_used = int(node.hermit_ticks_used) + 1
        current_tick_at = current_tick_at + timedelta(seconds=interval_seconds)
        if chance > 0 and random_gen.random() < chance:
            node.hermit_resolved = True
            occ.last_hermit_tick_at = current_tick_at
            outcome = _build_hermit_award_outcome_locked(
                manor=manor,
                node=node,
                manor_state=manor_state,
                now=up_to,
                hermit_cfg=hermit_cfg,
                rng=random_gen,
                trigger_mode="periodic",
            )
            return outcome, ticks_consumed

    occ.last_hermit_tick_at = current_tick_at
    return None, ticks_consumed


def resolve_hermit_depletion_locked(
    *,
    manor: Manor,
    node: MapResourceNode,
    manor_state: ManorResourceNodeState,
    now: datetime,
    config: ResourceNodeConfig | None = None,
    rng: random.Random | None = None,
) -> dict[str, Any]:
    """在已锁事务内执行采空资源点时的终极隐士判定（未提前命中隐士时触发）。"""
    resolved_config = config or get_resource_node_config()
    hermit_cfg = resolved_config.hermit
    random_gen = rng or random.Random()

    if not node.has_hermit or node.hermit_resolved:
        return {"triggered": False, "reason": "no_hermit"}

    node.hermit_resolved = True
    chance = float(hermit_cfg.deplete_chance_by_tier.get(int(node.tier), 0.0))
    if random_gen.random() >= chance:
        return {"triggered": False, "reason": "missed_roll"}

    return _build_hermit_award_outcome_locked(
        manor=manor,
        node=node,
        manor_state=manor_state,
        now=now,
        hermit_cfg=hermit_cfg,
        rng=random_gen,
        trigger_mode="depletion",
    )
