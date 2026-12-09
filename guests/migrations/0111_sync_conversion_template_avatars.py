"""将存量绿转蓝/蓝转紫转换模板的头像与源门客模板同步，并清理存量非易容转换门客因空模板写入的旧随机头像。"""

from __future__ import annotations

from typing import Any

from django.core.cache import cache
from django.db import migrations, transaction

from guests.constants import RARITY_CONVERSION_TEMPLATE_KEY_PREFIX


def _extract_source_template_id(conversion_key: str) -> int | None:
    if not conversion_key.startswith(RARITY_CONVERSION_TEMPLATE_KEY_PREFIX):
        return None
    suffix = conversion_key.rsplit("_", 1)[-1]
    if not suffix.isdigit():
        return None
    return int(suffix)


def sync_rarity_conversion_avatars(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    Guest = apps.get_model("guests", "Guest")
    GuestTemplate = apps.get_model("guests", "GuestTemplate")

    with transaction.atomic(using=database):
        conversion_templates = list(
            GuestTemplate.objects.using(database)
            .select_for_update()
            .filter(key__startswith=RARITY_CONVERSION_TEMPLATE_KEY_PREFIX)
            .order_by("pk")
        )
        if not conversion_templates:
            return

        source_ids = {
            source_id
            for template in conversion_templates
            if (source_id := _extract_source_template_id(str(template.key or ""))) is not None
        }
        sources_by_id = {
            source.pk: source
            for source in GuestTemplate.objects.using(database).filter(pk__in=source_ids).only("id", "avatar")
        }

        templates_to_update: list[Any] = []
        synced_template_ids: list[int] = []
        for template in conversion_templates:
            source_id = _extract_source_template_id(str(template.key or ""))
            if source_id is None:
                continue
            source = sources_by_id.get(source_id)
            if source is None:
                continue
            source_avatar = (source.avatar.name if source.avatar else "").strip()
            if not source_avatar:
                continue
            synced_template_ids.append(int(template.pk))
            current_avatar = (template.avatar.name if template.avatar else "").strip()
            if current_avatar != source_avatar:
                template.avatar = source_avatar
                templates_to_update.append(template)

        if templates_to_update:
            GuestTemplate.objects.using(database).bulk_update(templates_to_update, ["avatar"], batch_size=500)

        # 清理历史上因转换模板头像为空而被写入随机兜底头像的非易容门客，让其恢复使用同步后的源模板原画。
        if synced_template_ids:
            Guest.objects.using(database).filter(
                template_id__in=synced_template_ids,
                original_avatar_asset_key__isnull=True,
                avatar_override_key="",
                super_disguise_applied=False,
                use_original_avatar=False,
            ).exclude(avatar_asset_key="").update(avatar_asset_key="")

        if templates_to_update:
            transaction.on_commit(lambda: cache.delete("battle:guest_templates"), using=database, robust=True)


class Migration(migrations.Migration):
    dependencies = [
        ("guests", "0110_cleanup_orphan_barbarian_vanguard"),
    ]

    operations = [
        migrations.RunPython(
            sync_rarity_conversion_avatars,
            migrations.RunPython.noop,
            atomic=True,
        ),
    ]
