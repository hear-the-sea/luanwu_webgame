from __future__ import annotations

import random
import re
from dataclasses import dataclass
from typing import Any

from django.core.management.base import BaseCommand, CommandParser
from django.db import IntegrityError, transaction

from core.utils.db_locks import self_lock_targets
from gameplay.models import Manor
from gameplay.services.manor.naming import is_manor_name_available, validate_manor_name
from gameplay.services.virtual_player_core.identity import (
    ManorNameDiversityTracker,
    extract_manor_name_stem,
    generate_unique_manor_name,
    is_legacy_or_robotic_manor_name,
)


@dataclass(frozen=True)
class RenameCandidate:
    manor_id: int
    old_name: str
    new_name: str
    prestige_band: str
    is_ladder_dedicated: bool
    reason: str


def _resolve_bot_band(manor: Manor) -> str:
    profile = getattr(manor, "bot_profile", None)
    if profile is None:
        return "middle"
    for attr in ("current_prestige_band", "target_prestige_band", "prestige_band"):
        value = str(getattr(profile, attr, "") or "").strip()
        if value:
            return value
    return "middle"


def plan_virtual_player_renames(
    *,
    scope: str = "legacy",
    include_ordinary: bool = True,
    include_ladder: bool = True,
    limit: int | None = None,
    seed: int = 20261206,
) -> tuple[int, list[RenameCandidate]]:
    """计算虚拟庄园换名计划（纯读不落库），严格排除真实玩家并防止全名与词根冲突。"""
    real_names = [
        str(name).strip()
        for name in Manor.objects.filter(bot_profile__isnull=True).exclude(name="").values_list("name", flat=True)
        if name and str(name).strip()
    ]
    all_bot_manors = list(
        Manor.objects.filter(bot_profile__isnull=False)
        .select_related("bot_profile")
        .only(
            "id",
            "name",
            "bot_profile__prestige_band",
            "bot_profile__target_prestige_band",
            "bot_profile__current_prestige_band",
            "bot_profile__is_ladder_dedicated",
        )
        .order_by("id")
    )

    occupied_names_lower: set[str] = {name.lower() for name in real_names}
    occupied_stems: set[str] = {stem for name in real_names if (stem := extract_manor_name_stem(name))}
    seen_kept_stems: set[str] = set(occupied_stems)
    diversity_tracker = ManorNameDiversityTracker.from_names(real_names)

    for bot_manor in all_bot_manors:
        cleaned = str(bot_manor.name or "").strip()
        if cleaned:
            occupied_names_lower.add(cleaned.lower())

    targets: list[tuple[Manor, str, bool, str]] = []
    scanned_count = 0
    for bot_manor in all_bot_manors:
        is_ladder = bool(bot_manor.bot_profile.is_ladder_dedicated)
        if is_ladder and not include_ladder:
            cleaned = str(bot_manor.name or "").strip()
            if cleaned:
                diversity_tracker.add(cleaned)
                if stem := extract_manor_name_stem(cleaned):
                    seen_kept_stems.add(stem)
                    occupied_stems.add(stem)
            continue
        if not is_ladder and not include_ordinary:
            cleaned = str(bot_manor.name or "").strip()
            if cleaned:
                diversity_tracker.add(cleaned)
                if stem := extract_manor_name_stem(cleaned):
                    seen_kept_stems.add(stem)
                    occupied_stems.add(stem)
            continue

        scanned_count += 1
        cleaned = str(bot_manor.name or "").strip()
        band = _resolve_bot_band(bot_manor)
        stem = extract_manor_name_stem(cleaned)

        if scope == "all":
            targets.append((bot_manor, band, is_ladder, "all"))
            continue

        if is_legacy_or_robotic_manor_name(cleaned, prestige_band=band):
            targets.append((bot_manor, band, is_ladder, "legacy_pattern"))
        elif stem and stem in seen_kept_stems:
            targets.append((bot_manor, band, is_ladder, "duplicate_stem"))
        else:
            if cleaned:
                diversity_tracker.add(cleaned)
            if stem:
                seen_kept_stems.add(stem)
                occupied_stems.add(stem)

    if limit is not None and limit >= 0:
        targets = targets[:limit]

    rng = random.Random(seed)
    plan: list[RenameCandidate] = []
    for bot_manor, band, is_ladder, reason in targets:
        new_name = generate_unique_manor_name(
            rng,
            existing_names_lower=occupied_names_lower,
            existing_stems=occupied_stems,
            prestige_band=band,
            validator=validate_manor_name,
            diversity_tracker=diversity_tracker,
        )
        occupied_names_lower.add(new_name.lower())
        new_stem = extract_manor_name_stem(new_name)
        if new_stem:
            occupied_stems.add(new_stem)
        plan.append(
            RenameCandidate(
                manor_id=bot_manor.id,
                old_name=str(bot_manor.name or "").strip(),
                new_name=new_name,
                prestige_band=band,
                is_ladder_dedicated=is_ladder,
                reason=reason,
            )
        )
    return scanned_count, plan


def apply_virtual_player_renames(
    plan: list[RenameCandidate],
    *,
    seed: int = 20261206,
) -> tuple[int, int]:
    """逐条在行锁事务内安全落地换名；遇并发重名自动重试生成新名。"""
    if not plan:
        return 0, 0

    existing_names_raw = [
        str(name).strip()
        for name in Manor.objects.exclude(name="").values_list("name", flat=True)
        if name and str(name).strip()
    ]
    occupied_names_lower = {name.lower() for name in existing_names_raw}
    occupied_stems = {stem for name in existing_names_raw if (stem := extract_manor_name_stem(name))}
    diversity_tracker = ManorNameDiversityTracker.from_names(existing_names_raw)
    rng = random.Random(f"apply:{seed}")

    updated_count = 0
    skipped_count = 0
    for item in plan:
        candidate = item.new_name
        saved = False
        for attempt in range(10):
            if attempt > 0:
                candidate = generate_unique_manor_name(
                    rng,
                    existing_names_lower=occupied_names_lower,
                    existing_stems=occupied_stems,
                    prestige_band=item.prestige_band,
                    validator=validate_manor_name,
                    diversity_tracker=diversity_tracker,
                )
            try:
                with transaction.atomic():
                    locked_manor = (
                        Manor.objects.select_for_update(of=self_lock_targets())
                        .filter(pk=item.manor_id, bot_profile__isnull=False)
                        .first()
                    )
                    if locked_manor is None:
                        skipped_count += 1
                        saved = True
                        break
                    if not is_manor_name_available(candidate, exclude_manor_id=locked_manor.id):
                        occupied_names_lower.add(candidate.lower())
                        continue
                    locked_manor.name = candidate
                    locked_manor.save(update_fields=["name"])
                    occupied_names_lower.add(candidate.lower())
                    new_stem = extract_manor_name_stem(candidate)
                    if new_stem:
                        occupied_stems.add(new_stem)
                    updated_count += 1
                    saved = True
                    break
            except IntegrityError:
                occupied_names_lower.add(candidate.lower())
                continue
        if not saved:
            skipped_count += 1
    return updated_count, skipped_count


class Command(BaseCommand):
    help = "预览或批量重命名存量虚拟玩家庄园名称（默认仅预览，不修改数据库；传入 --apply 才写入）。"

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--scope",
            choices=("legacy", "all"),
            default="legacy",
            help="legacy=仅重命名旧模板/百科味/不自然拼接/段位违和/重复词根的虚拟玩家（默认）；all=重命名全部虚拟玩家。",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="实际写入数据库（不传时默认为只读 dry-run 预览）。",
        )
        parser.add_argument(
            "--ladder-only",
            action="store_true",
            help="仅处理排位专属虚拟宿敌。",
        )
        parser.add_argument(
            "--exclude-ladder",
            action="store_true",
            help="跳过排位专属虚拟宿敌，仅处理普通大地图虚拟玩家。",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=None,
            help="最多处理的虚拟玩家数量（便于分批灰度更换）。",
        )
        parser.add_argument(
            "--seed",
            type=int,
            default=20261206,
            help="随机种子，保证预览与执行结果可复现。",
        )
        parser.add_argument(
            "--preview",
            type=int,
            default=30,
            help="终端展示的样本预览行数（默认 30）。",
        )

    def handle(self, *args: object, **options: Any) -> None:
        scope: str = options["scope"]
        apply_changes: bool = bool(options["apply"])
        ladder_only: bool = bool(options["ladder_only"])
        exclude_ladder: bool = bool(options["exclude_ladder"])
        limit: int | None = options["limit"]
        seed: int = int(options["seed"])
        preview_limit: int = max(0, int(options["preview"]))

        if ladder_only and exclude_ladder:
            self.stderr.write(self.style.ERROR("--ladder-only 与 --exclude-ladder 不能同时使用。"))
            raise SystemExit(2)
        if limit is not None and limit < 0:
            self.stderr.write(self.style.ERROR("--limit 不能为负数。"))
            raise SystemExit(2)

        include_ordinary = not ladder_only
        include_ladder = not exclude_ladder

        scanned_count, plan = plan_virtual_player_renames(
            scope=scope,
            include_ordinary=include_ordinary,
            include_ladder=include_ladder,
            limit=limit,
            seed=seed,
        )

        mode_label = "APPLY" if apply_changes else "DRY-RUN"
        self.stdout.write(f"[{mode_label}] scope={scope} scanned={scanned_count} matched={len(plan)} seed={seed}")

        if plan and preview_limit > 0:
            self.stdout.write("Preview samples:")
            for item in plan[:preview_limit]:
                kind = "ladder" if item.is_ladder_dedicated else "world"
                self.stdout.write(
                    f"  #{item.manor_id} [{kind}/{item.prestige_band}/{item.reason}] {item.old_name} -> {item.new_name}"
                )
            if len(plan) > preview_limit:
                self.stdout.write(f"  ... ({len(plan) - preview_limit} more)")

        if plan:
            new_names = [item.new_name for item in plan]
            n = len(new_names)
            pure_zh = sum(1 for x in new_names if re.fullmatch(r"[\u4e00-\u9fa5]+", x))
            pure_ascii = sum(1 for x in new_names if x.isascii())
            has_digit = sum(1 for x in new_names if any(c.isdigit() for c in x))
            ends_zy = sum(1 for x in new_names if x.endswith("庄园"))
            self.stdout.write(
                f"Planned distribution ({n}): pure_zh={pure_zh/n:.1%} "
                f"pure_ascii={pure_ascii/n:.1%} mixed={(n-pure_zh-pure_ascii)/n:.1%} "
                f"has_digit={has_digit/n:.1%} ends_庄园={ends_zy/n:.1%}"
            )

        if not apply_changes:
            self.stdout.write(
                self.style.WARNING("Dry-run only: no database rows modified. Re-run with --apply to commit.")
            )
            return

        updated_count, skipped_count = apply_virtual_player_renames(plan, seed=seed)
        self.stdout.write(self.style.SUCCESS(f"Renamed {updated_count} virtual manor(s), skipped {skipped_count}."))
