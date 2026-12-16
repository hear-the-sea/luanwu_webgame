import gameplay.services.buildings.forge as forge_service


def test_load_forge_equipment_config_normalizes_yaml_payload(monkeypatch):
    forge_service.clear_forge_equipment_cache()
    monkeypatch.setattr(
        forge_service,
        "load_yaml_data",
        lambda *args, **kwargs: {
            "equipment": {
                "equip_test": {
                    "category": "helmet",
                    "materials": {"tong": "3"},
                    "base_duration": "120",
                    "required_forging": "2",
                },
            }
        },
    )

    forge_service.clear_forge_equipment_cache()
    loaded = forge_service.load_forge_equipment_config()

    assert loaded == {
        "equip_test": {
            "category": "helmet",
            "materials": {"tong": 3},
            "base_duration": 120,
            "required_forging": 2,
        }
    }


def test_load_forge_equipment_config_rejects_invalid_entry(monkeypatch):
    forge_service.clear_forge_equipment_cache()
    monkeypatch.setattr(
        forge_service,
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
    forge_service.load_forge_equipment_config.cache_clear()

    try:
        with __import__("pytest").raises(
            AssertionError, match="invalid forge config equipment.equip_bad.materials.tong"
        ):
            forge_service.load_forge_equipment_config()
    finally:
        monkeypatch.undo()
        forge_service.clear_forge_equipment_cache()


def test_clear_forge_equipment_cache_refreshes_global_equipment_config(monkeypatch):
    forge_service.clear_forge_equipment_cache()
    monkeypatch.setattr(
        forge_service,
        "load_yaml_data",
        lambda *args, **kwargs: {
            "equipment": {
                "equip_refresh": {
                    "category": "armor",
                    "materials": {"tie": 5},
                    "base_duration": 180,
                    "required_forging": 3,
                }
            }
        },
    )

    forge_service.clear_forge_equipment_cache()

    assert forge_service.EQUIPMENT_CONFIG == {
        "equip_refresh": {
            "category": "armor",
            "materials": {"tie": 5},
            "base_duration": 180,
            "required_forging": 3,
        }
    }


def test_load_forge_equipment_config_includes_advanced_helmets():
    forge_service.clear_forge_equipment_cache()

    loaded = forge_service.load_forge_equipment_config()

    assert loaded["equip_yulindin"] == {
        "category": "helmet",
        "materials": {"tie": 1},
        "base_duration": 105,
        "required_forging": 5,
    }
    assert loaded["equip_baihongkui"] == {
        "category": "helmet",
        "materials": {"tie": 1, "xi": 1},
        "base_duration": 150,
        "required_forging": 7,
    }
