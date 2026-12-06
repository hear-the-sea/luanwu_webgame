from __future__ import annotations

from django.contrib import admin

from core.admin_records import ReadOnlyAdmin
from gameplay.models import (
    ArenaLadderDailyRewardLog,
    ArenaLadderDailySettlement,
    ArenaLadderMatch,
    ArenaLadderParticipant,
    ArenaLadderSeason,
)


@admin.register(ArenaLadderSeason)
class ArenaLadderSeasonAdmin(ReadOnlyAdmin):
    list_display = ("season_number", "season_key", "status", "starts_at", "ends_at", "settled_at")
    list_filter = ("status",)
    ordering = ("-season_number",)


@admin.register(ArenaLadderParticipant)
class ArenaLadderParticipantAdmin(ReadOnlyAdmin):
    list_display = (
        "season",
        "manor",
        "tier_key",
        "score",
        "peak_score",
        "wins",
        "losses",
        "is_virtual",
        "final_rank",
    )
    list_filter = ("season", "tier_key", "is_virtual")
    list_select_related = ("season", "manor__user")
    search_fields = ("manor__name", "manor__user__username")
    ordering = ("-score", "-peak_score", "id")


@admin.register(ArenaLadderMatch)
class ArenaLadderMatchAdmin(ReadOnlyAdmin):
    list_display = (
        "id",
        "season",
        "attacker_manor",
        "defender_manor",
        "attacker_won",
        "is_revenge",
        "attacker_score_delta",
        "defender_score_delta",
        "created_at",
    )
    list_filter = ("season", "attacker_won", "is_revenge")
    list_select_related = ("season", "attacker_manor__user", "defender_manor__user")
    search_fields = ("attacker_manor__name", "defender_manor__name")
    ordering = ("-created_at", "-id")
    show_full_result_count = False


@admin.register(ArenaLadderDailySettlement)
class ArenaLadderDailySettlementAdmin(ReadOnlyAdmin):
    list_display = ("settlement_date", "season", "status", "rewarded_count", "settled_at")
    list_filter = ("status",)
    list_select_related = ("season",)
    ordering = ("-settlement_date",)


@admin.register(ArenaLadderDailyRewardLog)
class ArenaLadderDailyRewardLogAdmin(ReadOnlyAdmin):
    list_display = ("settlement", "manor", "tier_key", "wins_count", "arena_coins", "silver", "created_at")
    list_filter = ("tier_key",)
    list_select_related = ("settlement", "manor__user")
    search_fields = ("manor__name",)
    ordering = ("-created_at", "-id")
    show_full_result_count = False
