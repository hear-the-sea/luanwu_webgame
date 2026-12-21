"""装备主题归位、橙装稀缺度收紧、60片保底与跨玩法奇珍秘匣回归测试。"""

from __future__ import annotations

from datetime import timedelta
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from django.apps import apps
from django.core.files.storage import default_storage
from django.db import connection
from django.utils import timezone
from PIL import Image

from core.game_data.item_catalog import load_item_templates_payload
from gameplay.item_categories import ItemCategoryKey, ItemSubcategoryKey, infer_item_taxonomy
from gameplay.models import ArenaTrialCycle, InventoryItem, ItemTemplate
from gameplay.services.inventory import use as inventory_use
from gameplay.services.manor.core import ensure_manor
from guilds.models import Guild, GuildWarehouse, GuildWeeklyBossCycle
from guilds.services.warehouse_config import get_production_items
from trade.services.auction_config import get_enabled_auction_items

DATA = Path(__file__).resolve().parents[1] / "data"
migration_0300 = import_module("gameplay.migrations.0300_rebalance_equipment_drops_and_pity")
migration_guilds_0046 = import_module("guilds.migrations.0046_sync_weekly_boss_relic_chest_rewards")

RELIC_CHEST_KEYS = (
    "arena_trial_relic_chest",
    "guild_boss_relic_chest",
    "auction_ancient_relic_chest",
)


def _load_yaml(filename: str) -> dict:
    if filename == "item_templates.yaml":
        return load_item_templates_payload(DATA / filename)
    return yaml.safe_load((DATA / filename).read_text(encoding="utf-8"))


def test_all_orange_and_purple_equipment_have_active_obtainable_sources():
    items = {entry["key"]: entry for entry in _load_yaml("item_templates.yaml")["items"]}
    missions = {entry["key"]: entry for entry in _load_yaml("mission_templates.yaml")["missions"]}
    recipes = _load_yaml("forge_blueprints.yaml")["recipes"]
    arena_rewards = _load_yaml("arena_rewards.yaml")["rewards"]
    warehouse = _load_yaml("warehouse_production.yaml")

    obtainable: set[str] = set()

    for mission_key in missions:
        chest = items.get(f"mission_chest_v3_{mission_key}")
        if not chest:
            continue
        payload = chest["effect_payload"]
        for row in payload.get("item_rewards") or []:
            obtainable.add(row["item_key"])
        for group in payload.get("random_item_groups") or []:
            for choice in group.get("choices") or []:
                obtainable.add(choice["item_key"])

    for entry in items.values():
        payload = entry.get("effect_payload") or {}
        if payload.get("action") == "synthesize_item" and entry["key"] in (payload.get("required_items") or {}):
            obtainable.add(payload["result_item_key"])

    for recipe in recipes:
        obtainable.add(recipe["result_item_key"])

    for reward in arena_rewards:
        block = reward.get("rewards") or {}
        obtainable.update((block.get("items") or {}).keys())
        for choice in block.get("random_items") or []:
            obtainable.add(choice["item_key"])

    for chest_key in RELIC_CHEST_KEYS:
        for group in items[chest_key]["effect_payload"]["random_item_groups"]:
            for choice in group["choices"]:
                obtainable.add(choice["item_key"])

    for tech_key, tech_cfg in warehouse.items():
        if tech_key.startswith("legacy_"):
            continue
        for entries in (tech_cfg.get("levels") or {}).values():
            for row in entries:
                item_key = row["item_key"]
                obtainable.add(item_key)
                if item_key in items and items[item_key]["effect_type"] == "loot_box":
                    box_payload = items[item_key].get("effect_payload") or {}
                    obtainable.update(box_payload.get("gear_keys") or [])
                    for choice in box_payload.get("gear_choices") or []:
                        obtainable.add(choice["item_key"])

    from gameplay.services.inventory.aladdin_lamp import ORANGE_HEADLINER_EQUIPMENT_KEY, PURPLE_EQUIPMENT_POOL

    obtainable.add(ORANGE_HEADLINER_EQUIPMENT_KEY)
    obtainable.update(PURPLE_EQUIPMENT_POOL)

    orange_equips = {k for k, v in items.items() if v["effect_type"].startswith("equip_") and v["rarity"] == "orange"}
    purple_equips = {k for k, v in items.items() if v["effect_type"].startswith("equip_") and v["rarity"] == "purple"}
    assert len(orange_equips) == 57
    # 含 0396 新增的紫色器械 equip_ruixue_sleigh（图纸打造）
    assert len(purple_equips) == 78
    assert orange_equips - obtainable == set()
    assert purple_equips - obtainable == set()


def test_cross_mode_configs_and_60_piece_pity_contracts():
    items = {entry["key"]: entry for entry in _load_yaml("item_templates.yaml")["items"]}

    for relic_key in RELIC_CHEST_KEYS:
        assert infer_item_taxonomy(key=relic_key, effect_type="loot_box") == (
            ItemCategoryKey.CHEST_SUPPLY,
            ItemSubcategoryKey.MISSION_CHEST,
        )

    # 6 条碎片全部收紧至 60 片，且白门楼战魂改为合成龙鳞战甲（保留旧 key 兼容既有背包）
    baimen = items["baimenlou_dragon_fragment"]
    assert baimen["name"] == "白门楼龙鳞战魂"
    assert baimen["effect_payload"]["result_item_key"] == "equip_longlinzhanjia"
    assert "collection_cost" not in baimen["effect_payload"]
    assert baimen["effect_payload"]["required_items"] == {"baimenlou_dragon_fragment": 59}
    assert "60个" in baimen["description"]

    # 拍卖行新增上古瑞兽奇珍匣
    auction_by_key = {item.item_key: item for item in get_enabled_auction_items()}
    assert "auction_ancient_relic_chest" in auction_by_key
    ancient_slot = auction_by_key["auction_ancient_relic_chest"]
    assert (ancient_slot.slots, ancient_slot.quantity_per_slot, ancient_slot.starting_price) == (1, 1, 25)

    # 狼系橙坐骑帮会仓库成本、限购与 3/2/1 天周期收敛
    from guilds.technology_tree import get_technology_production_interval_days

    lightning = {lvl: get_production_items("wolf_lightning_horse", lvl)[0] for lvl in (1, 2, 3)}
    assert [
        (lightning[lvl].quantity, lightning[lvl].contribution_cost, lightning[lvl].weekly_personal_limit)
        for lvl in (1, 2, 3)
    ] == [
        (1, 6000, 1),
        (1, 6000, 1),
        (1, 6000, 1),
    ]
    assert [get_technology_production_interval_days("wolf_lightning_horse", lvl) for lvl in (1, 2, 3)] == [3, 2, 1]
    white = {lvl: get_production_items("wolf_golden_white_horse", lvl)[0] for lvl in (1, 2, 3)}
    assert [
        (white[lvl].quantity, white[lvl].contribution_cost, white[lvl].weekly_personal_limit) for lvl in (1, 2, 3)
    ] == [
        (1, 10000, 1),
        (1, 10000, 1),
        (1, 10000, 1),
    ]
    assert [get_technology_production_interval_days("wolf_golden_white_horse", lvl) for lvl in (1, 2, 3)] == [3, 2, 1]

    # 演武秘境仅在 F30 与 F35 首通发放演武玄境秘匣，排行奖励不包含
    trial = _load_yaml("arena_trial.yaml")
    for tier in trial["ranking_rewards"]:
        assert "arena_trial_relic_chest" not in (tier.get("bound_items") or {})


@pytest.mark.parametrize(
    ("chest_key", "expected_base_key", "expected_bound"),
    [
        ("arena_trial_relic_chest", "equip_taixudiguan", True),
        ("guild_boss_relic_chest", "equip_panlonggun", True),
        ("auction_ancient_relic_chest", "equip_qilin", False),
    ],
)
@pytest.mark.django_db
def test_new_relic_chests_open_and_roll_affix_equipment(
    chest_key, expected_base_key, expected_bound, django_user_model, monkeypatch, settings, tmp_path
):
    settings.MEDIA_ROOT = tmp_path
    items = {entry["key"]: entry for entry in _load_yaml("item_templates.yaml")["items"]}
    migration_0300.sync_equipment_drops_and_pity(apps, SimpleNamespace(connection=connection))

    chest_tpl = ItemTemplate.objects.get(key=chest_key)
    for choice in chest_tpl.effect_payload["random_item_groups"][0]["choices"]:
        entry = items[choice["item_key"]]
        ItemTemplate.objects.update_or_create(
            key=entry["key"],
            defaults={
                "name": entry["name"],
                "description": entry.get("description", ""),
                "effect_type": entry["effect_type"],
                "effect_payload": entry.get("effect_payload") or {},
                "rarity": entry.get("rarity", "gray"),
                "tradeable": bool(entry.get("tradeable", False)),
                "price": int(entry.get("price") or 0),
                "storage_space": int(entry.get("storage_space") or 1),
                "is_usable": bool(entry.get("is_usable", False)),
            },
        )

    manor = ensure_manor(django_user_model.objects.create_user(username=f"open_{chest_key}"))
    inv = InventoryItem.objects.create(
        manor=manor,
        template=chest_tpl,
        quantity=1,
        bound_quantity=1 if expected_bound else 0,
    )
    monkeypatch.setattr(inventory_use.inventory_random, "random", lambda: 0.0)
    monkeypatch.setattr(
        inventory_use,
        "weighted_random_choice",
        lambda choices, weights, rng: next(
            c for c in choices if (c["item_key"] if isinstance(c, dict) else c) == expected_base_key
        ),
    )

    result = inventory_use.use_inventory_item(inv, manor)
    assert result["rewards"]
    granted = [
        row
        for row in InventoryItem.objects.filter(manor=manor).select_related("template")
        if row.template.effect_payload.get("equipment_base_key", row.template.key) == expected_base_key
    ]
    assert len(granted) == 1
    assert granted[0].quantity == 1
    assert granted[0].bound_quantity == (1 if expected_bound else 0)


@pytest.mark.django_db
def test_migrations_0300_and_guilds_0046_sync_idempotently(django_user_model, settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    now = timezone.now()

    # 准备旧版碎片、旧版宝箱、旧版演武周期与旧版帮会周常周期
    old_frag, _ = ItemTemplate.objects.update_or_create(
        key="baimenlou_dragon_fragment",
        defaults={
            "name": "白门楼盘龙战魂",
            "description": "旧描述40个",
            "effect_type": "tool",
            "rarity": "orange",
            "is_usable": True,
            "effect_payload": {
                "action": "synthesize_item",
                "result_item_key": "equip_panlonggun",
                "result_quantity": 1,
                "required_items": {"baimenlou_dragon_fragment": 39},
                "collection_cost": 40,
            },
        },
    )
    old_chest, _ = ItemTemplate.objects.update_or_create(
        key="mission_chest_v3_zhuolu_zhongyuan",
        defaults={
            "name": "蚩尤宝箱",
            "description": "旧逐鹿描述",
            "effect_type": "loot_box",
            "rarity": "purple",
            "is_usable": True,
            "storage_space": 5,
            "effect_payload": {"mission_key": "zhuolu_zhongyuan", "random_item_groups": []},
        },
    )
    active_trial = ArenaTrialCycle.objects.create(
        cycle_key="2099-T01",
        theme_key="balanced",
        theme_name="旧主题",
        affix_summary="旧词缀",
        starts_at=now,
        ends_at=now + timedelta(days=14),
        status=ArenaTrialCycle.Status.ACTIVE,
        rules_snapshot={"floors": []},
    )
    active_boss = GuildWeeklyBossCycle.objects.create(
        week_key="2099-W46",
        boss_key="blackwind_trilogy",
        boss_name="黑风铁壁·三关总攻",
        starts_at=now,
        ends_at=now + timedelta(days=7),
        status=GuildWeeklyBossCycle.Status.ACTIVE,
        rules_snapshot={"weekly_race_rewards": [], "member_dividend_pools": {}},
    )
    user = django_user_model.objects.create_user(username="mig_0300_guild_owner", password="pw")
    ensure_manor(user)
    guild = Guild.objects.create(name="迁移价格校验帮", founder=user, is_active=True)
    wh_lightning = GuildWarehouse.objects.create(
        guild=guild, item_key="equip_shandianqiulongju", quantity=2, contribution_cost=1800
    )
    wh_white = GuildWarehouse.objects.create(
        guild=guild, item_key="equip_jinjingbailongju", quantity=1, contribution_cost=3500
    )
    guild_free = Guild.objects.create(name="战利品免贡献帮", founder=user, is_active=True)
    wh_free_salvage = GuildWarehouse.objects.create(
        guild=guild_free, item_key="equip_shandianqiulongju", quantity=1, contribution_cost=0
    )

    for _ in range(2):
        migration_0300.sync_equipment_drops_and_pity(apps, SimpleNamespace(connection=connection))
        migration_guilds_0046.sync_weekly_boss_relic_chest_rewards(apps, SimpleNamespace(connection=connection))

    for key in RELIC_CHEST_KEYS:
        tpl = ItemTemplate.objects.get(key=key)
        assert (tpl.category, tpl.subcategory) == (
            ItemCategoryKey.CHEST_SUPPLY,
            ItemSubcategoryKey.MISSION_CHEST,
        )
        assert default_storage.exists(str(tpl.image))
        with default_storage.open(str(tpl.image), "rb") as stored:
            with Image.open(stored) as im:
                assert im.format == "WEBP"

    old_frag.refresh_from_db()
    assert old_frag.name == "白门楼龙鳞战魂"
    assert old_frag.effect_payload["result_item_key"] == "equip_longlinzhanjia"
    assert "collection_cost" not in old_frag.effect_payload
    assert old_frag.effect_payload["required_items"] == {"baimenlou_dragon_fragment": 59}

    old_chest.refresh_from_db()
    choices = old_chest.effect_payload["random_item_groups"][0]["choices"]
    assert sum(c["weight"] for c in choices) == 1000

    active_trial.refresh_from_db()
    floors_by_no = {int(f["floor"]): f for f in active_trial.rules_snapshot["floors"]}
    assert floors_by_no[30]["first_clear_rewards"]["bound_items"]["arena_trial_relic_chest"] == 1
    assert floors_by_no[35]["first_clear_rewards"]["bound_items"]["arena_trial_relic_chest"] == 1
    assert "arena_trial_relic_chest" not in floors_by_no[25]["first_clear_rewards"]["bound_items"]

    active_boss.refresh_from_db()
    race_rewards = active_boss.rules_snapshot["weekly_race_rewards"]
    assert race_rewards[0]["warehouse_items"] == {"soul_container": {"quantity": 1, "contribution_cost": 5000}}
    assert "guild_boss_relic_chest" not in race_rewards[0]["warehouse_items"]
    top_bonus = active_boss.rules_snapshot["member_dividend_pools"]["top_member_bonus_items"]
    assert top_bonus == {
        "1": {"xisuidan": 1},
        "2": {"experience_watermelon": 2},
        "3": {"experience_watermelon": 2},
    }

    wh_lightning.refresh_from_db()
    wh_white.refresh_from_db()
    wh_free_salvage.refresh_from_db()
    assert wh_lightning.contribution_cost == 6000
    assert wh_white.contribution_cost == 10000
    assert wh_free_salvage.contribution_cost == 0
