"""单人演武秘境核心业务服务：双周周期管理、多队接力挑战（零兵损零伤势）与周期结算。"""

from __future__ import annotations

import copy
import random
from datetime import date, datetime, time, timedelta
from datetime import timezone as dt_timezone
from types import SimpleNamespace
from typing import Any, cast

from django.db import IntegrityError, transaction
from django.db.models import Exists, F, OuterRef, Q
from django.utils import timezone

from battle.combatants_pkg import build_scaled_ai_guests
from battle.execution import BattleOptions, execute_battle
from battle.random_context import MAX_PERSISTED_SEED
from core.exceptions import ActionPointsInsufficientError, ArenaGuestSelectionError
from core.utils.db_locks import self_lock_targets
from gameplay.models import ArenaTrialAttempt, ArenaTrialCycle, ArenaTrialProgress, Manor, Message
from gameplay.services.action_points import (
    ACTION_POINT_EXPEDITION_COST,
    consume_action_points,
    get_current_action_points,
)
from gameplay.services.battle_snapshots import build_full_hp_guest_snapshot_proxies
from gameplay.services.resources import grant_resources_locked
from gameplay.services.utils.messages import create_message
from gameplay.utils.template_loader import ensure_item_templates_from_yaml, resolve_item_display_names_by_keys
from guests.guest_rules import compute_guest_attack_attribute_component
from guests.models import Guest

from .trial_rules import (
    compute_trial_ranking_rounds,
    get_trial_floor_config,
    get_trial_ranking_min_floor,
    get_trial_sweep_config,
    get_trial_theme_config,
    load_arena_trial_rules,
    merge_trial_combat_modifiers,
)

ARENA_TRIAL_ACTION_POINT_COST = ACTION_POINT_EXPEDITION_COST
_MIN_AWARE_DATETIME = datetime.min.replace(tzinfo=dt_timezone.utc)


def _combine_local_midnight(day: date) -> datetime:
    naive = datetime.combine(day, time.min)
    return timezone.make_aware(naive, timezone.get_current_timezone())


def resolve_trial_cycle_bounds(
    *, now: datetime | None = None, rules: dict[str, Any] | None = None
) -> tuple[str, int, datetime, datetime]:
    resolved_rules = rules or load_arena_trial_rules()
    cycle_cfg = resolved_rules["cycle"]
    anchor_date = date.fromisoformat(str(cycle_cfg["anchor_date"]))
    duration_days = max(1, int(cycle_cfg["duration_days"]))
    current_local = timezone.localtime(now or timezone.now())
    today = current_local.date()

    cycle_index = (today - anchor_date).days // duration_days
    start_day = anchor_date + timedelta(days=cycle_index * duration_days)
    end_day = start_day + timedelta(days=duration_days)
    cycle_key = f"trial-{start_day.strftime('%Y%m%d')}"
    return cycle_key, cycle_index, _combine_local_midnight(start_day), _combine_local_midnight(end_day)


def _select_theme_for_cycle(cycle_index: int, *, rules: dict[str, Any]) -> dict[str, str]:
    themes = rules.get("cycle", {}).get("themes") or []
    if not themes:
        return {"key": "iron_bastion", "name": "玄铁演武", "summary": "多队轮换演武试炼。"}
    chosen = themes[cycle_index % len(themes)]
    return {
        "key": str(chosen.get("key") or "iron_bastion"),
        "name": str(chosen.get("name") or "玄铁演武"),
        "summary": str(chosen.get("summary") or ""),
    }


def _match_ranking_reward_tier(
    rank: int,
    highest_floor: int,
    ranking_rewards: list[dict[str, Any]],
    *,
    ranking_min_floor: int = 1,
) -> dict[str, Any] | None:
    if highest_floor < ranking_min_floor:
        return None
    for tier in ranking_rewards:
        min_rank = int(tier.get("min_rank") or 1)
        max_rank = int(tier.get("max_rank") or min_rank)
        min_floor = max(ranking_min_floor, int(tier.get("min_floor") or ranking_min_floor))
        if min_rank <= rank <= max_rank and highest_floor >= min_floor:
            return tier
    return None


def _filter_existing_bound_items(raw_items: dict[str, Any] | None) -> dict[str, int]:
    if not isinstance(raw_items, dict) or not raw_items:
        return {}
    cleaned = {str(k).strip(): int(v) for k, v in raw_items.items() if str(k).strip() and int(v or 0) > 0}
    if not cleaned:
        return {}
    templates = ensure_item_templates_from_yaml(cleaned.keys())
    return {k: v for k, v in cleaned.items() if k in templates}


def settle_due_arena_trial_cycles(*, now: datetime | None = None) -> int:
    """结算所有已结束但尚未结算的演武秘境双周周期。"""

    settled_at = now or timezone.now()
    has_unpaid_ranked_progress = Exists(
        ArenaTrialProgress.objects.filter(
            cycle_id=OuterRef("pk"),
            final_rank__isnull=False,
            ranking_reward_settled=False,
        )
    )
    due_cycle_ids = list(
        ArenaTrialCycle.objects.filter(
            Q(status=ArenaTrialCycle.Status.ACTIVE, ends_at__lte=settled_at)
            | (Q(status=ArenaTrialCycle.Status.SETTLED) & has_unpaid_ranked_progress)
        )
        .order_by("ends_at", "id")
        .values_list("pk", flat=True)
    )
    if not due_cycle_ids:
        return 0

    settled_count = 0
    for cycle_id in due_cycle_ids:
        reward_targets: list[tuple[int, int, int]] = []
        ranking_rewards: list[dict[str, Any]] = []
        ranking_min_floor = 1
        theme_name = ""

        # 阶段 A：仅锁周期与进度行（按 id 升序）定榜并关闭周期，绝不反向锁 Manor，避免与挑战路径死锁
        with transaction.atomic():
            cycle = ArenaTrialCycle.objects.select_for_update().filter(pk=cycle_id).first()
            if cycle is None:
                continue

            rules = cycle.rules_snapshot or load_arena_trial_rules()
            ranking_rewards = list(rules.get("ranking_rewards") or [])
            ranking_min_floor = get_trial_ranking_min_floor(rules=rules)
            theme_name = str(cycle.theme_name)

            if cycle.status == ArenaTrialCycle.Status.ACTIVE:
                if cycle.ends_at > settled_at:
                    continue
                lock_targets = self_lock_targets()
                locked_progresses = list(
                    ArenaTrialProgress.objects.select_for_update(of=lock_targets)
                    .filter(
                        cycle=cycle,
                        highest_cleared_floor__gte=ranking_min_floor,
                        manor__bot_profile__isnull=True,
                    )
                    .order_by("id")
                )
                ranked_progresses = sorted(
                    locked_progresses,
                    key=lambda p: (
                        -int(p.highest_cleared_floor),
                        int(p.total_clear_rounds),
                        p.best_cleared_at is None,
                        p.best_cleared_at or _MIN_AWARE_DATETIME,
                        int(p.manor_id),
                    ),
                )
                rank_dirty: list[ArenaTrialProgress] = []
                for index, progress in enumerate(ranked_progresses, start=1):
                    if progress.final_rank != index:
                        progress.final_rank = index
                        rank_dirty.append(progress)
                    if not progress.ranking_reward_settled:
                        reward_targets.append((int(progress.manor_id), int(progress.pk), index))
                if rank_dirty:
                    ArenaTrialProgress.objects.bulk_update(rank_dirty, ["final_rank"], batch_size=200)

                cycle.status = ArenaTrialCycle.Status.SETTLED
                cycle.settled_at = settled_at
                cycle.save(update_fields=["status", "settled_at"])
                settled_count += 1
            elif cycle.status == ArenaTrialCycle.Status.SETTLED:
                unpaid_progresses = list(
                    ArenaTrialProgress.objects.filter(
                        cycle=cycle,
                        final_rank__isnull=False,
                        ranking_reward_settled=False,
                    ).order_by("manor_id", "id")
                )
                reward_targets = [
                    (int(progress.manor_id), int(progress.pk), int(progress.final_rank))
                    for progress in unpaid_progresses
                    if progress.final_rank is not None
                ]
            else:
                continue

        # 阶段 B：按 manor_id 升序逐玩家短事务发奖（先锁 Manor 再锁 Progress，与挑战路径锁序一致）
        reward_targets.sort(key=lambda item: item[0])
        for manor_id, progress_id, fallback_rank in reward_targets:
            with transaction.atomic():
                locked_manor = Manor.objects.select_for_update().filter(pk=manor_id).first()
                if locked_manor is None:
                    continue
                locked_progress = ArenaTrialProgress.objects.select_for_update().filter(pk=progress_id).first()
                if locked_progress is None or locked_progress.ranking_reward_settled:
                    continue
                index = int(locked_progress.final_rank) if locked_progress.final_rank is not None else fallback_rank
                tier = _match_ranking_reward_tier(
                    index,
                    locked_progress.highest_cleared_floor,
                    ranking_rewards,
                    ranking_min_floor=ranking_min_floor,
                )
                if tier:
                    coins = max(0, int(tier.get("arena_coins") or 0))
                    silver = max(0, int(tier.get("silver") or 0))
                    bound_items = _filter_existing_bound_items(tier.get("bound_items"))
                    if coins > 0:
                        Manor.objects.filter(pk=locked_manor.pk).update(arena_coins=F("arena_coins") + coins)
                    attachments: dict[str, Any] = {}
                    if silver > 0:
                        attachments["resources"] = {"silver": silver}
                    if bound_items:
                        attachments["bound_items"] = bound_items
                    if coins > 0 or attachments:
                        parts = [
                            f"第 {index} 名（最高通关第 {locked_progress.highest_cleared_floor} 层）",
                        ]
                        if coins > 0:
                            parts.append(f"角斗币×{coins}（已直接入账）")
                        if silver > 0:
                            parts.append(f"银两×{silver:,}（见附件）")
                        if bound_items:
                            item_names = resolve_item_display_names_by_keys(bound_items.keys())
                            readable_items = "、".join(
                                f"{item_names.get(k, '未知物品')}×{v}" for k, v in bound_items.items()
                            )
                            parts.append(f"绑定道具：{readable_items}")
                        claim_hint = "请点击下方按钮领取附件。" if attachments else ""
                        create_message(
                            manor=locked_manor,
                            kind=Message.Kind.REWARD,
                            title=f"演武秘境第 {index} 名周期结算奖励",
                            body=f"本周期「{theme_name}」已结算：{'，'.join(parts)}。{claim_hint}",
                            attachments=attachments,
                        )
                locked_progress.ranking_reward_settled = True
                locked_progress.save(update_fields=["ranking_reward_settled"])
    return settled_count


def _build_active_trial_cycle_spec(
    *,
    now: datetime,
) -> tuple[str, dict[str, Any]]:
    rules = load_arena_trial_rules()
    cycle_key, cycle_index, starts_at, ends_at = resolve_trial_cycle_bounds(now=now, rules=rules)
    theme = _select_theme_for_cycle(cycle_index, rules=rules)
    defaults = {
        "theme_key": theme["key"],
        "theme_name": theme["name"],
        "affix_summary": theme["summary"],
        "starts_at": starts_at,
        "ends_at": ends_at,
        "status": ArenaTrialCycle.Status.ACTIVE,
        "rules_snapshot": copy.deepcopy(rules),
    }
    return cycle_key, defaults


def get_active_trial_cycle_for_read(*, now: datetime | None = None) -> ArenaTrialCycle:
    """只读获取当前演武秘境周期：若尚未落库则返回内存视图对象，绝不在 GET 路径写库或触发全服结算。"""
    current_now = now or timezone.now()
    cycle_key, defaults = _build_active_trial_cycle_spec(now=current_now)
    existing = ArenaTrialCycle.objects.filter(cycle_key=cycle_key).first()
    if existing is not None:
        return existing
    return ArenaTrialCycle(cycle_key=cycle_key, **defaults)


def get_or_create_active_trial_cycle(*, now: datetime | None = None) -> ArenaTrialCycle:
    """获取或创建当前演武秘境周期（到期旧周期统一交由 Celery Beat `settle_due_arena_trial_cycles` 结算）。"""
    current_now = now or timezone.now()
    cycle_key, defaults = _build_active_trial_cycle_spec(now=current_now)
    existing = ArenaTrialCycle.objects.filter(cycle_key=cycle_key).first()
    if existing is not None:
        return existing

    try:
        with transaction.atomic():
            cycle, _created = ArenaTrialCycle.objects.get_or_create(
                cycle_key=cycle_key,
                defaults=defaults,
            )
            return cycle
    except IntegrityError:
        return ArenaTrialCycle.objects.get(cycle_key=cycle_key)


def _get_or_create_locked_progress(cycle: ArenaTrialCycle, manor: Manor) -> ArenaTrialProgress:
    progress = ArenaTrialProgress.objects.select_for_update().filter(cycle=cycle, manor=manor).first()
    if progress is not None:
        return progress
    try:
        with transaction.atomic():
            return ArenaTrialProgress.objects.create(cycle=cycle, manor=manor)
    except IntegrityError:
        return ArenaTrialProgress.objects.select_for_update().get(cycle=cycle, manor=manor)


def _build_trial_wave_defenders(
    wave_cfg: dict[str, Any],
    *,
    seed: int,
    defender_attr_scales: dict[str, float] | None = None,
) -> list[Any]:
    return build_scaled_ai_guests(
        list(wave_cfg.get("guests") or []),
        level=int(wave_cfg.get("enemy_level") or 50),
        stat_scale=float(wave_cfg.get("stat_scale") or 1.0),
        hp_scale=float(wave_cfg.get("hp_scale") or 1.0),
        attr_scales=defender_attr_scales or None,
        rng=random.Random(seed),
    )


def apply_trial_attacker_bonuses_to_proxies(
    proxies: list[Any],
    source_guests: list[Guest],
    attacker_bonuses: dict[str, dict[str, float]],
) -> None:
    """按全员及文/武分类词缀缩放内存战斗快照，绝不修改真实 Guest 模型。"""
    if not attacker_bonuses:
        return
    max_stat = 999999
    all_scope = attacker_bonuses.get("all") or {}
    for proxy, source_guest in zip(proxies, source_guests):
        archetype = str(getattr(source_guest, "archetype", "") or "").strip()
        arch_scope = attacker_bonuses.get(archetype) or {}
        if not all_scope and not arch_scope:
            continue
        combined: dict[str, float] = dict(all_scope)
        for stat_key, mult in arch_scope.items():
            combined[stat_key] = combined.get(stat_key, 1.0) * float(mult)

        orig_attr_attack = compute_guest_attack_attribute_component(
            SimpleNamespace(force=proxy.force, intellect=proxy.intellect, archetype=archetype)
        )
        explicit_attack_scaled = False
        attr_attack_changed = False

        for stat_key, mult in combined.items():
            if mult == 1.0:
                continue
            if stat_key == "hp":
                new_max = max(1, min(max_stat, int(round(int(proxy.max_hp) * mult))))
                proxy.max_hp = new_max
                proxy.current_hp = new_max
            elif stat_key in {"attack", "defense", "force", "intellect", "agility", "luck"}:
                current = int(getattr(proxy, stat_key, 1) or 1)
                setattr(proxy, stat_key, max(1, min(max_stat, int(round(current * mult)))))
                if stat_key == "attack":
                    explicit_attack_scaled = True
                elif stat_key in {"force", "intellect"}:
                    attr_attack_changed = True
                elif stat_key == "defense":
                    proxy.defense_stat = max(1, min(max_stat, int(round(int(proxy.defense_stat) * mult))))
            elif stat_key == "defense_stat":
                proxy.defense_stat = max(1, min(max_stat, int(round(int(proxy.defense_stat) * mult))))

        if attr_attack_changed and not explicit_attack_scaled:
            new_attr_attack = compute_guest_attack_attribute_component(
                SimpleNamespace(force=proxy.force, intellect=proxy.intellect, archetype=archetype)
            )
            proxy.attack = max(1, min(max_stat, int(proxy.attack) + (new_attr_attack - orig_attr_attack)))


def _validate_trial_teams(
    *,
    locked_manor: Manor,
    team_guest_ids: list[list[int]],
    required_teams: int,
    max_guests_per_team: int,
) -> list[list[Guest]]:
    if len(team_guest_ids) != required_teams:
        raise ArenaGuestSelectionError(f"本层需要派遣 {required_teams} 支不重复的门客队伍")

    all_ids: list[int] = []
    seen_ids: set[int] = set()
    for team_idx, raw_team in enumerate(team_guest_ids, start=1):
        if not raw_team:
            raise ArenaGuestSelectionError(f"第 {team_idx} 队至少需要选择 1 名门客")
        if len(raw_team) > max_guests_per_team:
            raise ArenaGuestSelectionError(f"第 {team_idx} 队最多派遣 {max_guests_per_team} 名门客")
        for gid in raw_team:
            if gid <= 0:
                raise ArenaGuestSelectionError("门客参数无效")
            if gid in seen_ids:
                raise ArenaGuestSelectionError("同一门客不能在同一层多支队伍中重复出战")
            seen_ids.add(gid)
            all_ids.append(gid)

    guest_map = {
        g.pk: g
        for g in Guest.objects.select_related("template")
        .prefetch_related("skills", "gear_items__template")
        .filter(manor=locked_manor, pk__in=all_ids)
    }
    if len(guest_map) != len(seen_ids):
        raise ArenaGuestSelectionError("只能派遣本庄园的门客")

    resolved_teams: list[list[Guest]] = []
    for raw_team in team_guest_ids:
        team_guests: list[Guest] = []
        for gid in raw_team:
            team_guests.append(guest_map[gid])
        resolved_teams.append(team_guests)
    return resolved_teams


def _grant_trial_first_clear_rewards(
    *,
    locked_manor: Manor,
    floor: int,
    reward_cfg: dict[str, Any],
    is_boss_floor: bool = False,
) -> dict[str, Any]:
    coins = max(0, int(reward_cfg.get("arena_coins") or 0))
    silver = max(0, int(reward_cfg.get("silver") or 0))
    bound_items = _filter_existing_bound_items(reward_cfg.get("bound_items"))

    if silver > 0:
        grant_resources_locked(locked_manor, {"silver": silver}, note=f"演武秘境第{floor}层首通奖励")
    if coins > 0:
        Manor.objects.filter(pk=locked_manor.pk).update(arena_coins=F("arena_coins") + coins)
        locked_manor.arena_coins = int(locked_manor.arena_coins) + coins

    if bound_items:
        item_names = resolve_item_display_names_by_keys(bound_items.keys())
        item_desc = "、".join(f"{item_names.get(k, '未知物品')}×{v}" for k, v in bound_items.items())
        mail_title = f"演武秘境第 {floor} 层首领首通里程碑" if is_boss_floor else f"演武秘境第 {floor} 层首通奖励"
        direct_parts = []
        if coins > 0:
            direct_parts.append("角斗币")
        if silver > 0:
            direct_parts.append("银两")
        direct_note = f"（{'与'.join(direct_parts)}已直接入账）" if direct_parts else ""
        create_message(
            manor=locked_manor,
            kind=Message.Kind.REWARD,
            title=mail_title,
            body=f"恭喜首次通关演武秘境第 {floor} 层，获赠绑定道具：{item_desc}{direct_note}。",
            attachments={"bound_items": bound_items},
        )
    return {"arena_coins": coins, "silver": silver, "bound_items": bound_items}


def resolve_trial_sweep_plan(
    manor: Manor,
    *,
    cycle: ArenaTrialCycle,
    rules: dict[str, Any],
    current_highest_cleared: int,
) -> dict[str, Any]:
    """只读计算当前庄园基于历史最近一期进度的一键扫荡方案，绝不写库。"""
    total_floors = len(rules.get("floors") or []) or 35
    sweep_max_floor, sweep_offset_floors, ap_per_floor = get_trial_sweep_config(rules=rules)
    prev_progress = (
        ArenaTrialProgress.objects.filter(
            manor=manor,
            highest_cleared_floor__gt=0,
            cycle__starts_at__lt=cycle.starts_at,
        )
        .order_by("-cycle__starts_at", "-id")
        .only("highest_cleared_floor")
        .first()
    )
    prev_highest = int(prev_progress.highest_cleared_floor) if prev_progress is not None else 0
    sweep_target = min(total_floors, sweep_max_floor, max(0, prev_highest - sweep_offset_floors))
    cleared_now = max(0, int(current_highest_cleared))
    floors_count = max(0, sweep_target - cleared_now)
    return {
        "can_sweep": floors_count > 0,
        "prev_highest": prev_highest,
        "from_floor": cleared_now + 1 if floors_count > 0 else 0,
        "to_floor": sweep_target if floors_count > 0 else cleared_now,
        "floors_count": floors_count,
        "ap_cost": floors_count * ap_per_floor,
        "ap_per_floor": ap_per_floor,
        "sweep_max_floor": sweep_max_floor,
        "sweep_offset_floors": sweep_offset_floors,
    }


def sweep_arena_trial_floors(
    *,
    manor: Manor,
    now: datetime | None = None,
    cycle: ArenaTrialCycle | None = None,
) -> dict[str, Any]:
    """按历史最近一期进度一键扫荡低层，折扣消耗行动力并合并发放所有未领首通奖励。"""
    current_now = now or timezone.now()
    resolved_cycle = cycle if cycle is not None else get_or_create_active_trial_cycle(now=current_now)
    if resolved_cycle.status != ArenaTrialCycle.Status.ACTIVE or resolved_cycle.ends_at <= current_now:
        raise ArenaGuestSelectionError("当前演武秘境周期已结算或已截止，请刷新页面后挑战新周期")
    rules = resolved_cycle.rules_snapshot or load_arena_trial_rules()

    with transaction.atomic():
        locked_manor = Manor.objects.select_for_update().get(pk=manor.pk)
        if not ArenaTrialCycle.objects.filter(
            pk=resolved_cycle.pk,
            status=ArenaTrialCycle.Status.ACTIVE,
            ends_at__gt=current_now,
        ).exists():
            raise ArenaGuestSelectionError("当前演武秘境周期已结算或已截止，请刷新页面后挑战新周期")
        locked_progress = _get_or_create_locked_progress(resolved_cycle, locked_manor)

        plan = resolve_trial_sweep_plan(
            locked_manor,
            cycle=resolved_cycle,
            rules=rules,
            current_highest_cleared=int(locked_progress.highest_cleared_floor),
        )
        if not plan["can_sweep"]:
            raise ArenaGuestSelectionError("当前没有可一键扫荡的低层关卡")

        from_floor = int(plan["from_floor"])
        to_floor = int(plan["to_floor"])
        ap_cost = int(plan["ap_cost"])
        insufficient_msg = f"行动力不足（一键扫荡第 {from_floor}~{to_floor} 层需要 {ap_cost} 点行动力）"
        consume_action_points(
            locked_manor,
            ap_cost,
            now=current_now,
            insufficient_message=insufficient_msg,
        )
        manor.action_points = locked_manor.action_points
        manor.action_points_updated_at = locked_manor.action_points_updated_at

        claimed_set = {int(x) for x in (locked_progress.claimed_floors or [])}
        total_coins = 0
        total_silver = 0
        merged_items: dict[str, int] = {}
        swept_floors = list(range(from_floor, to_floor + 1))

        for floor_no in swept_floors:
            if floor_no in claimed_set:
                continue
            claimed_set.add(floor_no)
            floor_cfg = get_trial_floor_config(floor_no, rules=rules) or {}
            reward_cfg = dict(floor_cfg.get("first_clear_rewards") or {})
            total_coins += max(0, int(reward_cfg.get("arena_coins") or 0))
            total_silver += max(0, int(reward_cfg.get("silver") or 0))
            for item_key, qty in _filter_existing_bound_items(reward_cfg.get("bound_items")).items():
                merged_items[item_key] = merged_items.get(item_key, 0) + int(qty)

        if total_coins > 0:
            Manor.objects.filter(pk=locked_manor.pk).update(arena_coins=F("arena_coins") + total_coins)
            locked_manor.arena_coins = int(locked_manor.arena_coins) + total_coins
        attachments: dict[str, Any] = {}
        if total_silver > 0:
            attachments["resources"] = {"silver": total_silver}
        if merged_items:
            attachments["bound_items"] = merged_items
        if attachments:
            body_parts: list[str] = []
            if total_coins > 0:
                body_parts.append(f"角斗币×{total_coins}（已直接入账）")
            if total_silver > 0:
                body_parts.append(f"银两×{total_silver:,}（见附件）")
            if merged_items:
                item_names = resolve_item_display_names_by_keys(merged_items.keys())
                item_desc = "、".join(f"{item_names.get(k, '未知物品')}×{v}" for k, v in merged_items.items())
                body_parts.append(f"绑定道具：{item_desc}")
            create_message(
                manor=locked_manor,
                kind=Message.Kind.REWARD,
                title=f"演武秘境第 {from_floor}~{to_floor} 层扫荡首通奖励",
                body=f"已完成演武秘境第 {from_floor}~{to_floor} 层一键扫荡：{'，'.join(body_parts)}。请点击下方按钮领取附件。",
                attachments=attachments,
            )

        locked_progress.highest_cleared_floor = max(int(locked_progress.highest_cleared_floor), to_floor)
        locked_progress.claimed_floors = sorted(claimed_set)
        locked_progress.best_cleared_at = current_now
        locked_progress.total_clear_rounds = compute_trial_ranking_rounds(
            locked_progress.floor_best_rounds,
            rules=rules,
        )
        locked_progress.save(
            update_fields=[
                "highest_cleared_floor",
                "claimed_floors",
                "best_cleared_at",
                "total_clear_rounds",
            ]
        )

    return {
        "from_floor": from_floor,
        "to_floor": to_floor,
        "swept_count": len(swept_floors),
        "ap_cost": ap_cost,
        "arena_coins": total_coins,
        "silver": total_silver,
        "bound_items": merged_items,
    }


def challenge_arena_trial_floor(
    *,
    manor: Manor,
    floor: int,
    team_guest_ids: list[list[int]],
    now: datetime | None = None,
    cycle: ArenaTrialCycle | None = None,
) -> ArenaTrialAttempt:
    """挑战演武秘境指定层数（零兵损、零门客伤势，高层强制多队不重复接力）。

    锁外完成快照构建与多波纯内存战斗模拟，再在短事务内持 Manor/Progress 锁
    复核解锁与行动力并原子落库，避免多波模拟长时间占用庄园行锁。
    """

    current_now = now or timezone.now()
    resolved_cycle = cycle if cycle is not None else get_or_create_active_trial_cycle(now=current_now)
    if resolved_cycle.status != ArenaTrialCycle.Status.ACTIVE or resolved_cycle.ends_at <= current_now:
        raise ArenaGuestSelectionError("当前演武秘境周期已结算或已截止，请刷新页面后挑战新周期")
    rules = resolved_cycle.rules_snapshot or load_arena_trial_rules()
    floor_cfg = get_trial_floor_config(floor, rules=rules)
    if floor_cfg is None:
        raise ArenaGuestSelectionError("演武秘境层数无效")

    total_floors = len(rules.get("floors") or []) or 35
    manor_snapshot = Manor.objects.get(pk=manor.pk)
    existing_progress = ArenaTrialProgress.objects.filter(cycle=resolved_cycle, manor_id=manor.pk).first()
    highest_cleared_before = int(existing_progress.highest_cleared_floor) if existing_progress is not None else 0
    max_unlocked_before = min(total_floors, highest_cleared_before + 1)
    if floor > max_unlocked_before:
        raise ArenaGuestSelectionError(f"请先通关第 {highest_cleared_before + 1} 层后再挑战第 {floor} 层")

    required_teams = int(floor_cfg.get("required_teams") or 1)
    default_max_guests = int((rules.get("cycle") or {}).get("max_guests_per_team") or 5)
    raw_floor_max = floor_cfg.get("max_guests_per_team")
    max_guests_per_team = max(1, int(raw_floor_max)) if raw_floor_max else default_max_guests
    resolved_teams = _validate_trial_teams(
        locked_manor=manor_snapshot,
        team_guest_ids=team_guest_ids,
        required_teams=required_teams,
        max_guests_per_team=max_guests_per_team,
    )

    insufficient_ap_message = f"行动力不足（挑战演武秘境需要 {ARENA_TRIAL_ACTION_POINT_COST} 点行动力）"
    if get_current_action_points(manor_snapshot, now=current_now) < ARENA_TRIAL_ACTION_POINT_COST:
        raise ActionPointsInsufficientError(insufficient_ap_message)

    theme_cfg = get_trial_theme_config(resolved_cycle.theme_key, rules=rules)
    waves = list(floor_cfg.get("waves") or [])
    simulated_reports: list[Any] = []
    total_rounds = 0
    passed = True
    reward_summary: dict[str, Any] = {}
    teams_payload = [
        [{"guest_id": g.pk, "name": g.display_name, "rarity": g.template.rarity, "level": g.level} for g in team]
        for team in resolved_teams
    ]
    selected_guest_ids = [int(g.pk) for team in resolved_teams for g in team]

    for wave_idx, (team_guests, wave_cfg) in enumerate(zip(resolved_teams, waves), start=1):
        attacker_bonuses, defender_attr_scales, defender_troops = merge_trial_combat_modifiers(
            theme_cfg, floor_cfg, wave_cfg
        )
        proxies = build_full_hp_guest_snapshot_proxies(team_guests, include_guest_identity=True)
        apply_trial_attacker_bonuses_to_proxies(proxies, team_guests, attacker_bonuses)
        seed_basis = abs(hash((resolved_cycle.cycle_key, manor_snapshot.pk, floor, wave_idx, current_now.timestamp())))
        wave_seed = (seed_basis % MAX_PERSISTED_SEED) or 1
        defenders = _build_trial_wave_defenders(
            wave_cfg,
            seed=wave_seed,
            defender_attr_scales=defender_attr_scales,
        )
        defender_setup = {"troop_loadout": defender_troops} if defender_troops else None
        wave_name = str(wave_cfg.get("name") or f"第{wave_idx}阵")
        report = execute_battle(
            manor_snapshot,
            cast(Any, proxies),
            cast(Any, proxies),
            BattleOptions(
                battle_type="arena_trial",
                seed=wave_seed,
                troop_loadout={},
                fill_default_troops=False,
                defender_setup=defender_setup,
                defender_guests=defenders,
                limit=len(proxies),
                defender_limit=max(1, len(defenders)),
                opponent_name=f"演武秘境·第{floor}层（{wave_name}）",
                auto_reward=False,
                send_message=False,
                apply_damage=False,
                apply_victory_loyalty=False,
                recover_live_guest_hp=False,
                validate_attacker_troop_capacity=False,
                persist_report=False,
            ),
        )
        simulated_reports.append(report)
        total_rounds += max(1, len(report.rounds or []))
        if hasattr(report, "prepare_rounds_for_storage"):
            report.prepare_rounds_for_storage()
        if report.winner != "attacker":
            passed = False
            break

    max_rounds = int(floor_cfg.get("max_rounds") or 0)
    if passed and max_rounds > 0 and total_rounds > max_rounds:
        passed = False
        reward_summary = {
            "timeout": True,
            "max_rounds": max_rounds,
            "actual_rounds": total_rounds,
        }

    with transaction.atomic():
        locked_manor = Manor.objects.select_for_update().get(pk=manor.pk)
        if not ArenaTrialCycle.objects.filter(
            pk=resolved_cycle.pk,
            status=ArenaTrialCycle.Status.ACTIVE,
            ends_at__gt=current_now,
        ).exists():
            raise ArenaGuestSelectionError("当前演武秘境周期已结算或已截止，请刷新页面后挑战新周期")
        locked_progress = _get_or_create_locked_progress(resolved_cycle, locked_manor)

        max_unlocked = min(total_floors, locked_progress.highest_cleared_floor + 1)
        if floor > max_unlocked:
            raise ArenaGuestSelectionError(
                f"请先通关第 {locked_progress.highest_cleared_floor + 1} 层后再挑战第 {floor} 层"
            )
        if Guest.objects.filter(manor=locked_manor, pk__in=selected_guest_ids).count() != len(selected_guest_ids):
            raise ArenaGuestSelectionError("只能派遣本庄园的门客")

        consume_action_points(
            locked_manor,
            ARENA_TRIAL_ACTION_POINT_COST,
            now=current_now,
            insufficient_message=insufficient_ap_message,
        )
        manor.action_points = locked_manor.action_points
        manor.action_points_updated_at = locked_manor.action_points_updated_at

        report_ids: list[int] = []
        primary_report = None
        for report in simulated_reports:
            if report.pk is None:
                report.manor = locked_manor
                report.save(force_insert=True)
            report_ids.append(report.pk)
            if primary_report is None:
                primary_report = report

        if passed:
            best_rounds_map = dict(locked_progress.floor_best_rounds or {})
            floor_key = str(floor)
            prev_best = best_rounds_map.get(floor_key)
            improved_from: int | None = None
            if prev_best is None or total_rounds < int(prev_best):
                if prev_best is not None:
                    improved_from = int(prev_best)
                best_rounds_map[floor_key] = total_rounds
            locked_progress.floor_best_rounds = best_rounds_map
            locked_progress.total_clear_rounds = compute_trial_ranking_rounds(best_rounds_map, rules=rules)
            if floor > locked_progress.highest_cleared_floor:
                locked_progress.highest_cleared_floor = floor
                locked_progress.best_cleared_at = current_now

            claimed = list(locked_progress.claimed_floors or [])
            if floor not in claimed:
                claimed.append(floor)
                locked_progress.claimed_floors = sorted(set(int(x) for x in claimed))
                reward_summary = _grant_trial_first_clear_rewards(
                    locked_manor=locked_manor,
                    floor=floor,
                    reward_cfg=dict(floor_cfg.get("first_clear_rewards") or {}),
                    is_boss_floor=bool(floor_cfg.get("is_boss_floor")),
                )

            if improved_from is not None:
                reward_summary["improved_best"] = {
                    "previous_rounds": improved_from,
                    "new_rounds": total_rounds,
                }

            locked_progress.save(
                update_fields=[
                    "highest_cleared_floor",
                    "floor_best_rounds",
                    "total_clear_rounds",
                    "claimed_floors",
                    "best_cleared_at",
                ]
            )

        return ArenaTrialAttempt.objects.create(
            cycle=resolved_cycle,
            manor=locked_manor,
            floor=floor,
            passed=passed,
            teams_payload=teams_payload,
            battle_report_ids=report_ids,
            primary_battle_report=primary_report,
            total_rounds=total_rounds,
            reward_summary=reward_summary,
        )
