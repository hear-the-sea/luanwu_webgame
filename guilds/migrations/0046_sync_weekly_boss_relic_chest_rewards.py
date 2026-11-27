"""同步活跃帮会周常讨伐周期快照：为周竞速前三与帮内伤害前三加入黑风秘藏匣，并同步帮会仓库狼系坐骑贡献定价。"""

from __future__ import annotations

from copy import deepcopy

from django.db import migrations

UPDATED_WAREHOUSE_COSTS: dict[str, int] = {
    "equip_shandianqiulongju": 6000,
    "equip_jinjingbailongju": 10000,
}


def sync_weekly_boss_relic_chest_rewards(apps, schema_editor) -> None:
    from guilds.services.weekly_boss_rules import clear_guild_weekly_boss_rules_cache, load_guild_weekly_boss_rules

    database = schema_editor.connection.alias
    GuildWeeklyBossCycle = apps.get_model("guilds", "GuildWeeklyBossCycle")
    GuildWarehouse = apps.get_model("guilds", "GuildWarehouse")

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

    # 同步已存在帮会仓库库存中的狼系橙坐骑兑换贡献度，避免旧库存继续按低价兑换（保留 0 贡献战利品）
    for item_key, cost in UPDATED_WAREHOUSE_COSTS.items():
        GuildWarehouse.objects.using(database).filter(item_key=item_key, contribution_cost__gt=0).exclude(
            contribution_cost=cost
        ).update(contribution_cost=cost)


class Migration(migrations.Migration):
    dependencies = [
        ("guilds", "0045_sync_weekly_boss_race_rewards"),
        ("gameplay", "0300_rebalance_equipment_drops_and_pity"),
    ]

    operations = [
        migrations.RunPython(sync_weekly_boss_relic_chest_rewards, migrations.RunPython.noop, atomic=True),
    ]
