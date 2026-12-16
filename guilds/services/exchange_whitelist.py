"""帮会资产免审批领用白名单服务。"""

from __future__ import annotations

import re
from typing import Any

from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction

from core.exceptions import GuildPermissionError, GuildWarehouseError
from gameplay.models import ItemTemplate
from gameplay.utils.template_loader import get_item_templates_by_keys

from ..models import Guild, GuildExchangeRequest, GuildExchangeWhitelist, GuildMember, GuildWarehouse
from ..technology_tree import TECHNOLOGY_NODE_BY_KEY
from .cavalry import CAVALRY_ITEM_KEY
from .exchange_requests import approve_exchange_request, resolve_live_stock_map
from .warehouse import (
    NON_EXCHANGEABLE_GUILD_RESOURCE_KEYS,
    WAREHOUSE_LIST_PROJECTED_RESOURCE_KEYS,
    get_item_display_image_url,
    is_free_guild_battle_reward_item,
    resolve_warehouse_item_display_meta,
    resolve_warehouse_item_display_name,
    resolve_warehouse_item_display_name_with_db,
)
from .warehouse_config import (
    get_technology_production_config_key,
    get_warehouse_production,
    get_warehouse_production_item_keys,
)
from .weekly_boss_rules import load_guild_weekly_boss_rules

ITEM_KEY_PATTERN = re.compile(r"^[a-z0-9_]+$")
DISALLOWED_WHITELIST_ITEM_KEYS = NON_EXCHANGEABLE_GUILD_RESOURCE_KEYS
MAX_EXCHANGE_WHITELIST_ITEMS = 100
WHITELIST_AUTO_APPROVE_NOTE = "加入免审批白名单自动发放"
RESOURCE_AND_CAVALRY_ITEM_KEYS = tuple(
    key
    for key in (*WAREHOUSE_LIST_PROJECTED_RESOURCE_KEYS, CAVALRY_ITEM_KEY)
    if key not in DISALLOWED_WHITELIST_ITEM_KEYS
)


def _normalize_item_key(item_key: str, *, allow_disallowed: bool = False) -> str:
    normalized = str(item_key or "").strip()
    if not normalized or not ITEM_KEY_PATTERN.match(normalized):
        raise GuildWarehouseError("无效的物品标识")
    if not allow_disallowed and normalized in DISALLOWED_WHITELIST_ITEM_KEYS:
        raise GuildWarehouseError("该物品不可设为领用白名单")
    return normalized


def _collect_weekly_boss_warehouse_item_keys() -> set[str]:
    keys: set[str] = set()
    rules = load_guild_weekly_boss_rules()
    for reward in rules.get("weekly_race_rewards") or []:
        warehouse_items = reward.get("warehouse_items") if isinstance(reward, dict) else None
        if not isinstance(warehouse_items, dict):
            continue
        for raw_key in warehouse_items:
            key = str(raw_key or "").strip()
            if key and key not in DISALLOWED_WHITELIST_ITEM_KEYS:
                keys.add(key)
    return keys


def _get_active_production_item_keys() -> set[str]:
    production = get_warehouse_production()
    active_config_keys = {
        cfg_key
        for tech_key in TECHNOLOGY_NODE_BY_KEY
        if (cfg_key := get_technology_production_config_key(tech_key)) is not None
    }
    keys: set[str] = set()
    for config_key in active_config_keys:
        tech_prod = production.get(config_key)
        if tech_prod is None:
            continue
        for items in tech_prod.levels.values():
            for item in items:
                if item.item_key and item.item_key not in DISALLOWED_WHITELIST_ITEM_KEYS:
                    keys.add(item.item_key)
    return keys


def _get_active_catalog_item_keys() -> set[str]:
    """返回现行有效可预配置目录（排除已停产的旧版兼容产出项）。"""
    catalog_keys = set(RESOURCE_AND_CAVALRY_ITEM_KEYS)
    catalog_keys.update(_get_active_production_item_keys())
    catalog_keys.update(_collect_weekly_boss_warehouse_item_keys())
    catalog_keys.difference_update(DISALLOWED_WHITELIST_ITEM_KEYS)
    return catalog_keys


def _get_known_catalog_item_keys() -> set[str]:
    """返回全部合法帮会产出与资源目录（兼容历史停产库存项）。"""
    catalog_keys = set(RESOURCE_AND_CAVALRY_ITEM_KEYS)
    catalog_keys.update(get_warehouse_production_item_keys())
    catalog_keys.update(_collect_weekly_boss_warehouse_item_keys())
    catalog_keys.difference_update(DISALLOWED_WHITELIST_ITEM_KEYS)
    return catalog_keys


def _is_exchangeable_non_catalog_item(
    item_key: str,
    *,
    template: ItemTemplate | None,
    display_meta: dict[str, Any],
    contribution_cost: int,
) -> bool:
    if template is None and not display_meta:
        return False
    is_usable = template.is_usable if template is not None else bool(display_meta.get("is_usable", False))
    if is_usable:
        return True
    effect_type = str(getattr(template, "effect_type", "") or display_meta.get("effect_type", "") or "")
    stub = (
        template if template is not None else type("TemplateStub", (), {"key": item_key, "effect_type": effect_type})()
    )
    return is_free_guild_battle_reward_item(template=stub, contribution_cost=contribution_cost)


def _is_valid_whitelist_item_key_locked(guild_locked: Guild, item_key: str) -> bool:
    if item_key in DISALLOWED_WHITELIST_ITEM_KEYS:
        return False
    if item_key in _get_known_catalog_item_keys():
        return True

    warehouse_item = GuildWarehouse.objects.filter(guild=guild_locked, item_key=item_key, quantity__gt=0).first()
    if warehouse_item is None:
        return False
    template = ItemTemplate.objects.filter(key=item_key).first()
    display_meta = resolve_warehouse_item_display_meta(item_key)
    return _is_exchangeable_non_catalog_item(
        item_key,
        template=template,
        display_meta=display_meta,
        contribution_cost=int(warehouse_item.contribution_cost or 0),
    )


def _resolve_user_display_name(user: Any) -> str:
    if user is None:
        return "系统"
    try:
        manor = user.manor
    except ObjectDoesNotExist:
        manor = None
    display_name = getattr(manor, "display_name", "") if manor is not None else ""
    return str(display_name or getattr(user, "username", "") or "系统")


def add_exchange_whitelist_item(guild: Guild, operator: Any, item_key: str) -> dict[str, Any]:
    """帮主或管理员添加领用白名单，并按提交顺序尝试自动发放已有待审批申请。"""
    normalized_key = _normalize_item_key(item_key)

    with transaction.atomic():
        guild_locked = Guild.objects.select_for_update().get(pk=guild.pk)
        if not guild_locked.is_active:
            raise GuildWarehouseError("帮会已解散")

        operator_locked = (
            GuildMember.objects.select_for_update().filter(guild=guild_locked, user=operator, is_active=True).first()
        )
        if operator_locked is None or not operator_locked.can_manage:
            raise GuildPermissionError("您没有管理权限")

        if not _is_valid_whitelist_item_key_locked(guild_locked, normalized_key):
            raise GuildWarehouseError("物品不存在或不可设为领用白名单")

        existing_entry = GuildExchangeWhitelist.objects.filter(
            guild=guild_locked,
            item_key=normalized_key,
        ).first()
        if existing_entry is None:
            current_count = GuildExchangeWhitelist.objects.filter(guild=guild_locked).count()
            if current_count >= MAX_EXCHANGE_WHITELIST_ITEMS:
                raise GuildWarehouseError(f"领用白名单最多配置 {MAX_EXCHANGE_WHITELIST_ITEMS} 项物品")
            entry = GuildExchangeWhitelist.objects.create(
                guild=guild_locked,
                item_key=normalized_key,
                added_by=operator,
            )
            created = True
        else:
            entry = existing_entry
            created = False
        pending_request_ids = list(
            GuildExchangeRequest.objects.filter(
                guild=guild_locked,
                item_key=normalized_key,
                status="pending",
            )
            .order_by("created_at", "id")
            .values_list("id", flat=True)
        )

    # 每条待审申请独立走标准 Manor -> Guild -> GuildMember 锁序，避免与捐献/审批路径产生交叉锁。
    auto_approved_count = 0
    remaining_pending_count = 0
    for index, request_id in enumerate(pending_request_ids):
        pending_req = GuildExchangeRequest.objects.filter(
            pk=request_id,
            guild_id=guild.pk,
            status="pending",
        ).first()
        if pending_req is None:
            continue
        try:
            approve_exchange_request(
                pending_req,
                operator,
                is_whitelist=True,
                review_note=WHITELIST_AUTO_APPROVE_NOTE,
                require_whitelisted=True,
            )
        except GuildWarehouseError:
            if not GuildExchangeWhitelist.objects.filter(guild_id=guild.pk, item_key=normalized_key).exists():
                remaining_ids = pending_request_ids[index:]
                remaining_pending_count += GuildExchangeRequest.objects.filter(
                    pk__in=remaining_ids,
                    guild_id=guild.pk,
                    status="pending",
                ).count()
                break
            if GuildExchangeRequest.objects.filter(pk=request_id, status="pending").exists():
                remaining_pending_count += 1
        except GuildPermissionError:
            remaining_ids = pending_request_ids[index:]
            remaining_pending_count += GuildExchangeRequest.objects.filter(
                pk__in=remaining_ids,
                guild_id=guild.pk,
                status="pending",
            ).count()
            break
        else:
            auto_approved_count += 1

    return {
        "entry": entry,
        "created": created,
        "item_key": normalized_key,
        "item_display_name": resolve_warehouse_item_display_name_with_db(normalized_key),
        "auto_approved_count": auto_approved_count,
        "remaining_pending_count": remaining_pending_count,
    }


def remove_exchange_whitelist_item(guild: Guild, operator: Any, item_key: str) -> dict[str, Any]:
    """帮主或管理员移出领用白名单（允许清理历史遗留的禁止项）。"""
    normalized_key = _normalize_item_key(item_key, allow_disallowed=True)

    with transaction.atomic():
        guild_locked = Guild.objects.select_for_update().get(pk=guild.pk)
        if not guild_locked.is_active:
            raise GuildWarehouseError("帮会已解散")

        operator_locked = (
            GuildMember.objects.select_for_update().filter(guild=guild_locked, user=operator, is_active=True).first()
        )
        if operator_locked is None or not operator_locked.can_manage:
            raise GuildPermissionError("您没有管理权限")

        deleted_count, _ = GuildExchangeWhitelist.objects.filter(
            guild=guild_locked,
            item_key=normalized_key,
        ).delete()

    return {
        "item_key": normalized_key,
        "item_display_name": resolve_warehouse_item_display_name_with_db(normalized_key),
        "removed": deleted_count > 0,
    }


def load_exchange_whitelist_panel_data(guild: Guild) -> dict[str, Any]:
    """加载领用审批页的白名单集中管理数据与可预配置物品目录。"""
    entries = list(
        GuildExchangeWhitelist.objects.filter(guild=guild)
        .select_related("added_by__manor")
        .order_by("created_at", "item_key")
    )
    whitelisted_keys = {str(entry.item_key or "").strip() for entry in entries if str(entry.item_key or "").strip()}

    warehouse_live_rows = list(
        GuildWarehouse.objects.filter(guild=guild, quantity__gt=0)
        .exclude(item_key__in=DISALLOWED_WHITELIST_ITEM_KEYS)
        .only("item_key", "contribution_cost")
    )
    warehouse_cost_by_key = {row.item_key: int(row.contribution_cost or 0) for row in warehouse_live_rows}
    known_catalog_keys = _get_known_catalog_item_keys()
    active_catalog_keys = _get_active_catalog_item_keys()
    all_keys = active_catalog_keys | set(warehouse_cost_by_key) | whitelisted_keys

    templates_dict = get_item_templates_by_keys(all_keys)
    template_names = {
        key: tpl.name for key, tpl in templates_dict.items() if getattr(tpl, "name", "") and tpl.name != key
    }
    live_stock_by_key = resolve_live_stock_map(guild, all_keys)

    warehouse_live_keys: set[str] = set()
    for key, cost in warehouse_cost_by_key.items():
        if key in known_catalog_keys:
            warehouse_live_keys.add(key)
            continue
        template = templates_dict.get(key)
        display_meta = resolve_warehouse_item_display_meta(key)
        if _is_exchangeable_non_catalog_item(
            key,
            template=template,
            display_meta=display_meta,
            contribution_cost=cost,
        ):
            warehouse_live_keys.add(key)

    catalog_keys = active_catalog_keys | warehouse_live_keys

    for entry in entries:
        key = str(entry.item_key or "").strip()
        template = templates_dict.get(key)
        display_meta = resolve_warehouse_item_display_meta(key)
        setattr(entry, "item_display_name", resolve_warehouse_item_display_name(key, template_names))
        setattr(
            entry,
            "item_display_rarity",
            getattr(template, "rarity", "") or display_meta.get("rarity") or "gray",
        )
        setattr(entry, "item_display_image_url", get_item_display_image_url(key, template, display_meta))
        setattr(entry, "item_display_icon", getattr(template, "icon", "") or display_meta.get("icon", ""))
        setattr(entry, "current_stock", live_stock_by_key.get(key, 0))
        setattr(entry, "added_by_display", _resolve_user_display_name(entry.added_by))

    def _build_option(key: str) -> dict[str, Any]:
        display_name = resolve_warehouse_item_display_name(key, template_names)
        stock = live_stock_by_key.get(key, 0)
        stock_text = f"库存 ×{stock}" if stock > 0 else "暂无库存"
        return {
            "item_key": key,
            "display_name": display_name,
            "current_stock": stock,
            "label": f"{display_name}（{stock_text}）",
        }

    resource_options = [_build_option(key) for key in RESOURCE_AND_CAVALRY_ITEM_KEYS if key not in whitelisted_keys]
    resource_key_set = set(RESOURCE_AND_CAVALRY_ITEM_KEYS)
    in_stock_options = sorted(
        [
            _build_option(key)
            for key in warehouse_live_keys
            if key not in whitelisted_keys and key not in resource_key_set
        ],
        key=lambda opt: (opt["display_name"], opt["item_key"]),
    )
    in_stock_key_set = {opt["item_key"] for opt in in_stock_options}
    catalog_only_options = sorted(
        [
            _build_option(key)
            for key in catalog_keys
            if key not in whitelisted_keys and key not in resource_key_set and key not in in_stock_key_set
        ],
        key=lambda opt: (opt["display_name"], opt["item_key"]),
    )

    candidate_groups: list[dict[str, Any]] = []
    if resource_options:
        candidate_groups.append({"label": "帮会资源与精骑", "options": resource_options})
    if in_stock_options:
        candidate_groups.append({"label": "当前有库存物品", "options": in_stock_options})
    if catalog_only_options:
        candidate_groups.append({"label": "可预配置物品目录（暂无库存）", "options": catalog_only_options})

    return {
        "whitelist_entries": entries,
        "whitelist_count": len(entries),
        "whitelist_candidate_groups": candidate_groups,
        "has_whitelist_candidates": bool(candidate_groups),
    }
