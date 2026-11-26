"""同步活跃帮会周常讨伐周期快照：更新全服前三竞速榜仓库奖励为灵魂容器与洗髓丹。"""

from copy import deepcopy

from django.db import migrations


def sync_active_weekly_boss_race_rewards(apps, schema_editor):
    from guilds.services.weekly_boss_rules import clear_guild_weekly_boss_rules_cache, load_guild_weekly_boss_rules

    database = schema_editor.connection.alias
    GuildWeeklyBossCycle = apps.get_model("guilds", "GuildWeeklyBossCycle")

    clear_guild_weekly_boss_rules_cache()
    rules = load_guild_weekly_boss_rules()
    latest_race_rewards = deepcopy(rules.get("weekly_race_rewards") or [])

    for cycle in GuildWeeklyBossCycle.objects.using(database).filter(status="active"):
        snapshot = deepcopy(cycle.rules_snapshot or {})
        if snapshot.get("weekly_race_rewards") != latest_race_rewards:
            snapshot["weekly_race_rewards"] = deepcopy(latest_race_rewards)
            cycle.rules_snapshot = snapshot
            cycle.save(using=database, update_fields=["rules_snapshot"])


class Migration(migrations.Migration):
    dependencies = [("guilds", "0044_sync_weekly_boss_tuning_and_top3_race_rewards")]
    operations = [
        migrations.RunPython(sync_active_weekly_boss_race_rewards, migrations.RunPython.noop, atomic=True),
    ]
