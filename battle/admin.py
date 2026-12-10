from django.contrib import admin

from core.admin_i18n import apply_common_field_labels

from .models import BattleReport, TroopTemplate

apply_common_field_labels(TroopTemplate, BattleReport)


@admin.register(TroopTemplate)
class TroopTemplateAdmin(admin.ModelAdmin):
    list_display = ("name", "key", "base_attack", "base_defense", "base_hp", "priority")
    list_filter = ("priority",)
    search_fields = ("name", "key", "description")
    ordering = ("priority", "key")


@admin.register(BattleReport)
class BattleReportAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "manor",
        "opponent_name",
        "battle_type",
        "winner",
        "seed",
        "rng_version",
        "battle_engine_version",
        "starts_at",
        "completed_at",
    )
    list_filter = ("winner", "battle_type")
    list_select_related = ("manor", "manor__user")
    raw_id_fields = ("manor",)
    search_fields = ("=id", "manor__user__username", "opponent_name")
    readonly_fields = ("seed", "rng_version", "battle_engine_version", "starts_at", "completed_at")
    list_per_page = 50
    show_full_result_count = False

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .defer(
                "rounds",
                "rounds_compressed",
                "attacker_team",
                "defender_team",
                "attacker_troops",
                "defender_troops",
                "losses",
                "drops",
            )
        )
