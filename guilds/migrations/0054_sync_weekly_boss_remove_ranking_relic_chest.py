"""同步活跃帮会周常讨伐周期快照：移除周竞速与帮内伤害前三的黑风秘藏匣装备箱奖励。"""

from __future__ import annotations

from copy import deepcopy

from django.db import migrations


def sync_active_weekly_boss_remove_relic_chest(apps, schema_editor) -> None:
    from guilds.services.weekly_boss_rules import clear_guild_weekly_boss_rules_cache, load_guild_weekly_boss_rules

    database = schema_editor.connection.alias
    GuildWeeklyBossCycle = apps.get_model("guilds", "GuildWeeklyBossCycle")

    clear_guild_weekly_boss_rules_cache()
    rules = load_guild_weekly_boss_rules()
    latest_race_rewards = deepcopy(rules.get("weekly_race_rewards") or [])
    latest_dividend_pools = deepcopy(rules.get("member_dividend_pools") or {})

    for cycle in GuildWeeklyBossCycle.objects.using(database).filter(status="active"):
        snapshot = deepcopy(cycle.rules_snapshot or {})
        changed = False
        if snapshot.get("weekly_race_rewards") != latest_race_rewards:
            snapshot["weekly_race_rewards"] = deepcopy(latest_race_rewards)
            changed = True
        if snapshot.get("member_dividend_pools") != latest_dividend_pools:
            snapshot["member_dividend_pools"] = deepcopy(latest_dividend_pools)
            changed = True
        if changed:
            cycle.rules_snapshot = snapshot
            cycle.save(using=database, update_fields=["rules_snapshot"])


class Migration(migrations.Migration):
    dependencies = [
        ("guilds", "0053_guildweeklybossattack_gwba_user_date_idx"),
    ]

    operations = [
        migrations.RunPython(sync_active_weekly_boss_remove_relic_chest, migrations.RunPython.noop, atomic=True),
    ]
