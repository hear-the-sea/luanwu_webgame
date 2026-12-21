"""将「雪夜红袍客」任务排序调整到「富贵山庄」(3) 与「英雄救美」(5) 之间（display_order=4）。"""

from __future__ import annotations

from typing import Any

from django.db import migrations, transaction

NEW_ORDERS: tuple[tuple[str, int], ...] = (
    ("xueye_hongpaoke", 4),
    ("yingxiong_jiumei", 5),
    ("wulongshan", 6),
    ("wagangzhai", 7),
    ("biwu_zhaoqin", 8),
    ("jiguanshou_chuxian", 9),
    ("taozi_fenban", 10),
    ("yaolu_hujing", 11),
    ("qiuxi_duan_queqiao", 12),
)

OLD_ORDERS: tuple[tuple[str, int], ...] = (
    ("yingxiong_jiumei", 4),
    ("wulongshan", 5),
    ("wagangzhai", 6),
    ("biwu_zhaoqin", 7),
    ("jiguanshou_chuxian", 8),
    ("taozi_fenban", 9),
    ("yaolu_hujing", 10),
    ("qiuxi_duan_queqiao", 11),
    ("xueye_hongpaoke", 12),
)


def _apply_orders(apps: Any, schema_editor: Any, orders: tuple[tuple[str, int], ...]) -> None:
    database = schema_editor.connection.alias
    MissionTemplate = apps.get_model("gameplay", "MissionTemplate")
    with transaction.atomic(using=database):
        for key, display_order in orders:
            MissionTemplate.objects.using(database).filter(key=key).update(display_order=display_order)


def apply_new_order(apps: Any, schema_editor: Any) -> None:
    _apply_orders(apps, schema_editor, NEW_ORDERS)


def revert_new_order(apps: Any, schema_editor: Any) -> None:
    _apply_orders(apps, schema_editor, OLD_ORDERS)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0398_revert_attendant_avatar"),
    ]

    operations = [
        migrations.RunPython(apply_new_order, revert_new_order, atomic=True),
    ]
