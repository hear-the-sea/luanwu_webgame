from __future__ import annotations

from django.core.management.base import BaseCommand

from gameplay.services.runtime_configs import format_runtime_config_summary, reload_runtime_configs


class Command(BaseCommand):
    help = "刷新运行期 YAML 配置缓存（商铺/乱舞商城/拍卖/仓库/锻造/生产/门客成长/竞技场/交易/帮会/监牢招降）。"

    def handle(self, *args, **options):
        summary = reload_runtime_configs()
        self.stdout.write(self.style.SUCCESS(f"[OK] 运行期配置已刷新: {format_runtime_config_summary(summary)}"))
        self.stderr.write(
            self.style.WARNING(
                "提示：仅刷新当前进程内存缓存；多进程/Docker 部署须重启受影响的应用容器，"
                "导入期固化配置（如 data/virtual_player_names.yaml）亦须重启进程生效。"
            )
        )
