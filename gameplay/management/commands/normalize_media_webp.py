"""将历史媒体字段中的非 WebP 或超尺寸图片安全归一化为受控尺寸的 WebP。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from django.core.cache import cache
from django.core.management.base import BaseCommand
from PIL import Image

from battle.models import TroopTemplate
from core.utils.image_utils import clear_preferred_webp_cache, convert_image_content_to_webp
from gameplay.models import ItemTemplate
from gameplay.services.utils.template_cache import clear_troop_template_caches
from guests.models import GuestTemplate


@dataclass(frozen=True)
class _TargetSpec:
    label: str
    model: type[Any]
    field_name: str
    max_size: tuple[int, int]


_TARGET_SPECS: tuple[_TargetSpec, ...] = (
    _TargetSpec("items", ItemTemplate, "image", (200, 200)),
    _TargetSpec("guests", GuestTemplate, "avatar", (400, 400)),
    _TargetSpec("troops", TroopTemplate, "avatar", (300, 300)),
)


def _is_compliant_webp(storage: Any, name: str, max_size: tuple[int, int]) -> bool:
    if not name.lower().endswith(".webp") or not storage.exists(name):
        return False
    try:
        with storage.open(name, "rb") as file_obj:
            with Image.open(file_obj) as image:
                return image.format == "WEBP" and image.width <= max_size[0] and image.height <= max_size[1]
    except (OSError, ValueError):
        return False


def _target_webp_name(old_name: str) -> str:
    posix_path = PurePosixPath(old_name.replace("\\", "/"))
    if posix_path.suffix.lower() == ".webp":
        return str(posix_path.with_name(f"{posix_path.stem}_opt.webp"))
    return str(posix_path.with_suffix(".webp"))


class Command(BaseCommand):
    help = "扫描并归一化数据库中仍指向非 WebP 或超尺寸的媒体图片（默认仅预览，加 --apply 生效）。"

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply",
            action="store_true",
            help="写入优化后的 WebP 并更新数据库路径；默认仅预览不写入。",
        )
        parser.add_argument(
            "--models",
            nargs="+",
            choices=[spec.label for spec in _TARGET_SPECS],
            default=[spec.label for spec in _TARGET_SPECS],
            help="仅处理指定模型类型（items / guests / troops）。",
        )
        parser.add_argument(
            "--quality",
            type=int,
            default=85,
            help="WebP 压缩质量（1-100，默认 85）。",
        )

    def handle(self, *args, **options):
        apply_changes = bool(options["apply"])
        selected_labels = set(options["models"])
        quality = max(1, min(100, int(options["quality"])))

        checked = skipped = planned = updated = missing = failed = 0
        updated_labels: set[str] = set()

        for spec in _TARGET_SPECS:
            if spec.label not in selected_labels:
                continue
            queryset = spec.model.objects.only("pk", spec.field_name).order_by("pk")
            for obj in queryset.iterator(chunk_size=500):
                checked += 1
                field_file = getattr(obj, spec.field_name)
                old_name = (field_file.name or "").strip() if field_file else ""
                if not old_name:
                    skipped += 1
                    continue

                storage = field_file.storage
                if not storage.exists(old_name):
                    missing += 1
                    continue

                if _is_compliant_webp(storage, old_name, spec.max_size):
                    skipped += 1
                    continue

                target_name = _target_webp_name(old_name)
                can_reuse = _is_compliant_webp(storage, target_name, spec.max_size)

                if not apply_changes:
                    planned += 1
                    mode = "reuse" if can_reuse else "convert"
                    self.stdout.write(f"[DRY RUN][{spec.label}:{obj.pk}][{mode}] {old_name} -> {target_name}")
                    continue

                try:
                    final_name = target_name
                    if not can_reuse:
                        with storage.open(old_name, "rb") as source_file:
                            content, _ = convert_image_content_to_webp(
                                source_file,
                                PurePosixPath(old_name).name,
                                max_size=spec.max_size,
                                quality=quality,
                            )
                        final_name = storage.save(target_name, content)
                    rows = spec.model.objects.filter(
                        pk=obj.pk,
                        **{spec.field_name: old_name},
                    ).update(**{spec.field_name: final_name})
                    if rows:
                        updated += rows
                        updated_labels.add(spec.label)
                        self.stdout.write(
                            self.style.SUCCESS(f"[UPDATED][{spec.label}:{obj.pk}] {old_name} -> {final_name}")
                        )
                except (OSError, ValueError) as exc:
                    failed += 1
                    self.stdout.write(self.style.WARNING(f"[FAILED][{spec.label}:{obj.pk}] {old_name}: {exc}"))

        if apply_changes and updated:
            clear_preferred_webp_cache()
            if "guests" in updated_labels:
                cache.delete("battle:guest_templates")
            if "troops" in updated_labels:
                clear_troop_template_caches()

        self.stdout.write(
            f"媒体 WebP 归一化完成：checked={checked}, skipped={skipped}, "
            f"planned={planned}, updated={updated}, missing={missing}, failed={failed}"
        )
