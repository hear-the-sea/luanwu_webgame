from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING, Any

from django.contrib.auth.mixins import LoginRequiredMixin
from django.db.models import Q, QuerySet
from django.http import Http404
from django.urls import reverse
from django.utils import timezone
from django.views.generic import DetailView

from core.utils.http import resolve_safe_return_url

from .models import BattleReport
from .report_access import resolve_report_runtime_context
from .report_presentation import (
    build_arena_matchup_context,
    build_battle_prelude,
    build_matchup_display,
    build_raid_matchup_context,
    build_report_title,
    build_rounds_display,
    build_side_labels,
    collect_template_keys,
    load_avatar_map,
    resolve_city_defense_perspective,
    resolve_equipment_bonus_perspective,
    resolve_perspective,
    serialize_casualty_rows,
    serialize_city_defense_rows,
    serialize_troops,
    with_avatar_urls,
)
from .report_rewards import (
    build_reward_context,
    resolve_capture_loss_label,
    resolve_display_drops,
    resolve_display_losses,
)
from .troops import load_troop_templates

if TYPE_CHECKING:
    from gameplay.models import Manor


class BattleReportDetailView(LoginRequiredMixin, DetailView):
    template_name = "battle/report_detail.html"
    model = BattleReport
    context_object_name = "report"
    _request_manor: Manor | None = None
    _request_manor_loaded = False

    def _get_request_manor(self) -> Manor | None:
        from gameplay.services.manor.core import ManorNotFoundError, get_manor

        if not self._request_manor_loaded:
            try:
                self._request_manor = get_manor(self.request.user)
            except ManorNotFoundError:
                self._request_manor = None
            self._request_manor_loaded = True
        return self._request_manor

    def get_queryset(self) -> QuerySet[BattleReport]:
        return BattleReport.objects.select_related("manor")

    def _can_view_report(self, report_id: int, report_manor_id: int, battle_type_raw: str, manor: Manor) -> bool:
        # 1) 战报归属方直接放行（覆盖绝大多数请求，0 额外 SQL）。
        if report_manor_id == manor.pk:
            return True

        from gameplay.models import (
            ArenaCoopEvent,
            ArenaLadderMatch,
            ArenaMatch,
            ArenaRingMatch,
            ArenaWheelBout,
            Message,
            SeasonAction,
        )
        from guilds.models import GuildWeeklyBossAttack

        # 2) 站内信收件人直接放行，同时预缓存轻量消息供视角解析复用，避免重复查 gameplay_message。
        matched_messages = list(
            Message.objects.filter(battle_report_id=report_id, manor_id=manor.pk)
            .only("id", "title", "attachments")
            .order_by("-created_at", "-id")[:5]
        )
        if matched_messages:
            self._preloaded_report_records["report_messages"] = matched_messages
            return True

        import gameplay.services.arena.coop_core as arena_coop_core
        import gameplay.services.arena.core as arena_core
        import gameplay.services.arena.wheel_core as arena_wheel_core

        now = timezone.now()

        def _check_arena_match() -> bool:
            matched = (
                ArenaMatch.objects.select_related("attacker_entry__manor", "defender_entry__manor")
                .filter(battle_report_id=report_id)
                .filter(
                    Q(tournament__status="running")
                    | Q(
                        tournament__status__in=["completed", "cancelled"],
                        tournament__ended_at__gte=now - timedelta(seconds=arena_core.ARENA_COMPLETED_RETENTION_SECONDS),
                    )
                )
                .first()
            )
            if matched is not None:
                self._preloaded_report_records["arena_match"] = matched
                return True
            return False

        def _check_arena_coop() -> bool:
            matched = (
                ArenaCoopEvent.objects.filter(battle_report_id=report_id)
                .filter(
                    Q(entries__manor=manor)
                    | Q(status__in=["preparing", "running"])
                    | Q(
                        status__in=["completed", "cancelled"],
                        ended_at__gte=now - timedelta(seconds=arena_coop_core.ARENA_COOP_COMPLETED_RETENTION_SECONDS),
                    )
                )
                .first()
            )
            if matched is not None:
                self._preloaded_report_records["arena_coop_event"] = matched
                return True
            return False

        def _check_arena_ring() -> bool:
            matched = (
                ArenaRingMatch.objects.filter(battle_report_id=report_id)
                .filter(
                    Q(tenure__ended_at__isnull=True)
                    | Q(tenure__ended_at__gt=now - timedelta(hours=24))
                    | Q(defender=manor)
                )
                .first()
            )
            if matched is not None:
                self._preloaded_report_records["arena_ring_match"] = matched
                return True
            return False

        def _check_arena_ladder() -> bool:
            base_qs = ArenaLadderMatch.objects.select_related("attacker_manor__user", "defender_manor__user").filter(
                Q(attacker_manor_id=manor.pk) | Q(defender_manor_id=manor.pk)
            )
            # 拆分为按单列 FK 索引短路查询，避免 3 列 OR 退化为全表扫描。
            matched = None
            for col in ("bout_1_report_id", "bout_2_report_id", "bout_3_report_id"):
                matched = base_qs.filter(**{col: report_id}).first()
                if matched is not None:
                    break
            if matched is not None:
                self._preloaded_report_records["arena_ladder_match"] = matched
                return True
            return False

        def _check_arena_wheel() -> bool:
            matched = (
                ArenaWheelBout.objects.select_related("event", "team_a_entry__manor", "team_b_entry__manor")
                .filter(battle_report_id=report_id)
                .filter(
                    Q(event__status__in=["preparing", "running"])
                    | Q(
                        event__status__in=["completed", "cancelled"],
                        event__ended_at__gte=now
                        - timedelta(seconds=arena_wheel_core.ARENA_WHEEL_COMPLETED_RETENTION_SECONDS),
                    )
                )
                .first()
            )
            if matched is not None:
                self._preloaded_report_records["arena_wheel_bout"] = matched
                return True
            return False

        def _check_season() -> bool:
            return SeasonAction.objects.filter(report_id=report_id, member__manor_id=manor.pk).exists()

        def _check_guild_boss() -> bool:
            user_id = getattr(self.request.user, "pk", None)
            if user_id is None:
                return False
            return GuildWeeklyBossAttack.objects.filter(
                battle_report_id=report_id,
                instance__guild__members__user_id=int(user_id),
                instance__guild__members__is_active=True,
            ).exists()

        checks_by_name = {
            "arena_match": _check_arena_match,
            "arena_coop": _check_arena_coop,
            "arena_ring": _check_arena_ring,
            "arena_ladder": _check_arena_ladder,
            "arena_wheel": _check_arena_wheel,
            "season": _check_season,
            "guild_boss": _check_guild_boss,
        }
        battle_type = str(battle_type_raw or "").strip()
        # 封闭私密战报类型不存在跨玩法旁观权限，无需对未授权请求探测 7 张竞技/赛季/帮会 BOSS 表。
        if battle_type in {
            "raid",
            "task",
            "task1",
            "skirmish",
            "arena_trial",
            "guild_raid",
            "guild_mission",
            "wild_resource",
        }:
            return False
        priority_map = {
            "season": ("season",),
            "guild_boss": ("guild_boss",),
            "arena_coop": ("arena_coop",),
            "arena_ladder": ("arena_ladder",),
            "arena": ("arena_match", "arena_wheel", "arena_ring", "arena_coop"),
        }
        ordered_names = list(priority_map.get(battle_type, ())) + [
            name for name in checks_by_name if name not in priority_map.get(battle_type, ())
        ]
        return any(checks_by_name[name]() for name in ordered_names)

    def get_object(self, queryset: QuerySet[BattleReport] | None = None) -> BattleReport:
        self._preloaded_report_records: dict[str, Any] = {}
        manor = self._get_request_manor()
        if manor is None:
            raise Http404("战报不存在")
        pk = self.kwargs.get(self.pk_url_kwarg)
        # 仅在 BattleReport 单表按主键拉取 3 个标量鉴权，避免无意义的 Manor 全表 JOIN 与 rounds BLOB 加载。
        stub_source = BattleReport.objects if queryset is None else queryset
        report_stub = stub_source.filter(pk=pk).values("id", "manor_id", "battle_type").first()
        if report_stub is None or not self._can_view_report(
            int(report_stub["id"]),
            int(report_stub["manor_id"]),
            str(report_stub["battle_type"] or ""),
            manor,
        ):
            raise Http404("战报不存在")
        qs = self.get_queryset() if queryset is None else queryset
        report = qs.filter(pk=report_stub["id"]).first()
        if report is None:
            raise Http404("战报不存在")
        return report

    def _resolve_return_url(self, report: BattleReport, report_runtime: dict[str, Any] | None = None) -> str:
        """优先返回发起跳转的同源上一页，无有效来源时按战报归属赛事/玩法精准回落。"""
        runtime = report_runtime or {}
        arena_match = runtime.get("arena_match")
        arena_wheel_bout = runtime.get("arena_wheel_bout")
        if arena_match is not None and getattr(arena_match, "tournament_id", None):
            fallback_url = reverse("gameplay:arena_event_detail", kwargs={"tournament_id": arena_match.tournament_id})
        elif arena_wheel_bout is not None and getattr(arena_wheel_bout, "event_id", None):
            fallback_url = reverse("gameplay:arena_wheel_detail", kwargs={"event_id": arena_wheel_bout.event_id})
        else:
            battle_type = str(getattr(report, "battle_type", "") or "").strip()
            if battle_type == "wild_resource":
                fallback_url = f"{reverse('gameplay:map')}?region=resource_nodes"
            else:
                fallback_map = {
                    "arena_ladder": "gameplay:arena_ladder",
                    "arena_trial": "gameplay:arena_trial",
                    "arena": "gameplay:arena_events",
                    "arena_coop": "gameplay:arena_events",
                    "guild_boss": "guilds:hall",
                    "season": "gameplay:season",
                }
                fallback_url = reverse(fallback_map.get(battle_type, "gameplay:messages"))
        return resolve_safe_return_url(self.request, fallback_url=fallback_url)

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        report: BattleReport = context["report"]
        manor = self._get_request_manor()
        viewer_manor_id = manor.id if manor is not None else 0
        troop_definitions = load_troop_templates()

        report_runtime = resolve_report_runtime_context(
            report,
            manor_id=viewer_manor_id,
            preloaded=getattr(self, "_preloaded_report_records", None),
        )
        player_side = str(report_runtime["player_side"])
        side_context = build_side_labels(player_side=player_side, winner=report.winner)
        context["arena_wheel_teams"] = report_runtime.get("arena_wheel_teams", [])

        attacker_team_raw = report.attacker_team or []
        defender_team_raw = report.defender_team or []
        rounds_data = report.rounds or []
        template_keys = collect_template_keys(attacker_team_raw, defender_team_raw, rounds_data)
        avatar_map = load_avatar_map(template_keys)
        attacker_team = with_avatar_urls(attacker_team_raw, avatar_map)
        defender_team = with_avatar_urls(defender_team_raw, avatar_map)
        context["battle_rounds"] = build_rounds_display(
            rounds_data,
            avatar_map,
            left_side=str(side_context["left_side"]),
        )
        context["battle_prelude"] = build_battle_prelude(rounds_data, template_keys)

        my_team, enemy_team, my_troops_raw, enemy_troops_raw, my_loss, enemy_loss = resolve_perspective(
            report,
            player_side,
            attacker_team=attacker_team,
            defender_team=defender_team,
        )
        my_city_defenses_raw, enemy_city_defenses_raw = resolve_city_defense_perspective(report, player_side)
        my_equipment_bonuses, enemy_equipment_bonuses = resolve_equipment_bonus_perspective(report, player_side)

        context["attacker_team_display"] = my_team
        context["defender_team_display"] = enemy_team
        context["attacker_troops"] = serialize_troops(my_troops_raw, troop_definitions)
        context["defender_troops"] = serialize_troops(enemy_troops_raw, troop_definitions)
        context["attacker_city_defenses"] = serialize_city_defense_rows(my_city_defenses_raw)
        context["defender_city_defenses"] = serialize_city_defense_rows(enemy_city_defenses_raw)
        context["attacker_equipment_bonuses"] = my_equipment_bonuses
        context["defender_equipment_bonuses"] = enemy_equipment_bonuses
        context["equipment_left_bonuses"] = my_equipment_bonuses
        context["equipment_right_bonuses"] = enemy_equipment_bonuses
        context["attacker_loss"] = my_loss
        context["defender_loss"] = enemy_loss
        context["loss_left"] = my_loss
        context["loss_right"] = enemy_loss
        context["loss_left_casualties"] = serialize_casualty_rows(my_loss)
        context["loss_right_casualties"] = serialize_casualty_rows(enemy_loss)

        from .season_outcome import season_guard_wave_cleared

        context["season_guard_wave_cleared"] = season_guard_wave_cleared(report)
        is_spectator = bool(side_context["is_spectator"])
        player_won = bool(side_context["player_won"])
        context["report_title"] = build_report_title(report, player_side=player_side, viewer_manor_id=viewer_manor_id)
        context["arena_matchup"] = build_arena_matchup_context(
            report,
            arena_match=report_runtime.get("arena_match"),
            arena_wheel_bout=report_runtime.get("arena_wheel_bout"),
        )
        context["report_matchup"] = context["arena_matchup"] or build_raid_matchup_context(
            report,
            raid_run=report_runtime.get("raid_run"),
        )
        context["report_matchup_display"] = build_matchup_display(
            context["report_matchup"],
            player_side=player_side,
        )
        context.update(side_context)

        raid_run = None if is_spectator else report_runtime.get("raid_run")
        drops = (
            report.drops or {}
            if is_spectator
            else resolve_display_drops(report, player_won=player_won, player_side=player_side, raid_run=raid_run)
        )
        loss_map: dict[str, int] = {}
        if not is_spectator:
            loss_map = resolve_display_losses(player_won=player_won, player_side=player_side, raid_run=raid_run)

        capture_loss_label = (
            "" if is_spectator else resolve_capture_loss_label(player_side=player_side, raid_run=raid_run)
        )
        context.update(
            build_reward_context(
                drops=drops,
                loss_map=loss_map,
                capture_loss_label=capture_loss_label,
            )
        )
        context["return_url"] = self._resolve_return_url(report, report_runtime)
        return context
