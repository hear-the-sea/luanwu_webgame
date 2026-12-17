from __future__ import annotations

import pytest

from guilds.models import GuildWarehouse
from guilds.services import warehouse as warehouse_service

pytest_plugins = ("tests.guild_warehouse_service.support",)


@pytest.mark.django_db
def test_get_warehouse_items_hides_silver_grain_and_gold_bar(guild_with_mixed_warehouse_resources):
    guild = guild_with_mixed_warehouse_resources

    payload = warehouse_service.get_warehouse_items(guild, page=1, per_page=20)
    items_by_key = {item.item_key: item for item in payload["items"]}

    assert "silver" not in items_by_key
    assert "grain" not in items_by_key
    assert "gold_bar" not in items_by_key

    balances = warehouse_service.get_guild_material_balances(guild)
    assert balances["grain"] == 25
    assert balances["gold_bar"] == 4


@pytest.mark.django_db
def test_get_warehouse_items_does_not_project_disabled_resources(
    guild_member_with_projected_resources,
):
    guild, _member, _manor = guild_member_with_projected_resources

    payload = warehouse_service.get_warehouse_items(guild, page=1, per_page=20)
    projected_items = {item.item_key: item for item in payload["items"] if getattr(item, "is_projected", False)}

    assert projected_items == {}


@pytest.mark.django_db
def test_get_warehouse_items_hides_all_core_guild_resources(guild_member_with_projected_resources):
    guild, member, _manor = guild_member_with_projected_resources

    payload = warehouse_service.get_warehouse_items(guild, page=1, per_page=20, member=member)
    resources = {
        item.item_key: item for item in payload["items"] if item.item_key in {"silver", "grain", "gold_bar", "red_ruby"}
    }

    assert resources == {}


@pytest.mark.django_db
def test_donate_grain_adds_real_guild_warehouse_item(guild_member_ready_for_grain_donation):
    from guilds.services import contribution as contribution_service

    member, manor = guild_member_ready_for_grain_donation

    contribution_service.donate_resource(member, "grain", 2_000)

    warehouse_row = GuildWarehouse.objects.get(guild=member.guild, item_key="grain")
    member.refresh_from_db()
    member.guild.refresh_from_db()
    manor.refresh_from_db()

    assert warehouse_row.quantity == 2_000
    assert warehouse_row.contribution_cost == 1
    assert member.current_contribution == 1
    assert member.guild.grain == 0
    assert manor.grain == 3_000
