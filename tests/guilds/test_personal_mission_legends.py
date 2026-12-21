"""民间传说任务的配置、迁移兼容与真实页面回归。"""

import random
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from django.apps import apps
from django.db import connection
from django.urls import reverse

from battle.combatants_pkg.ai_generator import build_named_ai_guests
from gameplay.models import MissionTemplate
from guests.management.commands.load_guest_templates import Command
from guests.models import GuestTemplate
from guilds.services.personal_missions import PERSONAL_GUILD_MISSION_KEYS

rules = import_module("gameplay.migrations.0217_personal_guild_folk_legends")
names = import_module("gameplay.migrations.0218_personal_guild_mission_names")
profile_alignment = import_module("gameplay.migrations.0229_personal_guild_guest_profile_alignment")
DATA = Path(__file__).resolve().parents[2] / "data"
MISSIONS = {
    row["key"]: row
    for row in yaml.safe_load((DATA / "mission_templates.yaml").read_text())["missions"]
    if row["key"] in PERSONAL_GUILD_MISSION_KEYS
}


def test_folk_legends_reference_existing_skills_and_match_importer_and_migration():
    boss_hp_rebalance = import_module("gameplay.migrations.0283_boss_hp_callback")
    mission_rebalance_289 = import_module("gameplay.migrations.0289_high_difficulty_mission_rebalance")
    mission_rebalance_299 = import_module("gameplay.migrations.0299_rebalance_mission_difficulty_curve")
    mission_rebalance_314 = import_module("gameplay.migrations.0314_rebalance_endgame_mission_difficulty")
    mission_rebalance_375 = import_module("gameplay.migrations.0375_rebalance_personal_guild_missions")
    skills = {row["key"] for row in yaml.safe_load((DATA / "guest_skills.yaml").read_text())["skills"]}
    heroes = yaml.safe_load((DATA / "guests/folk_legends.yaml").read_text())["heroes"]
    assert set(MISSIONS) == set(PERSONAL_GUILD_MISSION_KEYS) == set(rules.MISSION_DEFAULTS)
    for rarity, entries in heroes.items():
        for entry in entries:
            imported = Command()._build_template_from_stats(entry, rarity, entry["archetype"], entry["custom_stats"])
            expected = {
                **rules.ENEMY_DEFAULTS[entry["key"]],
                **profile_alignment.GUEST_DEFAULT_OVERRIDES.get(entry["key"], {}),
            }
            if entry["key"] in boss_hp_rebalance.BOSS_BASE_HP_UPDATES:
                expected["base_hp"] = boss_hp_rebalance.BOSS_BASE_HP_UPDATES[entry["key"]][1]
            if entry["key"] in mission_rebalance_375.BOSS_BASE_HP_UPDATES:
                expected["base_hp"] = mission_rebalance_375.BOSS_BASE_HP_UPDATES[entry["key"]][1]
            assert {key: imported[key] for key in expected} == expected
            assert imported["recruitable"] is False
    description_copy_updates = {
        "guild_personal_shaolin_night_shadow": (
            "八仙各执法宝渡海，惊动东海龙宫，惊涛骤起间水族封锁航道。帮会应邀遣人驰援，助众仙冲破海面围堵。\n\n"
            "此战仅可派遣门客（不带护院）。蟹将横甲嘲讽护阵，虾兵先锋趁势突进双目标穿刺，东海龙王居中以龙吟横扫全局。"
            "建议先集火破开蟹将防线，适合中期成型的蓝紫门客阵容稳步挑战。\n"
        ),
        "guild_personal_yanziwu_secret_letter": (
            "沉香负斧独赴华山，欲劈绝壁救出三圣母，山门之外却已被天兵天将层层封锁。帮会义不容辞，派你率众牵制守军，为他争得劈山之机。\n\n"
            "此战仅可派遣门客（不带护院）。梅山守将铁壁引敌，哮天犬残血愈战愈勇，二郎神兼具穿透强攻与稳步增伤。"
            "需注意阵容续航与爆发配合，适合后期紫将队伍挑战，赢取丰厚帮会贡献与红宝石。\n"
        ),
    }
    for key, mission in MISSIONS.items():
        expected = {
            **rules.MISSION_DEFAULTS[key],
            "name": names.MISSION_NAMES[key],
            "base_travel_time": 1200,
            **mission_rebalance_289.MISSION_UPDATES.get(key, {}),
            **mission_rebalance_299.MISSION_UPDATES.get(key, {}),
            **mission_rebalance_314.MISSION_UPDATES.get(key, {}),
            **mission_rebalance_375.MISSION_UPDATES.get(key, {}),
        }
        if key in description_copy_updates:
            expected["description"] = description_copy_updates[key]
        assert {field: value for field, value in mission.items() if field != "key"} == expected
        assert mission["guest_only"] and mission["mission_card_daily_limit"] == 0
        for enemy in mission["enemy_guests"]:
            assert enemy["key"] in rules.ENEMY_DEFAULTS
            assert set(enemy["skills"]) <= skills


@pytest.mark.django_db
def test_legend_migration_preserves_mission_identity_and_existing_run(django_user_model):
    from gameplay.models import Manor, MissionRun
    from guilds.models import Guild, GuildMember, GuildPersonalMissionParticipation

    user = django_user_model.objects.create_user(username="legend_history")
    manor = Manor.objects.get(user=user)
    guild = Guild.objects.create(name="传说帮会", founder=user)
    member = GuildMember.objects.create(guild=guild, user=user)
    key = next(iter(rules.MISSION_DEFAULTS))
    mission, _ = MissionTemplate.objects.update_or_create(key=key, defaults={"name": "旧任务"})
    run = MissionRun.objects.create(manor=manor, mission=mission)
    participation = GuildPersonalMissionParticipation.objects.create(
        mission_run=run, guild=guild, member=member, user=user, contribution_reward=100
    )
    unrelated = MissionTemplate.objects.create(key="legend_unrelated", name="其他任务", daily_limit=7)
    schema = SimpleNamespace(connection=connection)
    for _ in range(2):
        rules.sync_folk_legend_missions(apps, schema)
        names.rename_personal_guild_missions(apps, schema)
    mission.refresh_from_db()
    run.refresh_from_db()
    participation.refresh_from_db()
    unrelated.refresh_from_db()
    assert mission.name == "白蛇盗仙草"
    assert run.mission_id == mission.pk
    assert participation.mission_run_id == run.pk and participation.contribution_reward == 100
    assert unrelated.name == "其他任务" and unrelated.daily_limit == 7
    assert GuestTemplate.objects.filter(key__in=rules.ENEMY_DEFAULTS).count() == 8


@pytest.mark.django_db
@pytest.mark.parametrize("key", sorted(PERSONAL_GUILD_MISSION_KEYS))
def test_legend_enemy_rosters_build_with_their_declared_skills(key, monkeypatch):
    templates = {
        enemy_key: GuestTemplate.objects.update_or_create(key=enemy_key, defaults=defaults)[0]
        for enemy_key, defaults in rules.ENEMY_DEFAULTS.items()
    }
    monkeypatch.setattr("battle.combatants_pkg.ai_generator.get_all_guest_templates", lambda: templates)
    mission = MISSIONS[key]
    enemies = build_named_ai_guests(
        mission["enemy_guests"], mission["enemy_technology"]["guest_level"], rng=random.Random(42)
    )
    assert len(enemies) == len(mission["enemy_guests"])
    for enemy, config in zip(enemies, mission["enemy_guests"]):
        assert enemy.current_hp == enemy.max_hp and enemy.current_hp > 0
        assert enemy._override_skills == config["skills"]
        assert enemy._display_name_override == config["label"]


@pytest.mark.django_db
def test_legend_board_keeps_original_table_and_detail_layout(manor_with_user):
    _manor, client = manor_with_user
    key = "guild_personal_zhenlong_qipu"
    defaults = {**rules.MISSION_DEFAULTS[key], "name": names.MISSION_NAMES[key]}
    MissionTemplate.objects.update_or_create(key=key, defaults=defaults)
    response = client.get(reverse("gameplay:tasks") + f"?tab=guild&mission={key}")
    assert response.status_code == 200
    body = response.content.decode()
    for text in (
        "白蛇盗仙草",
        "本周剩余",
        "任务情报",
        "任务简介",
        "加入帮会后参加",
        "初级 · 门客",
        "初级 · 个人帮会任务",
        "<br>",
    ):
        assert text in body
    assert body.count('class="tw-mission-name-col">任务名称</th>') == 5
    assert "personal-guild-legends.css" not in body
    assert "legend-book" not in body
    assert "此行所为" not in body
    assert "天龙旧闻" not in body
    assert response.context["active_tab"] == "guild"


@pytest.mark.django_db
def test_0375_personal_guild_rebalance_is_idempotent_and_reversible():
    migration_375 = import_module("gameplay.migrations.0375_rebalance_personal_guild_missions")
    schema = SimpleNamespace(connection=connection)
    for key, prev in migration_375.PREVIOUS_MISSION_UPDATES.items():
        MissionTemplate.objects.update_or_create(
            key=key,
            defaults={"name": key, "description": prev["description"], "enemy_technology": prev["enemy_technology"]},
        )
    for guest_key, (old_hp, _new_hp) in migration_375.BOSS_BASE_HP_UPDATES.items():
        GuestTemplate.objects.update_or_create(
            key=guest_key,
            defaults={"name": guest_key, "archetype": "military", "rarity": "purple", "base_hp": old_hp},
        )

    for _ in range(2):
        migration_375.apply_personal_guild_mission_rebalance(apps, schema)
    for key, updated in migration_375.MISSION_UPDATES.items():
        row = MissionTemplate.objects.get(key=key)
        assert row.description == updated["description"]
        assert row.enemy_technology == updated["enemy_technology"]
    for guest_key, (_old_hp, new_hp) in migration_375.BOSS_BASE_HP_UPDATES.items():
        assert GuestTemplate.objects.get(key=guest_key).base_hp == new_hp

    migration_375.revert_personal_guild_mission_rebalance(apps, schema)
    for key, prev in migration_375.PREVIOUS_MISSION_UPDATES.items():
        row = MissionTemplate.objects.get(key=key)
        assert row.description == prev["description"]
        assert row.enemy_technology == prev["enemy_technology"]
    for guest_key, (old_hp, _new_hp) in migration_375.BOSS_BASE_HP_UPDATES.items():
        assert GuestTemplate.objects.get(key=guest_key).base_hp == old_hp
