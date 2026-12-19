"""同步去重后的 3 个道具专属图标到 ItemTemplate.image。"""

from __future__ import annotations

from importlib import import_module

from django.db import migrations, transaction

_tiangong = import_module("gameplay.migrations.0348_tiangong_weicheng_mission")

DEDUPLICATED_ITEM_IMAGES: dict[str, str] = {
    "upgrade_speedup_card": "upgrade_speedup_card.png",
    "xiaozhao_recruit_scroll": "xiaozhao_recruit_scroll.png",
    "mission_chest_v3_surname_legend_li": "surname_li/li_chest.webp",
}


def sync_deduplicated_item_images(apps, schema_editor) -> None:
    database = schema_editor.connection.alias
    items = apps.get_model("gameplay", "ItemTemplate").objects.using(database)
    existing_keys = set(items.filter(key__in=DEDUPLICATED_ITEM_IMAGES).values_list("key", flat=True))
    if not existing_keys:
        return

    with transaction.atomic(using=database):
        for key, relative_source in DEDUPLICATED_ITEM_IMAGES.items():
            if key not in existing_keys:
                continue
            target_name = _tiangong._ensure_deterministic_webp(
                kind="items",
                relative_source=relative_source,
                max_size=(200, 200),
            )
            items.filter(key=key).update(image=target_name)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0389_alter_resourceevent_reason_raid_loot_loss"),
    ]

    operations = [
        migrations.RunPython(sync_deduplicated_item_images, migrations.RunPython.noop),
    ]
