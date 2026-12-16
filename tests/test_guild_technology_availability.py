from __future__ import annotations

import re

import pytest
from django.test import Client
from django.urls import reverse

from core.exceptions import GuildTechnologyError
from gameplay.services.manor.core import ensure_manor
from guilds import technology_tree
from guilds.models import Guild, GuildMember, GuildResourceLog, GuildTechnology, GuildWarehouse
from guilds.services import technology_production as production_service
from guilds.services.technology import select_technology_route, upgrade_technology
from guilds.services.warehouse import get_technology_daily_output_display, produce_technology_items
from guilds.services.warehouse_config import get_technology_production_items
from guilds.tasks import process_single_guild_production
from guilds.technology_tree import PRODUCTION_TECH_KEYS, TECHNOLOGY_NODE_BY_KEY, TECHNOLOGY_ROUTES

pytestmark = pytest.mark.django_db
BLUE_PURPLE_KEY = "hero_blue_purple_pill"
HERO_ROUTE = next(route for route in TECHNOLOGY_ROUTES if route["key"] == "hero")


@pytest.fixture
def technology_world(django_user_model, monkeypatch):
    user = django_user_model.objects.create_user(username="technology_availability")
    ensure_manor(user)
    guild = Guild.objects.create(
        name="科技开放条件", founder=user, silver=1000000000, is_active=True, active_technology_route="hero"
    )
    member = GuildMember.objects.create(guild=guild, user=user, position="leader", is_active=True)
    monkeypatch.setattr("guilds.services.technology.create_announcement", lambda *args, **kwargs: None)
    return guild, member


@pytest.fixture
def disabled_blue_purple_node(monkeypatch):
    monkeypatch.setitem(TECHNOLOGY_NODE_BY_KEY[BLUE_PURPLE_KEY], "enabled", False)
    filtered = tuple(key for key in technology_tree.PRODUCTION_TECH_KEYS if key != BLUE_PURPLE_KEY)
    monkeypatch.setattr(technology_tree, "PRODUCTION_TECH_KEYS", filtered)
    monkeypatch.setattr(production_service, "PRODUCTION_TECH_KEYS", filtered)
    return BLUE_PURPLE_KEY


def seed_hero_route(guild, *, unfinished_key=None):
    for node in HERO_ROUTE["nodes"]:
        level = node["max_level"] if node["enabled"] else 0
        if node["key"] == unfinished_key:
            level -= 1
        GuildTechnology.objects.create(guild=guild, tech_key=node["key"], level=level, max_level=node["max_level"])


def test_blue_purple_pill_is_enabled_upgrades_produces_every_7_days_and_completes_hero_route(
    technology_world, client, monkeypatch
):
    from datetime import timedelta

    from django.utils import timezone

    guild, member = technology_world
    node_def = TECHNOLOGY_NODE_BY_KEY[BLUE_PURPLE_KEY]
    assert node_def["enabled"] is True
    assert node_def["max_level"] == 1
    assert node_def["production_interval_days"] == 7
    assert BLUE_PURPLE_KEY in PRODUCTION_TECH_KEYS

    seed_hero_route(guild, unfinished_key=BLUE_PURPLE_KEY)
    GuildTechnology.objects.filter(guild=guild, tech_key="hero_green_blue_pill").update(level=0)

    GuildWarehouse.objects.create(guild=guild, item_key="grain", quantity=100000000)
    GuildWarehouse.objects.create(guild=guild, item_key="gold_bar", quantity=1000)
    GuildWarehouse.objects.create(guild=guild, item_key="red_ruby", quantity=1000)

    with pytest.raises(GuildTechnologyError, match="前置科技未达到1级"):
        upgrade_technology(guild, BLUE_PURPLE_KEY, member.user)

    GuildTechnology.objects.filter(guild=guild, tech_key="hero_green_blue_pill").update(level=3)

    with pytest.raises(GuildTechnologyError, match="开放节点尚未全部研究完成"):
        select_technology_route(guild, "wolf", member.user)

    upgrade_technology(guild, BLUE_PURPLE_KEY, member.user)
    guild.refresh_from_db()
    assert GuildTechnology.objects.get(guild=guild, tech_key=BLUE_PURPLE_KEY).level == 1
    assert guild.active_technology_route == ""
    assert guild.completed_technology_routes == ["hero"]

    with pytest.raises(GuildTechnologyError, match="科技已达最高等级"):
        upgrade_technology(guild, BLUE_PURPLE_KEY, member.user)

    client.force_login(member.user)
    page = client.get(reverse("guilds:technology"))
    assert page.status_code == 200
    hero = next(route for route in page.context["technology_routes"] if route["key"] == "hero")
    node = next(item for item in hero["nodes"] if item["key"] == BLUE_PURPLE_KEY)
    assert node["enabled"] is True
    assert node["max_level"] == 1
    assert node["production_interval_days"] == 7
    assert node["current_effect"] == "每7天产出已解锁"
    assert node["daily_output"] == "蓝转紫丸子 ×1"
    assert "每7天产出" in page.content.decode()

    outputs = get_technology_production_items(BLUE_PURPLE_KEY, 1)
    assert [(item.item_key, item.quantity, item.contribution_cost, item.weekly_personal_limit) for item in outputs] == [
        ("blue_to_purple_pill", 1, 10000, 1)
    ]
    assert get_technology_daily_output_display(BLUE_PURPLE_KEY, 1) == "蓝转紫丸子 ×1"

    now = timezone.localtime(timezone.now()).replace(hour=0, minute=1, second=0, microsecond=0)
    monkeypatch.setattr("guilds.tasks.timezone.now", lambda: now)
    process_single_guild_production.run(guild.pk)
    pill_stock = GuildWarehouse.objects.get(guild=guild, item_key="blue_to_purple_pill")
    assert (pill_stock.quantity, pill_stock.contribution_cost) == (1, 10000)

    monkeypatch.setattr("guilds.tasks.timezone.now", lambda: now + timedelta(days=6))
    process_single_guild_production.run(guild.pk)
    assert GuildWarehouse.objects.get(guild=guild, item_key="blue_to_purple_pill").quantity == 1

    monkeypatch.setattr("guilds.tasks.timezone.now", lambda: now + timedelta(days=7))
    process_single_guild_production.run(guild.pk)
    assert GuildWarehouse.objects.get(guild=guild, item_key="blue_to_purple_pill").quantity == 2


def test_enable_blue_purple_migration_reopens_completed_hero_route_without_resetting_progress(technology_world):
    from importlib import import_module
    from types import SimpleNamespace

    from django.apps import apps
    from django.db import connection

    guild, _member = technology_world
    Guild.objects.filter(pk=guild.pk).update(
        completed_technology_routes=["hero", "wolf"], active_technology_route="forging"
    )
    green_blue = GuildTechnology.objects.create(
        guild=guild, tech_key="hero_green_blue_pill", category="hero", level=3, max_level=3
    )
    GuildTechnology.objects.create(guild=guild, tech_key=BLUE_PURPLE_KEY, category="hero", level=0, max_level=3)
    legacy_stock = GuildWarehouse.objects.create(
        guild=guild, item_key="blue_to_purple_pill", quantity=2, contribution_cost=600, total_produced=3
    )
    migration = import_module("guilds.migrations.0040_enable_hero_blue_purple_pill")
    migration.enable_hero_blue_purple_pill(apps, SimpleNamespace(connection=connection))

    tech = GuildTechnology.objects.get(guild=guild, tech_key=BLUE_PURPLE_KEY)
    assert (tech.level, tech.max_level, tech.category) == (0, 1, "hero")
    legacy_stock.refresh_from_db()
    assert (legacy_stock.quantity, legacy_stock.contribution_cost, legacy_stock.total_produced) == (2, 10000, 3)
    guild.refresh_from_db()
    assert guild.completed_technology_routes == ["wolf"]
    assert guild.active_technology_route == "forging"
    green_blue.refresh_from_db()
    assert green_blue.level == 3

    tech.level = 1
    tech.save(update_fields=["level"])
    Guild.objects.filter(pk=guild.pk).update(completed_technology_routes=["hero", "wolf"])
    migration.enable_hero_blue_purple_pill(apps, SimpleNamespace(connection=connection))
    guild.refresh_from_db()
    assert guild.completed_technology_routes == ["hero", "wolf"]


@pytest.mark.parametrize("level", [0, 1])
def test_disabled_technology_rejects_upgrade_without_charging(technology_world, disabled_blue_purple_node, level):
    guild, member = technology_world
    tech = GuildTechnology.objects.create(guild=guild, tech_key=disabled_blue_purple_node, level=level, max_level=1)
    with pytest.raises(GuildTechnologyError, match="暂未开放"):
        upgrade_technology(guild, disabled_blue_purple_node, member.user)
    guild.refresh_from_db()
    tech.refresh_from_db()
    assert tech.level == level
    assert guild.silver == 1000000000
    assert not GuildResourceLog.objects.filter(guild=guild).exists()


def test_disabled_existing_technology_does_not_produce_through_any_entry(technology_world, disabled_blue_purple_node):
    guild, _member = technology_world
    tech = GuildTechnology.objects.create(guild=guild, tech_key=disabled_blue_purple_node, level=1, max_level=1)
    assert disabled_blue_purple_node not in technology_tree.PRODUCTION_TECH_KEYS
    assert get_technology_production_items(disabled_blue_purple_node, 1) == []
    assert get_technology_daily_output_display(disabled_blue_purple_node, 1) is None
    produce_technology_items(guild, disabled_blue_purple_node, 1)
    process_single_guild_production.run(guild.pk)
    assert not GuildWarehouse.objects.filter(guild=guild).exists()
    tech.refresh_from_db()
    assert tech.last_production_at is None


def test_last_open_hero_upgrade_completes_route_without_disabled_node(technology_world, disabled_blue_purple_node):
    guild, member = technology_world
    seed_hero_route(guild, unfinished_key="hero_skill_books")
    GuildWarehouse.objects.create(guild=guild, item_key="grain", quantity=100000000, contribution_cost=2)
    GuildWarehouse.objects.create(guild=guild, item_key="gold_bar", quantity=10000000, contribution_cost=50)
    GuildWarehouse.objects.create(guild=guild, item_key="red_ruby", quantity=10000, contribution_cost=50)
    upgrade_technology(guild, "hero_skill_books", member.user)
    guild.refresh_from_db()
    assert guild.active_technology_route == ""
    assert guild.completed_technology_routes == ["hero"]
    assert GuildTechnology.objects.get(guild=guild, tech_key=disabled_blue_purple_node).level == 0
    select_technology_route(guild, "wolf", member.user)
    guild.refresh_from_db()
    assert guild.active_technology_route == "wolf"


@pytest.mark.parametrize("position", ["leader", "admin"])
def test_already_maxed_open_nodes_can_switch_without_an_extra_upgrade(
    technology_world, disabled_blue_purple_node, position
):
    guild, member = technology_world
    member.position = position
    member.save(update_fields=["position"])
    seed_hero_route(guild)
    select_technology_route(guild, "wolf", member.user)
    guild.refresh_from_db()
    assert guild.active_technology_route == "wolf"
    assert guild.completed_technology_routes == ["hero"]


def test_other_unfinished_open_nodes_still_prevent_switching(technology_world, disabled_blue_purple_node):
    guild, member = technology_world
    seed_hero_route(guild, unfinished_key="hero_skill_books")
    with pytest.raises(GuildTechnologyError, match="开放节点尚未全部研究完成"):
        select_technology_route(guild, "wolf", member.user)
    guild.refresh_from_db()
    assert guild.active_technology_route == "hero"
    assert guild.completed_technology_routes == []


def test_member_cannot_switch_even_when_all_open_nodes_are_maxed(technology_world, disabled_blue_purple_node):
    guild, member = technology_world
    seed_hero_route(guild)
    member.position = "member"
    member.save(update_fields=["position"])
    with pytest.raises(GuildTechnologyError, match="只有帮主和管理员"):
        select_technology_route(guild, "wolf", member.user)
    guild.refresh_from_db()
    assert guild.active_technology_route == "hero"


def test_route_switch_rechecks_manager_permission_inside_transaction(
    technology_world, disabled_blue_purple_node, monkeypatch
):
    from guilds.services import technology as service

    guild, member = technology_world
    seed_hero_route(guild)
    original = service.get_active_membership

    def demote_after_initial_check(*args, **kwargs):
        membership = original(*args, **kwargs)
        GuildMember.objects.filter(pk=member.pk).update(position="member")
        return membership

    monkeypatch.setattr(service, "get_active_membership", demote_after_initial_check)
    with pytest.raises(GuildTechnologyError, match="只有帮主和管理员"):
        select_technology_route(guild, "wolf", member.user)
    guild.refresh_from_db()
    assert guild.active_technology_route == "hero"
    assert guild.completed_technology_routes == []


def test_page_disables_locked_node_and_offers_next_route_for_existing_guild(
    technology_world, disabled_blue_purple_node, client
):
    guild, member = technology_world
    seed_hero_route(guild)
    client.force_login(member.user)
    response = client.get(reverse("guilds:technology"))
    assert response.status_code == 200
    routes = {route["key"]: route for route in response.context["technology_routes"]}
    node = next(node for node in routes["hero"]["nodes"] if node["key"] == disabled_blue_purple_node)
    assert not node["enabled"] and not node["available"]
    assert node["current_effect"] == "暂未开放" and node["daily_output"] is None
    assert routes["hero"]["ready_to_complete"]
    assert routes["wolf"]["selectable"]
    content = response.content.decode()
    assert reverse("guilds:upgrade_tech", args=[disabled_blue_purple_node]) not in content
    assert reverse("guilds:select_technology_route", args=["wolf"]) in content
    assert "暂未开放的节点不计入完成条件" in content


def test_equipment_forge_unlocks_mechanism_blueprint(technology_world):
    guild, member = technology_world
    equipment_forge = GuildTechnology.objects.create(
        guild=guild, tech_key="forging_equipment_forge", level=0, max_level=3
    )
    mechanism_blueprint = GuildTechnology.objects.create(
        guild=guild, tech_key="forging_mechanism_blueprint", level=0, max_level=5
    )
    grain = GuildWarehouse.objects.create(guild=guild, item_key="grain", quantity=100_000_000, contribution_cost=2)
    gold = GuildWarehouse.objects.create(guild=guild, item_key="gold_bar", quantity=500, contribution_cost=1200)
    ruby = GuildWarehouse.objects.create(guild=guild, item_key="red_ruby", quantity=500, contribution_cost=1200)
    with pytest.raises(GuildTechnologyError, match="请先选择并开启该科技路线"):
        upgrade_technology(guild, "forging_equipment_forge", member.user)
    Guild.objects.filter(pk=guild.pk).update(active_technology_route="forging")
    with pytest.raises(GuildTechnologyError, match="前置科技未达到1级"):
        upgrade_technology(guild, "forging_mechanism_blueprint", member.user)
    gold.refresh_from_db()
    ruby.refresh_from_db()
    assert gold.quantity == 500
    upgrade_technology(guild, "forging_equipment_forge", member.user)
    grain.refresh_from_db()
    gold.refresh_from_db()
    ruby.refresh_from_db()
    equipment_forge.refresh_from_db()
    assert grain.quantity == 80_000_000
    assert gold.quantity == 455
    assert ruby.quantity == 360
    assert equipment_forge.level == 1
    upgrade_technology(guild, "forging_mechanism_blueprint", member.user)
    grain.refresh_from_db()
    gold.refresh_from_db()
    ruby.refresh_from_db()
    mechanism_blueprint.refresh_from_db()
    assert grain.quantity == 74_000_000
    assert gold.quantity == 445
    assert ruby.quantity == 324
    assert mechanism_blueprint.level == 1


def test_equipment_forge_upgrade_form_submits_csrf_token(technology_world):
    guild, member = technology_world
    Guild.objects.filter(pk=guild.pk).update(active_technology_route="forging")
    GuildTechnology.objects.create(guild=guild, tech_key="forging_equipment_forge", level=0, max_level=3)
    GuildWarehouse.objects.create(guild=guild, item_key="grain", quantity=50_000_000, contribution_cost=2)
    GuildWarehouse.objects.create(guild=guild, item_key="gold_bar", quantity=500, contribution_cost=1200)
    GuildWarehouse.objects.create(guild=guild, item_key="red_ruby", quantity=500, contribution_cost=1200)

    client = Client(enforce_csrf_checks=True)
    client.force_login(member.user)
    page = client.get(reverse("guilds:technology"))
    upgrade_url = reverse("guilds:upgrade_tech", args=["forging_equipment_forge"])
    upgrade_form = re.search(
        rf'<form\b[^>]*action="{re.escape(upgrade_url)}"[^>]*>(.*?)</form>',
        page.content.decode(),
        re.DOTALL,
    )
    assert upgrade_form is not None
    token = re.search(r'name="csrfmiddlewaretoken"\s+value="([^"]+)"', upgrade_form.group(1))
    assert token is not None

    response = client.post(upgrade_url, {"csrfmiddlewaretoken": token.group(1)})

    assert response.status_code == 302
    assert GuildTechnology.objects.get(guild=guild, tech_key="forging_equipment_forge").level == 1


def test_equipment_forge_migration_reopens_completed_route_without_resetting_progress(technology_world):
    from importlib import import_module
    from types import SimpleNamespace

    from django.apps import apps
    from django.db import connection

    guild, _member = technology_world
    Guild.objects.filter(pk=guild.pk).update(
        completed_technology_routes=["hero", "forging"], active_technology_route="wolf"
    )
    blueprint = GuildTechnology.objects.create(
        guild=guild, tech_key="forging_mechanism_blueprint", level=5, max_level=5
    )
    migration = import_module("guilds.migrations.0035_forging_equipment_forge")
    migration.add_equipment_forge(apps, SimpleNamespace(connection=connection))
    tech = GuildTechnology.objects.get(guild=guild, tech_key="forging_equipment_forge")
    assert (tech.level, tech.max_level, tech.category) == (0, 10, "forging")
    guild.refresh_from_db()
    assert guild.completed_technology_routes == ["hero"]
    assert guild.active_technology_route == "wolf"
    blueprint.refresh_from_db()
    assert blueprint.level == 5
    tech.level = 4
    tech.save(update_fields=["level"])
    migration.add_equipment_forge(apps, SimpleNamespace(connection=connection))
    tech.refresh_from_db()
    assert tech.level == 4


def test_equipment_forge_is_in_the_forging_tree_and_shows_daily_boxes(technology_world, client):
    guild, member = technology_world
    GuildTechnology.objects.create(guild=guild, tech_key="forging_equipment_forge", level=3, max_level=3)
    client.force_login(member.user)
    response = client.get(reverse("guilds:technology"))
    assert response.status_code == 200
    forging = next(route for route in response.context["technology_routes"] if route["key"] == "forging")
    node = next(node for node in forging["nodes"] if node["key"] == "forging_equipment_forge")
    blueprint = next(node for node in forging["nodes"] if node["key"] == "forging_mechanism_blueprint")
    node_keys = [node["key"] for node in forging["nodes"]]
    tactical_cards = {
        node["key"]: node
        for node in forging["nodes"]
        if node["key"] in {"forging_slave_card", "forging_theft_card", "forging_injury_card"}
    }
    assert node["max_level"] == 3
    assert node["requires"] == ()
    assert blueprint["requires"] == ("forging_equipment_forge",)
    assert node_keys.index("forging_equipment_forge") < node_keys.index("forging_mechanism_blueprint")
    assert set(tactical_cards) == {"forging_slave_card", "forging_theft_card", "forging_injury_card"}
    assert all(card["requires"] == ("forging_equipment_forge",) for card in tactical_cards.values())
    assert "帮会蓝装箱 ×2" in node["daily_output"]
    assert "帮会精铸装备箱 ×1" in node["daily_output"]
    assert "帮会宗师秘匣 ×1" in node["daily_output"]


def test_wolf_orange_horses_scale_production_interval_3_2_1_by_level(technology_world, client, monkeypatch):
    from datetime import timedelta
    from decimal import Decimal

    from django.utils import timezone

    guild, member = technology_world
    GuildWarehouse.objects.create(guild=guild, item_key="grain", quantity=100_000_000)
    horse = GuildTechnology.objects.create(
        guild=guild, tech_key="wolf_lightning_horse", category="wolf", level=1, max_level=3
    )
    white = GuildTechnology.objects.create(
        guild=guild, tech_key="wolf_golden_white_horse", category="wolf", level=2, max_level=3
    )

    upkeep = production_service.get_guild_technology_daily_upkeep(guild)
    # Lv1 lightning: 6000 / 3 = 2000 contrib/d; Lv2 white: 10000 / 2 = 5000 contrib/d -> total 7000 contrib/d
    assert upkeep == {"silver": Decimal("420000"), "grain": Decimal("630000")}

    client.force_login(member.user)
    response = client.get(reverse("guilds:technology"))
    wolf = next(route for route in response.context["technology_routes"] if route["key"] == "wolf")
    nodes = {node["key"]: node for node in wolf["nodes"]}
    assert nodes["wolf_lightning_horse"]["production_interval_days"] == 3
    assert nodes["wolf_lightning_horse"]["current_effect"] == "每3天产出已解锁"
    assert nodes["wolf_lightning_horse"]["next_effect"] == "每2天产出已解锁"
    assert nodes["wolf_golden_white_horse"]["production_interval_days"] == 2
    assert nodes["wolf_golden_white_horse"]["current_effect"] == "每2天产出已解锁"
    assert nodes["wolf_golden_white_horse"]["next_effect"] == "每日产出已解锁"

    now = timezone.localtime(timezone.now()).replace(hour=0, minute=1, second=0, microsecond=0)
    monkeypatch.setattr("guilds.tasks.timezone.now", lambda: now)
    process_single_guild_production.run(guild.pk)
    assert GuildWarehouse.objects.get(guild=guild, item_key="equip_shandianqiulongju").quantity == 1
    assert GuildWarehouse.objects.get(guild=guild, item_key="equip_jinjingbailongju").quantity == 1

    # Day +2 (even 10s earlier due to Celery beat jitter): white horse (2-day interval) produces again;
    # lightning horse (3-day interval) does not yet.
    monkeypatch.setattr("guilds.tasks.timezone.now", lambda: now + timedelta(days=2) - timedelta(seconds=10))
    process_single_guild_production.run(guild.pk)
    assert GuildWarehouse.objects.get(guild=guild, item_key="equip_shandianqiulongju").quantity == 1
    assert GuildWarehouse.objects.get(guild=guild, item_key="equip_jinjingbailongju").quantity == 2

    # Day +3: lightning horse (3-day interval) produces again; white horse (last ran on Day +2) does not.
    monkeypatch.setattr("guilds.tasks.timezone.now", lambda: now + timedelta(days=3))
    process_single_guild_production.run(guild.pk)
    assert GuildWarehouse.objects.get(guild=guild, item_key="equip_shandianqiulongju").quantity == 2
    assert GuildWarehouse.objects.get(guild=guild, item_key="equip_jinjingbailongju").quantity == 2

    # Upgrade lightning horse to Lv3 -> produces every day (1 horse/day).
    horse.level = 3
    horse.save(update_fields=["level"])
    monkeypatch.setattr("guilds.tasks.timezone.now", lambda: now + timedelta(days=4))
    process_single_guild_production.run(guild.pk)
    assert GuildWarehouse.objects.get(guild=guild, item_key="equip_shandianqiulongju").quantity == 3
    assert GuildWarehouse.objects.get(guild=guild, item_key="equip_jinjingbailongju").quantity == 3
    assert white.level == 2


def test_migration_0051_rebalances_equipment_forge_levels_warehouse_costs_and_box_templates_idempotently(
    django_user_model,
):
    from importlib import import_module
    from types import SimpleNamespace

    from django.apps import apps
    from django.db import connection

    from gameplay.models import ItemTemplate

    migration = import_module("guilds.migrations.0051_rebalance_guild_tech_and_gear_boxes")
    founder = django_user_model.objects.create_user(username="mig_0051_founder")
    ensure_manor(founder)

    cases = [(0, 0), (1, 1), (6, 1), (7, 2), (8, 2), (9, 3), (10, 3)]
    techs = []
    for idx, (old_level, expected_level) in enumerate(cases):
        g = Guild.objects.create(name=f"迁移0051帮_{idx}", founder=founder, is_active=True)
        t = GuildTechnology.objects.create(
            guild=g, tech_key="forging_equipment_forge", category="forging", level=old_level, max_level=10
        )
        techs.append((t, expected_level))

    wh_guild = Guild.objects.create(name="迁移0051仓库帮", founder=founder, is_active=True)
    refined_wh = GuildWarehouse.objects.create(
        guild=wh_guild, item_key="guild_gear_box_refined_purple", quantity=2, contribution_cost=1500
    )
    master_wh = GuildWarehouse.objects.create(
        guild=wh_guild, item_key="guild_gear_box_master", quantity=1, contribution_cost=2500
    )

    for box_key in ("guild_gear_box_refined_purple", "guild_gear_box_master"):
        ItemTemplate.objects.update_or_create(
            key=box_key,
            defaults={
                "name": "旧帮会箱",
                "description": "旧概率10%",
                "effect_type": ItemTemplate.EffectType.LOOT_BOX,
                "effect_payload": {"gear_chance": 1, "gear_choices": [{"item_key": "equip_panlonggun", "weight": 1}]},
                "rarity": "purple",
                "is_usable": True,
                "image": f"items/keep_{box_key}.webp",
            },
        )

    migration.rebalance_guild_tech_and_gear_boxes(apps, SimpleNamespace(connection=connection))
    # 再次运行保持幂等（不会把已映射的 2/3 级再次压回 1 级）。
    migration.rebalance_guild_tech_and_gear_boxes(apps, SimpleNamespace(connection=connection))

    for tech, expected_level in techs:
        tech.refresh_from_db()
        assert (tech.level, tech.max_level) == (expected_level, 3)

    refined_wh.refresh_from_db()
    master_wh.refresh_from_db()
    assert refined_wh.contribution_cost == 2000
    assert master_wh.contribution_cost == 3500

    from pathlib import Path

    from core.game_data.item_catalog import load_item_templates_by_key

    yaml_items = load_item_templates_by_key(Path(__file__).resolve().parents[1] / "data" / "item_templates.yaml")
    for box_key in ("guild_gear_box_refined_purple", "guild_gear_box_master"):
        tpl = ItemTemplate.objects.get(key=box_key)
        assert tpl.description == yaml_items[box_key]["description"]
        assert "%" not in tpl.description
        assert tpl.default_bound is False
        assert tpl.image.name == f"items/keep_{box_key}.webp"


def test_migration_0052_rebalances_skill_books_levels_warehouse_costs_and_box_templates_idempotently(
    django_user_model,
):
    from importlib import import_module
    from types import SimpleNamespace

    from django.apps import apps
    from django.db import connection

    from gameplay.models import ItemTemplate

    migration = import_module("guilds.migrations.0052_rebalance_guild_skill_and_gear_boxes_3tier")
    founder = django_user_model.objects.create_user(username="mig_0052_founder")
    ensure_manor(founder)

    cases = [(0, 0), (1, 1), (6, 1), (7, 2), (8, 2), (9, 3), (10, 3)]
    techs = []
    for idx, (old_level, expected_level) in enumerate(cases):
        g = Guild.objects.create(name=f"迁移0052帮_{idx}", founder=founder, is_active=True)
        t = GuildTechnology.objects.create(
            guild=g, tech_key="hero_skill_books", category="hero", level=old_level, max_level=10
        )
        techs.append((t, expected_level))

    wh_guild = Guild.objects.create(name="迁移0052仓库帮", founder=founder, is_active=True)
    wh_rows = {}
    for item_key in migration.UPDATED_WAREHOUSE_CONTRIBUTION_COSTS:
        wh_rows[item_key] = GuildWarehouse.objects.create(
            guild=wh_guild, item_key=item_key, quantity=2, contribution_cost=999
        )

    for box_key in migration.UPDATED_GUILD_BOX_KEYS:
        ItemTemplate.objects.update_or_create(
            key=box_key,
            defaults={
                "name": "旧帮会箱",
                "description": "旧文案",
                "effect_type": ItemTemplate.EffectType.LOOT_BOX,
                "effect_payload": {
                    "skill_book_chance": 1,
                    "skill_book_choices": [{"item_key": "book_ice_curse", "weight": 1}],
                },
                "rarity": "purple",
                "is_usable": True,
                "image": f"items/keep_0052_{box_key}.webp",
            },
        )

    # 若帮会当前在研英雄系且其余节点已满、仅门客技能书为 9/10 级，压缩至 3/3 满级后应同步结算完成态。
    completing_guild = Guild.objects.create(
        name="迁移0052满线帮",
        founder=founder,
        is_active=True,
        active_technology_route="hero",
        completed_technology_routes=["wolf"],
    )
    hero_route = next(route for route in TECHNOLOGY_ROUTES if route["key"] == "hero")
    for node in hero_route["nodes"]:
        if not node["enabled"]:
            continue
        if node["key"] == "hero_skill_books":
            GuildTechnology.objects.create(
                guild=completing_guild, tech_key="hero_skill_books", category="hero", level=9, max_level=10
            )
        else:
            GuildTechnology.objects.create(
                guild=completing_guild,
                tech_key=node["key"],
                category="hero",
                level=int(node["max_level"]),
                max_level=int(node["max_level"]),
            )

    migration.rebalance_guild_skill_and_gear_boxes_3tier(apps, SimpleNamespace(connection=connection))
    # 再次运行保持幂等（不会把已映射的 2/3 级再次压回 1 级）。
    migration.rebalance_guild_skill_and_gear_boxes_3tier(apps, SimpleNamespace(connection=connection))

    completing_guild.refresh_from_db()
    assert completing_guild.active_technology_route == ""
    assert completing_guild.completed_technology_routes == ["wolf", "hero"]

    for tech, expected_level in techs:
        tech.refresh_from_db()
        assert (tech.level, tech.max_level) == (expected_level, 3)

    for item_key, expected_cost in migration.UPDATED_WAREHOUSE_CONTRIBUTION_COSTS.items():
        wh_rows[item_key].refresh_from_db()
        assert wh_rows[item_key].contribution_cost == expected_cost

    from pathlib import Path

    from core.game_data.item_catalog import load_item_templates_by_key

    yaml_items = load_item_templates_by_key(Path(__file__).resolve().parents[1] / "data" / "item_templates.yaml")
    for box_key in migration.UPDATED_GUILD_BOX_KEYS:
        tpl = ItemTemplate.objects.get(key=box_key)
        assert "random_item_groups" not in tpl.effect_payload
        assert tpl.description == yaml_items[box_key]["description"]
        assert "%" not in tpl.description
        assert tpl.default_bound is False
        assert tpl.image.name == f"items/keep_0052_{box_key}.webp"


def test_sheep_wrath_node_hides_redeemable_item_details(technology_world, client):
    guild, member = technology_world
    GuildTechnology.objects.create(guild=guild, tech_key="sheep_wrath", level=1, max_level=1)
    client.force_login(member.user)

    response = client.get(reverse("guilds:technology"))

    content = response.content.decode("utf-8")
    assert response.status_code == 200
    assert "帮会资产道具 · 羊的愤怒" not in content
    assert "每 5 天产出 1 个" not in content
    assert content.count("guild_sheep_wrath.webp") == 1
    assert "5000 贡献兑换" not in content
    assert "1 根金条" not in content
    assert "每位成员每 7 天" not in content
