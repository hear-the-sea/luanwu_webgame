from __future__ import annotations

import pytest

from core.exceptions import GuildWarehouseError
from gameplay.models import InventoryItem
from gameplay.services.manor.core import ensure_manor
from guilds.models import Guild, GuildMember, GuildWarehouse
from guilds.services import warehouse_config
from guilds.services.warehouse import add_item_to_warehouse, exchange_item, produce_equipment, produce_technology_items

pytest_plugins = ("tests.guild_warehouse_service.support",)


@pytest.mark.django_db
def test_add_item_to_warehouse_rejects_non_positive_quantity(guild_member_with_warehouse_item):
    guild, _member = guild_member_with_warehouse_item

    with pytest.raises(GuildWarehouseError, match="产出数量必须为正整数"):
        add_item_to_warehouse(guild, "guild_wh_item", 0, 5)

    with pytest.raises(GuildWarehouseError, match="产出数量必须为正整数"):
        add_item_to_warehouse(guild, "guild_wh_item", -1, 5)


@pytest.mark.django_db
def test_add_item_to_warehouse_rejects_negative_cost(guild_member_with_warehouse_item):
    guild, _member = guild_member_with_warehouse_item

    with pytest.raises(GuildWarehouseError, match="兑换成本不能为负数"):
        add_item_to_warehouse(guild, "guild_wh_item", 1, -1)


@pytest.mark.django_db
def test_add_item_to_warehouse_refreshes_existing_item_contribution_cost(guild_member_with_warehouse_item):
    guild, _member = guild_member_with_warehouse_item

    add_item_to_warehouse(guild, "guild_wh_item", 2, 9)

    warehouse_item = GuildWarehouse.objects.get(guild=guild, item_key="guild_wh_item")

    assert warehouse_item.quantity == 12
    assert warehouse_item.contribution_cost == 9


def test_get_warehouse_production_item_keys_collects_unique_items_across_all_tech_levels(monkeypatch):
    monkeypatch.setattr(
        warehouse_config,
        "get_warehouse_production",
        lambda: {
            "equipment": warehouse_config.TechProduction(
                tech_key="equipment",
                levels={
                    1: [warehouse_config.ProductionItem("guild_box_green", 1, 70)],
                    2: [
                        warehouse_config.ProductionItem("guild_box_green", 2, 70),
                        warehouse_config.ProductionItem("guild_box_blue", 1, 180),
                    ],
                },
            ),
            "mysticism": warehouse_config.TechProduction(
                tech_key="mysticism",
                levels={1: [warehouse_config.ProductionItem("soul_container", 1, 1000)]},
            ),
        },
    )
    monkeypatch.setattr(
        warehouse_config,
        "get_legacy_exchange_whitelist",
        lambda: (warehouse_config.LegacyExchangeWhitelistItem("legacy_guard_box", 2),),
    )

    assert warehouse_config.get_warehouse_production_item_keys() == frozenset(
        {"guild_box_green", "guild_box_blue", "soul_container", "legacy_guard_box"}
    )
    assert warehouse_config.get_weekly_personal_limit("legacy_guard_box") == 2


@pytest.mark.django_db
def test_produce_equipment_reads_latest_runtime_warehouse_production_config(django_user_model, monkeypatch):
    leader = django_user_model.objects.create_user(username="guild_wh_runtime_refresh", password="pass123")
    ensure_manor(leader)
    guild = Guild.objects.create(name="运行时仓库帮", founder=leader, is_active=True)

    payload = {
        "value": {
            "equipment": {
                "levels": {
                    1: [
                        {
                            "item_key": "runtime_old_item",
                            "quantity": 1,
                            "contribution_cost": 10,
                        }
                    ]
                }
            }
        }
    }
    monkeypatch.setattr(warehouse_config, "load_yaml_data", lambda *args, **kwargs: payload["value"])

    try:
        warehouse_config.reload_warehouse_production()
        produce_equipment(guild, 1)

        old_item = GuildWarehouse.objects.get(guild=guild, item_key="runtime_old_item")
        assert old_item.quantity == 1
        assert old_item.contribution_cost == 10

        payload["value"] = {
            "equipment": {
                "levels": {
                    1: [
                        {
                            "item_key": "runtime_new_item",
                            "quantity": 3,
                            "contribution_cost": 99,
                        }
                    ]
                }
            }
        }

        warehouse_config.reload_warehouse_production()
        produce_equipment(guild, 1)

        old_item.refresh_from_db()
        new_item = GuildWarehouse.objects.get(guild=guild, item_key="runtime_new_item")
        assert old_item.quantity == 1
        assert new_item.quantity == 3
        assert new_item.contribution_cost == 99
    finally:
        warehouse_config.reload_warehouse_production()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("tech_level", "expected_outputs"),
    [
        (
            1,
            {
                "guild_gear_box_blue": (2, 500),
            },
        ),
        (
            2,
            {
                "guild_gear_box_blue": (2, 500),
                "guild_gear_box_refined_purple": (1, 1500),
            },
        ),
        (
            3,
            {
                "guild_gear_box_blue": (2, 500),
                "guild_gear_box_refined_purple": (1, 1500),
                "guild_gear_box_master": (1, 3000),
            },
        ),
    ],
)
def test_produce_equipment_keeps_earlier_tier_outputs(django_user_model, tech_level, expected_outputs):
    leader = django_user_model.objects.create_user(username=f"guild_wh_level_{tech_level}", password="pass123")
    ensure_manor(leader)
    guild = Guild.objects.create(name=f"{tech_level}级仓库帮", founder=leader, is_active=True)

    produce_equipment(guild, tech_level)

    outputs = {
        item.item_key: (item.quantity, item.contribution_cost) for item in GuildWarehouse.objects.filter(guild=guild)
    }
    assert outputs == expected_outputs


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("tech_level", "expected_outputs"),
    [
        (
            1,
            {
                "guild_skill_book_box_blue": (2, 300),
            },
        ),
        (
            2,
            {
                "guild_skill_book_box_blue": (2, 300),
                "guild_skill_book_box_refined": (1, 1000),
            },
        ),
        (
            3,
            {
                "guild_skill_book_box_blue": (2, 300),
                "guild_skill_book_box_refined": (1, 1000),
                "guild_skill_book_box_master": (1, 2000),
            },
        ),
    ],
)
def test_produce_experience_keeps_earlier_tier_outputs(django_user_model, tech_level, expected_outputs):
    from guilds.services.warehouse import produce_experience_items

    leader = django_user_model.objects.create_user(username=f"guild_skill_level_{tech_level}", password="pass123")
    ensure_manor(leader)
    guild = Guild.objects.create(name=f"{tech_level}级藏书帮", founder=leader, is_active=True)

    produce_experience_items(guild, tech_level)

    outputs = {
        item.item_key: (item.quantity, item.contribution_cost) for item in GuildWarehouse.objects.filter(guild=guild)
    }
    assert outputs == expected_outputs


def test_retired_warehouse_blocks_keep_exchange_whitelist_and_weekly_limits():
    allowed_keys = warehouse_config.get_warehouse_production_item_keys()

    for expected_key, expected_limit in [
        ("guild_guard_box_basic", 4),
        ("guild_guard_box_advanced", 3),
        ("guild_guard_box_elite", 2),
        ("guild_guard_box_refined", 1),
        ("guild_guard_box_master", 1),
        ("guild_gear_box_green", 4),
        ("guild_gear_box_purple", 2),
        ("guild_skill_book_box_green", 4),
        ("guild_skill_book_box_purple", 1),
        ("resource_pack_silver", 0),
        ("resource_pack_grain", 0),
        ("resource_pack_mixed", 0),
        ("resource_pack_advanced", 0),
        ("blueprint_xiaoxingjiguanshu", 5),
        ("blueprint_tongchanjiguan", 5),
        ("blueprint_jixiemao", 4),
        ("blueprint_jiguanchuniao", 4),
        ("blueprint_taotieding", 3),
    ]:
        assert expected_key in allowed_keys
        assert warehouse_config.get_weekly_personal_limit(expected_key) == expected_limit

    assert "mysticism" not in warehouse_config.get_warehouse_production()


@pytest.mark.django_db
def test_wolf_soul_container_produces_and_exchanges_one_soul_container_for_5000_contribution(django_user_model):
    leader = django_user_model.objects.create_user(username="guild_wolf_soul_leader", password="pass123")
    manor = ensure_manor(leader)
    guild = Guild.objects.create(name="聚魂帮", founder=leader, is_active=True)
    from datetime import timedelta

    from django.utils import timezone

    member = GuildMember.objects.create(
        guild=guild,
        user=leader,
        position="leader",
        current_contribution=5000,
    )
    GuildMember.objects.filter(pk=member.pk).update(joined_at=timezone.now() - timedelta(hours=73))
    member.refresh_from_db()

    produce_technology_items(guild, "wolf_soul_container", 1)

    warehouse_item = GuildWarehouse.objects.get(guild=guild, item_key="soul_container")
    assert warehouse_item.quantity == 1
    assert warehouse_item.contribution_cost == 5000

    exchange_item(member, "soul_container", 1)

    member.refresh_from_db()
    assert member.current_contribution == 0
    assert not GuildWarehouse.objects.filter(guild=guild, item_key="soul_container").exists()
    inventory_item = InventoryItem.objects.get(manor=manor, template__key="soul_container")
    assert inventory_item.quantity == 1


@pytest.mark.django_db
def test_active_hero_techs_produce_rebirth_reset_and_marrow_items(django_user_model):
    leader = django_user_model.objects.create_user(username="guild_hero_tech_leader", password="pass123")
    guild = Guild.objects.create(name="英雄线帮", founder=leader, is_active=True)

    produce_technology_items(guild, "hero_rebirth_card", 1)
    produce_technology_items(guild, "hero_reset_card", 1)
    produce_technology_items(guild, "hero_marrow_pill", 1)

    produced = {
        item_key: (quantity, contribution_cost)
        for item_key, quantity, contribution_cost in GuildWarehouse.objects.filter(guild=guild).values_list(
            "item_key",
            "quantity",
            "contribution_cost",
        )
    }
    assert produced == {
        "guest_rebirth_card": (1, 300),
        "xidianka": (1, 250),
        "xisuidan": (1, 3000),
    }


@pytest.mark.django_db
def test_add_item_to_warehouse_rejects_bool_inputs(guild_member_with_warehouse_item):
    guild, _member = guild_member_with_warehouse_item

    with pytest.raises(GuildWarehouseError, match="产出数量必须为正整数"):
        add_item_to_warehouse(guild, "guild_wh_item", True, 5)
    with pytest.raises(GuildWarehouseError, match="兑换成本不能为负数"):
        add_item_to_warehouse(guild, "guild_wh_item", 1, True)


@pytest.mark.django_db
def test_add_item_to_warehouse_retries_when_row_deleted_before_update(guild_member_with_warehouse_item, monkeypatch):
    guild, _member = guild_member_with_warehouse_item
    real_get_or_create = GuildWarehouse.objects.get_or_create
    calls = {"count": 0}

    def delete_once_after_get_or_create(*args, **kwargs):
        obj, created = real_get_or_create(*args, **kwargs)
        calls["count"] += 1
        if calls["count"] == 1:
            GuildWarehouse.objects.filter(pk=obj.pk).delete()
        return obj, created

    monkeypatch.setattr(GuildWarehouse.objects, "get_or_create", delete_once_after_get_or_create)

    add_item_to_warehouse(guild, "race_reward_item", 4, 15, count_as_production=False)

    assert calls["count"] == 2
    row = GuildWarehouse.objects.get(guild=guild, item_key="race_reward_item")
    assert row.quantity == 4
    assert row.contribution_cost == 15


@pytest.mark.django_db
def test_add_item_to_warehouse_raises_when_all_update_retries_miss(guild_member_with_warehouse_item, monkeypatch):
    guild, _member = guild_member_with_warehouse_item
    real_get_or_create = GuildWarehouse.objects.get_or_create

    def always_delete_after_get_or_create(*args, **kwargs):
        obj, created = real_get_or_create(*args, **kwargs)
        GuildWarehouse.objects.filter(pk=obj.pk).delete()
        return obj, created

    monkeypatch.setattr(GuildWarehouse.objects, "get_or_create", always_delete_after_get_or_create)

    with pytest.raises(GuildWarehouseError, match="并发冲突"):
        add_item_to_warehouse(guild, "race_fail_item", 3, 10, count_as_production=False)


@pytest.mark.django_db
def test_add_item_to_warehouse_preserve_existing_cost_protects_paid_stack(guild_member_with_warehouse_item):
    from guilds.services.guild_raid_loot import grant_guild_raid_battle_rewards

    guild, _member = guild_member_with_warehouse_item
    GuildWarehouse.objects.create(guild=guild, item_key="experience_fruit", quantity=5, contribution_cost=120)

    grant_guild_raid_battle_rewards(guild=guild, rewards={"experience_fruit": 2, "brand_new_free_loot": 1})

    fruit = GuildWarehouse.objects.get(guild=guild, item_key="experience_fruit")
    new_loot = GuildWarehouse.objects.get(guild=guild, item_key="brand_new_free_loot")
    assert (fruit.quantity, fruit.contribution_cost) == (7, 120)
    assert (new_loot.quantity, new_loot.contribution_cost) == (1, 0)


@pytest.mark.django_db
def test_add_item_to_warehouse_preserve_existing_cost_keeps_cost_even_when_default_nonzero(
    guild_member_with_warehouse_item,
):
    guild, _member = guild_member_with_warehouse_item
    GuildWarehouse.objects.create(guild=guild, item_key="gold_bar", quantity=3, contribution_cost=250)

    add_item_to_warehouse(
        guild,
        "gold_bar",
        2,
        100,
        count_as_production=False,
        preserve_existing_cost=True,
    )

    row = GuildWarehouse.objects.get(guild=guild, item_key="gold_bar")
    assert (row.quantity, row.contribution_cost, row.total_produced) == (5, 250, 0)
