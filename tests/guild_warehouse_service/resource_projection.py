from __future__ import annotations

import pytest

from guilds.constants import CONTRIBUTION_RATES
from guilds.models import GuildWarehouse
from guilds.services import warehouse as warehouse_service

pytest_plugins = ("tests.guild_warehouse_service.support",)


@pytest.mark.django_db
def test_get_warehouse_items_hides_silver_and_grain_and_keeps_gold_bar(guild_with_mixed_warehouse_resources):
    guild = guild_with_mixed_warehouse_resources

    payload = warehouse_service.get_warehouse_items(guild, page=1, per_page=20)
    items_by_key = {item.item_key: item for item in payload["items"]}

    assert "silver" not in items_by_key
    assert "grain" not in items_by_key
    assert items_by_key["gold_bar"].display_quantity == 4
    assert not getattr(items_by_key["gold_bar"], "is_projected", False)

    balances = warehouse_service.get_guild_material_balances(guild)
    assert balances["grain"] == 25
    assert balances["gold_bar"] == 4


@pytest.mark.django_db
def test_get_warehouse_items_projects_only_legacy_gold_bar_when_real_rows_missing(
    guild_member_with_projected_resources,
):
    guild, _member, _manor = guild_member_with_projected_resources

    payload = warehouse_service.get_warehouse_items(guild, page=1, per_page=20)
    projected_items = {item.item_key: item for item in payload["items"] if getattr(item, "is_projected", False)}

    assert set(projected_items) == {"gold_bar"}
    assert projected_items["gold_bar"].display_quantity == 3


@pytest.mark.django_db
def test_get_warehouse_items_exposes_gold_bar_exchange_rules_only(guild_member_with_projected_resources):
    guild, member, _manor = guild_member_with_projected_resources

    payload = warehouse_service.get_warehouse_items(guild, page=1, per_page=20, member=member)
    resources = {item.item_key: item for item in payload["items"] if item.item_key in {"silver", "grain", "gold_bar"}}

    assert set(resources) == {"gold_bar"}
    assert (resources["gold_bar"].exchange_unit, resources["gold_bar"].exchange_unit_cost) == (
        1,
        CONTRIBUTION_RATES["gold_bar"],
    )
    assert resources["gold_bar"].exchange_max_quantity == 3
    assert resources["gold_bar"].can_exchange is True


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
