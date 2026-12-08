from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from common.constants.resources import ResourceType
from gameplay.utils.template_loader import get_item_templates_by_keys
from guests.models import SkillBook

from .report_access import resolve_report_raid_run

if TYPE_CHECKING:
    from .models import BattleReport

_RESOURCE_LABELS = {key: label for key, label in ResourceType.choices}
_RESOURCE_LABELS["guild_contribution"] = "帮会贡献"
_REWARD_RARITIES = frozenset({"default", "black", "gray", "green", "blue", "red", "purple", "orange"})


def _extract_raid_resource_drops(raid_run: Any) -> dict[str, int]:
    drops = {
        str(key): int(amount)
        for key, amount in dict(getattr(raid_run, "loot_resources", {}) or {}).items()
        if int(amount)
    }
    loot_silver = int(getattr(raid_run, "loot_silver", 0) or 0)
    if loot_silver:
        drops["silver"] = drops.get("silver", 0) + loot_silver
    return drops


def _extract_raid_item_drops(raid_run: Any) -> dict[str, int]:
    return {
        str(key): int(amount) for key, amount in dict(getattr(raid_run, "loot_items", {}) or {}).items() if int(amount)
    }


def merge_nonzero_drops(target: dict[str, int], source: dict[str, Any]) -> None:
    for key, amount in source.items():
        if amount:
            target[key] = target.get(key, 0) + int(amount)


def _normalize_reward_rarity(value: Any) -> str:
    rarity = str(value or "default").strip().lower()
    return rarity if rarity in _REWARD_RARITIES else "default"


def load_reward_metadata_maps(
    drop_keys: Iterable[str],
    loss_keys: Iterable[str],
) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    all_keys = {str(key).strip() for key in tuple(drop_keys) + tuple(loss_keys) if str(key).strip()}
    if not all_keys:
        return {}, {}, {}

    item_templates = get_item_templates_by_keys(all_keys)
    item_labels = {key: template.name for key, template in item_templates.items()}
    item_rarities = {
        key: _normalize_reward_rarity(getattr(template, "rarity", None)) for key, template in item_templates.items()
    }
    skill_books = SkillBook.objects.filter(key__in=all_keys).select_related("skill")
    skill_book_labels = {book.key: book.name for book in skill_books}
    for book in skill_books:
        item_rarities.setdefault(book.key, _normalize_reward_rarity(getattr(book.skill, "rarity", None)))
    return item_labels, skill_book_labels, item_rarities


def build_drop_items(
    drops: dict[str, int],
    *,
    item_template_names_by_key: dict[str, str],
    skill_book_names_by_key: dict[str, str],
    rarity_by_key: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    rarity_by_key = rarity_by_key or {}
    return [
        {
            "key": key,
            "label": _RESOURCE_LABELS.get(key)
            or item_template_names_by_key.get(key)
            or skill_book_names_by_key.get(key)
            or "未知奖励",
            "amount": amount,
            "rarity": _normalize_reward_rarity(rarity_by_key.get(key)),
        }
        for key, amount in drops.items()
    ]


def build_reward_context(
    *,
    drops: dict[str, int],
    loss_map: dict[str, int],
    capture_loss_label: str = "",
) -> dict[str, Any]:
    item_template_names, skill_book_names, item_rarities = load_reward_metadata_maps(drops.keys(), loss_map.keys())
    drop_items = build_drop_items(
        drops,
        item_template_names_by_key=item_template_names,
        skill_book_names_by_key=skill_book_names,
        rarity_by_key=item_rarities,
    )
    loss_items = build_drop_items(
        loss_map,
        item_template_names_by_key=item_template_names,
        skill_book_names_by_key=skill_book_names,
        rarity_by_key=item_rarities,
    )
    if capture_loss_label:
        loss_items.append({"key": "captured_guest", "label": capture_loss_label})
    return {
        "drop_items": drop_items,
        "has_drops": bool(drop_items),
        "loss_items": loss_items,
    }


def resolve_display_drops(
    report: "BattleReport",
    *,
    player_won: bool,
    player_side: str,
    raid_run=None,
) -> dict[str, int]:
    battle_type = str(getattr(report, "battle_type", "") or "").strip()
    if raid_run is None and battle_type in {"", "raid"}:
        raid_run = resolve_report_raid_run(report)
    if not raid_run:
        return report.drops or {}

    drops: dict[str, int] = {}
    if not player_won:
        return drops

    if player_side == "attacker":
        merge_nonzero_drops(drops, _extract_raid_resource_drops(raid_run))
        merge_nonzero_drops(drops, _extract_raid_item_drops(raid_run))

    battle_rewards = raid_run.battle_rewards or {}
    exp_fruit = battle_rewards.get("exp_fruit", 0)
    if exp_fruit:
        drops["experience_fruit"] = drops.get("experience_fruit", 0) + int(exp_fruit)

    equipment = battle_rewards.get("equipment", {}) or {}
    merge_nonzero_drops(drops, equipment)
    return drops


def resolve_display_losses(*, player_won: bool, player_side: str, raid_run) -> dict[str, int]:
    if player_won or player_side == "spectator" or not raid_run:
        return {}

    losses: dict[str, int] = {}
    if player_side == "defender":
        merge_nonzero_drops(losses, _extract_raid_resource_drops(raid_run))
        merge_nonzero_drops(losses, _extract_raid_item_drops(raid_run))
    return losses


def resolve_capture_loss_label(*, player_side: str, raid_run) -> str:
    if not raid_run:
        return ""
    battle_rewards = raid_run.battle_rewards or {}
    capture_payload = battle_rewards.get("capture")
    if not isinstance(capture_payload, dict):
        return ""
    capture_from = str(capture_payload.get("from") or "").strip()
    if capture_from != player_side:
        return ""
    guest_name = str(capture_payload.get("guest_name") or "").strip()
    if not guest_name:
        return ""
    return f"门客被俘（{guest_name}）"
