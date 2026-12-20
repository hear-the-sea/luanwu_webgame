from __future__ import annotations

from io import StringIO

import pytest
from django.core.management import call_command
from django.utils import timezone

from gameplay.services.runtime_configs import format_runtime_config_summary, reload_runtime_configs


def test_format_runtime_config_summary_orders_known_keys():
    summary = {
        "shop_items": 3,
        "auction_items": 2,
        "warehouse_techs": 1,
        "forge_equipment": 4,
    }

    rendered = format_runtime_config_summary(summary)

    assert rendered == "shop_items=3, auction_items=2, warehouse_techs=1, forge_equipment=4"


def test_reload_runtime_configs_command_renders_summary(monkeypatch):
    out = StringIO()
    err = StringIO()
    monkeypatch.setattr(
        "gameplay.management.commands.reload_runtime_configs.reload_runtime_configs",
        lambda: {
            "shop_items": 3,
            "auction_items": 2,
            "warehouse_techs": 1,
            "forge_equipment": 4,
            "guest_growth_rarities": 7,
        },
    )

    call_command("reload_runtime_configs", stdout=out, stderr=err, verbosity=0)
    rendered = out.getvalue()
    warning = err.getvalue()

    assert "[OK] 运行期配置已刷新:" in rendered
    assert "shop_items=3" in rendered
    assert "forge_equipment=4" in rendered
    assert "guest_growth_rarities=7" in rendered
    assert "仅刷新当前进程内存缓存" not in rendered
    assert "仅刷新当前进程内存缓存" in warning
    assert "virtual_player_names.yaml" in warning
    assert "will not reflect the new values until the process is restarted" not in rendered
    assert "will not reflect the new values until the process is restarted" not in warning


def test_reload_runtime_configs_refreshes_jail_persuasion_profiles(monkeypatch):
    import gameplay.services.jail_persuasion.profiles as profiles_module

    calls: list[str] = []
    monkeypatch.setattr(
        profiles_module,
        "clear_jail_persuasion_profiles_cache",
        lambda: calls.append("clear"),
    )
    monkeypatch.setattr(
        profiles_module,
        "load_jail_persuasion_profiles",
        lambda: calls.append("load") or {"methods": {"a": {}, "b": {}, "c": {}, "d": {}}},
    )

    summary = reload_runtime_configs()

    assert calls == ["clear", "load"]
    assert summary["jail_persuasion_methods"] == 4
    assert "jail_persuasion_methods=4" in format_runtime_config_summary(summary)


def test_reload_runtime_configs_updates_arena_module_constants(monkeypatch):
    """reload_runtime_configs() must propagate fresh values into arena/core.py module globals."""
    import gameplay.services.arena.core as arena_core
    import gameplay.services.arena.rules as arena_rules_module
    from gameplay.services.arena.rules import clear_arena_rules_cache

    try:
        clear_arena_rules_cache()
        with monkeypatch.context() as patcher:
            patcher.setattr(
                arena_rules_module,
                "load_yaml_data",
                lambda *args, **kwargs: {
                    "registration": {
                        "max_guests_per_entry": 7,
                        "registration_silver_cost": 1234,
                        "daily_participation_limit": 5,
                        "tournament_player_limit": 4,
                    },
                    "runtime": {
                        "round_interval_seconds": 300,
                        "completed_retention_seconds": 120,
                        "round_retry_seconds": 10,
                        "recruiting_lock_key": "arena:test:refresh",
                        "recruiting_lock_timeout": 3,
                    },
                    "rewards": {
                        "base_participation_coins": 99,
                        "rank_bonus_coins": {1: 500, 2: 250},
                    },
                },
            )

            reload_runtime_configs()

            assert arena_core.ARENA_MAX_GUESTS_PER_ENTRY == 7
            assert arena_core.ARENA_REGISTRATION_SILVER_COST == 1234
            assert arena_core.ARENA_ROUND_INTERVAL_SECONDS == 300
            assert arena_core.ARENA_BASE_PARTICIPATION_COINS == 99
            assert arena_core.ARENA_RECRUITING_LOCK_KEY == "arena:test:refresh"
    finally:
        clear_arena_rules_cache()
        reload_runtime_configs()


def test_reload_runtime_configs_updates_arena_coop_module_constants(monkeypatch):
    """reload_runtime_configs() must propagate fresh values into arena/coop_core.py module globals."""
    import gameplay.services.arena.coop_core as arena_coop_core
    import gameplay.services.arena.coop_rules as arena_coop_rules_module
    from gameplay.services.arena.coop_rules import clear_arena_coop_rules_cache

    try:
        clear_arena_coop_rules_cache()
        with monkeypatch.context() as patcher:
            patcher.setattr(
                arena_coop_rules_module,
                "load_yaml_data",
                lambda *args, **kwargs: {
                    "registration": {
                        "player_limit": 4,
                        "guest_limit_per_entry": 2,
                        "daily_participation_limit": 6,
                        "prepare_duration_seconds": 45,
                        "registration_silver_cost": 888,
                        "recruiting_lock_key": "arena:coop:test:refresh",
                        "recruiting_lock_timeout": 9,
                    },
                    "runtime": {
                        "completed_retention_seconds": 321,
                    },
                    "contribution": {
                        "minimum_share_bps": 777,
                    },
                    "rewards": {
                        "participation_coins": 66,
                    },
                    "enemy": {
                        "boss": {
                            "template_key": "arena_gl_top_zhang_wuji_boss",
                            "display_name": "测试张无忌",
                        }
                    },
                },
            )

            summary = reload_runtime_configs()

            assert arena_coop_core.ARENA_COOP_PLAYER_LIMIT == 4
            assert arena_coop_core.ARENA_COOP_MAX_GUESTS_PER_ENTRY == 2
            assert arena_coop_core.ARENA_COOP_DAILY_PARTICIPATION_LIMIT == 6
            assert arena_coop_core.ARENA_COOP_PREPARE_DURATION_SECONDS == 45
            assert arena_coop_core.ARENA_COOP_COMPLETED_RETENTION_SECONDS == 321
            assert arena_coop_core.ARENA_COOP_MINIMUM_SHARE_BPS == 777
            assert arena_coop_core.ARENA_COOP_REGISTRATION_SILVER_COST == 888
            assert arena_coop_core.ARENA_COOP_RECRUITING_LOCK_KEY == "arena:coop:test:refresh"
            assert arena_coop_core.ARENA_COOP_RECRUITING_LOCK_TIMEOUT == 9
            assert summary["arena_coop_rank_rules"] == len(arena_coop_core.ARENA_COOP_RULES["rewards"]["rank_rewards"])
    finally:
        clear_arena_coop_rules_cache()
        reload_runtime_configs()


def test_reload_runtime_configs_rejects_invalid_arena_override_setting(monkeypatch, settings):
    import gameplay.services.arena.rules as arena_rules_module
    from gameplay.services.arena.rules import clear_arena_rules_cache

    settings.ARENA_DAILY_PARTICIPATION_LIMIT = "bad-limit"

    try:
        clear_arena_rules_cache()
        with monkeypatch.context() as patcher:
            patcher.setattr(
                arena_rules_module,
                "load_yaml_data",
                lambda *args, **kwargs: {
                    "registration": {
                        "max_guests_per_entry": 7,
                        "registration_silver_cost": 1234,
                        "daily_participation_limit": 5,
                        "tournament_player_limit": 4,
                    },
                    "runtime": {
                        "round_interval_seconds": 300,
                        "completed_retention_seconds": 120,
                        "round_retry_seconds": 10,
                        "recruiting_lock_key": "arena:test:refresh",
                        "recruiting_lock_timeout": 3,
                    },
                    "rewards": {
                        "base_participation_coins": 99,
                        "rank_bonus_coins": {1: 500, 2: 250},
                    },
                },
            )

            with pytest.raises(AssertionError, match="invalid arena setting ARENA_DAILY_PARTICIPATION_LIMIT"):
                reload_runtime_configs()
    finally:
        clear_arena_rules_cache()
        del settings.ARENA_DAILY_PARTICIPATION_LIMIT
        reload_runtime_configs()


def test_reload_runtime_configs_rejects_invalid_stable_production_config(monkeypatch):
    import gameplay.services.buildings.stable as stable_module

    try:
        stable_module.clear_stable_production_cache()
        with monkeypatch.context() as patcher:
            patcher.setattr(
                stable_module,
                "load_yaml_data",
                lambda *args, **kwargs: {
                    "production": {
                        "equip_bad_horse": {
                            "grain_cost": True,
                            "base_duration": 180,
                            "required_horsemanship": 2,
                        }
                    }
                },
            )

            with pytest.raises(AssertionError, match="invalid stable production grain_cost"):
                reload_runtime_configs()
    finally:
        stable_module.clear_stable_production_cache()
        reload_runtime_configs()


def test_reload_runtime_configs_rejects_invalid_forge_equipment_config(monkeypatch):
    import gameplay.services.buildings.forge as forge_module

    try:
        forge_module.clear_forge_equipment_cache()
        with monkeypatch.context() as patcher:
            patcher.setattr(
                forge_module,
                "load_yaml_data",
                lambda *args, **kwargs: {
                    "equipment": {
                        "equip_bad": {
                            "category": "helmet",
                            "materials": {"tong": True},
                            "base_duration": 120,
                            "required_forging": 2,
                        }
                    }
                },
            )

            with pytest.raises(AssertionError, match="invalid forge config equipment.equip_bad.materials.tong"):
                reload_runtime_configs()
    finally:
        forge_module.clear_forge_equipment_cache()
        reload_runtime_configs()


def test_reload_runtime_configs_updates_guild_module_constants(monkeypatch):
    """reload_runtime_configs() must propagate fresh values into guilds/constants.py module globals."""
    import guilds.constants as guild_constants
    from guilds.constants import clear_guild_rules_cache

    try:
        clear_guild_rules_cache()
        with monkeypatch.context() as patcher:
            patcher.setattr(
                "guilds.constants.load_yaml_data",
                lambda *args, **kwargs: {
                    "pagination": {"guild_list_page_size": 55, "guild_hall_display_limit": 33},
                    "creation": {"guild_creation_cost": {"gold_bar": 9}, "guild_upgrade_base_cost": 12},
                    "contribution": {
                        "units": {"silver": 1000, "grain": 2000, "gold_bar": 1},
                        "rates": {"silver": 3, "grain": 4},
                        "daily_limits": {"silver": 200000, "grain": 80000},
                        "troop_rates": {0: 1, 1: 1, 3: 3, 5: 6, 7: 12},
                        "daily_troop_contribution_limit": 321,
                        "min_donation_amount": 500,
                    },
                    "technology": {
                        "upgrade_costs": {
                            "forging_equipment_forge": {"silver": 7000, "grain": 3000, "gold_bar": 2},
                        },
                        "names": {"forging_equipment_forge": "刷新锻造"},
                        "descriptions": {"forging_equipment_forge": "刷新后的科技简介"},
                    },
                    "warehouse": {"daily_exchange_limit": 15},
                    "hero_pool": {
                        "slot_limit": 4,
                        "battle_lineup_limit": 30,
                        "dispatch_guest_base_limit": 8,
                        "replace_cooldown_seconds": 900,
                    },
                },
            )

            reload_runtime_configs()

            assert guild_constants.GUILD_LIST_PAGE_SIZE == 55
            assert guild_constants.GUILD_HALL_DISPLAY_LIMIT == 33
            assert guild_constants.GUILD_CREATION_COST == {"gold_bar": 9}
            assert guild_constants.GUILD_UPGRADE_BASE_COST == 12
            assert guild_constants.CONTRIBUTION_UNITS == {"silver": 1000, "grain": 2000, "gold_bar": 1, "red_ruby": 1}
            assert guild_constants.TROOP_CONTRIBUTION_RATES == {"0": 1, "1": 1, "3": 3, "5": 6, "7": 12}
            assert guild_constants.DAILY_TROOP_CONTRIBUTION_LIMIT == 321
            assert guild_constants.MIN_DONATION_AMOUNT == 500
            assert guild_constants.TECH_DESCRIPTIONS["forging_equipment_forge"] == "刷新后的科技简介"
            assert guild_constants.DAILY_EXCHANGE_LIMIT == 15
            assert guild_constants.GUILD_HERO_POOL_SLOT_LIMIT == 2
            assert guild_constants.GUILD_BATTLE_LINEUP_LIMIT == 20
            assert guild_constants.GUILD_DISPATCH_GUEST_BASE_LIMIT == 5
            assert guild_constants.GUILD_HERO_POOL_REPLACE_COOLDOWN_SECONDS == 900
    finally:
        clear_guild_rules_cache()
        reload_runtime_configs()


def test_reload_runtime_configs_updates_guild_service_runtime_values(monkeypatch):
    import guilds.services.hero_pool as hero_pool_service
    import guilds.services.technology as technology_service
    from guilds.constants import clear_guild_rules_cache

    try:
        clear_guild_rules_cache()
        with monkeypatch.context() as patcher:
            patcher.setattr(
                "guilds.constants.load_yaml_data",
                lambda *args, **kwargs: {
                    "technology": {
                        "upgrade_costs": {"forging_equipment_forge": {"silver": 7000, "grain": 3000, "gold_bar": 2}},
                        "upgrade_cost_curves": {"standard_10": {2: 5}},
                        "upgrade_cost_curve_by_tech": {"forging_equipment_forge": "standard_10"},
                    },
                    "hero_pool": {
                        "replace_cooldown_seconds": 120,
                    },
                },
            )

            reload_runtime_configs()

            cost = technology_service.calculate_tech_upgrade_cost("forging_equipment_forge", 0)
            level_two_cost = technology_service.calculate_tech_upgrade_cost("forging_equipment_forge", 1)
            lineup_cost = technology_service.calculate_tech_upgrade_cost("guild_lineup_capacity", 0)
            submitted_at = timezone.now()
            cooldown_until = hero_pool_service._replace_cooldown_until(
                type("Entry", (), {"last_submitted_at": submitted_at})()
            )

            assert cost == {"silver": 7000, "grain": 3000, "gold_bar": 2, "red_ruby": 140}
            assert level_two_cost == {"silver": 35000, "grain": 15000, "gold_bar": 10, "red_ruby": 700}
            assert lineup_cost == {"silver": 400000, "grain": 400000, "red_ruby": 7}
            assert int((cooldown_until - submitted_at).total_seconds()) == 120
    finally:
        clear_guild_rules_cache()
        reload_runtime_configs()


def test_reload_runtime_configs_refreshes_recruitment_rarity_cache(monkeypatch):
    import guests.utils.recruitment_utils as recruitment_utils

    payload = {
        "value": {
            "total_weight": 100,
            "weights": {
                "orange": 1,
                "hermit": 2,
                "purple": 3,
                "red": 4,
                "blue": 5,
                "green": 6,
                "gray": 7,
            },
        }
    }

    try:
        recruitment_utils.clear_recruitment_rarity_cache()
        with monkeypatch.context() as patcher:
            patcher.setattr(recruitment_utils, "load_yaml_data", lambda *args, **kwargs: payload["value"])

            total_weight, rarity_weights, rarity_distribution = recruitment_utils.get_recruitment_rarity_distribution()
            assert total_weight == 100
            assert dict(rarity_weights)["green"] == 6
            assert dict(rarity_distribution)["black"] == 72

            payload["value"] = {
                "total_weight": 100,
                "weights": {
                    "orange": 11,
                    "hermit": 12,
                    "purple": 13,
                    "red": 14,
                    "blue": 15,
                    "green": 16,
                    "gray": 17,
                },
            }

            reload_runtime_configs()

            refreshed_total_weight, refreshed_weights, refreshed_distribution = (
                recruitment_utils.get_recruitment_rarity_distribution()
            )
            assert refreshed_total_weight == 100
            assert dict(refreshed_weights)["green"] == 16
            assert dict(refreshed_distribution)["black"] == 2
            assert recruitment_utils.TOTAL_WEIGHT == 100
            assert dict(recruitment_utils.RARITY_WEIGHTS)["green"] == 16
            assert recruitment_utils.BLACK_WEIGHT == 2
            assert dict(recruitment_utils.RARITY_DISTRIBUTION)["black"] == 2
    finally:
        recruitment_utils.clear_recruitment_rarity_cache()
        reload_runtime_configs()


def test_reload_runtime_configs_clears_additional_caches_in_order(monkeypatch):
    import battle.troops as battle_troops
    import core.game_data.equipment_value as equipment_value
    import gameplay.services.buildings.forge as forge_module
    import gameplay.services.qiannv as qiannv_module
    import gameplay.services.recruitment.templates as recruitment_templates

    calls: list[str] = []
    monkeypatch.setattr(recruitment_templates, "clear_troop_cache", lambda: calls.append("clear_troop_cache"))
    monkeypatch.setattr(
        battle_troops,
        "invalidate_troop_templates_cache",
        lambda: calls.append("invalidate_troop_templates_cache"),
    )
    monkeypatch.setattr(
        forge_module,
        "clear_recruitment_equipment_keys_cache",
        lambda: calls.append("clear_recruitment_equipment_keys_cache"),
    )
    monkeypatch.setattr(qiannv_module, "clear_qiannv_rescue_cache", lambda: calls.append("clear_qiannv_rescue_cache"))
    monkeypatch.setattr(equipment_value, "clear_skill_catalog_cache", lambda: calls.append("clear_skill_catalog_cache"))

    reload_runtime_configs()

    assert calls.index("clear_troop_cache") < calls.index("clear_recruitment_equipment_keys_cache")
    assert calls.index("clear_recruitment_equipment_keys_cache") < calls.index("invalidate_troop_templates_cache")
    assert "clear_qiannv_rescue_cache" in calls
    assert "clear_skill_catalog_cache" in calls


def test_reload_runtime_configs_clears_local_caches_when_redis_delete_fails(monkeypatch):
    import battle.troops as battle_troops
    import core.game_data.equipment_value as equipment_value
    import gameplay.services.buildings.forge as forge_module
    import gameplay.services.qiannv as qiannv_module
    import gameplay.services.recruitment.templates as recruitment_templates

    calls: list[str] = []
    monkeypatch.setattr(
        battle_troops.cache,
        "delete",
        lambda _key: (_ for _ in ()).throw(RuntimeError("redis down")),
    )
    monkeypatch.setattr(
        battle_troops.load_troop_templates_from_yaml,
        "cache_clear",
        lambda: calls.append("battle_troops_yaml_cleared"),
    )
    monkeypatch.setattr(recruitment_templates, "clear_troop_cache", lambda: calls.append("clear_troop_cache"))
    monkeypatch.setattr(
        forge_module,
        "clear_recruitment_equipment_keys_cache",
        lambda: calls.append("clear_recruitment_equipment_keys_cache"),
    )
    monkeypatch.setattr(qiannv_module, "clear_qiannv_rescue_cache", lambda: calls.append("clear_qiannv_rescue_cache"))
    monkeypatch.setattr(equipment_value, "clear_skill_catalog_cache", lambda: calls.append("clear_skill_catalog_cache"))

    with pytest.raises(RuntimeError, match="redis down"):
        reload_runtime_configs()

    assert "clear_troop_cache" in calls
    assert "clear_recruitment_equipment_keys_cache" in calls
    assert "clear_qiannv_rescue_cache" in calls
    assert "clear_skill_catalog_cache" in calls
    assert "battle_troops_yaml_cleared" in calls


def test_reload_runtime_configs_invalidates_recruitment_equipment_keys_cache(monkeypatch):
    import gameplay.services.buildings.forge as forge_module
    import gameplay.services.recruitment.templates as recruitment_templates

    state = {"equipment": ["equip_old_spear"]}

    try:
        recruitment_templates.clear_troop_cache()
        forge_module.clear_recruitment_equipment_keys_cache()
        with monkeypatch.context() as patcher:
            patcher.setattr(
                recruitment_templates,
                "load_yaml_data",
                lambda *args, **kwargs: {
                    "troops": [{"key": "spearman", "recruit": {"equipment": list(state["equipment"])}}]
                },
            )
            assert forge_module.get_recruitment_equipment_keys() == {"equip_old_spear"}

            state["equipment"] = ["equip_new_blade"]
            assert forge_module.get_recruitment_equipment_keys() == {"equip_old_spear"}

            reload_runtime_configs()
            assert forge_module.get_recruitment_equipment_keys() == {"equip_new_blade"}
    finally:
        recruitment_templates.clear_troop_cache()
        forge_module.clear_recruitment_equipment_keys_cache()


def test_reload_runtime_configs_invalidates_qiannv_and_skill_catalog_caches(tmp_path, monkeypatch):
    from pathlib import Path

    import core.game_data.equipment_value as equipment_value
    import gameplay.services.qiannv as qiannv_module

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    rescue_path = data_dir / "qiannv_rescue.yaml"
    rescue_path.write_text("enemy_guests: []\nenemy_troops: {dao_ke: 10}\nenemy_technology: {}\n", encoding="utf-8")

    # equipment_value._load_skill_catalog resolves Path(__file__).resolve().parent.parent.parent / "data"
    skill_path = Path(equipment_value.__file__).resolve().parent.parent.parent / "data" / "guest_skills.yaml"
    original_read_text = Path.read_text
    skill_state = {"name": "旧技能名"}

    def _fake_read_text(self: Path, *args, **kwargs):
        if self == skill_path:
            return f"skills:\n  - key: test_skill\n    name: {skill_state['name']}\n"
        return original_read_text(self, *args, **kwargs)

    # Only redirect qiannv's BASE_DIR lookup without affecting runtime_configs' other YAML loads.
    fake_settings = type("FakeSettings", (), {"BASE_DIR": tmp_path})()
    try:
        qiannv_module.clear_qiannv_rescue_cache()
        equipment_value.clear_skill_catalog_cache()
        with monkeypatch.context() as patcher:
            patcher.setattr(qiannv_module, "settings", fake_settings)
            patcher.setattr(Path, "read_text", _fake_read_text)

            assert qiannv_module._rescue_enemy()["enemy_troops"] == {"dao_ke": 10}
            assert equipment_value._load_skill_catalog()["test_skill"]["name"] == "旧技能名"

            rescue_path.write_text(
                "enemy_guests: []\nenemy_troops: {dao_ke: 99}\nenemy_technology: {}\n", encoding="utf-8"
            )
            skill_state["name"] = "新技能名"
            assert qiannv_module._rescue_enemy()["enemy_troops"] == {"dao_ke": 10}
            assert equipment_value._load_skill_catalog()["test_skill"]["name"] == "旧技能名"

            reload_runtime_configs()
            assert qiannv_module._rescue_enemy()["enemy_troops"] == {"dao_ke": 99}
            assert equipment_value._load_skill_catalog()["test_skill"]["name"] == "新技能名"
    finally:
        qiannv_module.clear_qiannv_rescue_cache()
        equipment_value.clear_skill_catalog_cache()
