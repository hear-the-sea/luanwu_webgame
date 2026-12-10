"""将存量未压缩的 BattleReport.rounds 批量迁移为紧凑 zlib 二进制存储。

使用方式：
    python manage.py compress_battle_reports --dry-run
    python manage.py compress_battle_reports --batch-size 100
    python manage.py compress_battle_reports --batch-size 100 --max-batches 50
"""

from __future__ import annotations

import json
from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import transaction

from battle.models import BattleReport
from battle.report_compaction import compact_rounds_for_storage, compress_rounds_payload


class Command(BaseCommand):
    help = "将历史未压缩战报的 rounds 批量裁剪并压缩到 rounds_compressed 列"

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="仅统计待压缩战报数量与抽样体积，不写入数据库",
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=100,
            help="每批处理的战报条数（默认 100）",
        )
        parser.add_argument(
            "--max-batches",
            type=int,
            default=0,
            help="最大批次数；0 表示持续处理至全部完成（默认 0）",
        )

    def handle(self, *args: object, **options: Any) -> None:
        dry_run = bool(options["dry_run"])
        batch_size = int(options["batch_size"])
        max_batches = int(options["max_batches"])
        if batch_size < 1:
            raise CommandError("batch-size must be at least 1")
        if max_batches < 0:
            raise CommandError("max-batches must be non-negative")

        if dry_run:
            self.stdout.write(self.style.WARNING("=== 模拟运行模式，不会写入数据库 ==="))

        last_pk = 0
        batches_processed = 0
        scanned_rows = 0
        compressed_rows = 0
        skipped_empty_rows = 0
        raw_bytes_total = 0
        compressed_bytes_total = 0

        while True:
            if max_batches and batches_processed >= max_batches:
                break
            rows = list(
                BattleReport.objects.filter(pk__gt=last_pk, rounds_compressed__isnull=True)
                .only("pk", "rounds", "rounds_compressed")
                .order_by("pk")[:batch_size]
            )
            if not rows:
                break

            batches_processed += 1
            pending_updates: list[tuple[int, bytes, int]] = []
            for report in rows:
                last_pk = int(report.pk)
                scanned_rows += 1
                raw_rounds = report.__dict__.get("rounds")
                if not raw_rounds or not isinstance(raw_rounds, list):
                    skipped_empty_rows += 1
                    continue

                raw_size = len(json.dumps(raw_rounds, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                compacted = compact_rounds_for_storage(raw_rounds)
                compressed_blob = compress_rounds_payload(compacted)
                if compressed_blob is None:
                    skipped_empty_rows += 1
                    continue

                if dry_run:
                    raw_bytes_total += raw_size
                    compressed_bytes_total += len(compressed_blob)
                    compressed_rows += 1
                else:
                    pending_updates.append((int(report.pk), compressed_blob, raw_size))

            if pending_updates:
                with transaction.atomic():
                    for report_pk, compressed_blob, raw_size in pending_updates:
                        updated = BattleReport.objects.filter(
                            pk=report_pk,
                            rounds_compressed__isnull=True,
                        ).update(
                            rounds=[],
                            rounds_compressed=compressed_blob,
                        )
                        if updated:
                            raw_bytes_total += raw_size
                            compressed_bytes_total += len(compressed_blob)
                            compressed_rows += 1

            if len(rows) < batch_size:
                break

        ratio_pct = ((1.0 - (compressed_bytes_total / raw_bytes_total)) * 100.0) if raw_bytes_total else 0.0
        verb = "将压缩" if dry_run else "已压缩"
        self.stdout.write(
            self.style.SUCCESS(
                f"{verb}战报 {compressed_rows} 条（扫描 {scanned_rows} 条，跳过空回合 {skipped_empty_rows} 条，"
                f"批次 {batches_processed}）：原始 JSON {raw_bytes_total / 1024 / 1024:.2f} MiB -> "
                f"压缩后 {compressed_bytes_total / 1024 / 1024:.2f} MiB（节省 {ratio_pct:.1f}%）"
            )
        )
