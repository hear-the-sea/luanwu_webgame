"""P1-1 集市反定向交易、动态定价区间、随机延迟公开与复合准入门槛专项回归测试。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone

from core.config import TRADE
from core.exceptions import TradeValidationError
from gameplay.models import InventoryItem, ItemTemplate, Message
from gameplay.services.manor.core import ensure_manor
from tests.helpers.auction import create_active_round_slot, ensure_gold_bar_template
from trade.models import MarketListing, MarketTransaction
from trade.page_context import build_trade_request_params
from trade.selectors import get_trade_context
from trade.services import auction_service, market_service
from trade.services.auction import access as auction_access

pytestmark = pytest.mark.django_db


def _create_manor(
    django_user_model,
    *,
    username: str,
    display_name: str = "",
    spending_prestige: int = 2000,
    pvp_prestige: int = 0,
    account_age_days: int = 5,
    silver: int = 5_000_000,
):
    user = django_user_model.objects.create_user(username=username, password="pass12345")
    user.date_joined = timezone.now() - timedelta(days=account_age_days)
    user.save(update_fields=["date_joined"])
    manor = ensure_manor(user)
    manor.prestige_silver_spent = max(0, int(spending_prestige)) * 1000
    manor.prestige = max(0, int(spending_prestige)) + max(0, int(pvp_prestige))
    manor.silver = silver
    manor.silver_capacity = max(silver, 10_000_000)
    if display_name:
        manor.name = display_name
    manor.save(update_fields=["prestige_silver_spent", "prestige", "silver", "silver_capacity", "name"])
    return user, manor


def test_composite_trade_access_requires_prestige_and_account_age(django_user_model):
    # 1) 总声望不足 2000 但注册满 10 天 -> 集市与拍卖行均拦截
    _, low_prestige_manor = _create_manor(
        django_user_model,
        username="trade_gate_low_prestige",
        spending_prestige=1000,
        pvp_prestige=999,
        account_age_days=10,
    )
    assert market_service.can_enter_market(low_prestige_manor) is False
    assert auction_access.can_enter_auction(low_prestige_manor) is False
    with pytest.raises(TradeValidationError, match="声望达到 2000（当前声望为 1999）") as market_exc:
        market_service.validate_market_buy_or_list_access(low_prestige_manor)
    assert "消费声望" not in str(market_exc.value)
    with pytest.raises(TradeValidationError, match="声望达到 2000（当前声望为 1999）") as auction_exc:
        auction_access.require_auction_access(low_prestige_manor)
    assert "消费声望" not in str(auction_exc.value)

    # 2) 纯靠 PVP 声望达到 2000 且注册满 10 天 -> 按庄园总声望放行
    _, pvp_only_manor = _create_manor(
        django_user_model,
        username="trade_gate_pvp_only",
        spending_prestige=0,
        pvp_prestige=2000,
        account_age_days=10,
    )
    assert market_service.can_enter_market(pvp_only_manor) is True
    assert auction_access.can_enter_auction(pvp_only_manor) is True
    market_service.validate_market_buy_or_list_access(pvp_only_manor)
    auction_access.require_auction_access(pvp_only_manor)

    # 3) 声望达标但注册不足 3 天 -> 集市与拍卖行均拦截
    _, fresh_account_manor = _create_manor(
        django_user_model,
        username="trade_gate_fresh",
        spending_prestige=2500,
        account_age_days=1,
    )
    assert market_service.can_enter_market(fresh_account_manor) is False
    assert auction_access.can_enter_auction(fresh_account_manor) is False
    with pytest.raises(TradeValidationError, match="账号注册满 3 天"):
        market_service.validate_market_buy_or_list_access(fresh_account_manor)
    with pytest.raises(TradeValidationError, match="账号注册满 3 天"):
        auction_access.require_auction_access(fresh_account_manor)

    # 4) 双条件均满足 -> 集市上架与拍卖出价均放行，且后续失去资格时仍允许卖家取消自己挂单
    _, eligible_manor = _create_manor(
        django_user_model,
        username="trade_gate_ok",
        spending_prestige=2000,
        account_age_days=TRADE.TRADE_MIN_ACCOUNT_AGE_DAYS,
    )
    assert market_service.can_enter_market(eligible_manor) is True
    assert auction_access.can_enter_auction(eligible_manor) is True

    gold_tpl = ensure_gold_bar_template()
    InventoryItem.objects.update_or_create(
        manor=eligible_manor,
        template=gold_tpl,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        defaults={"quantity": 20},
    )
    slot = create_active_round_slot(item_key="trade_gate_auction_item", starting_price=5)
    bid, _ = auction_service.place_bid(eligible_manor, slot.id, 5)
    assert bid.amount == 5

    item_tpl = ItemTemplate.objects.create(key="trade_gate_item", name="准入测试剑", tradeable=True, price=1000)
    InventoryItem.objects.create(
        manor=eligible_manor,
        template=item_tpl,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        quantity=5,
    )
    listing = market_service.create_listing(eligible_manor, item_tpl.key, 2, 1000, 7200)
    eligible_manor.prestige = 0
    eligible_manor.prestige_silver_spent = 0
    eligible_manor.save(update_fields=["prestige", "prestige_silver_spent"])
    assert market_service.can_enter_market(eligible_manor) is False
    cancelled = market_service.cancel_listing(eligible_manor, listing.id)
    assert cancelled["quantity"] == 2


def test_dynamic_pricing_bounds_zero_price_overrides_and_median_clamping(django_user_model):
    # 1) 常规有价商品：[0.7x, 3.0x]
    regular_tpl = ItemTemplate.objects.create(key="dyn_price_regular", name="常规道具", tradeable=True, price=1000)
    bounds = market_service.get_item_market_price_bounds(regular_tpl)
    assert (bounds.min_unit_price, bounds.max_unit_price) == (700, 3000)
    market_service.validate_listing_price(regular_tpl, 700)
    market_service.validate_listing_price(regular_tpl, 3000)
    with pytest.raises(TradeValidationError, match="单价不能低于 700"):
        market_service.validate_listing_price(regular_tpl, 699)
    with pytest.raises(TradeValidationError, match="单价不能超过 3,000"):
        market_service.validate_listing_price(regular_tpl, 3001)

    # 2) 零价高价值道具使用独立参考估值，且不修改 ItemTemplate.price（商店回收价不变）
    yijinjing_tpl, _ = ItemTemplate.objects.update_or_create(
        key="yijinjing",
        defaults={"name": "易筋经", "tradeable": True, "price": 0},
    )
    boost_tpl, _ = ItemTemplate.objects.update_or_create(
        key="guild_silver_boost_card",
        defaults={"name": "帮会银两增益卡", "tradeable": True, "price": 0},
    )
    yjj_bounds = market_service.get_item_market_price_bounds(yijinjing_tpl)
    boost_bounds = market_service.get_item_market_price_bounds(boost_tpl)
    assert yijinjing_tpl.price == 0
    assert (yjj_bounds.reference_price, yjj_bounds.min_unit_price, yjj_bounds.max_unit_price) == (
        500_000,
        350_000,
        1_500_000,
    )
    assert (boost_bounds.reference_price, boost_bounds.min_unit_price, boost_bounds.max_unit_price) == (
        150_000,
        105_000,
        450_000,
    )
    with pytest.raises(TradeValidationError, match="单价不能低于"):
        market_service.validate_listing_price(yijinjing_tpl, 1)

    # 3) 近 7 日成交中位数校准（需同时满 5 位独立买家与 5 位独立卖家，且账龄达标、按挂单/对手方去重）+ 硬钳制在基础价 [0.5x, 3.0x] 内
    _, seller_1 = _create_manor(django_user_model, username="dyn_price_seller_1", account_age_days=10)
    _, seller_2 = _create_manor(django_user_model, username="dyn_price_seller_2", account_age_days=10)
    _, seller_3 = _create_manor(django_user_model, username="dyn_price_seller_3", account_age_days=10)
    _, seller_4 = _create_manor(django_user_model, username="dyn_price_seller_4", account_age_days=10)
    _, seller_5 = _create_manor(django_user_model, username="dyn_price_seller_5", account_age_days=10)
    _, buyer_1 = _create_manor(django_user_model, username="dyn_price_buyer_1", account_age_days=10)
    _, buyer_2 = _create_manor(django_user_model, username="dyn_price_buyer_2", account_age_days=10)
    _, buyer_3 = _create_manor(django_user_model, username="dyn_price_buyer_3", account_age_days=10)
    _, buyer_4 = _create_manor(django_user_model, username="dyn_price_buyer_4", account_age_days=10)
    _, buyer_5 = _create_manor(django_user_model, username="dyn_price_buyer_5", account_age_days=10)
    all_pairs_5 = (
        (seller_1, buyer_1),
        (seller_2, buyer_2),
        (seller_3, buyer_3),
        (seller_4, buyer_4),
        (seller_5, buyer_5),
    )
    now = timezone.now()

    def _record_sale(
        tpl: ItemTemplate,
        unit_price: int,
        *,
        buyer_manor=buyer_1,
        seller_manor=seller_1,
        days_ago: int = 1,
        split_chunks: int = 1,
    ):
        listing = MarketListing.objects.create(
            seller=seller_manor,
            buyer=buyer_manor,
            item_template=tpl,
            quantity=split_chunks,
            unit_price=unit_price,
            total_price=unit_price * split_chunks,
            duration=7200,
            listing_fee=5000,
            expires_at=now + timedelta(hours=2),
            status=MarketListing.Status.SOLD,
        )
        for _ in range(split_chunks):
            tx = MarketTransaction.objects.create(
                listing=listing,
                buyer=buyer_manor,
                quantity=1,
                total_price=unit_price,
                tax_amount=max(1, unit_price // 10),
                seller_received=unit_price - max(1, unit_price // 10),
            )
            MarketTransaction.objects.filter(pk=tx.pk).update(transaction_at=now - timedelta(days=days_ago))

    # 3a) 单笔挂单拆买 5 次与同一买卖对重复交易 5 次均只能贡献 1 个去重样本，无法突破 3 样本门槛
    split_tpl = ItemTemplate.objects.create(
        key="dyn_price_split_wash", name="拆单防操纵测试", tradeable=True, price=1000
    )
    _record_sale(split_tpl, 2800, buyer_manor=buyer_1, split_chunks=5)
    for _ in range(4):
        _record_sale(split_tpl, 2800, buyer_manor=buyer_1)
    split_bounds = market_service.get_item_market_price_bounds(split_tpl)
    assert split_bounds.used_market_median is False
    assert (split_bounds.min_unit_price, split_bounds.max_unit_price) == (700, 3000)

    # 3b) 单卖家向 3 位独立小号买家出货（仅 1 位独立卖家）不得撬动 7 日中位数参考价
    single_seller_tpl = ItemTemplate.objects.create(
        key="dyn_price_single_seller_wash", name="单卖家控价防操纵测试", tradeable=True, price=1000
    )
    for b_manor in (buyer_1, buyer_2, buyer_3):
        _record_sale(single_seller_tpl, 2900, seller_manor=seller_1, buyer_manor=b_manor)
    single_seller_bounds = market_service.get_item_market_price_bounds(single_seller_tpl)
    assert single_seller_bounds.used_market_median is False
    assert (single_seller_bounds.min_unit_price, single_seller_bounds.max_unit_price) == (700, 3000)

    # 4v4 独立样本仍不足 5 对门槛 -> 不触发中位数漂移（防 4v4 小号控价）
    for s_manor, b_manor in all_pairs_5[:4]:
        _record_sale(regular_tpl, 2000, seller_manor=s_manor, buyer_manor=b_manor)
    bounds_4 = market_service.get_item_market_price_bounds(regular_tpl)
    assert bounds_4.used_market_median is False
    assert (bounds_4.min_unit_price, bounds_4.max_unit_price) == (700, 3000)

    # 满 5 位独立买家且满 5 位独立卖家（中位数 2000）-> 下限跟涨至 1400，上限严格硬封顶在基础价 3.0x（3000）
    _record_sale(regular_tpl, 2000, seller_manor=seller_5, buyer_manor=buyer_5)
    bounds_5 = market_service.get_item_market_price_bounds(regular_tpl)
    assert bounds_5.used_market_median is True
    assert bounds_5.reference_price == 2000
    assert (bounds_5.min_unit_price, bounds_5.max_unit_price) == (1400, 3000)

    # 极端抬价对倒（中位数 999,999）被钳制到基础价 3.0x（3000），最终上限仍封死在 3000（绝不叠乘到 9000）
    high_wash_tpl = ItemTemplate.objects.create(
        key="dyn_price_high_wash", name="高价对倒测试", tradeable=True, price=1000
    )
    for s_manor, b_manor in all_pairs_5:
        _record_sale(high_wash_tpl, 999_999, seller_manor=s_manor, buyer_manor=b_manor)
    high_bounds = market_service.get_item_market_price_bounds(high_wash_tpl)
    assert high_bounds.reference_price == 3000
    assert (high_bounds.min_unit_price, high_bounds.max_unit_price) == (2100, 3000)

    # 极端砸价对倒（中位数 1）被钳制到基础价 0.5x（500），最终下限封死在 500（绝不跌破 0.5x 到 350）
    low_wash_tpl = ItemTemplate.objects.create(
        key="dyn_price_low_wash", name="低价对倒测试", tradeable=True, price=1000
    )
    for s_manor, b_manor in all_pairs_5:
        _record_sale(low_wash_tpl, 1, seller_manor=s_manor, buyer_manor=b_manor)
    low_bounds = market_service.get_item_market_price_bounds(low_wash_tpl)
    assert low_bounds.reference_price == 500
    assert (low_bounds.min_unit_price, low_bounds.max_unit_price) == (500, 1500)


def test_random_visibility_delay_hides_and_blocks_early_purchase_and_keeps_item_unbound(django_user_model):
    _, seller = _create_manor(django_user_model, username="delay_seller")
    _, buyer = _create_manor(django_user_model, username="delay_buyer")
    tpl = ItemTemplate.objects.create(key="delay_item", name="延迟公示测试玉", tradeable=True, price=1000)
    InventoryItem.objects.create(
        manor=seller,
        template=tpl,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        quantity=10,
        bound_quantity=0,
    )

    before_create = timezone.now()
    listing = market_service.create_listing(seller, tpl.key, 3, 1500, 7200)
    after_create = timezone.now()

    # 1) visible_at 落在 [180s, 900s]，且过期时间从 visible_at 起算
    assert listing.visible_at is not None
    assert listing.visible_at >= before_create + timedelta(seconds=180)
    assert listing.visible_at <= after_create + timedelta(seconds=900)
    assert listing.expires_at == listing.visible_at + timedelta(seconds=7200)
    assert listing.is_pending_visibility is True
    assert listing.is_visible_to_buyers is False

    # 2) 公示期内对买家隐藏，直调购买返回模糊报错（与不存在挂单一致），且无资格小号在锁表前即被拦截无法探测到点时间
    _, ineligible_alt = _create_manor(
        django_user_model,
        username="delay_probe_alt",
        spending_prestige=0,
        account_age_days=10,
    )
    with pytest.raises(TradeValidationError, match="声望达到 2000"):
        market_service.purchase_listing(ineligible_alt, listing.id)

    assert not market_service.get_active_listings().filter(pk=listing.pk).exists()
    assert market_service._build_market_stats_payload()["active_count"] == 0
    with pytest.raises(TradeValidationError, match="挂单不存在或暂不可购买"):
        market_service.purchase_listing(buyer, listing.id)

    # 3) 卖家在“我的挂单”中可见该待公开挂单，且可正常取消
    assert market_service.get_my_listings(seller).filter(pk=listing.pk).exists()
    cancel_listing = market_service.create_listing(seller, tpl.key, 1, 1500, 7200)
    assert market_service.cancel_listing(seller, cancel_listing.id)["quantity"] == 1

    # 4) 到达公开时间后进入公共列表，买家可购买，且买入物品保持非绑定（依确认方案）
    MarketListing.objects.filter(pk=listing.pk).update(visible_at=timezone.now() - timedelta(seconds=1))
    listing.refresh_from_db()
    assert listing.is_visible_to_buyers is True
    assert market_service.get_active_listings().filter(pk=listing.pk).exists()

    tx = market_service.purchase_listing(buyer, listing.id)
    assert tx.quantity == 3
    buyer_inv = InventoryItem.objects.get(
        manor=buyer,
        template=tpl,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
    )
    assert (buyer_inv.quantity, buyer_inv.bound_quantity) == (3, 0)


def test_market_anonymity_hides_seller_and_buyer_identities_in_ui_and_emails(client, django_user_model):
    seller_user, seller = _create_manor(
        django_user_model,
        username="anon_seller_secret_id",
        display_name="机密卖家庄园",
    )
    buyer_user, buyer = _create_manor(
        django_user_model,
        username="anon_buyer_secret_id",
        display_name="机密买家庄园",
    )
    tpl = ItemTemplate.objects.create(key="anon_jade", name="匿名羊脂玉", tradeable=True, price=2000)
    InventoryItem.objects.create(
        manor=seller,
        template=tpl,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        quantity=5,
    )

    listing = market_service.create_listing(seller, tpl.key, 2, 2000, 7200)
    MarketListing.objects.filter(pk=listing.pk).update(visible_at=timezone.now() - timedelta(seconds=1))

    # 1) 集市购买页不渲染卖家列，也不泄露卖家庄园名或用户名
    client.force_login(buyer_user)
    buy_resp = client.get(reverse("trade:trade"), {"tab": "market", "view": "buy"})
    assert buy_resp.status_code == 200
    buy_html = buy_resp.content.decode("utf-8")
    assert "匿名羊脂玉" in buy_html
    assert "<th>卖家</th>" not in buy_html
    assert "机密卖家庄园" not in buy_html
    assert "anon_seller_secret_id" not in buy_html

    # 2) 成交后双端邮件均匿名
    market_service.purchase_listing(buyer, listing.id)
    buyer_mail = Message.objects.filter(manor=buyer, title__contains="你购买的物品已送达").latest("id")
    seller_mail = Message.objects.filter(manor=seller, title__contains="你的物品已售出").latest("id")
    assert "- 卖家：匿名卖家" in buyer_mail.body
    assert "机密卖家庄园" not in buyer_mail.body
    assert "anon_seller_secret_id" not in buyer_mail.body
    assert "- 买家：匿名买家" in seller_mail.body
    assert "机密买家庄园" not in seller_mail.body
    assert "anon_buyer_secret_id" not in seller_mail.body

    # 3) 卖家“我的挂单”页不泄露买家庄园名或用户名
    client.force_login(seller_user)
    my_resp = client.get(reverse("trade:trade"), {"tab": "market", "view": "my_listings"})
    assert my_resp.status_code == 200
    my_html = my_resp.content.decode("utf-8")
    assert "已售出" in my_html
    assert "机密买家庄园" not in my_html
    assert "anon_buyer_secret_id" not in my_html

    # 4) 确认 selector 为上架页下发了动态价格区间
    req = RequestFactory().get("/trade", {"tab": "market", "view": "sell"})
    ctx = get_trade_context(manor=seller, params=build_trade_request_params(req))
    sell_rows = list(ctx["tradeable_items"])
    jade_row = next(row for row in sell_rows if row.template.key == tpl.key)
    assert (jade_row.min_unit_price, jade_row.max_unit_price) == (1400, 6000)


def test_market_edge_cases_partial_rules_naive_date_joined_and_zero_price_buy_tooltip(
    client, django_user_model, monkeypatch
):
    from datetime import datetime
    from types import SimpleNamespace

    from trade.services.access import evaluate_trade_access

    # 1) 账龄校验：朴素 datetime 不抛出 TypeError，且距离满 3 天仍差 0.5 秒时绝不提前解锁
    now = timezone.now()
    naive_joined = timezone.make_naive(now - timedelta(days=3) + timedelta(milliseconds=500))
    stub_manor = SimpleNamespace(
        prestige=2000,
        prestige_silver_spent=2_000_000,
        user=SimpleNamespace(date_joined=naive_joined),
    )
    status = evaluate_trade_access(stub_manor, min_prestige=2000, scene_label="集市", min_account_age_days=3, now=now)
    assert status.allowed is False
    assert status.account_age_remaining_seconds >= 1

    naive_now = datetime(2026, 12, 17, 12, 0, 0)
    aware_joined = timezone.make_aware(naive_now - timedelta(days=4))
    stub_manor_ok = SimpleNamespace(
        prestige=2000,
        prestige_silver_spent=2_000_000,
        user=SimpleNamespace(date_joined=aware_joined),
    )
    status_ok = evaluate_trade_access(
        stub_manor_ok, min_prestige=2000, scene_label="集市", min_account_age_days=3, now=naive_now
    )
    assert status_ok.allowed is True

    # 2) load_trade_market_rules 返回仅含 listing_fees 的部分字典时，定价与延迟规则安全兜底不抛 KeyError
    monkeypatch.setattr(market_service, "load_trade_market_rules", lambda: {"listing_fees": {7200: 5000}})
    pricing_rules = market_service.get_pricing_rules()
    delay_rules = market_service.get_visibility_delay_rules()
    assert pricing_rules["min_multiplier"] == market_service.MIN_PRICE_MULTIPLIER
    assert pricing_rules["reference_price_overrides"]["yijinjing"] == 500_000
    assert delay_rules["enabled"] is True

    # 3) 买方浏览零价高价值道具（如易筋经）时展示独立参考估值而非 0 银两；卖家“我的挂单”在公示期内隐藏倒计时
    seller_user, seller = _create_manor(django_user_model, username="edge_yjj_seller")
    buyer_user, _buyer = _create_manor(django_user_model, username="edge_yjj_buyer")
    yjj_tpl, _ = ItemTemplate.objects.update_or_create(
        key="yijinjing",
        defaults={"name": "易筋经", "tradeable": True, "price": 0},
    )
    InventoryItem.objects.create(
        manor=seller,
        template=yjj_tpl,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        quantity=2,
    )
    listing = market_service.create_listing(seller, yjj_tpl.key, 1, 500_000, 7200)

    client.force_login(seller_user)
    my_pending_resp = client.get(reverse("trade:trade"), {"tab": "market", "view": "my_listings"})
    assert my_pending_resp.status_code == 200
    my_pending_html = my_pending_resp.content.decode("utf-8")
    assert "tw-market-status-pending" in my_pending_html
    assert "随机公示中" in my_pending_html
    assert "数分钟内随机公开" in my_pending_html
    assert "data-expires=" not in my_pending_html

    MarketListing.objects.filter(pk=listing.pk).update(visible_at=timezone.now() - timedelta(seconds=1))
    client.force_login(buyer_user)
    buy_resp = client.get(reverse("trade:trade"), {"tab": "market", "view": "buy"})
    assert buy_resp.status_code == 200
    buy_html = buy_resp.content.decode("utf-8")
    assert "参考价：500000 银两" in buy_html
    assert "参考价：0 银两" not in buy_html


def test_market_public_token_purchase_blocks_integer_id_probing_and_hides_token_in_my_listings(
    client, django_user_model
):
    from django.contrib.messages import get_messages

    seller_user, seller = _create_manor(django_user_model, username="tok_seller")
    buyer_user, buyer = _create_manor(django_user_model, username="tok_buyer")
    tpl = ItemTemplate.objects.create(key="tok_sword", name="令牌防探测剑", tradeable=True, price=1000)
    InventoryItem.objects.create(
        manor=seller,
        template=tpl,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        quantity=5,
    )
    listing = market_service.create_listing(seller, tpl.key, 2, 1000, 7200)
    assert len(listing.public_token) == 32

    # 1) 卖家“我的挂单”页绝不暴露 public_token（防提前拷贝给小号定时抢拍）
    client.force_login(seller_user)
    my_resp = client.get(reverse("trade:trade"), {"tab": "market", "view": "my_listings"})
    assert my_resp.status_code == 200
    assert listing.public_token not in my_resp.content.decode("utf-8")

    # 2) 公示期满后：公共购买页下发 public_token URL，而直接拿自增 listing.id POST 被拒
    MarketListing.objects.filter(pk=listing.pk).update(visible_at=timezone.now() - timedelta(seconds=1))
    client.force_login(buyer_user)
    buy_resp = client.get(reverse("trade:trade"), {"tab": "market", "view": "buy"})
    buy_html = buy_resp.content.decode("utf-8")
    assert reverse("trade:market_purchase", args=[listing.public_token]) in buy_html
    assert reverse("trade:market_purchase", args=[str(listing.id)]) not in buy_html

    id_probe_resp = client.post(reverse("trade:market_purchase", args=[str(listing.id)]))
    assert id_probe_resp.status_code == 302
    probe_msgs = [m.message for m in get_messages(id_probe_resp.wsgi_request)]
    assert any("挂单不存在或暂不可购买" in m for m in probe_msgs)
    listing.refresh_from_db()
    assert listing.status == MarketListing.Status.ACTIVE

    # 3) 使用公开令牌购买成功
    ok_resp = client.post(reverse("trade:market_purchase", args=[listing.public_token]))
    assert ok_resp.status_code == 302
    listing.refresh_from_db()
    assert listing.status == MarketListing.Status.SOLD
    assert listing.buyer_id == buyer.pk


def test_locked_out_player_retains_cancel_escape_hatch_and_degraded_pricing_and_hardening(
    client, django_user_model, monkeypatch
):
    from django.db import DatabaseError

    from gameplay.models import Manor
    from trade.services.access import format_account_age_remaining

    # 1) 曾有挂单/出价的账号若不满足新门槛：仍可在集市未解锁页看到并撤回挂单，但不出现“浏览购买”
    seller_user, seller = _create_manor(django_user_model, username="escape_hatch_seller")
    tpl = ItemTemplate.objects.create(key="escape_item", name="存量撤回玉", tradeable=True, price=1000)
    InventoryItem.objects.create(
        manor=seller,
        template=tpl,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        quantity=3,
    )
    listing = market_service.create_listing(seller, tpl.key, 1, 1000, 7200)
    gold_tpl = ensure_gold_bar_template()
    InventoryItem.objects.update_or_create(
        manor=seller,
        template=gold_tpl,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        defaults={"quantity": 20},
    )
    slot = create_active_round_slot(item_key="escape_auction_item", starting_price=5)
    auction_service.place_bid(seller, slot.id, 5)

    # 降级声望触发未解锁态
    seller.prestige = 0
    seller.prestige_silver_spent = 0
    seller.save(update_fields=["prestige", "prestige_silver_spent"])

    client.force_login(seller_user)
    locked_mkt_html = client.get(reverse("trade:trade"), {"tab": "market"}).content.decode("utf-8")
    assert "集市交易未解锁（仍可撤回在售挂单）" in locked_mkt_html
    assert "浏览购买" not in locked_mkt_html
    assert "存量撤回玉" in locked_mkt_html
    assert reverse("trade:market_cancel", args=[listing.id]) in locked_mkt_html
    assert listing.public_token not in locked_mkt_html

    locked_auc_html = client.get(reverse("trade:trade"), {"tab": "auction"}).content.decode("utf-8")
    assert "拍卖行未解锁" in locked_auc_html
    assert "tw-auction-info-bar" not in locked_auc_html
    assert "当前拍卖出价与冻结金条" in locked_auc_html

    # 2) 无资格账号调用 create_listing 必须在查询物品与历史成交价前即被预检拦截
    called_bounds = {"count": 0}
    monkeypatch.setattr(
        market_service,
        "get_item_market_price_bounds",
        lambda *_a, **_k: called_bounds.__setitem__("count", called_bounds["count"] + 1),
    )
    with pytest.raises(TradeValidationError, match="声望达到 2000"):
        market_service.create_listing(seller, tpl.key, 1, 1000, 7200)
    assert called_bounds["count"] == 0

    # 3) 卖方页批量动态定价查询异常降级时，仍保留零价道具覆盖估值与倍率区间（绝不回落为 1~10,000,000）
    _, ok_seller = _create_manor(django_user_model, username="degraded_bounds_seller")
    yjj_tpl, _ = ItemTemplate.objects.update_or_create(
        key="yijinjing",
        defaults={"name": "易筋经", "tradeable": True, "price": 0},
    )
    InventoryItem.objects.create(
        manor=ok_seller,
        template=yjj_tpl,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        quantity=1,
    )
    monkeypatch.setattr(
        market_service,
        "get_items_market_price_bounds",
        lambda *_a, **_k: (_ for _ in ()).throw(DatabaseError("pricing query failed")),
    )
    req = RequestFactory().get("/trade", {"tab": "market", "view": "sell"})
    ctx = get_trade_context(manor=ok_seller, params=build_trade_request_params(req))
    yjj_row = next(row for row in ctx["tradeable_items"] if row.template.key == "yijinjing")
    assert (yjj_row.reference_price, yjj_row.min_unit_price, yjj_row.max_unit_price) == (
        500_000,
        350_000,
        1_500_000,
    )

    # 4) _normalize_trade_market_rules 拒绝 NaN/Inf 及布尔手续费，format_account_age_remaining 精确到天+分，已删庄园拒绝拍卖
    normalized = market_service._normalize_trade_market_rules(
        {
            "listing_fees": {True: 5000, 7200: False, 28800: 9000},
            "pricing": {
                "min_multiplier": float("inf"),
                "max_multiplier": float("nan"),
                "median_floor_ratio": float("nan"),
                "median_ceiling_ratio": float("-inf"),
            },
        }
    )
    assert normalized["listing_fees"] == {28800: 9000}
    assert normalized["pricing"]["min_multiplier"] == market_service.MIN_PRICE_MULTIPLIER
    assert normalized["pricing"]["max_multiplier"] == market_service.MAX_PRICE_MULTIPLIER
    assert format_account_age_remaining(86401) == "1天1分钟"

    ghost_manor = Manor(pk=999_999_999)
    with pytest.raises(TradeValidationError, match="庄园不存在"):
        auction_access.require_auction_access(ghost_manor)


@pytest.mark.django_db(transaction=True)
def test_market_pricing_per_template_cache_atomic_guard_on_commit_invalidation_and_migration_0015(
    django_user_model,
):
    from importlib import import_module
    from types import SimpleNamespace

    from django.apps import apps
    from django.core.cache import cache
    from django.db import connection, transaction
    from django.test.utils import CaptureQueriesContext

    from trade.services import market_pricing

    cache.clear()
    market_service.clear_trade_market_rules_cache()

    _, seller_1 = _create_manor(django_user_model, username="pricing_cache_s1", account_age_days=10)
    _, seller_2 = _create_manor(django_user_model, username="pricing_cache_s2", account_age_days=10)
    _, seller_3 = _create_manor(django_user_model, username="pricing_cache_s3", account_age_days=10)
    _, seller_4 = _create_manor(django_user_model, username="pricing_cache_s4", account_age_days=10)
    _, seller_5 = _create_manor(django_user_model, username="pricing_cache_s5", account_age_days=10)
    _, buyer_1 = _create_manor(django_user_model, username="pricing_cache_b1", account_age_days=10)
    _, buyer_2 = _create_manor(django_user_model, username="pricing_cache_b2", account_age_days=10)
    _, buyer_3 = _create_manor(django_user_model, username="pricing_cache_b3", account_age_days=10)
    _, buyer_4 = _create_manor(django_user_model, username="pricing_cache_b4", account_age_days=10)
    _, buyer_5 = _create_manor(django_user_model, username="pricing_cache_b5", account_age_days=10)

    tpl_a = ItemTemplate.objects.create(key="pricing_cache_tpl_a", name="缓存测试剑A", tradeable=True, price=1000)
    tpl_b = ItemTemplate.objects.create(key="pricing_cache_tpl_b", name="缓存测试剑B", tradeable=True, price=2000)
    pricing_rules = market_service.get_pricing_rules()

    # 1) 在 transaction.atomic() 内不读写共享缓存，避免未提交数据污染缓存
    with transaction.atomic():
        bounds_in_tx = market_pricing.compute_market_price_bounds_batch([tpl_a], pricing_rules=pricing_rules)
        assert bounds_in_tx[tpl_a.pk].reference_price == 1000

    # 事务外首次调用仍应未命中并写回按模板粒度的缓存
    with CaptureQueriesContext(connection) as first_miss_queries:
        bounds_first = market_pricing.compute_market_price_bounds_batch([tpl_a, tpl_b], pricing_rules=pricing_rules)
    assert len(first_miss_queries) == 1
    assert bounds_first[tpl_a.pk].reference_price == 1000
    assert bounds_first[tpl_b.pk].reference_price == 2000

    # 2) 全命中缓存时 0 DB 查询（不再额外执行 latest_tx_id 查询）
    with CaptureQueriesContext(connection) as hit_queries:
        bounds_hit = market_pricing.compute_market_price_bounds_batch([tpl_a], pricing_rules=pricing_rules)
    assert len(hit_queries) == 0
    assert bounds_hit[tpl_a.pk] == bounds_first[tpl_a.pk]

    # 3) 通过真实成交购买 5 笔 tpl_a（5 位独立卖家 + 5 位独立买家）触发 on_commit 仅失效 tpl_a；tpl_b 仍保持缓存命中
    for seller_manor, buyer_manor in (
        (seller_1, buyer_1),
        (seller_2, buyer_2),
        (seller_3, buyer_3),
        (seller_4, buyer_4),
        (seller_5, buyer_5),
    ):
        InventoryItem.objects.create(
            manor=seller_manor,
            template=tpl_a,
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
            quantity=1,
        )
        listing = market_service.create_listing(seller_manor, tpl_a.key, 1, 2000, 7200)
        MarketListing.objects.filter(pk=listing.pk).update(visible_at=timezone.now() - timedelta(seconds=1))
        market_service.purchase_listing(buyer_manor, listing.id)

    with CaptureQueriesContext(connection) as partial_hit_queries:
        bounds_after_purchase = market_pricing.compute_market_price_bounds_batch(
            [tpl_a, tpl_b], pricing_rules=pricing_rules
        )
    assert len(partial_hit_queries) == 1
    assert str(tpl_b.pk) not in partial_hit_queries[0]["sql"]
    assert bounds_after_purchase[tpl_a.pk].used_market_median is True
    assert bounds_after_purchase[tpl_a.pk].reference_price == 2000
    assert bounds_after_purchase[tpl_b.pk].reference_price == 2000

    # 4) clear_trade_market_rules_cache() 同步清空全局定价缓存纪元
    market_service.clear_trade_market_rules_cache()
    with CaptureQueriesContext(connection) as after_clear_queries:
        market_pricing.compute_market_price_bounds_batch([tpl_b], pricing_rules=pricing_rules)
    assert len(after_clear_queries) == 1

    # 5) 0015 迁移补齐脚本支持 .using(database) 与分批 bulk_update
    listing_empty_tok = MarketListing.objects.create(
        seller=seller_1,
        item_template=tpl_b,
        quantity=1,
        unit_price=2000,
        total_price=2000,
        duration=7200,
        listing_fee=5000,
        expires_at=timezone.now() + timedelta(hours=2),
        status=MarketListing.Status.ACTIVE,
    )
    MarketListing.objects.filter(pk=listing_empty_tok.pk).update(public_token="")
    migration_0015 = import_module("trade.migrations.0015_market_listing_visible_at")
    migration_0015._backfill_market_listing_public_tokens(apps, SimpleNamespace(connection=connection))
    listing_empty_tok.refresh_from_db()
    assert len(listing_empty_tok.public_token) == 32


def test_decoupled_market_pricing_overrides_categories_and_affix_variants():
    from trade.services import market_pricing, shop_config

    market_service.clear_trade_market_rules_cache()
    pricing_rules = market_service.get_pricing_rules()

    # 1) 单品 override 优先于非零 ItemTemplate.price，且不改变 NPC 商铺回收价
    shield_tpl, _ = ItemTemplate.objects.update_or_create(
        key="peace_shield_large",
        defaults={
            "name": "免战牌(大)",
            "effect_type": "tool",
            "rarity": "orange",
            "tradeable": True,
            "price": 4000,
        },
    )
    assert shop_config.get_sell_price_by_template(shield_tpl) == 4000
    shield_bounds = market_service.get_item_market_price_bounds(shield_tpl)
    assert (shield_bounds.reference_price, shield_bounds.min_unit_price, shield_bounds.max_unit_price) == (
        1_500_000,
        1_050_000,
        4_500_000,
    )

    # 2) 品类规则：机关兽按固定档位、蓝/紫/橙常规装备按倍率、黑/绿装备维持回收价、锻造图纸按固定档位
    purple_device = ItemTemplate.objects.create(
        key="decoupled_test_device_purple",
        name="解耦测试紫机关",
        effect_type="equip_device",
        rarity="purple",
        tradeable=True,
        price=16_000,
    )
    assert market_pricing.get_item_base_reference_price(purple_device, pricing_rules=pricing_rules) == 1_500_000

    green_armor = ItemTemplate.objects.create(
        key="decoupled_test_armor_green",
        name="解耦测试绿甲",
        effect_type="equip_armor",
        rarity="green",
        tradeable=True,
        price=3000,
    )
    blue_armor = ItemTemplate.objects.create(
        key="decoupled_test_armor_blue",
        name="解耦测试蓝甲",
        effect_type="equip_armor",
        rarity="blue",
        tradeable=True,
        price=6500,
    )
    purple_armor = ItemTemplate.objects.create(
        key="decoupled_test_armor_purple",
        name="解耦测试紫甲",
        effect_type="equip_armor",
        rarity="purple",
        tradeable=True,
        price=20_000,
    )
    orange_armor = ItemTemplate.objects.create(
        key="decoupled_test_armor_orange",
        name="解耦测试橙甲",
        effect_type="equip_armor",
        rarity="orange",
        tradeable=True,
        price=68_000,
    )
    assert market_pricing.get_item_base_reference_price(green_armor, pricing_rules=pricing_rules) == 3000
    assert market_pricing.get_item_base_reference_price(blue_armor, pricing_rules=pricing_rules) == 52_000
    assert market_pricing.get_item_base_reference_price(purple_armor, pricing_rules=pricing_rules) == 500_000
    assert market_pricing.get_item_base_reference_price(orange_armor, pricing_rules=pricing_rules) == 2_720_000

    orange_bp = ItemTemplate.objects.create(
        key="blueprint_decoupled_test_orange",
        name="解耦测试橙图",
        effect_type="tool",
        category="blueprint_fragment",
        subcategory="forge_blueprint",
        rarity="orange",
        tradeable=True,
        price=20_000,
    )
    assert market_pricing.get_item_base_reference_price(orange_bp, pricing_rules=pricing_rules) == 2_000_000

    # 高价值宝箱与永久属性橙卡同样命中单品覆盖
    wulin_chest, _ = ItemTemplate.objects.update_or_create(
        key="huashan_wulin_chest",
        defaults={
            "name": "武林宝箱",
            "effect_type": "loot_box",
            "rarity": "purple",
            "tradeable": True,
            "price": 100_000,
        },
    )
    super_disguise, _ = ItemTemplate.objects.update_or_create(
        key="super_guest_disguise_card",
        defaults={
            "name": "超级门客易容卡",
            "effect_type": "tool",
            "rarity": "orange",
            "tradeable": True,
            "price": 200_000,
        },
    )
    assert market_pricing.get_item_base_reference_price(wulin_chest, pricing_rules=pricing_rules) == 1_000_000
    assert market_pricing.get_item_base_reference_price(super_disguise, pricing_rules=pricing_rules) == 1_500_000

    # 3) 随机词条装备叠加 affix_equipment_multiplier (1.5x)，且最高上限安全钳制在 TRADE.MAX_PRICE
    purple_affix = ItemTemplate.objects.create(
        key="affix_force__decoupled_test_armor_purple",
        name="力量之解耦测试紫甲",
        effect_type="equip_armor",
        rarity="purple",
        tradeable=True,
        price=20_000,
        effect_payload={"equipment_base_key": purple_armor.key, "equipment_affix": "force"},
    )
    orange_affix = ItemTemplate.objects.create(
        key="affix_force__decoupled_test_armor_orange",
        name="力量之解耦测试橙甲",
        effect_type="equip_armor",
        rarity="orange",
        tradeable=True,
        price=68_000,
        effect_payload={"equipment_base_key": orange_armor.key, "equipment_affix": "force"},
    )
    assert market_pricing.get_item_base_reference_price(purple_affix, pricing_rules=pricing_rules) == 750_000
    orange_affix_bounds = market_service.get_item_market_price_bounds(orange_affix)
    assert orange_affix_bounds.base_reference_price == 4_080_000
    assert orange_affix_bounds.min_unit_price == 2_856_000
    assert orange_affix_bounds.max_unit_price == TRADE.MAX_PRICE

    # 4) 词条装继承基础装备单品 override 并叠加词条倍率；若单品有显式直连 override 则优先命中直连值
    custom_rules = {
        **pricing_rules,
        "affix_equipment_multiplier": 1.5,
        "reference_price_overrides": {
            purple_armor.key: 1_000_000,
            orange_affix.key: 5_000_000,
        },
        "category_reference_rules": {
            "equipment": {
                "blue": {"multiplier": 2.0, "min_price": 50_000},
            }
        },
    }
    assert market_pricing.get_item_base_reference_price(purple_affix, pricing_rules=custom_rules) == 1_500_000
    assert market_pricing.get_item_base_reference_price(orange_affix, pricing_rules=custom_rules) == 5_000_000

    blue_affix = ItemTemplate.objects.create(
        key="affix_agility__decoupled_test_armor_blue",
        name="敏捷之解耦测试蓝甲",
        effect_type="equip_armor",
        rarity="blue",
        tradeable=True,
        price=6500,
        effect_payload={"equipment_base_key": blue_armor.key, "equipment_affix": "agility"},
    )
    assert market_pricing.get_item_base_reference_price(blue_armor, pricing_rules=custom_rules) == 50_000
    assert market_pricing.get_item_base_reference_price(blue_affix, pricing_rules=custom_rules) == 75_000


def test_migration_0383_syncs_and_reverts_item_sell_prices_and_matches_yaml():
    from importlib import import_module
    from pathlib import Path
    from types import SimpleNamespace

    from django.apps import apps
    from django.db import connection

    from core.game_data.item_catalog import load_item_templates_by_key
    from gameplay.services.equipment_affixes import equipment_affix_key

    migration = import_module("gameplay.migrations.0383_sync_item_sell_price_fixes")
    data_dir = Path(__file__).resolve().parents[1] / "data"
    items_by_key = load_item_templates_by_key(data_dir / "item_templates.yaml")

    assert len(migration.ITEM_PRICE_UPDATES) == 33
    for item_key, (_old_price, new_price) in migration.ITEM_PRICE_UPDATES.items():
        assert items_by_key[item_key]["price"] == new_price, item_key

    bp_tpl, _ = ItemTemplate.objects.update_or_create(
        key="blueprint_chiyoujia",
        defaults={"name": "蚩尤甲图纸", "effect_type": "tool", "rarity": "orange", "price": 6000},
    )
    wood_tpl, _ = ItemTemplate.objects.update_or_create(
        key="wood_essence",
        defaults={"name": "木质精华", "effect_type": "resource", "rarity": "green", "price": 800},
    )
    horse_tpl, _ = ItemTemplate.objects.update_or_create(
        key="equip_huangbiaoma",
        defaults={"name": "黄膘马", "effect_type": "equip_mount", "rarity": "black", "price": 975},
    )
    base_armor, _ = ItemTemplate.objects.update_or_create(
        key="equip_tiancanbaoyi",
        defaults={"name": "天蚕宝衣", "effect_type": "equip_armor", "rarity": "purple", "price": 16000},
    )
    affix_by_key, _ = ItemTemplate.objects.update_or_create(
        key=equipment_affix_key("equip_tiancanbaoyi", "force"),
        defaults={"name": "力量之天蚕宝衣", "effect_type": "equip_armor", "rarity": "purple", "price": 16000},
    )
    affix_by_payload, _ = ItemTemplate.objects.update_or_create(
        key="legacy_affix_equip_ruanweijia",
        defaults={
            "name": "防御之软猬甲",
            "effect_type": "equip_armor",
            "rarity": "orange",
            "price": 58000,
            "effect_payload": {"equipment_base_key": "equip_ruanweijia", "equipment_affix": "defense"},
        },
    )

    schema = SimpleNamespace(connection=connection)
    for _ in range(2):
        migration.apply_item_sell_price_fixes(apps, schema)

    for obj, expected in (
        (bp_tpl, 20000),
        (wood_tpl, 1200),
        (horse_tpl, 976),
        (base_armor, 20000),
        (affix_by_key, 20000),
        (affix_by_payload, 68000),
    ):
        obj.refresh_from_db()
        assert obj.price == expected

    migration.revert_item_sell_price_fixes(apps, schema)
    for obj, expected in (
        (bp_tpl, 6000),
        (wood_tpl, 800),
        (horse_tpl, 975),
        (base_armor, 16000),
        (affix_by_key, 16000),
        (affix_by_payload, 58000),
    ):
        obj.refresh_from_db()
        assert obj.price == expected


def test_purchase_listing_blocks_banned_seller_without_charging_buyer(django_user_model):
    seller_user, seller = _create_manor(django_user_model, username="banned_seller_mkt")
    _, buyer = _create_manor(django_user_model, username="banned_seller_buyer", silver=500_000)
    tpl = ItemTemplate.objects.create(key="banned_seller_jade", name="封禁卖家玉", tradeable=True, price=1000)
    InventoryItem.objects.create(
        manor=seller,
        template=tpl,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        quantity=3,
    )

    listing = market_service.create_listing(seller, tpl.key, 2, 1500, 7200)
    MarketListing.objects.filter(pk=listing.pk).update(visible_at=timezone.now() - timedelta(seconds=1))

    # 卖家挂单后被封禁（临时或永久）-> 在途挂单禁止成交且不得扣买家银两或发放物品
    seller_user.ban_status = seller_user.BanStatus.PERMANENT
    seller_user.save(update_fields=["ban_status"])
    buyer_silver_before = buyer.silver

    with pytest.raises(TradeValidationError, match="该挂单已失效，暂无法购买"):
        market_service.purchase_listing(buyer, listing.id)

    buyer.refresh_from_db()
    listing.refresh_from_db()
    assert buyer.silver == buyer_silver_before
    assert listing.status == MarketListing.Status.ACTIVE
    assert listing.quantity == 2
    assert not MarketTransaction.objects.filter(listing=listing).exists()
    assert not InventoryItem.objects.filter(manor=buyer, template=tpl).exists()

    # 临时封禁同理拦截
    seller_user.ban_status = seller_user.BanStatus.TEMPORARY
    seller_user.banned_until = timezone.now() + timedelta(days=2)
    seller_user.save(update_fields=["ban_status", "banned_until"])
    with pytest.raises(TradeValidationError, match="该挂单已失效，暂无法购买"):
        market_service.purchase_listing(buyer, listing.id)
    buyer.refresh_from_db()
    assert buyer.silver == buyer_silver_before


def test_dynamic_pricing_excludes_underage_accounts_from_median_samples(django_user_model):
    from django.core.cache import cache

    cache.clear()
    market_service.clear_trade_market_rules_cache()
    tpl = ItemTemplate.objects.create(key="dyn_age_gate_tpl", name="账龄校准测试剑", tradeable=True, price=1000)
    now = timezone.now()
    for i in range(5):
        _, young_seller = _create_manor(django_user_model, username=f"dyn_young_s_{i}", account_age_days=2)
        _, young_buyer = _create_manor(django_user_model, username=f"dyn_young_b_{i}", account_age_days=2)
        listing = MarketListing.objects.create(
            seller=young_seller,
            buyer=young_buyer,
            item_template=tpl,
            quantity=1,
            unit_price=2000,
            total_price=2000,
            duration=7200,
            listing_fee=5000,
            expires_at=now + timedelta(hours=2),
            status=MarketListing.Status.SOLD,
        )
        tx = MarketTransaction.objects.create(
            listing=listing,
            buyer=young_buyer,
            quantity=1,
            total_price=2000,
            tax_amount=200,
            seller_received=1800,
        )
        MarketTransaction.objects.filter(pk=tx.pk).update(transaction_at=now - timedelta(hours=1))

    bounds = market_service.get_item_market_price_bounds(tpl)
    assert bounds.used_market_median is False
    assert (bounds.min_unit_price, bounds.max_unit_price) == (700, 3000)
