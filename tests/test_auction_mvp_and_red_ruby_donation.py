from __future__ import annotations

import random
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from zoneinfo import ZoneInfo

import pytest
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

import guilds.constants as guild_constants
from core.exceptions import GuildContributionError
from core.utils.yaml_validators import validate_auction_items
from gameplay.models import InventoryItem, ItemTemplate
from gameplay.services.manor.core import ensure_manor
from guilds.models import Guild, GuildDonationLog, GuildMember, GuildResourceLog, GuildWarehouse
from guilds.services.contribution import donate_resource
from guilds.services.member import build_member_exit_reset_updates
from tests.helpers.auction import ensure_auction_item_template, ensure_gold_bar_template
from trade.models import AuctionBid, AuctionDelivery, AuctionRound, AuctionSlot, FrozenGoldBar
from trade.page_context import build_trade_request_params
from trade.selectors import get_trade_context
from trade.services.auction import broadcast as auction_broadcast
from trade.services.auction.access import AUCTION_MIN_PRESTIGE
from trade.services.auction.bidding import place_bid
from trade.services.auction.rounds import create_auction_round, settle_auction_round
from trade.services.auction.selectors import get_auction_stats, get_last_sold_prices_map, get_recent_auction_history
from trade.services.auction_config import (
    AuctionItemConfig,
    AuctionPoolConfig,
    AuctionSettings,
    AuctionThemeConfig,
    compute_round_end_at,
    get_auction_config,
    reload_auction_config,
    select_round_lineup,
)
from websocket.backends.chat_history import WorldChatDeliveryStage


def _grant_warehouse_item(manor, key: str, quantity: int, *, bound_quantity: int = 0) -> InventoryItem:
    template, _ = ItemTemplate.objects.get_or_create(
        key=key,
        defaults={
            "name": "红宝石" if key == "red_ruby" else key,
            "effect_type": ItemTemplate.EffectType.RESOURCE if key == "red_ruby" else ItemTemplate.EffectType.TOOL,
            "is_usable": False,
            "tradeable": True,
            "rarity": "blue",
        },
    )
    item, _ = InventoryItem.objects.update_or_create(
        manor=manor,
        template=template,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        defaults={"quantity": quantity, "bound_quantity": bound_quantity},
    )
    return item


def _make_guild_member(django_user_model, username: str) -> tuple[Guild, GuildMember, object]:
    user = django_user_model.objects.create_user(username=username, password="pass12345")
    manor = ensure_manor(user)
    guild = Guild.objects.create(name=f"帮会_{username}", founder=user, level=1, silver=100_000, is_active=True)
    member = GuildMember.objects.create(guild=guild, user=user, position="leader", is_active=True)
    return guild, member, manor


def test_real_auction_config_has_themes_pools_and_red_ruby_ratio():
    reload_auction_config()
    config = get_auction_config()
    assert config.settings.cycle_days == 2
    assert config.settings.close_hour == 21
    assert config.settings.close_minute == 0
    assert len(config.themes) >= 3
    assert {"headline_relic", "daily_bundle", "rare_rotation", "equipment_showcase"}.issubset(config.pools.keys())

    by_key = {item.item_key: item for item in config.items if item.enabled}
    assert "relocation_order" not in by_key
    assert "edward_purple_guest_scroll" not in by_key
    assert {"millennium_zhuguo", "guest_rebirth_card", "xidianka"}.issubset(by_key.keys())

    ruby = by_key["red_ruby"]
    assert ruby.pool == ""
    assert ruby.bundle_quantity == 4
    assert ruby.starting_price == 2
    assert ruby.bundle_quantity == ruby.starting_price * 2
    assert ruby.quantity_per_slot == 5

    xiaoyao = by_key["xiaoyao_card"]
    assert xiaoyao.pool == ""
    assert (
        xiaoyao.slots,
        xiaoyao.quantity_per_slot,
        xiaoyao.bundle_quantity,
        xiaoyao.starting_price,
        xiaoyao.min_increment,
        xiaoyao.tier,
        xiaoyao.slot_label,
    ) == (1, 2, 1, 10, 1, "standard", "山庄扩建")

    headline = by_key["auction_ancient_relic_chest"]
    assert headline.tier == "headline"
    assert headline.pool == "headline_relic"
    assert (headline.slots, headline.quantity_per_slot, headline.starting_price, headline.min_increment) == (
        1,
        1,
        25,
        5,
    )

    headline_pill = by_key["blue_to_purple_pill"]
    assert headline_pill.tier == "headline"
    assert headline_pill.pool == "headline_relic"
    assert (
        headline_pill.slots,
        headline_pill.quantity_per_slot,
        headline_pill.bundle_quantity,
        headline_pill.starting_price,
        headline_pill.min_increment,
        headline_pill.weight,
    ) == (1, 1, 1, 35, 2, 1)

    headline_picks = {
        next(
            item.item_key
            for item in select_round_lineup(
                [item for item in config.items if item.enabled],
                pools=config.pools,
                themes=config.themes,
                round_number=1,
                rng=random.Random(seed),
            )[1]
            if item.pool == "headline_relic"
        )
        for seed in range(20)
    }
    assert headline_picks == {"auction_ancient_relic_chest", "blue_to_purple_pill"}

    # 毕业秘术与装备全部严格限流为单名额，且价格呈清晰阶梯
    for item in config.items:
        if item.pool in {"headline_relic", "rare_rotation", "equipment_showcase"}:
            assert item.quantity_per_slot == 1
            assert item.bundle_quantity == 1

    assert by_key["equip_panlonggun"].starting_price == 20
    assert by_key["equip_shenxingxue"].starting_price == 20
    assert by_key["equip_jinsirujia"].starting_price == 20
    hundun = by_key["equip_hundunlongpao"]
    assert hundun.pool == "equipment_showcase"
    assert hundun.tier == "featured"
    assert hundun.slot_label == "明牌验货"
    assert (
        hundun.slots,
        hundun.quantity_per_slot,
        hundun.bundle_quantity,
        hundun.starting_price,
        hundun.min_increment,
        hundun.weight,
    ) == (1, 1, 1, 30, 3, 2)
    showcase_picks = {
        next(
            item.item_key
            for item in select_round_lineup(
                [item for item in config.items if item.enabled],
                pools=config.pools,
                themes=config.themes,
                round_number=1,
                rng=random.Random(seed),
            )[1]
            if item.pool == "equipment_showcase"
        )
        for seed in range(60)
    }
    assert "equip_hundunlongpao" in showcase_picks
    assert by_key["equip_jinlun"].starting_price == 10
    assert by_key["book_brahma_true_fire"].starting_price == 18
    assert by_key["book_dragon_roar"].starting_price == 18
    assert by_key["book_five_thunder_descent"].starting_price == 12
    assert by_key["book_hell_instant_formation"].starting_price == 12
    assert by_key["book_brahma_true_fire"].starting_price > by_key["book_five_thunder_descent"].starting_price
    assert by_key["blueprint_feiyuan"].starting_price == 14
    assert by_key["millennium_zhuguo"].starting_price == 5

    # 三大专场错峰控量，每轮固定 7 格（2 常驻：红宝石 + 逍遥卡，加 5 轮换格）
    for round_number, expected_theme_key, expected_pools in (
        (1, "relic_treasure", {"", "headline_relic", "equipment_showcase", "daily_bundle"}),
        (2, "craft_arsenal", {"", "rare_rotation", "daily_bundle"}),
        (3, "hero_cultivation", {"", "daily_bundle"}),
    ):
        theme, lineup = select_round_lineup(
            [item for item in config.items if item.enabled],
            pools=config.pools,
            themes=config.themes,
            round_number=round_number,
            rng=random.Random(20261216 + round_number),
        )
        assert theme is not None and theme.key == expected_theme_key
        assert len(lineup) == 7
        assert {item.pool for item in lineup} == expected_pools
        assert {"red_ruby", "xiaoyao_card"} <= {item.item_key for item in lineup}


def test_compute_round_end_at_aligns_to_fixed_close_hour(settings):
    settings.TIME_ZONE = "Asia/Shanghai"
    shanghai = ZoneInfo("Asia/Shanghai")
    timezone.activate(shanghai)
    try:
        start_late = datetime(2026, 12, 16, 21, 5, tzinfo=shanghai).astimezone(dt_timezone.utc)
        cfg = AuctionSettings(
            cycle_days=2, min_increment_ratio=0.1, default_min_increment=1, close_hour=21, close_minute=0
        )
        end_at = compute_round_end_at(start_late, cfg)
        local_end = timezone.localtime(end_at, shanghai)
        assert (local_end.year, local_end.month, local_end.day, local_end.hour, local_end.minute) == (
            2026,
            12,
            18,
            21,
            0,
        )

        # 未配置 close_hour 时保持旧语义
        legacy_cfg = AuctionSettings(cycle_days=3, min_increment_ratio=0.1, default_min_increment=1)
        assert compute_round_end_at(start_late, legacy_cfg) == start_late + timedelta(days=3)
    finally:
        timezone.deactivate()


def test_select_round_lineup_rotates_theme_and_picks_distinct_pool_items():
    items = [
        AuctionItemConfig("pinned_a", 1, 1, 20, 5, True, tier="headline"),
        AuctionItemConfig("pool_1", 1, 4, 2, 1, True, bundle_quantity=3, pool="p1", weight=1),
        AuctionItemConfig("pool_2", 1, 4, 2, 1, True, bundle_quantity=3, pool="p1", weight=1),
        AuctionItemConfig("pool_3", 1, 4, 2, 1, True, bundle_quantity=3, pool="p1", weight=1),
    ]
    pools = {"p1": AuctionPoolConfig(key="p1", pick_count=2)}
    themes = [
        AuctionThemeConfig(key="t1", name="主题一", subtitle="副标题一", preferred_item_keys=("pool_2",)),
        AuctionThemeConfig(key="t2", name="主题二", subtitle="副标题二"),
    ]

    theme_r1, lineup_r1 = select_round_lineup(items, pools=pools, themes=themes, round_number=1, rng=random.Random(42))
    theme_r2, lineup_r2 = select_round_lineup(items, pools=pools, themes=themes, round_number=2, rng=random.Random(42))
    assert theme_r1 is not None and theme_r1.key == "t1"
    assert theme_r2 is not None and theme_r2.key == "t2"
    keys_r1 = [item.item_key for item in lineup_r1]
    assert keys_r1[0] == "pinned_a"
    assert len(keys_r1) == 3
    assert len(set(keys_r1)) == 3
    assert len(lineup_r2) == 3


def test_validate_auction_items_checks_new_schema_fields():
    base_item = {"item_key": "item_a", "slots": 1, "quantity_per_slot": 3, "starting_price": 2}
    assert validate_auction_items(
        {
            "settings": {"cycle_days": 2, "close_hour": 21, "close_minute": 0},
            "pools": {"p1": {"pick_count": 1}},
            "themes": [{"key": "t1", "name": "专场"}],
            "items": [{**base_item, "bundle_quantity": 4, "tier": "featured", "pool": "p1", "weight": 2}],
        }
    ).is_valid

    bad_hour = validate_auction_items({"settings": {"close_hour": 25}, "items": [base_item]})
    assert not bad_hour.is_valid
    bad_tier = validate_auction_items({"items": [{**base_item, "tier": "mythic"}]})
    assert not bad_tier.is_valid
    bad_pool = validate_auction_items({"pools": {"p1": {"pick_count": 1}}, "items": [{**base_item, "pool": "nope"}]})
    assert not bad_pool.is_valid
    bad_bundle = validate_auction_items({"items": [{**base_item, "bundle_quantity": 0}]})
    assert not bad_bundle.is_valid


@pytest.mark.django_db
def test_auction_bundle_settlement_records_history_and_fires_broadcasts(django_user_model):
    ensure_gold_bar_template()
    ruby_tpl = ensure_auction_item_template("red_ruby_bundle_test")
    ruby_tpl.name = "红宝石"
    ruby_tpl.save(update_fields=["name"])

    started_events: list[int] = []
    settled_events: list[tuple[int, int, int]] = []
    cfg_settings = AuctionSettings(cycle_days=2, min_increment_ratio=0.1, default_min_increment=1)
    cfg_items = [
        AuctionItemConfig(
            item_key=ruby_tpl.key,
            slots=1,
            quantity_per_slot=2,
            starting_price=2,
            min_increment=1,
            enabled=True,
            bundle_quantity=4,
            tier="standard",
            slot_label="帮会珍材",
        )
    ]
    cfg_themes = [AuctionThemeConfig(key="t1", name="上古珍宝夜", subtitle="测试副标题")]

    with TestCase.captureOnCommitCallbacks(execute=True):
        round_obj = create_auction_round(
            get_settings_func=lambda: cfg_settings,
            get_enabled_items_func=lambda: cfg_items,
            get_pools_func=lambda: {},
            get_themes_func=lambda: cfg_themes,
            on_round_created_func=started_events.append,
        )

    assert round_obj is not None
    assert round_obj.theme_name == "上古珍宝夜"
    assert started_events == [round_obj.pk]
    slot = round_obj.slots.get()
    assert slot.bundle_quantity == 4
    assert slot.display_item_name == "红宝石 ×4"

    # 3 位玩家竞拍 2 个名额：出价 5 / 3 / 2 -> 前两人按统一价 3 结算，各得 4 个
    manors = []
    for idx, bars in enumerate((10, 10, 10)):
        user = django_user_model.objects.create_user(username=f"auc_bundle_u{idx}", password="pass12345")
        user.date_joined = timezone.now() - timedelta(days=4)
        user.save(update_fields=["date_joined"])
        manor = ensure_manor(user)
        manor.prestige = AUCTION_MIN_PRESTIGE
        manor.prestige_silver_spent = AUCTION_MIN_PRESTIGE * 1000
        manor.save(update_fields=["prestige", "prestige_silver_spent"])
        _grant_warehouse_item(manor, "gold_bar", bars)
        manors.append(manor)

    place_bid(manors[0], slot.id, 5)
    place_bid(manors[1], slot.id, 3)

    round_obj.end_at = timezone.now() - timedelta(minutes=1)
    round_obj.save(update_fields=["end_at"])

    with TestCase.captureOnCommitCallbacks(execute=True):
        stats = settle_auction_round(
            round_obj.id,
            on_round_settled_func=lambda rid, sold, total: settled_events.append((rid, sold, total)),
        )

    assert stats["settled"] == 1
    assert stats["sold"] == 1
    assert stats["total_gold_bars"] == 6
    assert settled_events == [(round_obj.pk, 1, 6)]

    slot.refresh_from_db()
    assert slot.settlement_price == 3
    assert slot.winner_count_actual == 2
    deliveries = list(AuctionDelivery.objects.filter(slot=slot).order_by("manor_id"))
    assert len(deliveries) == 2
    assert all(d.quantity == 4 and d.settlement_price == 3 for d in deliveries)
    assert InventoryItem.objects.get(manor=manors[0], template__key="gold_bar").quantity == 7
    assert InventoryItem.objects.get(manor=manors[1], template__key="gold_bar").quantity == 7
    assert not FrozenGoldBar.objects.filter(manor=manors[0], is_frozen=True).exists()

    # 往期成交价与历史记录
    assert get_last_sold_prices_map([ruby_tpl.key]) == {ruby_tpl.key: 3}
    history = get_recent_auction_history(limit_rounds=5)
    assert history[0]["round_number"] == round_obj.round_number
    assert history[0]["slots"][0]["settlement_price"] == 3
    assert history[0]["slots"][0]["winner_count_actual"] == 2
    assert history[0]["slots"][0]["bundle_quantity"] == 4


@pytest.mark.django_db
def test_auction_broadcast_degrades_gracefully_and_publishes_world_chat(monkeypatch):
    tpl = ensure_auction_item_template("auc_bc_item")
    tpl.name = "上古瑞兽奇珍匣"
    tpl.save(update_fields=["name"])
    round_obj = AuctionRound.objects.create(
        round_number=9901,
        theme_key="relic",
        theme_name="上古珍宝夜",
        status=AuctionRound.Status.ACTIVE,
        start_at=timezone.now(),
        end_at=timezone.now() + timedelta(days=2),
    )
    AuctionSlot.objects.create(
        round=round_obj,
        item_template=tpl,
        quantity=1,
        bundle_quantity=2,
        tier=AuctionSlot.Tier.HEADLINE,
        starting_price=20,
        current_price=20,
        min_increment=5,
        status=AuctionSlot.Status.ACTIVE,
        config_key=tpl.key,
    )

    published: list[dict] = []
    monkeypatch.setattr(auction_broadcast, "append_history_sync", lambda payload, **_kw: WorldChatDeliveryStage.HISTORY)
    monkeypatch.setattr(auction_broadcast, "_broadcast_world_chat_payload", published.append)
    monkeypatch.setattr(auction_broadcast, "mark_delivery_broadcasted_sync", lambda _k: None)

    assert auction_broadcast.broadcast_auction_round_started(round_obj.pk) is True
    assert len(published) == 1
    assert published[0]["sender"] == {"id": 0, "name": "【拍卖行】"}
    assert "上古珍宝夜" in published[0]["text"]
    assert "上古瑞兽奇珍匣 ×2" in published[0]["text"]

    # 无 Redis 时安全降级
    monkeypatch.setattr(
        auction_broadcast,
        "append_history_sync",
        lambda *_a, **_kw: (_ for _ in ()).throw(NotImplementedError("no redis")),
    )
    assert auction_broadcast.broadcast_auction_round_started(round_obj.pk) is False


@pytest.mark.django_db
def test_auction_trade_context_splits_showcase_and_includes_history(django_user_model):
    user = django_user_model.objects.create_user(username="auc_ctx_mvp", password="pass12345")
    user.date_joined = timezone.now() - timedelta(days=4)
    user.save(update_fields=["date_joined"])
    manor = ensure_manor(user)
    manor.prestige = AUCTION_MIN_PRESTIGE
    manor.prestige_silver_spent = AUCTION_MIN_PRESTIGE * 1000
    manor.save(update_fields=["prestige", "prestige_silver_spent"])

    tpl_head = ensure_auction_item_template("auc_ctx_head")
    tpl_reg = ensure_auction_item_template("auc_ctx_reg")
    old_round = AuctionRound.objects.create(
        round_number=9910,
        theme_name="旧专场",
        status=AuctionRound.Status.COMPLETED,
        start_at=timezone.now() - timedelta(days=5),
        end_at=timezone.now() - timedelta(days=3),
        settled_at=timezone.now() - timedelta(days=3),
    )
    old_slot = AuctionSlot.objects.create(
        round=old_round,
        item_template=tpl_head,
        quantity=1,
        starting_price=20,
        current_price=28,
        settlement_price=28,
        winner_count_actual=1,
        status=AuctionSlot.Status.SOLD,
        config_key=tpl_head.key,
    )
    AuctionBid.objects.create(slot=old_slot, manor=manor, amount=28, status=AuctionBid.Status.WON)

    cur_round = AuctionRound.objects.create(
        round_number=9911,
        theme_name="新专场",
        theme_subtitle="副标题",
        status=AuctionRound.Status.ACTIVE,
        start_at=timezone.now() - timedelta(hours=1),
        end_at=timezone.now() + timedelta(days=2),
    )
    AuctionSlot.objects.create(
        round=cur_round,
        item_template=tpl_head,
        quantity=1,
        tier=AuctionSlot.Tier.HEADLINE,
        slot_label="压轴神匣",
        starting_price=20,
        current_price=20,
        status=AuctionSlot.Status.ACTIVE,
        config_key=tpl_head.key,
    )
    AuctionSlot.objects.create(
        round=cur_round,
        item_template=tpl_reg,
        quantity=5,
        bundle_quantity=4,
        tier=AuctionSlot.Tier.STANDARD,
        starting_price=2,
        current_price=2,
        status=AuctionSlot.Status.ACTIVE,
        config_key=tpl_reg.key,
    )

    stats = get_auction_stats(manor)
    assert stats["theme_name"] == "新专场"
    assert stats["end_at"] == cur_round.end_at

    browse_req = RequestFactory().get("/trade", {"tab": "auction", "view": "browse"})
    browse_ctx = get_trade_context(manor=manor, params=build_trade_request_params(browse_req))
    assert browse_ctx["show_auction_filters"] is False
    assert [s.config_key for s in browse_ctx["headline_slots"]] == [tpl_head.key]
    assert [s.config_key for s in browse_ctx["regular_slots"]] == [tpl_reg.key]
    assert browse_ctx["headline_slots"][0].last_sold_price == 28

    my_req = RequestFactory().get("/trade", {"tab": "auction", "view": "my_bids"})
    my_ctx = get_trade_context(manor=manor, params=build_trade_request_params(my_req))
    assert len(my_ctx["my_bids"]) == 1
    assert my_ctx["my_bids"][0].slot_id == old_slot.id

    hist_req = RequestFactory().get("/trade", {"tab": "auction", "view": "history"})
    hist_ctx = get_trade_context(manor=manor, params=build_trade_request_params(hist_req))
    assert hist_ctx["auction_history_rounds"][0]["round_number"] == 9910


@pytest.mark.django_db
def test_guild_red_ruby_donation_flow_limits_and_binding(django_user_model, client):
    guild, member, manor = _make_guild_member(django_user_model, "ruby_donor_1")
    inv = _grant_warehouse_item(manor, "red_ruby", 15, bound_quantity=3)
    assert inv.warehouse_use_hint == "请在帮会页面捐献"

    donate_resource(member, "red_ruby", 4)
    member.refresh_from_db()
    inv.refresh_from_db()
    assert member.daily_donation_red_ruby == 4
    assert member.current_contribution == 4 * guild_constants.CONTRIBUTION_RATES["red_ruby"]
    assert guild_constants.CONTRIBUTION_RATES["red_ruby"] * 2 == guild_constants.CONTRIBUTION_RATES["gold_bar"]
    assert inv.quantity == 11
    assert inv.bound_quantity == 3

    wh = GuildWarehouse.objects.get(guild=guild, item_key="red_ruby")
    assert wh.quantity == 4
    assert wh.contribution_cost == 0
    assert wh.total_produced == 0
    assert GuildDonationLog.objects.filter(guild=guild, member=member, resource_type="red_ruby", amount=4).exists()
    assert GuildResourceLog.objects.filter(guild=guild, action="donation", note__contains="红宝石").exists()

    # 超过每日上限（10）被拒绝
    with pytest.raises(GuildContributionError, match="上限"):
        donate_resource(member, "red_ruby", 7)

    # 跨日重置后，绑定红宝石不可捐赠
    member.daily_donation_reset_at = timezone.localdate() - timedelta(days=1)
    member.save(update_fields=["daily_donation_reset_at"])
    with pytest.raises(GuildContributionError, match="红宝石不足"):
        donate_resource(member, "red_ruby", 9)

    # 退帮/换帮不重置每日红宝石捐献上限，防止跨帮刷限额
    assert "daily_donation_red_ruby" not in build_member_exit_reset_updates()

    # 帮会详情页渲染红宝石捐献选项
    client.force_login(member.user)
    resp = client.get(reverse("guilds:detail", args=[guild.id]))
    assert resp.status_code == 200
    assert 'value="red_ruby"' in resp.content.decode("utf-8")


@pytest.mark.django_db
def test_auction_broadcast_degrades_on_db_operational_error_and_records_metric(monkeypatch):
    from django.db import OperationalError

    degraded_calls: list[str] = []
    monkeypatch.setattr(
        auction_broadcast,
        "increment_degraded_counter",
        lambda component, **_kw: degraded_calls.append(component),
    )

    def _raise_operational(*_args, **_kwargs):
        raise OperationalError("db transient timeout")

    monkeypatch.setattr(AuctionRound.objects, "prefetch_related", _raise_operational)

    assert auction_broadcast.broadcast_auction_round_started(123456) is False
    assert auction_broadcast.broadcast_auction_round_settled(123456, 2, 10) is False
    assert degraded_calls == ["auction_broadcast", "auction_broadcast"]


@pytest.mark.django_db
def test_auction_last_sold_price_respects_bundle_quantity_and_legacy_history_winners(django_user_model):
    tpl = ensure_auction_item_template("auc_bundle_match_item")
    manors = [
        ensure_manor(django_user_model.objects.create_user(username=f"auc_hist_u{idx}", password="pass12345"))
        for idx in range(2)
    ]

    old_round = AuctionRound.objects.create(
        round_number=9921,
        theme_name="旧整包专场",
        status=AuctionRound.Status.COMPLETED,
        start_at=timezone.now() - timedelta(days=4),
        end_at=timezone.now() - timedelta(days=2),
        settled_at=timezone.now() - timedelta(days=2),
    )
    # 模拟 0014 迁移前遗留的多中标成交拍位：winner_count_actual 为 0，但实际有 2 条 AuctionDelivery
    legacy_slot = AuctionSlot.objects.create(
        round=old_round,
        item_template=tpl,
        quantity=2,
        bundle_quantity=1,
        starting_price=5,
        current_price=12,
        settlement_price=12,
        winner_count_actual=0,
        status=AuctionSlot.Status.SOLD,
        config_key=tpl.key,
    )
    for manor in manors:
        bid = AuctionBid.objects.create(slot=legacy_slot, manor=manor, amount=12, status=AuctionBid.Status.WON)
        AuctionDelivery.objects.create(
            slot=legacy_slot,
            bid=bid,
            manor=manor,
            item_template=tpl,
            quantity=1,
            settlement_price=12,
        )

    assert get_last_sold_prices_map([tpl.key], bundle_quantities={tpl.key: 1}) == {tpl.key: 12}
    assert get_last_sold_prices_map([tpl.key], bundle_quantities={tpl.key: 4}) == {}

    history = get_recent_auction_history(limit_rounds=5)
    matched_round = next(item for item in history if item["round_number"] == 9921)
    assert matched_round["total_gold_bars"] == 24
    assert matched_round["slots"][0]["winner_count_actual"] == 2


def test_validate_auction_items_rejects_blank_and_unhashable_theme_or_pool():
    base_item = {"item_key": "item_a", "slots": 1, "quantity_per_slot": 1, "starting_price": 1}
    blank_theme = validate_auction_items({"themes": [{"key": "  ", "name": "专场"}], "items": [base_item]})
    assert not blank_theme.is_valid
    unhashable_theme = validate_auction_items({"themes": [{"key": ["bad"], "name": "专场"}], "items": [base_item]})
    assert not unhashable_theme.is_valid
    blank_pool = validate_auction_items({"pools": {"   ": {"pick_count": 1}}, "items": [base_item]})
    assert not blank_pool.is_valid
    bad_pool_picks = validate_auction_items(
        {
            "pools": {"p1": {"pick_count": 1}},
            "themes": [{"key": "t1", "name": "专场", "pool_picks": {"missing_pool": 1}}],
            "items": [base_item],
        }
    )
    assert not bad_pool_picks.is_valid


@pytest.mark.django_db
def test_auction_history_view_and_selector_default_to_latest_five_rounds(django_user_model):
    user = django_user_model.objects.create_user(username="auc_hist_5_u", password="pass12345")
    user.date_joined = timezone.now() - timedelta(days=4)
    user.save(update_fields=["date_joined"])
    manor = ensure_manor(user)
    manor.prestige = AUCTION_MIN_PRESTIGE
    manor.prestige_silver_spent = AUCTION_MIN_PRESTIGE * 1000
    manor.save(update_fields=["prestige", "prestige_silver_spent"])

    tpl = ensure_auction_item_template("auc_hist_5_item")
    now = timezone.now()
    for round_no in range(9951, 9958):
        r = AuctionRound.objects.create(
            round_number=round_no,
            theme_name=f"专场{round_no}",
            status=AuctionRound.Status.COMPLETED,
            start_at=now - timedelta(days=20 - (round_no - 9950)),
            end_at=now - timedelta(days=18 - (round_no - 9950)),
            settled_at=now - timedelta(days=18 - (round_no - 9950)),
        )
        AuctionSlot.objects.create(
            round=r,
            item_template=tpl,
            quantity=1,
            starting_price=5,
            current_price=10,
            settlement_price=10,
            winner_count_actual=1,
            status=AuctionSlot.Status.SOLD,
            config_key=tpl.key,
        )

    default_history = get_recent_auction_history()
    assert [row["round_number"] for row in default_history] == [9957, 9956, 9955, 9954, 9953]

    rf = RequestFactory()
    hist_req = rf.get("/trade/?tab=auction&view=history")
    hist_ctx = get_trade_context(manor=manor, params=build_trade_request_params(hist_req))
    assert [row["round_number"] for row in hist_ctx["auction_history_rounds"]] == [9957, 9956, 9955, 9954, 9953]
