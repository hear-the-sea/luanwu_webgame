from __future__ import annotations

import json
from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from gameplay.models import BotProfile, Manor
from gameplay.services.virtual_player_core.config import load_virtual_player_v2_config
from gameplay.services.virtual_player_core.profile_store import (
    list_mismatched_v2_prestige_band_profile_ids,
    sync_current_prestige_band_from_manor,
)
from guests.models import GearItem, Guest, GuestStatus
from guests.services.training import MAX_GUEST_LEVEL, auto_allocate_bot_manor_guest_points_locked, ensure_auto_training

_ACTIVE_STATES = (BotProfile.State.ACTIVE, BotProfile.State.SLOWING)


class Command(BaseCommand):
    help = (
        "幂等治理虚拟玩家存量培养数据（修正 V2 声望段位漂移、分配历史积压自由属性点、"
        "清理无主装备孤儿、按需重启缺失自动练功定时器）；默认 dry-run，需显式 --apply 才落库。"
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--apply",
            action="store_true",
            help="实际执行数据库修复（默认仅干跑统计）",
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=200,
            help="单批处理条数（1~1000，默认 200）",
        )
        parser.add_argument(
            "--restart-auto-training",
            action="store_true",
            help="在 --apply 模式下同步为缺失自动练功定时器的活跃/减速普通虚拟玩家门客重启自动练功",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        apply_changes = bool(options["apply"])
        batch_size = int(options["batch_size"])
        restart_auto_training = bool(options["restart_auto_training"])
        if batch_size < 1 or batch_size > 1000:
            raise CommandError("--batch-size 必须在 1 到 1000 之间")

        now = timezone.now()
        v2_config = load_virtual_player_v2_config()
        if v2_config is None:
            raise CommandError("bot_development_v2 未配置，无法执行声望段位校验")

        prestige_summary = self._repair_prestige_bands(
            apply_changes=apply_changes,
            batch_size=batch_size,
            config=v2_config,
        )
        points_summary = self._repair_unallocated_attribute_points(
            apply_changes=apply_changes,
            batch_size=batch_size,
            now=now,
        )
        gear_summary = self._cleanup_orphan_virtual_gears(
            apply_changes=apply_changes,
            batch_size=batch_size,
        )
        training_summary = self._restart_missing_auto_training(
            apply_changes=apply_changes and restart_auto_training,
            batch_size=batch_size,
            now=now,
        )

        payload = {
            "mode": "apply" if apply_changes else "dry_run",
            "restart_auto_training": restart_auto_training,
            "prestige_bands": prestige_summary,
            "attribute_points": points_summary,
            "orphan_gear": gear_summary,
            "auto_training": training_summary,
        }
        self.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2))

    def _repair_prestige_bands(
        self,
        *,
        apply_changes: bool,
        batch_size: int,
        config: Any,
    ) -> dict[str, int]:
        mismatched_total = 0
        repaired = 0
        locked_skipped = 0
        seen_ids: set[int] = set()

        while True:
            batch_ids = list_mismatched_v2_prestige_band_profile_ids(
                limit=batch_size,
                config=config,
            )
            fresh_ids = [pid for pid in batch_ids if pid not in seen_ids]
            if not fresh_ids:
                break
            seen_ids.update(fresh_ids)
            mismatched_total += len(fresh_ids)
            if not apply_changes:
                if len(batch_ids) < batch_size:
                    break
                # dry-run 模式直接全量计数剩余不匹配项避免重复扫同批
                extra_count = self._count_all_mismatched_v2_prestige_bands(config=config)
                mismatched_total = extra_count
                break

            for profile_id in fresh_ids:
                result = sync_current_prestige_band_from_manor(
                    profile_id,
                    config=config,
                    skip_locked=True,
                )
                if result.changed:
                    repaired += 1
                elif result.reason == "missing_or_locked":
                    locked_skipped += 1

        return {
            "mismatched_found": mismatched_total,
            "repaired": repaired,
            "locked_skipped": locked_skipped,
        }

    def _count_all_mismatched_v2_prestige_bands(self, *, config: Any) -> int:
        from django.db.models import Q

        correctly_classified = Q()
        for band in config.bands:
            membership = Q(
                current_prestige_band=band.name,
                manor__prestige__gte=band.lower_inclusive,
            )
            if band.upper_exclusive is not None:
                membership &= Q(manor__prestige__lt=band.upper_exclusive)
            correctly_classified |= membership
        return (
            BotProfile.objects.filter(engine_version=2, is_ladder_dedicated=False).exclude(correctly_classified).count()
        )

    def _repair_unallocated_attribute_points(
        self,
        *,
        apply_changes: bool,
        batch_size: int,
        now: Any,
    ) -> dict[str, int]:
        active_bot_manor_subquery = BotProfile.objects.filter(
            is_ladder_dedicated=False,
            state__in=_ACTIVE_STATES,
        ).values("manor_id")
        backlog_qs = Guest.objects.filter(
            manor_id__in=active_bot_manor_subquery,
            attribute_points__gt=0,
        )
        guests_found = backlog_qs.count()
        points_found = int(backlog_qs.aggregate(total=Sum("attribute_points")).get("total") or 0)
        profile_ids = list(
            BotProfile.objects.filter(
                is_ladder_dedicated=False,
                state__in=_ACTIVE_STATES,
                manor_id__in=backlog_qs.values("manor_id").distinct(),
            )
            .order_by("id")
            .values_list("id", flat=True)
        )
        if not apply_changes or not profile_ids:
            return {
                "profiles_found": len(profile_ids),
                "guests_found": guests_found,
                "points_found": points_found,
                "profiles_updated": 0,
                "guests_updated": 0,
                "locked_skipped": 0,
            }

        profiles_updated = 0
        guests_updated = 0
        locked_skipped = 0
        for start in range(0, len(profile_ids), batch_size):
            chunk = profile_ids[start : start + batch_size]
            for profile_id in chunk:
                with transaction.atomic():
                    profile = (
                        BotProfile.objects.select_for_update(skip_locked=True)
                        .filter(pk=profile_id, is_ladder_dedicated=False, state__in=_ACTIVE_STATES)
                        .first()
                    )
                    if profile is None:
                        locked_skipped += 1
                        continue
                    locked_manor = Manor.objects.select_for_update().get(pk=profile.manor_id)
                    updated_count = auto_allocate_bot_manor_guest_points_locked(locked_manor)
                    if updated_count > 0:
                        profiles_updated += 1
                        guests_updated += updated_count
                        if profile.last_strength_increase_at is None or profile.last_strength_increase_at < now:
                            profile.last_strength_increase_at = now
                            profile.save(update_fields=["last_strength_increase_at", "updated_at"])

        return {
            "profiles_found": len(profile_ids),
            "guests_found": guests_found,
            "points_found": points_found,
            "profiles_updated": profiles_updated,
            "guests_updated": guests_updated,
            "locked_skipped": locked_skipped,
        }

    def _cleanup_orphan_virtual_gears(
        self,
        *,
        apply_changes: bool,
        batch_size: int,
    ) -> dict[str, int]:
        bot_manor_subquery = BotProfile.objects.values("manor_id")
        orphan_qs = GearItem.objects.filter(
            manor_id__in=bot_manor_subquery,
            guest__isnull=True,
            inventory_backed=False,
        )
        found = orphan_qs.count()
        if not apply_changes or found == 0:
            return {"found": found, "deleted": 0}

        deleted = 0
        while True:
            batch_ids = list(orphan_qs.order_by("id").values_list("id", flat=True)[:batch_size])
            if not batch_ids:
                break
            with transaction.atomic():
                count_deleted, _ = GearItem.objects.filter(
                    pk__in=batch_ids,
                    guest__isnull=True,
                    inventory_backed=False,
                ).delete()
            deleted += int(count_deleted)

        return {"found": found, "deleted": deleted}

    def _restart_missing_auto_training(
        self,
        *,
        apply_changes: bool,
        batch_size: int,
        now: Any,
    ) -> dict[str, int]:
        active_bot_manor_subquery = BotProfile.objects.filter(
            is_ladder_dedicated=False,
            state__in=_ACTIVE_STATES,
        ).values("manor_id")
        missing_qs = Guest.objects.filter(
            manor_id__in=active_bot_manor_subquery,
            status=GuestStatus.IDLE,
            level__lt=MAX_GUEST_LEVEL,
            training_complete_at__isnull=True,
        )
        found = missing_qs.count()
        if not apply_changes or found == 0:
            return {"found": found, "restarted": 0}

        restarted = 0
        last_id = 0
        while True:
            guests = list(missing_qs.filter(id__gt=last_id).order_by("id")[:batch_size])
            if not guests:
                break
            last_id = int(guests[-1].pk)
            for guest in guests:
                if ensure_auto_training(guest, now=now):
                    restarted += 1

        return {"found": found, "restarted": restarted}
