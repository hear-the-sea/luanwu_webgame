"""按当前活跃真人玩家数量同步大地图野外资源点。"""

from __future__ import annotations

from django.core.management.base import BaseCommand

from gameplay.services.resource_nodes import sync_map_resource_nodes


class Command(BaseCommand):
    help = "按当前7日活跃真人玩家数量动态刷新大地图野外资源点"

    def handle(self, *args, **options) -> None:
        summary = sync_map_resource_nodes()
        self.stdout.write(
            self.style.SUCCESS(
                f"同步完成：活跃真人={summary['active_humans']}，"
                f"目标总数={summary['target_total']}，"
                f"新增={summary['created_count']}，"
                f"过期下架={summary['expired_count']}，"
                f"缩容下架={summary.get('trimmed_count', 0)}，"
                f"当前隐士点={summary['active_hermit_count']}"
            )
        )
