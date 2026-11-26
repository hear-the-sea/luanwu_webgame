"""同步活跃帮会周常讨伐周期快照：移除第三阶段破阵奖励中的蓝转紫丸子。"""

from copy import deepcopy

from django.db import migrations


def remove_stage3_pill_from_active_cycles(apps, schema_editor):
    database = schema_editor.connection.alias
    GuildWeeklyBossCycle = apps.get_model("guilds", "GuildWeeklyBossCycle")
    for cycle in GuildWeeklyBossCycle.objects.using(database).filter(status="active"):
        snapshot = deepcopy(cycle.rules_snapshot or {})
        stage_rewards = snapshot.get("stage_clear_rewards")
        if not isinstance(stage_rewards, dict):
            continue
        changed = False
        for stage_key in ("3", 3):
            stage_cfg = stage_rewards.get(stage_key)
            if not isinstance(stage_cfg, dict):
                continue
            warehouse_items = stage_cfg.get("warehouse_items")
            if isinstance(warehouse_items, dict) and "blue_to_purple_pill" in warehouse_items:
                warehouse_items.pop("blue_to_purple_pill", None)
                if not warehouse_items:
                    stage_cfg.pop("warehouse_items", None)
                changed = True
        if changed:
            cycle.rules_snapshot = snapshot
            cycle.save(using=database, update_fields=["rules_snapshot"])


class Migration(migrations.Migration):
    dependencies = [("guilds", "0042_guild_exchange_approval")]
    operations = [
        migrations.RunPython(remove_stage3_pill_from_active_cycles, migrations.RunPython.noop, atomic=True),
    ]
