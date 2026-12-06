from django.contrib import admin

from ..models import RaidRun, ScoutCooldown, ScoutRecord

# ============ PVP 踢馆系统 Admin ============


@admin.register(ScoutRecord)
class ScoutRecordAdmin(admin.ModelAdmin):
    list_display = ("attacker", "defender", "status", "success_rate", "started_at", "complete_at")
    list_filter = ("status",)
    list_select_related = ("attacker__user", "defender__user")
    raw_id_fields = ("attacker", "defender")
    search_fields = ("attacker__user__username", "defender__user__username")
    readonly_fields = ("started_at", "completed_at", "intel_data")
    date_hierarchy = "started_at"
    show_full_result_count = False


@admin.register(ScoutCooldown)
class ScoutCooldownAdmin(admin.ModelAdmin):
    list_display = ("attacker", "defender", "cooldown_until", "is_active")
    list_select_related = ("attacker__user", "defender__user")
    raw_id_fields = ("attacker", "defender")
    search_fields = ("attacker__user__username", "defender__user__username")

    @admin.display(boolean=True, description="冷却中")
    def is_active(self, obj):
        return obj.is_active


@admin.register(RaidRun)
class RaidRunAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "attacker",
        "defender",
        "status",
        "failure_reason",
        "base_seed",
        "rng_version",
        "battle_engine_version",
        "is_attacker_victory",
        "started_at",
        "battle_at",
        "return_at",
    )
    list_filter = ("status", "is_attacker_victory")
    list_select_related = ("attacker__user", "defender__user")
    raw_id_fields = ("attacker", "defender", "battle_report", "guests")
    search_fields = ("attacker__user__username", "defender__user__username")
    show_full_result_count = False
    readonly_fields = (
        "started_at",
        "battle_at",
        "return_at",
        "completed_at",
        "failure_reason",
        "resources_released",
        "base_seed",
        "rng_version",
        "battle_engine_version",
        "loot_resources",
        "loot_items",
        "attacker_prestige_change",
        "defender_prestige_change",
    )
    date_hierarchy = "started_at"
    filter_horizontal = ("guests",)
