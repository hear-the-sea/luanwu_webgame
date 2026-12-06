from __future__ import annotations

from datetime import date

from django.core.management.base import BaseCommand

from gameplay.services.arena.ladder_settlement import settle_arena_ladder_daily, settle_expired_ladder_seasons
from gameplay.services.arena.ladder_virtual import sync_arena_ladder_virtual_pool


class Command(BaseCommand):
    help = "手动触发群雄逐鹿排位赛每日结算、赛季结算或虚拟玩家池同步。"

    def add_arguments(self, parser):
        parser.add_argument("--daily", action="store_true", help="结算上一自然日（或指定日期）的每日段位奖励")
        parser.add_argument("--date", type=str, default="", help="指定日结日期 YYYY-MM-DD（配合 --daily）")
        parser.add_argument("--season", action="store_true", help="结算已到期的 45 天赛季并软重置")
        parser.add_argument("--sync-bots", action="store_true", help="同步 500 名虚拟玩家排位池与模拟对局")
        parser.add_argument("--batch", type=int, default=0, help="覆写单次虚拟玩家创建与同步批次上限")
        parser.add_argument("--full", action="store_true", help="一次性按目标规模（300+200）完整补齐虚拟玩家池")

    def handle(self, *args, **options):
        run_all = not (options["daily"] or options["season"] or options["sync_bots"])
        if options["daily"] or run_all:
            target = date.fromisoformat(options["date"]) if options["date"] else None
            res = settle_arena_ladder_daily(target_date=target)
            self.stdout.write(self.style.SUCCESS(f"daily_settlement={res}"))
        if options["season"] or run_all:
            res = settle_expired_ladder_seasons()
            self.stdout.write(self.style.SUCCESS(f"season_settlement={res}"))
        if options["sync_bots"] or run_all:
            kwargs = {}
            if options["full"]:
                kwargs["creation_batch_limit"] = 300
                kwargs["sync_batch_limit"] = 300
            elif int(options["batch"] or 0) > 0:
                kwargs["creation_batch_limit"] = int(options["batch"])
                kwargs["sync_batch_limit"] = int(options["batch"])
            res = sync_arena_ladder_virtual_pool(**kwargs)
            self.stdout.write(self.style.SUCCESS(f"virtual_sync={res}"))
