from guilds.constants import DEFAULT_GUILD_RULES, clear_guild_rules_cache, load_guild_rules, normalize_guild_rules


def test_normalize_guild_rules_uses_defaults_for_invalid_root():
    assert normalize_guild_rules(["invalid-root"]) == DEFAULT_GUILD_RULES


def test_default_daily_donation_limits_match_guild_rules():
    expected_rates = {"silver": 1, "grain": 1, "gold_bar": 800, "red_ruby": 400}
    expected_troop_rates = {"0": 1, "1": 1, "3": 2, "5": 4, "7": 6}
    assert DEFAULT_GUILD_RULES["contribution"]["daily_limits"] == {
        "silver": 1_000_000,
        "grain": 1_000_000,
        "gold_bar": 5,
        "red_ruby": 10,
    }
    assert load_guild_rules()["contribution"]["daily_limits"] == {
        "silver": 1_000_000,
        "grain": 1_000_000,
        "gold_bar": 5,
        "red_ruby": 10,
    }
    assert DEFAULT_GUILD_RULES["contribution"]["rates"] == expected_rates
    assert load_guild_rules()["contribution"]["rates"] == expected_rates
    assert DEFAULT_GUILD_RULES["contribution"]["troop_rates"] == expected_troop_rates
    assert load_guild_rules()["contribution"]["troop_rates"] == expected_troop_rates
    assert load_guild_rules()["technology"]["production_upkeep"] == {
        "silver_per_contribution": 60,
        "grain_per_contribution": 90,
    }


def test_normalize_guild_rules_merges_and_clamps_values():
    loaded = normalize_guild_rules(
        {
            "pagination": {"guild_list_page_size": "30"},
            "creation": {"guild_creation_cost": {"gold_bar": "3"}, "guild_upgrade_base_cost": "8"},
            "contribution": {
                "units": {"silver": "1000", "grain": "2000", "gold_bar": "1"},
                "rates": {"silver": "2", "gold_bar": "50"},
                "daily_limits": {"grain": "60000", "gold_bar": "20"},
                "troop_rates": {0: "1", 1: "1", 3: "3", 5: "6", 7: "12"},
                "daily_troop_contribution_limit": "300",
                "min_donation_amount": "1",
            },
            "technology": {
                "upgrade_costs": {"forging_equipment_forge": {"silver": "6000", "grain": 2500, "gold_bar": 2}},
                "upgrade_cost_curves": {"standard_10": {2: "3"}},
                "upgrade_cost_curve_by_tech": {"forging_equipment_forge": "standard_10"},
                "upgrade_cost_overrides": {
                    "wolf_soul_container": {2: {"red_ruby": "333", "gold_bar": "155"}},
                },
                "production_upkeep": {"silver_per_contribution": "70"},
                "names": {"forging_equipment_forge": "新装备锻造"},
                "descriptions": {"forging_equipment_forge": "新的科技简介"},
            },
            "warehouse": {
                "daily_exchange_limit": "12",
            },
            "hero_pool": {
                "slot_limit": "3",
                "battle_lineup_limit": "25",
                "replace_cooldown_seconds": "1200",
            },
        }
    )

    assert loaded["pagination"]["guild_list_page_size"] == 30
    assert loaded["creation"]["guild_creation_cost"]["gold_bar"] == 3
    assert loaded["creation"]["guild_upgrade_base_cost"] == 8
    assert loaded["contribution"]["units"] == {"silver": 1000, "grain": 2000, "gold_bar": 1, "red_ruby": 1}
    assert loaded["contribution"]["rates"]["silver"] == 2
    assert loaded["contribution"]["rates"]["gold_bar"] == 50
    assert loaded["contribution"]["daily_limits"]["grain"] == 60000
    assert loaded["contribution"]["daily_limits"]["gold_bar"] == 20
    assert loaded["contribution"]["troop_rates"] == {"0": 1, "1": 1, "3": 3, "5": 6, "7": 12}
    assert loaded["contribution"]["daily_troop_contribution_limit"] == 300
    assert loaded["contribution"]["min_donation_amount"] == 1
    assert loaded["technology"]["upgrade_costs"]["forging_equipment_forge"]["silver"] == 6000
    assert loaded["technology"]["upgrade_costs"]["forging_equipment_forge"]["grain"] == 2500
    assert loaded["technology"]["upgrade_costs"]["forging_equipment_forge"]["gold_bar"] == 2
    assert loaded["technology"]["names"]["forging_equipment_forge"] == "新装备锻造"
    assert loaded["technology"]["names"]["guild_lineup_capacity"] == "出战位扩容"
    assert loaded["technology"]["descriptions"]["forging_equipment_forge"] == "新的科技简介"
    assert (
        loaded["technology"]["descriptions"]["guild_lineup_capacity"]
        == "提高帮会出战名单的门客容量（基础20名，每级+1名，满级40名），适用于帮会任务与帮会PVP。"
    )
    assert loaded["technology"]["upgrade_costs"]["guild_lineup_capacity"] == {
        "silver": 400000,
        "grain": 400000,
        "red_ruby": 7,
    }
    assert loaded["technology"]["upgrade_costs"]["guild_dispatch_capacity"] == {
        "silver": 400000,
        "grain": 400000,
        "gold_bar": 1,
    }
    assert loaded["technology"]["upgrade_cost_overrides"].get("guild_lineup_capacity", {}) == {}
    assert "guild_dispatch_capacity" not in loaded["technology"]["upgrade_cost_overrides"]
    assert loaded["technology"]["upgrade_costs"]["wolf_soul_container"] == {
        "silver": 25000000,
        "grain": 25000000,
        "gold_bar": 26,
        "red_ruby": 145,
    }
    assert loaded["technology"]["production_upkeep"] == {
        "silver_per_contribution": 70,
        "grain_per_contribution": 90,
    }
    assert loaded["technology"]["upgrade_cost_curves"]["standard_10"]["2"] == 3
    assert loaded["technology"]["upgrade_cost_curves"]["standard_10"]["10"] == 55
    assert loaded["technology"]["upgrade_cost_curve_by_tech"]["forging_equipment_forge"] == "standard_10"
    assert loaded["technology"]["upgrade_cost_overrides"]["wolf_soul_container"] == {
        "2": {"red_ruby": 333, "gold_bar": 155},
    }
    assert loaded["technology"]["names"]["wolf_soul_container"] == "灵魂容器"
    assert loaded["warehouse"]["daily_exchange_limit"] == 12
    assert loaded["hero_pool"]["slot_limit"] == 2
    assert loaded["hero_pool"]["battle_lineup_limit"] == 20
    assert loaded["hero_pool"]["replace_cooldown_seconds"] == 1200


def test_load_guild_rules_reads_yaml_via_cache(monkeypatch):
    clear_guild_rules_cache()
    try:
        monkeypatch.setattr(
            "guilds.constants.load_yaml_data",
            lambda *args, **kwargs: {
                "pagination": {"guild_hall_display_limit": 9},
                "warehouse": {"daily_exchange_limit": 7},
            },
        )

        loaded = load_guild_rules()

        assert loaded["pagination"]["guild_hall_display_limit"] == 9
        assert loaded["warehouse"]["daily_exchange_limit"] == 7
    finally:
        clear_guild_rules_cache()


def test_load_guild_rules_normalizes_pvp_section():
    rules = normalize_guild_rules(
        {
            "pvp": {
                "base_travel_time_seconds": 28800,
                "newbie_protection_seconds": 172800,
                "defeat_protection_seconds": 43200,
                "max_daily_attack_count": 2,
                "max_daily_defense_count": 3,
                "max_target_level_gap": 3,
                "silver_floor": 20000,
                "silver_loot_percent": 10,
                "warehouse_loot_percent": 20,
                "fixed_attack_cost_silver": 10000,
                "warehouse_loot_whitelist": ["grain", "gold_bar", "red_ruby"],
            }
        }
    )

    assert rules["pvp"]["fixed_attack_cost_silver"] == 10000
    assert rules["pvp"]["base_travel_time_seconds"] == 28800
    assert rules["pvp"]["warehouse_loot_percent"] == 20
    assert rules["pvp"]["warehouse_loot_whitelist"] == ["grain", "gold_bar", "red_ruby"]
