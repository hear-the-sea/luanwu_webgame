from __future__ import annotations

from datetime import timedelta
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.db import connection
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone

from core.game_data.item_catalog import load_item_templates_payload
from core.utils.yaml_validators.templates import validate_item_templates
from gameplay.item_categories import ITEM_CATEGORY_SPECS, ItemCategoryKey, ItemSubcategoryKey, normalize_category_filter
from gameplay.models import InventoryItem, ItemTemplate
from gameplay.selectors.warehouse import get_warehouse_context
from gameplay.services.manor.core import ensure_manor
from trade.models import AuctionRound, AuctionSlot, MarketListing
from trade.page_context import build_trade_request_params
from trade.selectors import get_trade_context
from trade.services.auction.access import AUCTION_MIN_PRESTIGE
from trade.services.market_service import MARKET_MIN_PRESTIGE

DATA_DIR = Path(__file__).resolve().parents[1] / "data"
migration_0297 = import_module("gameplay.migrations.0297_item_template_categories")
migration_0298 = import_module("gameplay.migrations.0298_recategorize_haorenka_guest_summon")


def test_all_yaml_items_have_explicit_valid_two_tier_categories():
    raw = load_item_templates_payload((DATA_DIR / "item_templates.yaml"))
    validation = validate_item_templates(raw)
    assert validation.is_valid, [str(err) for err in validation.errors]

    items = raw["items"]
    assert len(items) >= 500
    for entry in items:
        assert entry.get("category"), f"{entry['key']} missing explicit category"
        assert entry.get("subcategory"), f"{entry['key']} missing explicit subcategory"

    by_key = {entry["key"]: entry for entry in items}
    assert (by_key["equip_huihugong"]["category"], by_key["equip_huihugong"]["subcategory"]) == (
        ItemCategoryKey.EQUIPMENT,
        ItemSubcategoryKey.EQUIP_WEAPON,
    )
    assert (by_key["haorenka"]["category"], by_key["haorenka"]["subcategory"]) == (
        ItemCategoryKey.GUEST_GROWTH,
        ItemSubcategoryKey.GUEST_SUMMON,
    )
    assert (by_key["zhang_clan_card"]["category"], by_key["zhang_clan_card"]["subcategory"]) == (
        ItemCategoryKey.GUEST_GROWTH,
        ItemSubcategoryKey.GUEST_SUMMON,
    )
    assert (
        by_key["mission_chest_v3_surname_legend_zhang"]["category"],
        by_key["mission_chest_v3_surname_legend_zhang"]["subcategory"],
    ) == (
        ItemCategoryKey.CHEST_SUPPLY,
        ItemSubcategoryKey.MISSION_CHEST,
    )
    assert (by_key["hengjing_guest_scroll"]["category"], by_key["hengjing_guest_scroll"]["subcategory"]) == (
        ItemCategoryKey.GUEST_GROWTH,
        ItemSubcategoryKey.GUEST_SUMMON,
    )
    assert (
        by_key["mission_chest_v3_chongyang_plague_god"]["category"],
        by_key["mission_chest_v3_chongyang_plague_god"]["subcategory"],
    ) == (
        ItemCategoryKey.CHEST_SUPPLY,
        ItemSubcategoryKey.MISSION_CHEST,
    )
    assert (
        by_key["mission_chest_v3_kunlun_fengtian_tan"]["category"],
        by_key["mission_chest_v3_kunlun_fengtian_tan"]["subcategory"],
    ) == (
        ItemCategoryKey.CHEST_SUPPLY,
        ItemSubcategoryKey.MISSION_CHEST,
    )
    assert (
        by_key["mission_chest_v3_sengoku_fenghualu"]["category"],
        by_key["mission_chest_v3_sengoku_fenghualu"]["subcategory"],
    ) == (
        ItemCategoryKey.CHEST_SUPPLY,
        ItemSubcategoryKey.MISSION_CHEST,
    )
    assert (
        by_key["sengoku_oda_nobunaga_guest_scroll"]["category"],
        by_key["sengoku_oda_nobunaga_guest_scroll"]["subcategory"],
    ) == (
        ItemCategoryKey.GUEST_GROWTH,
        ItemSubcategoryKey.GUEST_SUMMON,
    )
    for relic_key in ("arena_trial_relic_chest", "guild_boss_relic_chest", "auction_ancient_relic_chest"):
        assert (by_key[relic_key]["category"], by_key[relic_key]["subcategory"]) == (
            ItemCategoryKey.CHEST_SUPPLY,
            ItemSubcategoryKey.MISSION_CHEST,
        )
    for book_key in ("book_ceyin_heji", "book_qizheng_xiangsheng"):
        assert (by_key[book_key]["category"], by_key[book_key]["subcategory"]) == (
            ItemCategoryKey.GUEST_GROWTH,
            ItemSubcategoryKey.SKILL_BOOK,
        )

    counts_by_cat: dict[str, int] = {}
    for entry in items:
        counts_by_cat[entry["category"]] = counts_by_cat.get(entry["category"], 0) + 1
    assert set(counts_by_cat) == {spec.key for spec in ITEM_CATEGORY_SPECS}
    assert all(count > 0 for count in counts_by_cat.values())
    assert sum(counts_by_cat.values()) == len(items)


@pytest.mark.parametrize(
    ("patch", "expected_error_fragment"),
    [
        ({"category": "invalid_cat", "subcategory": "equip_weapon"}, "invalid_cat"),
        ({"category": "equipment", "subcategory": "invalid_sub"}, "invalid_sub"),
        ({"category": "equipment", "subcategory": "skill_book"}, "belongs to category 'guest_growth'"),
        ({"category": "equipment"}, "'subcategory' is required"),
        ({"subcategory": "equip_weapon"}, "'category' is required"),
    ],
)
def test_yaml_validator_rejects_invalid_item_category_pairs(patch, expected_error_fragment):
    payload = {
        "items": [
            {
                "key": "bad_cat_item",
                "name": "坏分类测试物品",
                "effect_type": "equip_weapon",
                **patch,
            }
        ]
    }
    result = validate_item_templates(payload)
    assert result.is_valid is False
    assert any(expected_error_fragment in err.message for err in result.errors)


@pytest.mark.parametrize(
    ("raw_cat", "raw_sub", "expected"),
    [
        ("all", "all", ("all", "all")),
        ("equipment", "all", ("equipment", "all")),
        ("equipment", "equip_weapon", ("equipment", "equip_weapon")),
        ("equipment", "skill_book", ("equipment", "all")),
        ("mission_chest", "all", ("chest_supply", "mission_chest")),
        ("equip_weapon", "all", ("equipment", "equip_weapon")),
        ("skill_book", "all", ("guest_growth", "skill_book")),
        ("medicine", "all", ("guest_growth", "medicine_exp")),
        ("experience_items", "all", ("guest_growth", "medicine_exp")),
        ("loot_box", "all", ("chest_supply", "all")),
        ("resource_pack", "all", ("chest_supply", "resource_pack")),
        ("resource", "all", ("material_token", "all")),
        ("tool", "all", ("utility_item", "all")),
        ("tools", "all", ("utility_item", "all")),
        ("magnifying_glass", "all", ("utility_item", "manor_utility")),
    ],
)
def test_normalize_category_filter_supports_new_and_legacy_keys(raw_cat, raw_sub, expected):
    assert normalize_category_filter(raw_cat, raw_sub) == expected


@pytest.mark.django_db
def test_item_template_auto_resolves_categories_and_migration_backfill_is_idempotent():
    weapon = ItemTemplate.objects.create(
        key="auto_weapon", name="测试长剑", effect_type="equip_weapon", rarity="purple"
    )
    chest = ItemTemplate.objects.create(
        key="mission_chest_auto_test", name="测试任务箱", effect_type="loot_box", is_usable=True
    )
    work_box = ItemTemplate.objects.create(
        key="work_chest_auto_test", name="测试打工箱", effect_type="loot_box", is_usable=True
    )
    blueprint = ItemTemplate.objects.create(key="blueprint_auto_sword", name="测试图纸", effect_type="tool")
    ranch_item = ItemTemplate.objects.create(key="ji", name="鸡", effect_type="resource")
    quest_token = ItemTemplate.objects.create(key="hulao_war_banner", name="虎牢关战旗", effect_type="resource")
    haorenka = ItemTemplate.objects.create(key="haorenka", name="好人卡", effect_type="resource")

    assert (weapon.category, weapon.subcategory) == (ItemCategoryKey.EQUIPMENT, ItemSubcategoryKey.EQUIP_WEAPON)
    assert weapon.category_display == "武器"
    assert weapon.full_category_display == "装备 · 武器"
    assert (chest.category, chest.subcategory) == (ItemCategoryKey.CHEST_SUPPLY, ItemSubcategoryKey.MISSION_CHEST)
    assert (work_box.category, work_box.subcategory) == (
        ItemCategoryKey.CHEST_SUPPLY,
        ItemSubcategoryKey.GUILD_WORK_CHEST,
    )
    assert (blueprint.category, blueprint.subcategory) == (
        ItemCategoryKey.BLUEPRINT_FRAGMENT,
        ItemSubcategoryKey.FORGE_BLUEPRINT,
    )
    assert (ranch_item.category, ranch_item.subcategory) == (
        ItemCategoryKey.MATERIAL_TOKEN,
        ItemSubcategoryKey.RANCH_PRODUCE,
    )
    assert (quest_token.category, quest_token.subcategory) == (
        ItemCategoryKey.MATERIAL_TOKEN,
        ItemSubcategoryKey.QUEST_TOKEN,
    )
    assert (haorenka.category, haorenka.subcategory) == (
        ItemCategoryKey.GUEST_GROWTH,
        ItemSubcategoryKey.GUEST_SUMMON,
    )

    # Clear stored categories directly in DB and verify migration backfill restores them idempotently.
    ItemTemplate.objects.filter(pk__in=[weapon.pk, chest.pk, ranch_item.pk, quest_token.pk, haorenka.pk]).update(
        category="", subcategory=""
    )
    for _ in range(2):
        migration_0297.backfill_item_template_categories(apps, SimpleNamespace(connection=connection))

    weapon.refresh_from_db()
    chest.refresh_from_db()
    ranch_item.refresh_from_db()
    quest_token.refresh_from_db()
    haorenka.refresh_from_db()
    assert (weapon.category, weapon.subcategory) == (ItemCategoryKey.EQUIPMENT, ItemSubcategoryKey.EQUIP_WEAPON)
    assert (chest.category, chest.subcategory) == (ItemCategoryKey.CHEST_SUPPLY, ItemSubcategoryKey.MISSION_CHEST)
    assert (ranch_item.category, ranch_item.subcategory) == (
        ItemCategoryKey.MATERIAL_TOKEN,
        ItemSubcategoryKey.RANCH_PRODUCE,
    )
    assert (quest_token.category, quest_token.subcategory) == (
        ItemCategoryKey.MATERIAL_TOKEN,
        ItemSubcategoryKey.QUEST_TOKEN,
    )
    assert (haorenka.category, haorenka.subcategory) == (
        ItemCategoryKey.GUEST_GROWTH,
        ItemSubcategoryKey.GUEST_SUMMON,
    )

    # Verify targeted migration 0298 moves legacy haorenka rows into guest_summon cleanly and reversibly.
    ItemTemplate.objects.filter(pk=haorenka.pk).update(
        category=ItemCategoryKey.MATERIAL_TOKEN,
        subcategory=ItemSubcategoryKey.CURRENCY_SUPPLY,
    )
    migration_0298.recategorize_haorenka_forward(apps, SimpleNamespace(connection=connection))
    haorenka.refresh_from_db()
    assert (haorenka.category, haorenka.subcategory) == (
        ItemCategoryKey.GUEST_GROWTH,
        ItemSubcategoryKey.GUEST_SUMMON,
    )
    migration_0298.recategorize_haorenka_reverse(apps, SimpleNamespace(connection=connection))
    haorenka.refresh_from_db()
    assert (haorenka.category, haorenka.subcategory) == (
        ItemCategoryKey.MATERIAL_TOKEN,
        ItemSubcategoryKey.CURRENCY_SUPPLY,
    )
    migration_0298.recategorize_haorenka_forward(apps, SimpleNamespace(connection=connection))
    haorenka.refresh_from_db()
    assert (haorenka.category, haorenka.subcategory) == (
        ItemCategoryKey.GUEST_GROWTH,
        ItemSubcategoryKey.GUEST_SUMMON,
    )


@pytest.mark.django_db
def test_warehouse_two_tier_categories_search_filters_and_sorting(django_user_model):
    user = django_user_model.objects.create_user(username="wh_taxonomy_filters", password="pass123")
    manor = ensure_manor(user)

    orange_weapon = ItemTemplate.objects.create(
        key="wh_cat_orange_sword", name="轩辕神剑", effect_type="equip_weapon", rarity="orange", price=90000
    )
    blue_armor = ItemTemplate.objects.create(
        key="wh_cat_blue_armor", name="校尉铠甲", effect_type="equip_armor", rarity="blue", price=5000
    )
    black_medicine = ItemTemplate.objects.create(
        key="wh_cat_black_med", name="止血散", effect_type="medicine", rarity="black", price=50
    )
    usable_chest = ItemTemplate.objects.create(
        key="work_chest_small_test",
        name="打工宝箱（小）",
        effect_type="loot_box",
        rarity="green",
        price=100,
        is_usable=True,
    )
    blueprint = ItemTemplate.objects.create(
        key="blueprint_qinglongdao_test",
        name="青龙刀图纸",
        effect_type="tool",
        rarity="blue",
        price=2000,
        is_usable=False,
    )

    inv_weapon = InventoryItem.objects.create(manor=manor, template=orange_weapon, quantity=3, bound_quantity=1)
    InventoryItem.objects.create(manor=manor, template=blue_armor, quantity=1, bound_quantity=0)
    InventoryItem.objects.create(manor=manor, template=black_medicine, quantity=20, bound_quantity=0)
    InventoryItem.objects.create(manor=manor, template=usable_chest, quantity=5, bound_quantity=5)
    InventoryItem.objects.create(manor=manor, template=blueprint, quantity=2, bound_quantity=0)

    # 1. All categories listed in canonical order with accurate counts
    ctx_all = get_warehouse_context(manor, "warehouse", "all")
    assert [c["key"] for c in ctx_all["categories"]] == ["all"] + [spec.key for spec in ITEM_CATEGORY_SPECS]
    counts = {c["key"]: c["count"] for c in ctx_all["categories"]}
    assert counts[ItemCategoryKey.EQUIPMENT] == 2
    assert counts[ItemCategoryKey.CHEST_SUPPLY] == 1
    assert counts[ItemCategoryKey.BLUEPRINT_FRAGMENT] == 1

    # 2. Primary category groups all equipment slots together & exposes subcategories
    ctx_equip = get_warehouse_context(manor, "warehouse", ItemCategoryKey.EQUIPMENT)
    assert {row.template.key for row in ctx_equip["inventory_items"]} == {
        "wh_cat_orange_sword",
        "wh_cat_blue_armor",
    }
    sub_keys = [s["key"] for s in ctx_equip["subcategories"]]
    assert (
        "all" in sub_keys and ItemSubcategoryKey.EQUIP_WEAPON in sub_keys and ItemSubcategoryKey.EQUIP_ARMOR in sub_keys
    )

    # 3. Subcategory narrows down precisely
    ctx_weapon = get_warehouse_context(
        manor, "warehouse", ItemCategoryKey.EQUIPMENT, selected_subcategory=ItemSubcategoryKey.EQUIP_WEAPON
    )
    assert {row.template.key for row in ctx_weapon["inventory_items"]} == {"wh_cat_orange_sword"}

    # 4. Search query, rarity='common' (matches black/gray), binding, usable_only
    ctx_search = get_warehouse_context(manor, "warehouse", "all", search_query="图纸")
    assert [row.template.key for row in ctx_search["inventory_items"]] == ["blueprint_qinglongdao_test"]

    ctx_common = get_warehouse_context(manor, "warehouse", "all", selected_rarity="common")
    assert {row.template.key for row in ctx_common["inventory_items"]} == {"wh_cat_black_med"}

    ctx_usable = get_warehouse_context(manor, "warehouse", "all", usable_only=True)
    assert all(row.template.is_usable for row in ctx_usable["inventory_items"])
    assert "work_chest_small_test" in {row.template.key for row in ctx_usable["inventory_items"]}
    assert "blueprint_qinglongdao_test" not in {row.template.key for row in ctx_usable["inventory_items"]}

    ctx_unbound = get_warehouse_context(manor, "warehouse", ItemCategoryKey.EQUIPMENT, binding_filter="unbound")
    weapon_rows = [row for row in ctx_unbound["inventory_items"] if row.template.key == "wh_cat_orange_sword"]
    assert len(weapon_rows) == 1
    assert weapon_rows[0].display_is_bound is False
    assert weapon_rows[0].display_quantity == 2

    # 5. Price & quantity sorting
    ctx_price = get_warehouse_context(manor, "warehouse", "all", sort_by="price")
    assert ctx_price["inventory_items"][0].template.key == "wh_cat_orange_sword"

    ctx_qty = get_warehouse_context(manor, "warehouse", "all", sort_by="quantity")
    assert ctx_qty["inventory_items"][0].template.key == "wh_cat_black_med"

    # 6. Recent sorting puts most recently updated row first
    InventoryItem.objects.filter(pk=inv_weapon.pk).update(updated_at=timezone.now() + timedelta(minutes=5))
    ctx_recent = get_warehouse_context(manor, "warehouse", "all", sort_by="recent")
    assert ctx_recent["inventory_items"][0].template.key == "wh_cat_orange_sword"


@pytest.mark.django_db
def test_warehouse_page_view_renders_tabs_and_preserves_filters(client, django_user_model):
    user = django_user_model.objects.create_user(username="wh_view_taxonomy", password="pass123")
    manor = ensure_manor(user)
    tpl = ItemTemplate.objects.create(
        key="mission_chest_view_taxonomy", name="景阳冈宝箱", effect_type="loot_box", rarity="green", is_usable=True
    )
    InventoryItem.objects.create(manor=manor, template=tpl, quantity=2)
    client.force_login(user)

    resp = client.get(
        reverse("gameplay:warehouse"),
        {"category": "chest_supply", "subcategory": "mission_chest", "q": "景阳冈", "usable": "1"},
    )
    assert resp.status_code == 200
    body = resp.content.decode("utf-8")
    assert "宝箱补给" in body
    assert "任务宝箱" in body
    assert "景阳冈宝箱" in body
    assert "仅看可使用" in body
    assert "onchange=" not in body
    assert "onclick=" not in body


@pytest.mark.django_db
def test_market_and_auction_unified_category_subcategory_and_search_filtering(django_user_model):
    seller = ensure_manor(django_user_model.objects.create_user(username="trade_tax_seller", password="pass123"))
    buyer_user = django_user_model.objects.create_user(username="trade_tax_buyer", password="pass123")
    buyer_user.date_joined = timezone.now() - timedelta(days=4)
    buyer_user.save(update_fields=["date_joined"])
    buyer = ensure_manor(buyer_user)
    min_prestige = max(MARKET_MIN_PRESTIGE, AUCTION_MIN_PRESTIGE)
    buyer.prestige = min_prestige
    buyer.prestige_silver_spent = min_prestige * 1000
    buyer.save(update_fields=["prestige", "prestige_silver_spent"])

    mission_chest = ItemTemplate.objects.create(
        key="huashan_wulin_chest",
        name="武林宝箱",
        effect_type="loot_box",
        rarity="purple",
        tradeable=True,
        price=1000,
        is_usable=True,
    )
    weapon = ItemTemplate.objects.create(
        key="trade_tax_weapon",
        name="青龙偃月刀",
        effect_type="equip_weapon",
        rarity="orange",
        tradeable=True,
        price=5000,
    )
    common_mat = ItemTemplate.objects.create(
        key="trade_tax_copper",
        name="精炼铜矿",
        effect_type="resource",
        rarity="black",
        tradeable=True,
        price=50,
    )

    expires = timezone.now() + timedelta(hours=4)
    for tpl in (mission_chest, weapon, common_mat):
        MarketListing.objects.create(
            seller=seller,
            item_template=tpl,
            quantity=1,
            unit_price=tpl.price,
            total_price=tpl.price,
            duration=MarketListing.Duration.SHORT,
            listing_fee=5000,
            expires_at=expires,
            status=MarketListing.Status.ACTIVE,
        )

    # Market Buy: mission_chest now works (previously returned 0 because effect_type was loot_box!)
    req_chest = RequestFactory().get("/trade", {"tab": "market", "view": "buy", "category": "mission_chest"})
    ctx_chest = get_trade_context(manor=buyer, params=build_trade_request_params(req_chest))
    assert ctx_chest["selected_category"] == ItemCategoryKey.CHEST_SUPPLY
    assert ctx_chest["selected_subcategory"] == ItemSubcategoryKey.MISSION_CHEST
    assert [row.item_template.key for row in ctx_chest["listings"]] == ["huashan_wulin_chest"]

    # Market Buy: rarity='common' matches black items; keyword q filters by name
    req_common = RequestFactory().get("/trade", {"tab": "market", "view": "buy", "rarity": "common", "q": "铜矿"})
    ctx_common = get_trade_context(manor=buyer, params=build_trade_request_params(req_common))
    assert [row.item_template.key for row in ctx_common["listings"]] == ["trade_tax_copper"]

    # Market Buy: primary category 'equipment' + subcategory 'equip_weapon'
    req_equip = RequestFactory().get(
        "/trade", {"tab": "market", "view": "buy", "category": "equipment", "subcategory": "equip_weapon"}
    )
    ctx_equip = get_trade_context(manor=buyer, params=build_trade_request_params(req_equip))
    assert [row.item_template.key for row in ctx_equip["listings"]] == ["trade_tax_weapon"]

    # Auction Browse: unified category + subcategory + search
    now = timezone.now()
    auction_round = AuctionRound.objects.create(
        round_number=999,
        start_at=now - timedelta(hours=1),
        end_at=now + timedelta(hours=23),
        status=AuctionRound.Status.ACTIVE,
    )
    AuctionSlot.objects.create(round=auction_round, item_template=weapon, starting_price=10, current_price=10)
    AuctionSlot.objects.create(round=auction_round, item_template=mission_chest, starting_price=5, current_price=5)

    req_auction = RequestFactory().get(
        "/trade",
        {"tab": "auction", "view": "browse", "category": "equipment", "subcategory": "equip_weapon", "q": "偃月"},
    )
    ctx_auction = get_trade_context(manor=buyer, params=build_trade_request_params(req_auction))
    assert [slot.item_template.key for slot in ctx_auction["auction_slots"]] == ["trade_tax_weapon"]
