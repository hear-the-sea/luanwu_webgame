from __future__ import annotations

import textwrap
from pathlib import Path

import pytest
import yaml

from gameplay.models import ItemTemplate
from trade.services import shop_config


@pytest.mark.django_db
def test_load_shop_config_normalizes_invalid_entries(tmp_path, monkeypatch):
    cfg_path = tmp_path / "shop_items.yaml"
    cfg_path.write_text(
        textwrap.dedent(
            """
            items:
              - item_key: item_a
                price: -5
                buy_price: 30
                stock: -3
                daily_refresh: "true"
                daily_limit: 3
              - item_key: item_b
                price: foo
                buy_price: -10
                stock: bar
                daily_refresh: "false"
                daily_limit: 0
              - item_key: item_c
                daily_limit: true
              - item_key: ""
                stock: 1
              - bad_entry
            """
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(shop_config, "SHOP_CONFIG_PATH", cfg_path)

    configs = shop_config.load_shop_config()
    assert [c.item_key for c in configs] == ["item_a", "item_b", "item_c"]

    assert configs[0].price is None
    assert configs[0].buy_price == 30
    assert configs[0].stock == 0
    assert configs[0].daily_refresh is True
    assert configs[0].daily_limit == 3

    assert configs[1].price is None
    assert configs[1].buy_price is None
    assert configs[1].stock == 0
    assert configs[1].daily_refresh is False
    assert configs[1].daily_limit is None

    assert configs[2].daily_limit is None


@pytest.mark.django_db
def test_shop_config_is_limited_to_grain_trumpet_medicine_recruit_equipment_and_guest_scrolls():
    allowed_medicine_keys = {
        "zhixuesan",
        "jinchuangyao",
        "baijiwan",
        "baicaodan",
        "buxuedan",
        "dingxiangdan",
        "tianxiangyuluwan",
    }
    allowed_scroll_keys = {
        "zhuyingtai_guest_scroll",
        "liangshanbo_guest_scroll",
        "mawencai_guest_scroll",
        "xiaozhao_recruit_scroll",
        "sengoku_oda_nobunaga_guest_scroll",
        "sengoku_tokugawa_ieyasu_guest_scroll",
        "sengoku_uesugi_kenshin_guest_scroll",
        "sengoku_toyotomi_hideyoshi_guest_scroll",
        "sengoku_takeda_shingen_guest_scroll",
        "sengoku_sanada_yukimura_guest_scroll",
        "sengoku_otani_yoshitsugu_guest_scroll",
        "sengoku_mori_motonari_guest_scroll",
        "sengoku_sanada_masayuki_guest_scroll",
        "sengoku_ishida_mitsunari_guest_scroll",
        "sengoku_mori_ranmaru_guest_scroll",
    }

    troop_data = yaml.safe_load(Path("data/troop_templates.yaml").read_text(encoding="utf-8"))
    allowed_equipment_keys = {
        equipment_key
        for troop in troop_data["troops"]
        for equipment_key in (troop.get("recruit") or {}).get("equipment") or []
    }

    expected_keys = (
        {"grain", "small_trumpet", "upgrade_speedup_card", "recruitment_speedup_card"}
        | allowed_medicine_keys
        | allowed_scroll_keys
        | allowed_equipment_keys
    )
    actual_keys = {config.item_key for config in shop_config.load_shop_config()}

    assert actual_keys == expected_keys


@pytest.mark.django_db
def test_recruitment_speedup_card_shop_config_price_and_daily_limit():
    config = shop_config.get_shop_item_config("recruitment_speedup_card")
    assert config is not None
    assert config.buy_price == 100_000
    assert config.price is None
    assert config.stock == -1
    assert config.daily_limit == 3


@pytest.mark.django_db
def test_tracked_skill_books_are_not_sold_in_shop():
    tracked_skill_books = {
        "book_prison_break_blade",
        "book_city_felling_strike",
        "book_fatal_chain_sword",
        "book_meteor_pierce_moon",
        "book_hell_instant_formation",
        "book_steadfast_planning",
        "book_iron_wall_heart",
        "book_last_chance_revival",
        "book_draw_enemy_blades",
        "book_desperate_beast",
        "book_bloodthirsty_fury",
        "book_comrade_command",
        "book_ceyin_heji",
        "book_qizheng_xiangsheng",
        "book_yiyi_dailao",
        "book_ningfeng_zhiying",
    }
    shop_item_keys = {config.item_key for config in shop_config.load_shop_config()}

    assert tracked_skill_books.isdisjoint(shop_item_keys)


@pytest.mark.django_db
def test_recruit_equipment_shop_prices_match_recruitment_tiers():
    troop_data = yaml.safe_load(Path("data/troop_templates.yaml").read_text(encoding="utf-8"))
    tier_buy_prices = {1: 300, 3: 750, 5: 1800, 7: 2800}
    tier_sell_prices = {1: 70, 3: 210, 5: 620, 7: 820}
    tier_costs = {1: 1200, 3: 4240, 5: 9152, 7: 14200}
    mount_prices = {
        "equip_zaohongma": (1240, 620),
        "equip_huangbiaoma": (1952, 976),
        "equip_dawanma": (3000, 1500),
    }
    shop_config_by_key = {config.item_key: config for config in shop_config.load_shop_config()}
    for troop in troop_data["troops"]:
        recruit = troop.get("recruit") or {}
        equipment = recruit.get("equipment") or []
        if not equipment:
            continue
        total_cost = 0
        for equipment_key in equipment:
            config = shop_config_by_key[equipment_key]
            mount_pair = mount_prices.get(equipment_key)
            if mount_pair is not None:
                expected_buy_price, expected_sell_price = mount_pair
            else:
                expected_buy_price = tier_buy_prices[recruit["tech_level"]]
                expected_sell_price = tier_sell_prices[recruit["tech_level"]]
            assert config.stock == -1
            assert config.buy_price == expected_buy_price, equipment_key
            assert config.price == expected_sell_price, equipment_key
            total_cost += config.buy_price
        if len(equipment) > 1:
            assert total_cost == tier_costs[recruit["tech_level"]], troop["key"]


@pytest.mark.django_db
def test_recruit_mounts_use_explicit_shop_prices():
    for item_key, sell_price, expected_buy_price in [
        ("equip_zaohongma", 620, 1240),
        ("equip_huangbiaoma", 975, 1952),
        ("equip_dawanma", 1500, 3000),
    ]:
        ItemTemplate.objects.create(
            key=item_key,
            name=item_key,
            effect_type="equip_mount",
            price=sell_price,
        )
        config = shop_config.get_shop_item_config(item_key)
        assert config is not None
        assert config.buy_price == expected_buy_price
        assert shop_config.get_sell_price(item_key) == expected_buy_price // 2
        assert shop_config.get_buy_price(item_key) == expected_buy_price
