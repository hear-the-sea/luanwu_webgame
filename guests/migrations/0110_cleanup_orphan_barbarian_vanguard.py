"""清理全仓库无引用且无任何实例的孤立敌将模板 task_barbarian_vanguard。"""

from __future__ import annotations

from typing import Any

from django.db import migrations, transaction

ORPHAN_GUEST_KEY = "task_barbarian_vanguard"
RESTORE_DEFAULTS = {
    "name": "蛮族先锋统领",
    "archetype": "military",
    "rarity": "red",
    "recruitable": False,
    "default_gender": "male",
    "base_attack": 228,
    "base_intellect": 104,
    "base_defense": 188,
    "base_agility": 136,
    "base_luck": 82,
    "base_hp": 2400,
}


def cleanup_orphan_barbarian_vanguard(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    GuestTemplate = apps.get_model("guests", "GuestTemplate")
    Guest = apps.get_model("guests", "Guest")
    WorldUniqueGuest = apps.get_model("guests", "WorldUniqueGuest")
    RecruitmentPoolEntry = apps.get_model("guests", "RecruitmentPoolEntry")
    RecruitmentCandidate = apps.get_model("guests", "RecruitmentCandidate")
    JailPrisoner = apps.get_model("gameplay", "JailPrisoner")

    with transaction.atomic(using=database):
        template = GuestTemplate.objects.using(database).filter(key=ORPHAN_GUEST_KEY).first()
        if template is None:
            return
        in_use = (
            Guest.objects.using(database).filter(template_id=template.pk).exists()
            or JailPrisoner.objects.using(database).filter(guest_template_id=template.pk).exists()
            or WorldUniqueGuest.objects.using(database).filter(template_id=template.pk).exists()
            or RecruitmentPoolEntry.objects.using(database).filter(template_id=template.pk).exists()
            or RecruitmentCandidate.objects.using(database).filter(template_id=template.pk).exists()
        )
        if not in_use:
            template.delete(using=database)


def restore_orphan_barbarian_vanguard(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    GuestTemplate = apps.get_model("guests", "GuestTemplate")
    with transaction.atomic(using=database):
        GuestTemplate.objects.using(database).get_or_create(key=ORPHAN_GUEST_KEY, defaults=RESTORE_DEFAULTS)


class Migration(migrations.Migration):
    dependencies = [
        ("guests", "0109_rebalance_thunder_and_red_lotus_skills"),
        ("gameplay", "0334_sync_all_skill_book_rarity_icons"),
    ]

    operations = [
        migrations.RunPython(cleanup_orphan_barbarian_vanguard, restore_orphan_barbarian_vanguard, atomic=True),
    ]
