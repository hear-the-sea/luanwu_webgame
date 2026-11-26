"""按真实玩家最近登录时间幂等回填 Manor.last_active_at，修复历史活跃度失真。"""

from __future__ import annotations

from django.db import migrations


def backfill_real_manor_last_active_at(apps, schema_editor):
    database = schema_editor.connection.alias
    Manor = apps.get_model("gameplay", "Manor")

    queryset = (
        Manor.objects.using(database)
        .filter(bot_profile__isnull=True, user__last_login__isnull=False)
        .select_related("user")
        .only("id", "last_active_at", "user__last_login")
        .order_by("id")
    )

    pending = []
    for manor in queryset.iterator(chunk_size=500):
        last_login = getattr(manor.user, "last_login", None)
        if last_login is None:
            continue
        if manor.last_active_at is None or manor.last_active_at < last_login:
            manor.last_active_at = last_login
            pending.append(manor)
            if len(pending) >= 500:
                Manor.objects.using(database).bulk_update(pending, ["last_active_at"], batch_size=500)
                pending.clear()
    if pending:
        Manor.objects.using(database).bulk_update(pending, ["last_active_at"], batch_size=500)


class Migration(migrations.Migration):
    dependencies = [("gameplay", "0295_sync_arena_trial_f31_35_difficulty")]
    operations = [
        migrations.RunPython(backfill_real_manor_last_active_at, migrations.RunPython.noop, atomic=True),
    ]
