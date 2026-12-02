from __future__ import annotations

import json
import logging
from pathlib import Path

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError

from core.utils.image_utils import (
    build_deterministic_webp_asset_name,
    compress_and_resize_image,
    is_deterministic_webp_asset_fresh,
    resolve_image_source_path,
    save_deterministic_webp_asset,
)
from core.utils.yaml_loader import ensure_mapping, load_yaml_data
from gameplay.item_categories import resolve_item_taxonomy
from gameplay.models import ItemTemplate
from gameplay.services.equipment_template_sync import synchronize_equipment_templates
from gameplay.services.inventory.core import GRAIN_ITEM_KEY

logger = logging.getLogger(__name__)


def _load_payload(file_path: Path):
    if file_path.suffix.lower() in {".yaml", ".yml"}:
        raw = load_yaml_data(
            file_path,
            logger=logger,
            context="item templates import file",
            default={},
        )
        return ensure_mapping(raw, logger=logger, context="item templates import root")
    with file_path.open("r", encoding="utf-8") as fh:
        if file_path.suffix.lower() == ".json":
            payload = json.load(fh)
            if isinstance(payload, dict):
                return payload
            raise CommandError("JSON payload root must be an object.")
    raise CommandError("Unsupported file type. Use .yaml/.yml/.json")


def _build_item_defaults(entry: dict) -> dict:
    if not isinstance(entry.get("default_bound", False), bool):
        raise CommandError("default_bound 必须为布尔值")
    effect_type = entry.get("effect_type", ItemTemplate.EffectType.RESOURCE_PACK)
    effect_payload = entry.get("effect_payload") or {}
    category, subcategory = resolve_item_taxonomy(
        category=entry.get("category"),
        subcategory=entry.get("subcategory"),
        key=str(entry.get("key") or ""),
        effect_type=effect_type,
        effect_payload=effect_payload if isinstance(effect_payload, dict) else None,
    )
    return {
        "name": entry.get("name"),
        "description": entry.get("description", ""),
        "effect_type": effect_type,
        "category": category,
        "subcategory": subcategory,
        "effect_payload": effect_payload,
        "icon": entry.get("icon", ""),
        "rarity": entry.get("rarity", "gray"),
        "tradeable": entry.get("tradeable", False),
        "default_bound": entry.get("default_bound", False),
        "price": entry.get("price", 0),
        "storage_space": entry.get("storage_space", 1),
        "is_usable": entry.get("is_usable", False),
    }


def _load_item_image(command: BaseCommand, obj: ItemTemplate, entry: dict, image_source_dir: Path) -> None:
    image_filename = entry.get("image")
    if not image_filename:
        return

    image_path = resolve_image_source_path(image_source_dir, image_filename)
    if image_path is None:
        command.stdout.write(
            command.style.WARNING(f"  [NOT FOUND] Image not found: {image_source_dir / image_filename}")
        )
        return

    target_name = build_deterministic_webp_asset_name("items/", image_filename)
    storage = obj.image.storage

    try:
        if is_deterministic_webp_asset_fresh(storage, target_name, image_path):
            stored_name = target_name
        else:
            compressed_file, _new_filename = compress_and_resize_image(
                image_path,
                max_size=(200, 200),
                quality=85,
                convert_to_webp=True,
            )
            stored_name = save_deterministic_webp_asset(storage, target_name, compressed_file, overwrite=True)
        if obj.image.name != stored_name:
            obj.image.name = stored_name
            obj.save(update_fields=["image"])
        command.stdout.write(command.style.SUCCESS(f"  [OK] Loaded item image: {image_filename} -> {stored_name}"))
    except OSError as exc:
        command.stdout.write(command.style.WARNING(f"  [FAIL] Failed to load image {image_filename}: {exc}"))


class Command(BaseCommand):
    help = "Load ItemTemplate definitions from a YAML/JSON file."

    def add_arguments(self, parser):
        parser.add_argument(
            "--file",
            type=str,
            default=str(Path(settings.BASE_DIR) / "data" / "item_templates.yaml"),
            help="Path to YAML/JSON file containing item templates.",
        )
        parser.add_argument(
            "--skip-images",
            action="store_true",
            help="跳过物品图片加载与压缩（适合仅做模板数据同步时）。",
        )
        parser.add_argument(
            "--repair-grain-ledger",
            action="store_true",
            help="同步模板后补建缺失的庄园仓库粮食账本。",
        )

    def handle(self, *args, **options):
        file_path = Path(options["file"])
        if not file_path.exists():
            raise CommandError(f"File {file_path} does not exist.")

        payload = _load_payload(file_path)
        items = payload.get("items") if isinstance(payload, dict) else None
        if not items:
            self.stdout.write(self.style.WARNING("No items found; nothing to import."))
            return

        image_source_dir = Path(settings.BASE_DIR) / "data" / "images" / "items"
        skip_images = bool(options.get("skip_images"))
        imported_keys: list[str] = []

        for entry in items:
            key = entry.get("key")
            name = entry.get("name")
            if not key or not name:
                self.stdout.write(self.style.WARNING(f"Skip entry {entry}: missing key or name."))
                continue

            obj, created = ItemTemplate.objects.update_or_create(key=key, defaults=_build_item_defaults(entry))
            imported_keys.append(obj.key)
            if not skip_images:
                _load_item_image(self, obj, entry, image_source_dir)

            action = "Created" if created else "Updated"
            self.stdout.write(f"{action} item template {obj.key}")

        sync_report = synchronize_equipment_templates(imported_keys)
        if sync_report.changed:
            self.stdout.write(
                self.style.SUCCESS(
                    "Synchronized equipment templates "
                    f"(updated={sync_report.gear_templates_updated}, "
                    f"aliases={sync_report.item_aliases_merged}, "
                    f"guests={sync_report.guests_reconciled})"
                )
            )

        # 默认不隐式执行全库修复；bootstrap_game_data 会显式开启该参数，
        # 保持一键部署的既有行为。
        if options.get("repair_grain_ledger") and GRAIN_ITEM_KEY in imported_keys:
            call_command("repair_grain_warehouse_ledger", verbosity=0)
