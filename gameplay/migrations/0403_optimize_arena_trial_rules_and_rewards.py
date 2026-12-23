"""同步活跃演武秘境周期快照：收敛双周奖励阶梯、拉平三大主题与高难曲线，并重算活跃周期核心竞速回合。"""

from __future__ import annotations

from copy import deepcopy

from django.db import migrations


def sync_active_arena_trial_optimization(apps, schema_editor) -> None:
    from gameplay.services.arena.trial_rules import (
        clear_arena_trial_rules_cache,
        compute_trial_ranking_rounds,
        get_trial_theme_config,
        load_arena_trial_rules,
    )

    database = schema_editor.connection.alias
    ArenaTrialCycle = apps.get_model("gameplay", "ArenaTrialCycle")
    ArenaTrialProgress = apps.get_model("gameplay", "ArenaTrialProgress")

    clear_arena_trial_rules_cache()
    rules = load_arena_trial_rules()
    if not (rules.get("floors") or []):
        return

    active_cycles = list(ArenaTrialCycle.objects.using(database).filter(status="active"))
    for cycle in active_cycles:
        new_snapshot = deepcopy(rules)
        theme_cfg = get_trial_theme_config(str(cycle.theme_key or ""), rules=rules)
        new_theme_name = str(theme_cfg.get("name") or cycle.theme_name)
        new_affix = str(theme_cfg.get("summary") or cycle.affix_summary)
        if (
            cycle.rules_snapshot != new_snapshot
            or cycle.theme_name != new_theme_name
            or cycle.affix_summary != new_affix
        ):
            cycle.rules_snapshot = new_snapshot
            cycle.theme_name = new_theme_name
            cycle.affix_summary = new_affix
            cycle.save(using=database, update_fields=["rules_snapshot", "theme_name", "affix_summary"])

        dirty_progresses = []
        for progress in ArenaTrialProgress.objects.using(database).filter(cycle_id=cycle.pk):
            best_rounds = progress.floor_best_rounds or {}
            if not best_rounds:
                continue
            recomputed = compute_trial_ranking_rounds(best_rounds, rules=rules)
            if int(progress.total_clear_rounds) != recomputed:
                progress.total_clear_rounds = recomputed
                dirty_progresses.append(progress)
        if dirty_progresses:
            ArenaTrialProgress.objects.using(database).bulk_update(
                dirty_progresses,
                ["total_clear_rounds"],
                batch_size=200,
            )


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0402_rebalance_work_rewards_and_chest_prices"),
    ]

    operations = [
        migrations.RunPython(
            sync_active_arena_trial_optimization,
            migrations.RunPython.noop,
            atomic=True,
        ),
    ]
