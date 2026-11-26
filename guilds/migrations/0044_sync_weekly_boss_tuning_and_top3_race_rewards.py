"""同步活跃帮会周常讨伐周期快照：更新三阶段梯进难度血池与全服前三帮会仓库奖励。"""

from copy import deepcopy

from django.db import migrations


def sync_active_weekly_boss_cycles(apps, schema_editor):
    from guilds.services.weekly_boss_rules import (
        clear_guild_weekly_boss_rules_cache,
        get_boss_stage_config,
        load_guild_weekly_boss_rules,
    )

    database = schema_editor.connection.alias
    GuildWeeklyBossCycle = apps.get_model("guilds", "GuildWeeklyBossCycle")
    GuildWeeklyBossInstance = apps.get_model("guilds", "GuildWeeklyBossInstance")

    clear_guild_weekly_boss_rules_cache()
    rules = load_guild_weekly_boss_rules()
    bosses = rules.get("bosses") or []
    if not bosses:
        return
    bosses_by_key = {str(b.get("key") or ""): b for b in bosses}

    for cycle in GuildWeeklyBossCycle.objects.using(database).filter(status="active"):
        boss_cfg = bosses_by_key.get(str(cycle.boss_key or "")) or bosses[0]
        new_snapshot = {**deepcopy(rules), "active_boss": deepcopy(boss_cfg)}
        new_boss_name = str(boss_cfg.get("name") or cycle.boss_name)
        if cycle.rules_snapshot != new_snapshot or cycle.boss_name != new_boss_name:
            cycle.rules_snapshot = new_snapshot
            cycle.boss_name = new_boss_name
            cycle.save(using=database, update_fields=["rules_snapshot", "boss_name"])

        for instance in GuildWeeklyBossInstance.objects.using(database).filter(cycle_id=cycle.pk, cleared_stages__lt=3):
            stage_no = max(1, min(3, int(instance.current_stage or 1)))
            stage_cfg = get_boss_stage_config(boss_cfg, stage_no)
            new_max = max(1, int(stage_cfg.get("stage_max_hp") or 8000000))
            old_max = int(instance.stage_max_hp or 0)
            if old_max == new_max:
                continue
            already_dealt = max(0, old_max - int(instance.stage_remaining_hp or 0))
            new_remaining = 0 if int(instance.stage_remaining_hp or 0) <= 0 else max(1, new_max - already_dealt)
            instance.stage_max_hp = new_max
            instance.stage_remaining_hp = new_remaining
            instance.save(using=database, update_fields=["stage_max_hp", "stage_remaining_hp"])


class Migration(migrations.Migration):
    dependencies = [("guilds", "0043_remove_weekly_boss_stage3_pill_reward")]
    operations = [
        migrations.RunPython(sync_active_weekly_boss_cycles, migrations.RunPython.noop, atomic=True),
    ]
