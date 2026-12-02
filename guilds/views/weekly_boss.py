"""帮会周常多阶段讨伐首领视图。"""

from __future__ import annotations

from typing import Any

from django.contrib.auth.decorators import login_required
from django.db.models import Count, F, Sum
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from core.utils import sanitize_error_message
from core.utils.rate_limit import rate_limit_redirect
from gameplay.services.recruitment.queries import get_player_troops
from gameplay.utils.template_loader import get_troop_templates_by_keys, resolve_item_display_names_by_keys
from guests.guest_rules import compute_guest_troop_capacity
from guests.models import Guest, GuestStatus, GuestTemplate
from guests.services.status import active_raid_guest_ids

from ..decorators import require_guild_member
from ..models import GuildMember, GuildWeeklyBossAttack, GuildWeeklyBossInstance
from ..services import guild_dispatch as guild_dispatch_service
from ..services import weekly_boss as weekly_boss_service
from ..services.weekly_boss_rules import get_boss_stage_config, load_guild_weekly_boss_rules
from .helpers import build_guild_member_context, execute_guild_action


def _safe_avatar_url(template: Any) -> str:
    avatar = getattr(template, "avatar", None)
    if not avatar:
        return ""
    try:
        return str(avatar.url)
    except (OSError, ValueError):
        return ""


def _format_boss_items(raw_items: dict[str, Any] | None, item_names: dict[str, str]) -> list[str]:
    if not isinstance(raw_items, dict):
        return []
    parts: list[str] = []
    for key, val in raw_items.items():
        if isinstance(val, dict):
            qty = int(val.get("quantity") or 0)
        else:
            qty = int(val or 0)
        if qty > 0:
            parts.append(f"{item_names.get(key, '未知物品')}×{qty}")
    return parts


def _format_rank_label(min_rank: int, max_rank: int) -> str:
    if min_rank == max_rank:
        return f"第 {min_rank} 名"
    return f"第 {min_rank}-{max_rank} 名"


def _resolve_guest_unavailable_reason(guest: Guest, *, used_today: bool, in_active_raid: bool) -> str:
    if guest.status == GuestStatus.INJURED:
        return "重伤中（今日已出战）" if used_today else "重伤中"
    if used_today:
        return "今日已出战锁定"
    if in_active_raid:
        return "踢馆中"
    if guest.status != GuestStatus.IDLE:
        return str(guest.get_status_display())
    return ""


def build_weekly_boss_page_context(member: GuildMember, *, now=None) -> dict[str, Any]:
    current_now = now or timezone.now()
    today = timezone.localtime(current_now).date()
    guild = member.guild
    manor = member.user.manor

    cycle = weekly_boss_service.get_active_weekly_boss_cycle_for_read(now=current_now)
    instance = weekly_boss_service.get_guild_weekly_boss_instance_for_read(guild, cycle=cycle, now=current_now)
    rules = cycle.rules_snapshot or load_guild_weekly_boss_rules()
    boss_cfg = rules.get("active_boss") or {}
    stage_clear_rewards = rules.get("stage_clear_rewards") or {}

    max_attempts = int(rules.get("daily_attempts_per_member") or 2)
    max_guests = int(rules.get("max_guests_per_attack") or 5)

    cycle_persisted = cycle.pk is not None
    instance_persisted = instance.pk is not None
    today_attacks = (
        list(
            GuildWeeklyBossAttack.objects.filter(
                instance__cycle=cycle,
                user_id=member.user_id,
                attack_date=today,
            )
        )
        if cycle_persisted
        else []
    )
    used_attempts = len(today_attacks)
    remaining_attempts = max(0, max_attempts - used_attempts)
    locked_guest_ids = {int(gid) for atk in today_attacks for gid in (atk.guest_ids or [])}

    all_item_keys: set[str] = {"red_ruby"}
    all_guest_keys: set[str] = set()
    all_troop_keys: set[str] = set()
    for st in boss_cfg.get("stages") or []:
        st_no = int(st.get("stage") or 1)
        for g_entry in st.get("guests") or []:
            if isinstance(g_entry, dict) and g_entry.get("key"):
                all_guest_keys.add(str(g_entry["key"]))
        for t_key in (st.get("troops") or {}).keys():
            if str(t_key).strip():
                all_troop_keys.add(str(t_key).strip())
        clear_wh = stage_clear_rewards.get(st_no) or stage_clear_rewards.get(str(st_no)) or {}
        all_item_keys.update((clear_wh.get("warehouse_items") or {}).keys())
    for tier in rules.get("weekly_race_rewards") or []:
        all_item_keys.update((tier.get("warehouse_items") or {}).keys())
    top_bonus = (rules.get("member_dividend_pools") or {}).get("top_member_bonus_items") or {}
    for item_map in top_bonus.values():
        if isinstance(item_map, dict):
            all_item_keys.update(item_map.keys())

    item_names = resolve_item_display_names_by_keys(all_item_keys)
    guest_templates = {
        tpl.key: tpl for tpl in GuestTemplate.objects.filter(key__in=all_guest_keys).only("key", "name", "avatar")
    }
    troop_templates = get_troop_templates_by_keys(all_troop_keys)

    current_stage_no = int(instance.current_stage)
    current_stage_cfg = get_boss_stage_config(boss_cfg, current_stage_no)
    stage_max_hp = max(1, int(instance.stage_max_hp))
    stage_remaining_hp = max(0, int(instance.stage_remaining_hp))
    stage_hp_percent = round((stage_remaining_hp * 100.0) / stage_max_hp, 2) if stage_max_hp else 0.0
    boss_all_cleared = instance.cleared_stages >= 3 or stage_remaining_hp <= 0

    stage_cards = []
    for st in boss_cfg.get("stages") or []:
        st_no = int(st.get("stage") or 1)
        clear_wh = stage_clear_rewards.get(st_no) or stage_clear_rewards.get(str(st_no)) or {}
        clear_parts = []
        if int(clear_wh.get("guild_red_ruby") or 0) > 0:
            clear_parts.append(f"红宝石×{int(clear_wh['guild_red_ruby'])}")
        clear_parts.extend(_format_boss_items(clear_wh.get("warehouse_items"), item_names))
        enemies: list[dict[str, str]] = []
        for g in st.get("guests") or []:
            if isinstance(g, dict):
                key = str(g.get("key") or "")
                tpl = guest_templates.get(key)
                label = str(g.get("label") or (tpl.name if tpl else key))
                enemies.append({"name": label, "avatar": _safe_avatar_url(tpl)})
        enemy_troops = [
            {
                "name": troop_templates[t_key].name if t_key in troop_templates else t_key,
                "avatar": _safe_avatar_url(troop_templates.get(t_key)),
                "count": int(qty),
            }
            for t_key, qty in (st.get("troops") or {}).items()
            if int(qty or 0) > 0
        ]
        stage_cards.append(
            {
                "stage": st_no,
                "name": str(st.get("name") or f"第{st_no}阶段"),
                "mechanism": str(st.get("mechanism") or ""),
                "stage_max_hp": int(st.get("stage_max_hp") or 4000000),
                "allow_troops": bool(st.get("allow_troops", True)),
                "recommend_troops": bool(st.get("recommend_troops", False)),
                "enemies": enemies,
                "enemy_troops": enemy_troops,
                "clear_parts": clear_parts,
                "is_cleared": st_no <= int(instance.cleared_stages),
                "is_current": (not boss_all_cleared) and st_no == current_stage_no,
            }
        )

    manor_guests = list(Guest.objects.filter(manor=manor).select_related("template").order_by("-level", "id"))
    raid_locked_ids = active_raid_guest_ids(g.pk for g in manor_guests)
    available_guests = []
    for g in manor_guests:
        used_today = g.pk in locked_guest_ids
        in_active_raid = g.pk in raid_locked_ids
        unavailable_reason = _resolve_guest_unavailable_reason(
            g,
            used_today=used_today,
            in_active_raid=in_active_raid,
        )
        available_guests.append(
            {
                "guest": g,
                "used_today": used_today,
                "disabled": bool(unavailable_reason),
                "unavailable_reason": unavailable_reason,
                "troop_capacity": compute_guest_troop_capacity(g),
            }
        )

    player_troop_rows = get_player_troops(manor, include_bank=True)

    member_ranking_rows = (
        list(
            GuildWeeklyBossAttack.objects.filter(instance=instance)
            .values("user_id", "user__username", "manor__name")
            .annotate(total_damage=Sum("damage_dealt"), attack_count=Count("id"))
            .order_by("-total_damage", "user_id")
        )
        if instance_persisted
        else []
    )
    guild_total_dmg = max(1, int(instance.total_damage_dealt or 0))
    for idx, row in enumerate(member_ranking_rows, start=1):
        row["rank"] = idx
        row["share_percent"] = (
            round((int(row["total_damage"] or 0) * 100.0) / guild_total_dmg, 1) if instance.total_damage_dealt else 0.0
        )
        row["is_me"] = int(row["user_id"]) == int(member.user_id)

    guild_race_qs = (
        GuildWeeklyBossInstance.objects.filter(cycle=cycle, guild__is_active=True, total_damage_dealt__gt=0)
        .select_related("guild")
        .order_by("-cleared_stages", F("cleared_at").asc(nulls_last=True), "-total_damage_dealt", "guild_id")[:20]
        if cycle_persisted
        else []
    )
    guild_race_rows: list[dict[str, Any]] = []
    my_guild_rank: int | None = None
    for idx, race_inst in enumerate(guild_race_qs, start=1):
        is_mine = race_inst.guild_id == guild.pk
        if is_mine:
            my_guild_rank = idx
        guild_race_rows.append(
            {
                "rank": idx,
                "guild_name": race_inst.guild.name,
                "cleared_stages": int(race_inst.cleared_stages),
                "total_damage_dealt": int(race_inst.total_damage_dealt),
                "is_mine": is_mine,
            }
        )

    weekly_race_reward_rows: list[dict[str, Any]] = []
    for tier in rules.get("weekly_race_rewards") or []:
        min_r = int(tier.get("min_rank") or 1)
        max_r = int(tier.get("max_rank") or min_r)
        reward_parts: list[str] = []
        ruby = max(0, int(tier.get("guild_red_ruby") or 0))
        if ruby > 0:
            reward_parts.append(f"红宝石×{ruby}")
        reward_parts.extend(_format_boss_items(tier.get("warehouse_items"), item_names))
        if not reward_parts:
            continue
        weekly_race_reward_rows.append(
            {
                "rank_label": _format_rank_label(min_r, max_r),
                "min_cleared_stages": max(0, int(tier.get("min_cleared_stages") or 0)),
                "reward_summary": "、".join(reward_parts),
                "is_current_rank": my_guild_rank is not None and min_r <= int(my_guild_rank) <= max_r,
            }
        )

    return build_guild_member_context(
        member,
        boss_cycle=cycle,
        boss_description=str(boss_cfg.get("description") or ""),
        boss_instance=instance,
        boss_cfg=boss_cfg,
        current_stage_cfg=current_stage_cfg,
        stage_hp_percent=stage_hp_percent,
        boss_all_cleared=boss_all_cleared,
        stage_cards=stage_cards,
        max_attempts=max_attempts,
        used_attempts=used_attempts,
        remaining_attempts=remaining_attempts,
        max_guests=max_guests,
        available_guests=available_guests,
        player_troop_rows=player_troop_rows,
        member_ranking_rows=member_ranking_rows,
        guild_race_rows=guild_race_rows,
        weekly_race_reward_rows=weekly_race_reward_rows,
    )


@login_required
@require_guild_member
def weekly_boss_page(request: Any) -> HttpResponse:
    context = build_weekly_boss_page_context(request.guild_member)
    return render(request, "guilds/weekly_boss.html", context)


@login_required
@require_guild_member
@require_POST
@rate_limit_redirect("guild_weekly_boss_attack", limit=20, window_seconds=60)
def attack_weekly_boss(request: Any) -> HttpResponse:
    member = request.guild_member
    guest_ids = guild_dispatch_service.normalize_positive_ids(request.POST.getlist("guest_ids"))
    troop_loadout = guild_dispatch_service.parse_troop_loadout_from_post(request.POST)

    execute_guild_action(
        request,
        action=lambda: weekly_boss_service.execute_weekly_boss_attack(
            member=member,
            guest_ids=guest_ids,
            troop_loadout=troop_loadout,
        ),
        success_message="周常讨伐出刀完成！战报已发送至站内信。",
        error_message_formatter=sanitize_error_message,
    )
    return redirect("guilds:weekly_boss")
