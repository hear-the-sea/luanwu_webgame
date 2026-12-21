from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.contrib.auth.models import AnonymousUser
from django.core.paginator import Paginator
from django.db import DatabaseError
from django.template.loader import render_to_string
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone

from core.config import TRADE
from gameplay.models import Manor
from gameplay.services.manor.core import ensure_manor
from gameplay.services.manor.troop_capacity import TROOP_BANK_CAPACITY
from trade.page_context import build_trade_page_context
from trade.services.auction.access import AUCTION_MIN_PRESTIGE
from trade.services.market_service import MARKET_MIN_PRESTIGE


@pytest.mark.django_db
def test_trade_view_renders(monkeypatch, client, django_user_model):
    monkeypatch.setattr("trade.views.build_trade_page_context", lambda *_args, **_kwargs: {"current_tab": "shop"})

    user = django_user_model.objects.create_user(username="trade_view", password="pass12345")
    _ = ensure_manor(user)
    client.force_login(user)

    resp = client.get(reverse("trade:trade"))
    assert resp.status_code == 200


@pytest.mark.django_db
@pytest.mark.parametrize("prestige, unlocked", [(1999, False), (2000, True)])
def test_market_page_requires_2000_prestige(client, django_user_model, prestige, unlocked):
    user = django_user_model.objects.create_user(username=f"trade_market_prestige_{prestige}", password="pass12345")
    user.date_joined = timezone.now() - timedelta(days=TRADE.TRADE_MIN_ACCOUNT_AGE_DAYS + 1)
    user.save(update_fields=["date_joined"])
    manor = ensure_manor(user)
    manor.prestige = prestige
    manor.prestige_silver_spent = prestige * 1000
    manor.save(update_fields=["prestige", "prestige_silver_spent"])
    client.force_login(user)

    resp = client.get(reverse("trade:trade"), {"tab": "market", "view": "buy"})

    assert resp.status_code == 200
    content = resp.content.decode("utf-8")
    if unlocked:
        assert "集市交易未解锁（仍可撤回在售挂单）" not in content
        assert "浏览购买" in content
    else:
        assert "集市交易未解锁（仍可撤回在售挂单）" in content
        assert f"声望达到 {MARKET_MIN_PRESTIGE}（当前声望为 {prestige}）" in content
        assert "消费声望" not in content
        assert "浏览购买" not in content


@pytest.mark.django_db
@pytest.mark.parametrize("prestige, unlocked", [(1999, False), (2000, True)])
def test_auction_page_requires_2000_prestige(client, django_user_model, prestige, unlocked):
    user = django_user_model.objects.create_user(username=f"trade_auction_prestige_{prestige}", password="pass12345")
    user.date_joined = timezone.now() - timedelta(days=TRADE.TRADE_MIN_ACCOUNT_AGE_DAYS + 1)
    user.save(update_fields=["date_joined"])
    manor = ensure_manor(user)
    manor.prestige = prestige
    manor.prestige_silver_spent = prestige * 1000
    manor.save(update_fields=["prestige", "prestige_silver_spent"])
    client.force_login(user)

    response = client.get(reverse("trade:trade"), {"tab": "auction"})

    assert response.status_code == 200
    content = response.content.decode("utf-8")
    if unlocked:
        assert "拍卖行未解锁" not in content
        assert "tw-auction-info-bar" in content
    else:
        assert "拍卖行未解锁" in content
        assert "tw-auction-info-bar" not in content
        assert f"声望达到 {AUCTION_MIN_PRESTIGE}（当前声望为 {prestige}）" in content
        assert "消费声望" not in content


@pytest.mark.django_db
def test_trade_view_creates_manor_when_missing(monkeypatch, client, django_user_model):
    monkeypatch.setattr("trade.views.build_trade_page_context", lambda *_args, **_kwargs: {"current_tab": "shop"})

    user = django_user_model.objects.create_user(username="trade_view_create_manor", password="pass12345")
    client.force_login(user)

    resp = client.get(reverse("trade:trade"))
    assert resp.status_code == 200
    assert Manor.objects.filter(user=user).exists()


@pytest.mark.django_db
def test_trade_view_tolerates_resource_sync_error(monkeypatch, client, django_user_model):
    monkeypatch.setattr("trade.page_context.get_trade_context", lambda *_args, **_kwargs: {"current_tab": "shop"})
    monkeypatch.setattr(
        "trade.page_context.project_resource_production_for_read",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(DatabaseError("sync failed")),
    )

    user = django_user_model.objects.create_user(username="trade_view_sync_err", password="pass12345")
    _ = ensure_manor(user)
    client.force_login(user)

    resp = client.get(reverse("trade:trade"))
    assert resp.status_code == 200


@pytest.mark.django_db
def test_trade_view_renders_bank_degraded_banner_and_disables_exchange(monkeypatch, client, django_user_model):
    user = django_user_model.objects.create_user(username="trade_view_bank_degraded", password="pass12345")
    manor = ensure_manor(user)
    monkeypatch.setattr(
        "trade.views.build_trade_page_context",
        lambda *_args, **_kwargs: {
            "current_tab": "bank",
            "tabs": [{"key": "bank", "name": "钱庄"}],
            "manor": manor,
            "trade_alerts": [{"section": "bank", "message": "钱庄汇率数据暂时不可用，已暂时关闭兑换。"}],
            "bank_info": {
                "current_rate": 0,
                "next_rate": 0,
                "total_cost_per_bar": 0,
                "gold_bar_fee_rate": 0,
                "today_count": 0,
                "manor_silver": manor.silver,
                "effective_supply": 0,
                "supply_factor": 0,
                "progressive_factor": 0,
                "gold_bar_base_price": 0,
                "gold_bar_min_price": 0,
                "gold_bar_max_price": 0,
                "exchange_available": False,
            },
            "troop_bank_capacity": TROOP_BANK_CAPACITY,
            "troop_bank_used": 0,
            "troop_bank_remaining": TROOP_BANK_CAPACITY,
            "troop_bank_rows": [],
            "troop_bank_categories": [{"key": "all", "name": "全部"}],
            "troop_bank_current_category": "all",
        },
    )
    client.force_login(user)

    resp = client.get(reverse("trade:trade"))
    assert resp.status_code == 200
    content = resp.content.decode("utf-8")
    assert "钱庄汇率数据暂时不可用，已暂时关闭兑换。" in content
    assert "兑换暂不可用" in content


@pytest.mark.django_db
def test_trade_page_context_passes_normalized_params_to_selector(monkeypatch, django_user_model):
    user = django_user_model.objects.create_user(username="trade_ctx_normalized_params", password="pass12345")
    manor = ensure_manor(user)
    request = RequestFactory().get("/trade", {"tab": "market", "view": "sell", "page": "3"})
    request.user = user
    captured: dict[str, object] = {}

    monkeypatch.setattr("trade.page_context.get_prepared_manor_for_read", lambda *_args, **_kwargs: manor)
    monkeypatch.setattr(
        "trade.page_context.build_trade_request_params",
        lambda _request: {"tab": "market", "view": "sell", "page": "3"},
    )

    def _fake_get_trade_context(*, manor, params):
        captured["manor"] = manor
        captured["params"] = params
        return {"current_tab": params["tab"]}

    monkeypatch.setattr("trade.page_context.get_trade_context", _fake_get_trade_context)

    context = build_trade_page_context(request)

    assert context == {"current_tab": "market"}
    assert captured == {
        "manor": manor,
        "params": {"tab": "market", "view": "sell", "page": "3"},
    }


@pytest.mark.django_db
def test_shop_tooltips_render_direct_stats_and_multi_tier_set_bonuses():
    buy_payload = {
        "attack": 7,
        "troop_capacity": 11,
        "set_key": "buy_set",
        "set_description": "买入套装",
        "set_bonus": [
            {"pieces": 2, "bonus": {"attack": 30, "troop_capacity": 40}},
            {"pieces": 4, "bonus": {"attack": 50, "troop_capacity": 80}},
        ],
    }
    sell_payload = {
        "attack": 9,
        "troop_capacity": 13,
        "set_key": "sell_set",
        "set_description": "回收套装",
        "set_bonus": [
            {"pieces": 2, "bonus": {"attack": 33, "troop_capacity": 44}},
            {"pieces": 4, "bonus": {"attack": 55, "troop_capacity": 88}},
        ],
    }
    shop_item = SimpleNamespace(
        key="buy_gear",
        name="买入装备",
        description="买入描述",
        price=100,
        stock_display="无限",
        available=True,
        image_url="",
        category="装备",
        rarity="blue",
        effect_payload=buy_payload,
        troop_stat_bonus_summary="弓系生命+1%",
    )
    sell_template = SimpleNamespace(
        key="sell_gear",
        name="回收装备",
        description="回收描述",
        image=None,
        rarity="blue",
        effect_payload=sell_payload,
        troop_stat_bonus_summary="枪系生命+1%",
    )
    sell_item = SimpleNamespace(
        inventory_item=SimpleNamespace(template=sell_template, quantity=1),
        quantity=1,
        sell_price=50,
    )
    request = RequestFactory().get("/trade")
    request.user = AnonymousUser()
    html = render_to_string(
        "trade/partials/_shop.html",
        {
            "shop_view": "buy",
            "shop_items": [shop_item],
            "inventory": [sell_item],
            "categories": [],
            "selected_category": "all",
            "shop_buy_page_obj": Paginator([shop_item], 20).page(1),
            "shop_sell_page_obj": Paginator([sell_item], 20).page(1),
            "manor": SimpleNamespace(silver=1000),
        },
        request=request,
    )

    assert '<span class="tw-attr-label">攻击</span><span class="tw-attr-value">+7</span>' in html
    assert '<span class="tw-attr-label">可携带护院人数</span><span class="tw-attr-value">+11</span>' in html
    assert "2 件套" in html
    assert "4 件套" in html
    assert "攻击+30" in html
    assert "可携带护院人数+40" in html
    assert "攻击+50" in html
    assert "可携带护院人数+80" in html
    assert '<span class="tw-attr-label">攻击</span><span class="tw-attr-value">+9</span>' in html
    assert '<span class="tw-attr-label">可携带护院人数</span><span class="tw-attr-value">+13</span>' in html
    assert "攻击+33" in html
    assert "可携带护院人数+44" in html
    assert "攻击+55" in html
    assert "可携带护院人数+88" in html
    assert '<span class="tw-attr-label">护院加成</span><span class="tw-attr-value">弓系生命+1%</span>' in html
    assert '<span class="tw-attr-label">护院加成</span><span class="tw-attr-value">枪系生命+1%</span>' in html
    assert "data-shop-sell-all" in html
    assert 'data-item-name="回收装备"' in html
    assert 'data-item-quantity="1"' in html
    assert "全部卖出" in html


@pytest.mark.django_db
def test_shop_sell_renders_bound_row_with_label_binding_mode_and_tenth_price_hint():
    sell_template = SimpleNamespace(
        key="bound_sword",
        name="玄铁剑",
        description="绑定装备测试",
        image=None,
        rarity="purple",
        effect_payload={},
        troop_stat_bonus_summary="",
    )
    bound_row = SimpleNamespace(
        inventory_item=SimpleNamespace(template=sell_template, quantity=3, bound_quantity=3),
        quantity=3,
        sell_price=15,
        binding_mode="bound",
        is_bound=True,
    )
    request = RequestFactory().get("/trade", {"tab": "shop", "view": "sell"})
    request.user = AnonymousUser()
    html = render_to_string(
        "trade/partials/_shop.html",
        {
            "shop_view": "sell",
            "shop_items": [],
            "inventory": [bound_row],
            "categories": [],
            "selected_category": "all",
            "shop_buy_page_obj": Paginator([], 20).page(1),
            "shop_sell_page_obj": Paginator([bound_row], 20).page(1),
            "manor": SimpleNamespace(silver=0),
        },
        request=request,
    )

    assert 'data-binding-mode="bound"' in html
    assert "玄铁剑（绑定）" in html
    assert "回收价：15 银两（绑定物品按原价 1/10 回收，向下取整，不足 1 银两不可出售）" in html
    assert '<input type="hidden" name="binding_mode" value="bound">' in html
    assert 'data-item-name="玄铁剑（绑定）"' in html


@pytest.mark.django_db
def test_shop_filter_is_available_in_both_views_when_results_are_empty():
    request = RequestFactory().get("/trade")
    request.user = AnonymousUser()
    html = render_to_string(
        "trade/partials/_shop.html",
        {
            "shop_view": "sell",
            "shop_items": [],
            "inventory": [],
            "categories": [{"key": "all", "label": "全部"}, {"key": "tool", "label": "道具"}],
            "selected_category": "tool",
            "shop_buy_page_obj": Paginator([], 20).page(1),
            "shop_sell_page_obj": Paginator([], 20).page(1),
        },
        request=request,
    )

    buy_section, sell_section = html.split('id="shop-sell-section"', 1)
    assert 'id="shop-category"' in buy_section
    assert 'name="view" value="buy"' in buy_section
    assert 'name="sell_page" value="1"' in buy_section
    assert 'id="shop-sell-category"' in sell_section
    assert 'name="view" value="sell"' in sell_section
    assert 'name="buy_page" value="1"' in sell_section
    assert "data-trade-auto-submit" in sell_section
    assert 'value="tool" selected' in sell_section
    assert "暂无可出售的物品" in sell_section


@pytest.mark.django_db
def test_market_and_auction_tooltips_render_device_troop_bonus_summary():
    equipment_summary = "武力+6；弓系生命+1%"
    item_template = SimpleNamespace(
        key="mechanical_cat",
        name="机械猫",
        description="灵巧的弓系机关兽",
        image=None,
        rarity="blue",
        category_display="器械",
        equipment_effect_summary=equipment_summary,
        price=100,
    )
    seller = SimpleNamespace(display_name="卖家庄园")
    manor = SimpleNamespace(prestige=500, silver=1000)
    listing = SimpleNamespace(
        id=1,
        item_template=item_template,
        quantity=1,
        unit_price=100,
        total_price=100,
        seller=seller,
        expires_at=SimpleNamespace(isoformat="2030-01-01T00:00:00+08:00"),
        time_remaining=600,
    )
    slot = SimpleNamespace(
        id=1,
        item_template=item_template,
        starting_price=10,
        min_increment=1,
        bid_info=SimpleNamespace(
            winner_count=5,
            cutoff_price=10,
            bidder_count=0,
            is_full=False,
            my_bid_amount=None,
            is_safe=False,
        ),
    )
    request = RequestFactory().get("/trade")
    request.user = AnonymousUser()

    market_html = render_to_string(
        "trade/partials/_market.html",
        {
            "market_view": "buy",
            "market_can_buy_or_list": True,
            "market_min_prestige": 2000,
            "manor": manor,
            "categories": [],
            "listings": [listing],
            "page_obj": Paginator([listing], 20).page(1),
        },
        request=request,
    )
    auction_html = render_to_string(
        "trade/partials/_auction.html",
        {
            "auction_view": "browse",
            "auction_stats": {
                "current_round": 1,
                "time_remaining": 600,
                "available_gold_bars": 100,
                "my_frozen_gold_bars": 0,
                "my_leading_count": 0,
            },
            "categories": [],
            "auction_slots": [slot],
            "page_obj": Paginator([slot], 20).page(1),
        },
        request=request,
    )

    assert equipment_summary in market_html
    assert equipment_summary in auction_html
    assert "我的安全" not in auction_html


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("tab", "view"),
    [
        ("shop", "buy"),
        ("shop", "sell"),
        ("market", "buy"),
        ("market", "sell"),
        ("market", "my_listings"),
    ],
)
def test_shop_and_market_views_display_current_silver_and_capacity(client, django_user_model, tab, view):
    user = django_user_model.objects.create_user(username=f"trade_silver_{tab}_{view}", password="pass12345")
    user.date_joined = timezone.now() - timedelta(days=TRADE.TRADE_MIN_ACCOUNT_AGE_DAYS + 1)
    user.save(update_fields=["date_joined"])
    manor = ensure_manor(user)
    manor.prestige = MARKET_MIN_PRESTIGE
    manor.prestige_silver_spent = MARKET_MIN_PRESTIGE * 1000
    manor.silver = 12500
    manor.silver_capacity = 20000
    manor.save(update_fields=["prestige", "prestige_silver_spent", "silver", "silver_capacity"])
    client.force_login(user)

    resp = client.get(reverse("trade:trade"), {"tab": tab, "view": view})

    assert resp.status_code == 200
    content = resp.content.decode("utf-8")
    assert 'class="tw-trade-silver-bar"' in content
    assert "当前银两" in content
    assert "银两上限" in content
    assert "data-trade-silver-current>12500</strong>" in content
    assert "data-trade-silver-capacity>20000</strong>" in content
    assert "已达上限" not in content
    if tab == "market":
        assert "当前银两 / 上限" in content


@pytest.mark.django_db
@pytest.mark.parametrize("tab", ["shop", "market"])
def test_shop_and_market_silver_bar_shows_full_status_at_capacity(client, django_user_model, tab):
    user = django_user_model.objects.create_user(username=f"trade_silver_full_{tab}", password="pass12345")
    user.date_joined = timezone.now() - timedelta(days=TRADE.TRADE_MIN_ACCOUNT_AGE_DAYS + 1)
    user.save(update_fields=["date_joined"])
    manor = ensure_manor(user)
    manor.prestige = MARKET_MIN_PRESTIGE
    manor.prestige_silver_spent = MARKET_MIN_PRESTIGE * 1000
    manor.silver = 20000
    manor.silver_capacity = 20000
    manor.save(update_fields=["prestige", "prestige_silver_spent", "silver", "silver_capacity"])
    client.force_login(user)

    resp = client.get(reverse("trade:trade"), {"tab": tab})

    assert resp.status_code == 200
    content = resp.content.decode("utf-8")
    assert "data-trade-silver-current>20000</strong>" in content
    assert "data-trade-silver-capacity>20000</strong>" in content
    assert "已达上限" in content
    assert "tw-trade-silver-current is-full" in content


@pytest.mark.django_db
def test_shop_buy_renders_daily_limit_remaining_and_exhausted_states():
    available_item = SimpleNamespace(
        key="recruitment_speedup_card",
        name="招募加速卡",
        description="立即完成当前招募",
        price=100_000,
        stock=-1,
        stock_display="今日剩余 2/3",
        available=True,
        image_url="",
        category="道具",
        rarity="blue",
        effect_payload={},
        troop_stat_bonus_summary="",
        daily_limit=3,
        daily_purchased=1,
        daily_remaining=2,
        max_purchase_quantity=2,
        unavailable_label="售罄",
    )
    exhausted_item = SimpleNamespace(
        key="limited_done",
        name="限购已满道具",
        description="已达今日上限",
        price=100_000,
        stock=-1,
        stock_display="今日剩余 0/3",
        available=False,
        image_url="",
        category="道具",
        rarity="blue",
        effect_payload={},
        troop_stat_bonus_summary="",
        daily_limit=3,
        daily_purchased=3,
        daily_remaining=0,
        max_purchase_quantity=0,
        unavailable_label="今日已限购",
    )
    request = RequestFactory().get("/trade", {"tab": "shop", "view": "buy"})
    request.user = AnonymousUser()
    html = render_to_string(
        "trade/partials/_shop.html",
        {
            "shop_view": "buy",
            "shop_items": [available_item, exhausted_item],
            "inventory": [],
            "categories": [],
            "selected_category": "all",
            "shop_buy_page_obj": Paginator([available_item, exhausted_item], 20).page(1),
            "shop_sell_page_obj": Paginator([], 20).page(1),
            "manor": SimpleNamespace(silver=500_000),
        },
        request=request,
    )

    assert "今日剩余 2/3" in html
    assert "每日限购：3 个（今日剩余 2 个）" in html
    assert 'max="2"' in html
    assert "今日剩余 0/3" in html
    assert "今日已限购" in html
