import trade.services.market_service as market_service


def test_load_trade_market_rules_normalizes_yaml_payload(monkeypatch):
    market_service.clear_trade_market_rules_cache()
    monkeypatch.setattr(
        market_service,
        "load_yaml_data",
        lambda *args, **kwargs: {"listing_fees": {"7200": "6000", "bad": 1, "0": 10, "86400": 20000}},
    )
    market_service.clear_trade_market_rules_cache()

    loaded = market_service.load_trade_market_rules()

    assert loaded["listing_fees"] == {7200: 6000, 86400: 20000}
    assert loaded["pricing"]["min_multiplier"] == market_service.MIN_PRICE_MULTIPLIER
    assert loaded["pricing"]["max_multiplier"] == market_service.MAX_PRICE_MULTIPLIER
    assert loaded["pricing"]["affix_equipment_multiplier"] == market_service.DEFAULT_AFFIX_EQUIPMENT_MULTIPLIER
    assert loaded["pricing"]["category_reference_rules"] == market_service.DEFAULT_CATEGORY_REFERENCE_RULES
    assert loaded["visibility_delay"]["enabled"] is True


def test_load_trade_market_rules_normalizes_decoupled_pricing_rules(monkeypatch):
    market_service.clear_trade_market_rules_cache()
    monkeypatch.setattr(
        market_service,
        "load_yaml_data",
        lambda *args, **kwargs: {
            "listing_fees": {7200: 5000},
            "pricing": {
                "affix_equipment_multiplier": "1.75",
                "category_reference_rules": {
                    "equip_device": {"orange": {"fixed": "3500000"}, "unknown_rarity": {"fixed": 100}},
                    "equipment": {
                        "purple": {"multiplier": "20", "min_price": "400000"},
                        "blue": {"multiplier": -1},
                    },
                    "bad_category": {"blue": {"fixed": 1000}},
                },
            },
        },
    )
    market_service.clear_trade_market_rules_cache()

    pricing = market_service.get_pricing_rules()

    assert pricing["affix_equipment_multiplier"] == 1.75
    assert pricing["category_reference_rules"] == {
        "equip_device": {"orange": {"fixed": 3_500_000}},
        "equipment": {"purple": {"multiplier": 20.0, "min_price": 400_000}},
    }

    # 非法词条倍率（< 1.0 或布尔）回退到默认值
    monkeypatch.setattr(
        market_service,
        "load_yaml_data",
        lambda *args, **kwargs: {
            "listing_fees": {7200: 5000},
            "pricing": {"affix_equipment_multiplier": 0.5},
        },
    )
    market_service.clear_trade_market_rules_cache()
    assert market_service.get_pricing_rules()["affix_equipment_multiplier"] == (
        market_service.DEFAULT_AFFIX_EQUIPMENT_MULTIPLIER
    )


def test_clear_trade_market_rules_cache_refreshes_listing_fees(monkeypatch):
    market_service.clear_trade_market_rules_cache()
    monkeypatch.setattr(
        market_service,
        "load_yaml_data",
        lambda *args, **kwargs: {"listing_fees": {7200: 7000, 28800: 12000}},
    )

    market_service.clear_trade_market_rules_cache()

    assert market_service.LISTING_FEES == {7200: 7000, 28800: 12000}
