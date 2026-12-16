from __future__ import annotations

import importlib
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from django.apps import apps
from django.db import connection

from gameplay.models import BuildingType, PlayerTechnology
from gameplay.services.manor.core import ensure_manor
from gameplay.services.missions_impl.launch_command import prepare_launch_inputs
from gameplay.services.raid.combat.travel import calculate_raid_travel_time
from gameplay.services.raid.map_search import get_manor_public_info
from gameplay.services.raid.scout import calculate_scout_travel_time
from gameplay.services.season.march import travel_time_seconds as season_travel_time_seconds
from gameplay.services.technology import get_march_speed_bonus, get_march_time_factor, get_technology_template
from gameplay.utils.resource_calculator import calculate_travel_time
from guilds.technology_tree import TECHNOLOGY_NODE_BY_KEY


@pytest.mark.django_db
def test_march_art_speeds_up_raid_scout_mission_and_season_travel(django_user_model):
    attacker_user = django_user_model.objects.create_user(username="march_attacker", password="pass123")
    defender_user = django_user_model.objects.create_user(username="march_defender", password="pass123")
    attacker = ensure_manor(attacker_user)
    defender = ensure_manor(defender_user)
    attacker.region = "region_a"
    attacker.coordinate_x = 0
    attacker.coordinate_y = 0
    attacker.save(update_fields=["region", "coordinate_x", "coordinate_y"])
    defender.region = "region_a"
    defender.coordinate_x = 60
    defender.coordinate_y = 0
    defender.save(update_fields=["region", "coordinate_x", "coordinate_y"])

    template = get_technology_template("march_art")
    assert template["effect_per_level"] == pytest.approx(0.05)
    assert template["max_level"] == 10

    assert get_march_speed_bonus(None) == 0.0
    assert get_march_speed_bonus(SimpleNamespace()) == 0.0
    assert get_march_speed_bonus(attacker) == 0.0
    assert get_march_time_factor(attacker) == pytest.approx(1.0)

    guest = SimpleNamespace(agility=160)
    raid_lv0 = calculate_raid_travel_time(attacker, defender, [guest], {})
    public_lv0 = get_manor_public_info(defender, viewer=attacker)
    scout_lv0 = calculate_scout_travel_time(attacker, defender)
    mission_lv0 = calculate_travel_time(1200, [guest], {}, {})
    season_lv0 = season_travel_time_seconds(1200, [guest], {})

    PlayerTechnology.objects.create(manor=attacker, tech_key="march_art", level=10)
    assert get_march_speed_bonus(attacker) == pytest.approx(0.50)
    assert get_march_time_factor(attacker) == pytest.approx(1.0 / 1.5)

    raid_lv10 = calculate_raid_travel_time(attacker, defender, [guest], {})
    public_lv10 = get_manor_public_info(defender, viewer=attacker)
    scout_lv10 = calculate_scout_travel_time(attacker, defender)
    mission_lv10 = calculate_travel_time(1200, [guest], {}, {}, march_speed_bonus=get_march_speed_bonus(attacker))
    season_lv10 = season_travel_time_seconds(1200, [guest], {}, march_speed_bonus=get_march_speed_bonus(attacker))

    assert raid_lv10 < raid_lv0
    assert public_lv10["travel_march_factor"] == pytest.approx(1.0 / 1.5)
    assert public_lv10["travel_time"] < public_lv0["travel_time"]
    assert scout_lv10 < scout_lv0
    assert mission_lv10 == int(mission_lv0 / 1.5)
    assert season_lv10 == int(season_lv0 / 1.5)

    # 防守任务为敌军来袭，不受己方行军术影响。
    defense_mission = SimpleNamespace(is_defense=True, base_travel_time=1800)
    _, _, defense_seconds = prepare_launch_inputs(
        attacker,
        defense_mission,
        [],
        {},
        scale_duration=lambda value, minimum=1: max(minimum, int(value)),
    )
    assert defense_seconds == 1800


@pytest.mark.django_db
def test_migration_0345_syncs_and_reverts_building_descriptions():
    migration = importlib.import_module("gameplay.migrations.0345_sync_building_descriptions")
    migration_0371 = importlib.import_module(
        "gameplay.migrations.0371_accelerate_troop_recruitment_and_training_ground"
    )
    yaml_data = yaml.safe_load(Path("data/building_templates.yaml").read_text(encoding="utf-8"))
    by_key = {row["key"]: row["description"] for row in yaml_data["buildings"]}

    for key, (_old_desc, new_desc) in migration.BUILDING_DESCRIPTION_UPDATES.items():
        if key == migration_0371.TRAINING_GROUND_KEY:
            assert migration_0371.OLD_DESCRIPTION == new_desc
            assert by_key[key] == migration_0371.NEW_DESCRIPTION
        else:
            assert by_key[key] == new_desc

    bt, _ = BuildingType.objects.update_or_create(
        key="oath_grove",
        defaults={
            "name": "结义林",
            "description": migration.BUILDING_DESCRIPTION_UPDATES["oath_grove"][0],
            "category": "special",
            "resource_type": "silver",
        },
    )

    schema_editor = SimpleNamespace(connection=connection)
    migration.apply_building_descriptions(apps, schema_editor)
    bt.refresh_from_db()
    assert bt.description == by_key["oath_grove"]

    migration.revert_building_descriptions(apps, schema_editor)
    bt.refresh_from_db()
    assert bt.description == migration.BUILDING_DESCRIPTION_UPDATES["oath_grove"][0]

    migration.apply_building_descriptions(apps, schema_editor)
    bt.refresh_from_db()
    assert bt.description == by_key["oath_grove"]


@pytest.mark.django_db
def test_migration_0371_syncs_and_reverts_training_ground_description():
    migration = importlib.import_module("gameplay.migrations.0371_accelerate_troop_recruitment_and_training_ground")
    yaml_data = yaml.safe_load(Path("data/building_templates.yaml").read_text(encoding="utf-8"))
    by_key = {row["key"]: row["description"] for row in yaml_data["buildings"]}

    assert by_key[migration.TRAINING_GROUND_KEY] == migration.NEW_DESCRIPTION

    bt, _ = BuildingType.objects.update_or_create(
        key=migration.TRAINING_GROUND_KEY,
        defaults={
            "name": "练功场",
            "description": migration.OLD_DESCRIPTION,
            "category": "personnel",
            "resource_type": "grain",
        },
    )

    schema_editor = SimpleNamespace(connection=connection)
    migration.apply_training_ground_description(apps, schema_editor)
    bt.refresh_from_db()
    assert bt.description == migration.NEW_DESCRIPTION

    migration.revert_training_ground_description(apps, schema_editor)
    bt.refresh_from_db()
    assert bt.description == migration.OLD_DESCRIPTION

    migration.apply_training_ground_description(apps, schema_editor)
    bt.refresh_from_db()
    assert bt.description == migration.NEW_DESCRIPTION


def test_unified_naming_and_guild_public_tech_copy_accuracy():
    tech_yaml = yaml.safe_load(Path("data/technology_templates.yaml").read_text(encoding="utf-8"))
    techs = {row["key"]: row for row in tech_yaml["technologies"]}
    assert techs["scout_art"]["name"] == "侦察术"
    assert techs["scout_art"]["effect_per_level"] == pytest.approx(0.01)
    assert techs["dao_defense"]["name"] == "横练铁衫"
    assert techs["dao_hp"]["name"] == "旭日回元"

    assert TECHNOLOGY_NODE_BY_KEY["wolf_force"]["name"] == "嗜血铁骑·攻击"
    assert "门客" in TECHNOLOGY_NODE_BY_KEY["guild_lineup_capacity"]["description"]
    assert "护院" not in TECHNOLOGY_NODE_BY_KEY["guild_lineup_capacity"]["description"]
    assert "帮会PVP" in TECHNOLOGY_NODE_BY_KEY["march_speed"]["description"]
    assert "帮会任务" not in TECHNOLOGY_NODE_BY_KEY["march_speed"]["description"]
    assert "蓝色及以上" in TECHNOLOGY_NODE_BY_KEY["wolf_plunder_card"]["description"]
    assert "蓝色及以上" in TECHNOLOGY_NODE_BY_KEY["forging_theft_card"]["description"]

    for guide_path in (
        Path("gameplay/templates/gameplay/partials/guide_guest_basics.html"),
        Path("gameplay/templates/gameplay/partials/guide_wealth.html"),
        Path("gameplay/templates/gameplay/partials/guide_troops.html"),
        Path("gameplay/templates/gameplay/partials/guide_battle_basics.html"),
    ):
        content = guide_path.read_text(encoding="utf-8")
        assert "游侠宝塔" not in content
        assert "侦查术" not in content
