"""同步活跃演武秘境周期快照：应用全 35 层难度平滑与强化、统一我方增益及精简页面描述。"""

from copy import deepcopy

from django.db import migrations


def sync_active_arena_trial_f31_35_difficulty(apps, schema_editor):
    from gameplay.services.arena.trial_rules import (
        clear_arena_trial_rules_cache,
        get_trial_theme_config,
        load_arena_trial_rules,
    )

    database = schema_editor.connection.alias
    ArenaTrialCycle = apps.get_model("gameplay", "ArenaTrialCycle")

    clear_arena_trial_rules_cache()
    rules = load_arena_trial_rules()
    if not (rules.get("floors") or []):
        return

    for cycle in ArenaTrialCycle.objects.using(database).filter(status="active"):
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


class Migration(migrations.Migration):
    dependencies = [("gameplay", "0294_sync_arena_trial_35_floors")]
    operations = [
        migrations.RunPython(sync_active_arena_trial_f31_35_difficulty, migrations.RunPython.noop, atomic=True),
    ]
