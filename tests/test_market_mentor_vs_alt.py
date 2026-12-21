"""Phase 2 集市 mentor_gift vs alt_feeding 区分、软隔离锁、挂单上限、钱庄低档限购与踢馆战报提示回归测试。"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone

from core.exceptions import TradeValidationError
from gameplay.models import InventoryItem, ItemTemplate
from gameplay.services.manor.core import ensure_manor
from gameplay.services.raid.combat.messaging import _send_raid_battle_messages
from trade.models import MarketListing, MarketTransaction
from trade.services import bank_service, market_service
from trade.services.market_risk import (
    CLASSIFICATION_ALT_FEEDING,
    CLASSIFICATION_MENTOR_GIFT,
    CLASSIFICATION_MUTUAL_SUSPICIOUS,
    CLASSIFICATION_NEUTRAL,
    analyze_pair_market_risk,
)

pytestmark = pytest.mark.django_db


def _make_player(
    django_user_model, username: str, *, age_days: int = 30, prestige: int = 10_000, silver: int = 10_000_000
):
    user = django_user_model.objects.create_user(username=username, password="pass12345")
    user.date_joined = timezone.now() - timedelta(days=age_days)
    user.save(update_fields=["date_joined"])
    manor = ensure_manor(user)
    manor.prestige = prestige
    manor.prestige_silver_spent = prestige * 1000
    manor.silver = silver
    manor.silver_capacity = max(silver, 50_000_000)
    manor.save(update_fields=["prestige", "prestige_silver_spent", "silver", "silver_capacity"])
    return user, manor


def _record_tx(seller_manor, buyer_manor, tpl: ItemTemplate, *, unit_price: int, quantity: int = 1, when=None):
    ts = when or timezone.now()
    listing = MarketListing.objects.create(
        seller=seller_manor,
        buyer=buyer_manor,
        item_template=tpl,
        quantity=quantity,
        unit_price=unit_price,
        total_price=unit_price * quantity,
        duration=7200,
        listing_fee=5000,
        expires_at=ts + timedelta(hours=2),
        status=MarketListing.Status.SOLD,
    )
    tx = MarketTransaction.objects.create(
        listing=listing,
        buyer=buyer_manor,
        quantity=quantity,
        total_price=unit_price * quantity,
        tax_amount=max(1, (unit_price * quantity) // 10),
        seller_received=(unit_price * quantity) - max(1, (unit_price * quantity) // 10),
    )
    MarketTransaction.objects.filter(pk=tx.pk).update(transaction_at=ts)
    return tx


def _norm(a: int, b: int) -> tuple[int, int]:
    return (a, b) if a <= b else (b, a)


def test_mentor_gift_allowed_for_cheap_sell_and_startup_overpay_but_fair_is_neutral(django_user_model):
    mentor_u, mentor_m = _make_player(django_user_model, "mv_mentor", age_days=60, prestige=20_000)
    newbie_u, newbie_m = _make_player(django_user_model, "mv_newbie", age_days=5, prestige=2_000)
    tpl = ItemTemplate.objects.create(key="mv_sword", name="新手过渡剑", tradeable=True, price=100_000)
    now = timezone.now()
    since = now - timedelta(days=7)

    # 1) 老玩家 0.7x 低价卖过渡装备给萌新
    _record_tx(mentor_m, newbie_m, tpl, unit_price=70_000, when=now - timedelta(days=1))
    res_cheap = analyze_pair_market_risk([(mentor_u.id, newbie_u.id)], since, now=now)
    s_cheap = res_cheap[_norm(mentor_u.id, newbie_u.id)]
    assert s_cheap.classification == CLASSIFICATION_MENTOR_GIFT
    assert s_cheap.mentor_gift_trades == 1
    assert s_cheap.suspicious_feeding_trades == 0
    expected_sign = 30_000 if _norm(mentor_u.id, newbie_u.id)[0] == newbie_u.id else -30_000
    assert s_cheap.net_surplus_to_first == expected_sign

    # 2) 老玩家偶尔高价买萌新 1 件物品送启动资金（2.5x）
    _record_tx(newbie_m, mentor_m, tpl, unit_price=250_000, when=now - timedelta(hours=6))
    res_both = analyze_pair_market_risk([(mentor_u.id, newbie_u.id)], since, now=now)
    s_both = res_both[_norm(mentor_u.id, newbie_u.id)]
    assert s_both.classification == CLASSIFICATION_MENTOR_GIFT
    assert s_both.mentor_gift_trades == 2
    assert s_both.suspicious_feeding_trades == 0

    # 3) 公平市价交易（1.0x）为 neutral
    p1_u, p1_m = _make_player(django_user_model, "mv_fair_1", age_days=30, prestige=10_000)
    p2_u, p2_m = _make_player(django_user_model, "mv_fair_2", age_days=30, prestige=10_000)
    _record_tx(p1_m, p2_m, tpl, unit_price=100_000, when=now - timedelta(hours=2))
    res_fair = analyze_pair_market_risk([(p1_u.id, p2_u.id)], since, now=now)
    assert res_fair[_norm(p1_u.id, p2_u.id)].classification == CLASSIFICATION_NEUTRAL


def test_alt_feeding_detects_newbie_to_main_fan_in_and_three_hop_cycle(django_user_model):
    main_u, main_m = _make_player(django_user_model, "af_main", age_days=60, prestige=20_000)
    alt1_u, alt1_m = _make_player(django_user_model, "af_alt1", age_days=4, prestige=2_000)
    alt2_u, alt2_m = _make_player(django_user_model, "af_alt2", age_days=4, prestige=2_000)
    tpl = ItemTemplate.objects.create(key="af_junk", name="垃圾木剑", tradeable=True, price=100_000)
    now = timezone.now()
    since = now - timedelta(days=7)

    # 两个小号各买 1 次主号 3.0x 垃圾 -> 反向输血 + fan_in == 2
    _record_tx(main_m, alt1_m, tpl, unit_price=300_000, when=now - timedelta(hours=5))
    _record_tx(main_m, alt2_m, tpl, unit_price=300_000, when=now - timedelta(hours=4))
    fan_res = analyze_pair_market_risk([(main_u.id, alt1_u.id), (main_u.id, alt2_u.id)], since, now=now)
    s1 = fan_res[_norm(main_u.id, alt1_u.id)]
    assert s1.classification == CLASSIFICATION_ALT_FEEDING
    assert s1.fan_in_sender_count >= 2
    assert s1.suspicious_feeding_trades == 1

    # 3-hop 环路 A -> B -> C -> A（高价购买，价值流向反向：B买A -> A收钱, C买B -> B收钱, A买C -> C收钱）
    a_u, a_m = _make_player(django_user_model, "cyc_a", age_days=40, prestige=12_000)
    b_u, b_m = _make_player(django_user_model, "cyc_b", age_days=40, prestige=12_000)
    c_u, c_m = _make_player(django_user_model, "cyc_c", age_days=40, prestige=12_000)
    _record_tx(b_m, a_m, tpl, unit_price=250_000, when=now - timedelta(hours=3))
    _record_tx(c_m, b_m, tpl, unit_price=250_000, when=now - timedelta(hours=2))
    _record_tx(a_m, c_m, tpl, unit_price=250_000, when=now - timedelta(hours=1))
    cyc_res = analyze_pair_market_risk([(a_u.id, b_u.id)], since, now=now)
    s_cyc = cyc_res[_norm(a_u.id, b_u.id)]
    assert s_cyc.has_round_trip_or_cycle is True
    assert s_cyc.classification == CLASSIFICATION_ALT_FEEDING

    # 双向对倒 X <-> Y -> mutual_suspicious
    x_u, x_m = _make_player(django_user_model, "bi_x", age_days=40, prestige=12_000)
    y_u, y_m = _make_player(django_user_model, "bi_y", age_days=40, prestige=12_000)
    _record_tx(x_m, y_m, tpl, unit_price=250_000, when=now - timedelta(hours=2))
    _record_tx(y_m, x_m, tpl, unit_price=250_000, when=now - timedelta(hours=1))
    bi_res = analyze_pair_market_risk([(x_u.id, y_u.id)], since, now=now)
    assert bi_res[_norm(x_u.id, y_u.id)].classification == CLASSIFICATION_MUTUAL_SUSPICIOUS


def test_mentor_gift_not_flipped_by_newbie_buying_cheap_from_unrelated_players(django_user_model):
    mentor_u, mentor_m = _make_player(django_user_model, "mg_safe_mentor", age_days=60, prestige=20_000)
    newbie_u, newbie_m = _make_player(django_user_model, "mg_safe_newbie", age_days=5, prestige=2_000)
    peer1_u, peer1_m = _make_player(django_user_model, "mg_safe_peer1", age_days=10, prestige=3_000)
    peer2_u, peer2_m = _make_player(django_user_model, "mg_safe_peer2", age_days=10, prestige=3_000)
    tpl = ItemTemplate.objects.create(key="mg_safe_gear", name="普通过渡甲", tradeable=True, price=100_000)
    now = timezone.now()
    since = now - timedelta(days=7)

    # 萌新从 2 名非资深普通玩家购买 0.8x 低价货（正常砍价/捡漏），再接受 1 名老玩家 0.7x 赠予
    _record_tx(peer1_m, newbie_m, tpl, unit_price=80_000, when=now - timedelta(hours=5))
    _record_tx(peer2_m, newbie_m, tpl, unit_price=80_000, when=now - timedelta(hours=4))
    _record_tx(mentor_m, newbie_m, tpl, unit_price=70_000, when=now - timedelta(hours=2))
    res = analyze_pair_market_risk([(mentor_u.id, newbie_u.id)], since, now=now)
    s_mentor = res[_norm(mentor_u.id, newbie_u.id)]
    assert s_mentor.classification == CLASSIFICATION_MENTOR_GIFT
    assert s_mentor.mentor_gift_trades == 1
    assert s_mentor.suspicious_feeding_trades == 0
    assert s_mentor.fan_in_sender_count == 0

    # 相反地，若 2 个小号高价买老号垃圾（fan_in=2），同时老号还试图低价送小号掩护 -> 仍判 alt_feeding（失去 mentor 豁免）
    alt_a_u, alt_a_m = _make_player(django_user_model, "mg_ring_alt_a", age_days=4, prestige=1_500)
    alt_b_u, alt_b_m = _make_player(django_user_model, "mg_ring_alt_b", age_days=4, prestige=1_500)
    alt_c_u, alt_c_m = _make_player(django_user_model, "mg_ring_alt_c", age_days=4, prestige=1_500)
    hub_u, hub_m = _make_player(django_user_model, "mg_ring_hub", age_days=60, prestige=20_000)
    _record_tx(hub_m, alt_a_m, tpl, unit_price=300_000, when=now - timedelta(hours=5))
    _record_tx(hub_m, alt_b_m, tpl, unit_price=300_000, when=now - timedelta(hours=4))
    _record_tx(hub_m, alt_c_m, tpl, unit_price=70_000, when=now - timedelta(hours=2))
    ring_res = analyze_pair_market_risk(
        [(hub_u.id, alt_a_u.id), (hub_u.id, alt_c_u.id)],
        since,
        now=now,
    )
    assert ring_res[_norm(hub_u.id, alt_a_u.id)].classification == CLASSIFICATION_ALT_FEEDING
    assert ring_res[_norm(hub_u.id, alt_a_u.id)].fan_in_sender_count >= 2
    assert ring_res[_norm(hub_u.id, alt_c_u.id)].classification != CLASSIFICATION_MENTOR_GIFT

    # DB 回退画像对齐 max(prestige_silver_spent // 1000, prestige)
    spent_u, spent_m = _make_player(django_user_model, "mg_spent_senior", age_days=30, prestige=100)
    spent_m.prestige_silver_spent = 12_000_000
    spent_m.save(update_fields=["prestige_silver_spent"])
    _record_tx(spent_m, newbie_m, tpl, unit_price=70_000, when=now - timedelta(hours=1))
    fb_res = analyze_pair_market_risk([(spent_u.id, newbie_u.id)], since, now=now)
    assert fb_res[_norm(spent_u.id, newbie_u.id)].classification == CLASSIFICATION_MENTOR_GIFT


def test_senior_buying_single_085x_from_newbies_is_neutral_and_keeps_mentor_gift(django_user_model):
    senior_u, senior_m = _make_player(django_user_model, "s085_senior", age_days=60, prestige=20_000)
    s1_u, s1_m = _make_player(django_user_model, "s085_s1", age_days=5, prestige=2_000)
    s2_u, s2_m = _make_player(django_user_model, "s085_s2", age_days=5, prestige=2_000)
    mentee_u, mentee_m = _make_player(django_user_model, "s085_mentee", age_days=4, prestige=1_500)
    tpl = ItemTemplate.objects.create(key="s085_mat", name="常规折价材料", tradeable=True, price=100_000)
    now = timezone.now()
    since = now - timedelta(days=7)

    # 资深玩家正常在公开集市购买 2 名新卖家各 1 件 0.85x 货，再单向赠送 2 件 0.7x 给萌新
    _record_tx(s1_m, senior_m, tpl, unit_price=85_000, when=now - timedelta(hours=6))
    _record_tx(s2_m, senior_m, tpl, unit_price=85_000, when=now - timedelta(hours=5))
    _record_tx(senior_m, mentee_m, tpl, unit_price=70_000, when=now - timedelta(hours=3))
    _record_tx(senior_m, mentee_m, tpl, unit_price=70_000, when=now - timedelta(hours=2))

    res = analyze_pair_market_risk(
        [(senior_u.id, s1_u.id), (senior_u.id, s2_u.id), (senior_u.id, mentee_u.id)],
        since,
        now=now,
    )
    assert res[_norm(senior_u.id, s1_u.id)].classification == CLASSIFICATION_NEUTRAL
    assert res[_norm(senior_u.id, s1_u.id)].fan_in_sender_count == 0
    assert res[_norm(senior_u.id, s2_u.id)].classification == CLASSIFICATION_NEUTRAL
    assert res[_norm(senior_u.id, mentee_u.id)].classification == CLASSIFICATION_MENTOR_GIFT
    assert res[_norm(senior_u.id, mentee_u.id)].mentor_gift_trades == 2

    # 对比：若新卖家以 0.7x 极低价甩卖给资深玩家，即使 1 笔也仍判 alt_feeding
    dump_u, dump_m = _make_player(django_user_model, "s085_dump", age_days=5, prestige=2_000)
    _record_tx(dump_m, senior_m, tpl, unit_price=70_000, when=now - timedelta(hours=1))
    dump_res = analyze_pair_market_risk([(senior_u.id, dump_u.id)], since, now=now)
    assert dump_res[_norm(senior_u.id, dump_u.id)].classification == CLASSIFICATION_ALT_FEEDING


def test_active_listing_cap_soft_lock_bank_low_tier_limit_and_raid_messaging(django_user_model, monkeypatch):
    # 1) 单卖家同时在售挂单上限
    _, seller = _make_player(django_user_model, "cap_seller", age_days=10, prestige=5_000)
    _, buyer = _make_player(django_user_model, "cap_buyer", age_days=10, prestige=5_000)
    tpl = ItemTemplate.objects.create(key="cap_jade", name="挂单上限玉", tradeable=True, price=1000)
    InventoryItem.objects.create(
        manor=seller,
        template=tpl,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        quantity=10,
    )
    base_rules = market_service.load_trade_market_rules()
    patched_rules = {
        **base_rules,
        "anti_directed_trade": {
            **base_rules["anti_directed_trade"],
            "max_active_listings_per_seller": 2,
        },
    }
    monkeypatch.setattr(market_service, "load_trade_market_rules", lambda: patched_rules)
    market_service.create_listing(seller, tpl.key, 1, 1000, 7200)
    listing_high = market_service.create_listing(seller, tpl.key, 1, 2500, 7200)
    with pytest.raises(TradeValidationError, match="同时在售挂单数量已达上限"):
        market_service.create_listing(seller, tpl.key, 1, 1000, 7200)

    # 2) MARKET_BAND_LOCK 软隔离：高偏离挂单拦截，公平市价挂单放行
    MarketListing.objects.filter(status=MarketListing.Status.ACTIVE).update(
        visible_at=timezone.now() - timedelta(seconds=1)
    )
    monkeypatch.setattr(
        "accounts.anti_alt.restrictions.has_active_soft_restriction",
        lambda u1, u2, restriction_type="", now=None: restriction_type == "MARKET_BAND_LOCK"
        and {u1, u2} == {seller.user_id, buyer.user_id},
    )
    with pytest.raises(TradeValidationError, match="该挂单价格异常，暂无法成交，请选择其他挂单或稍后再试"):
        market_service.purchase_listing(buyer, listing_high.id)
    fair_listing = MarketListing.objects.filter(seller=seller, unit_price=1000).first()
    assert fair_listing is not None
    tx_fair = market_service.purchase_listing(buyer, fair_listing.id)
    assert tx_fair.quantity == 1

    # 3) 钱庄低档保护：新号低声望每日限 2 根金条，老玩家不受限制
    gold_tpl, _ = ItemTemplate.objects.get_or_create(
        key="gold_bar",
        defaults={"name": "金条", "effect_type": ItemTemplate.EffectType.TOOL, "tradeable": True, "price": 1000},
    )
    assert gold_tpl.pk
    _, rookie = _make_player(django_user_model, "bank_rookie", age_days=1, prestige=500, silver=50_000_000)
    _, vet = _make_player(django_user_model, "bank_vet", age_days=20, prestige=5_000, silver=50_000_000)
    monkeypatch.setattr(bank_service, "calculate_supply_factor", lambda fail_closed=True: 1.0)
    bank_service.exchange_gold_bar(rookie, 2)
    with pytest.raises(TradeValidationError, match="当前每日限额 2 根，今日已兑换 2 根"):
        bank_service.exchange_gold_bar(rookie, 1)
    vet_res = bank_service.exchange_gold_bar(vet, 3)
    assert vet_res["quantity"] == 3

    # 4) 踢馆战报提示：补齐 shared_guild_cooldown / same_origin_cooldown / repeat_loot_* 且守方战报同样透出
    run = SimpleNamespace(
        attacker=seller,
        defender=buyer,
        is_attacker_victory=True,
        battle_report=None,
        loot_resources={},
        loot_items={},
        attacker_prestige_change=0,
        defender_prestige_change=0,
        battle_rewards={
            "anti_farm": {
                "prestige_block_reason": "repeat_loot_cooldown",
                "capture_block_reason": "shared_guild_cooldown",
                "allow_loot": False,
            }
        },
    )
    _send_raid_battle_messages(run)
    att_mail = seller.messages.order_by("-id").first()
    def_mail = buyer.messages.order_by("-id").first()
    assert (
        att_mail is not None
        and "战败免掠冷却中" in att_mail.body
        and "双方当前同处一帮或近7日内曾同帮" in att_mail.body
    )
    assert def_mail is not None and "双方当前同处一帮或近7日内曾同帮" in def_mail.body

    # 5) repeat_loot_cooldown 同时出现在 prestige_block_reason 和 capture_block_reason 时只提示一次（去重）
    dup_run = SimpleNamespace(
        attacker=seller,
        defender=buyer,
        is_attacker_victory=True,
        battle_report=None,
        loot_resources={},
        loot_items={},
        attacker_prestige_change=0,
        defender_prestige_change=0,
        battle_rewards={
            "anti_farm": {
                "prestige_block_reason": "repeat_loot_cooldown",
                "capture_block_reason": "repeat_loot_cooldown",
                "allow_loot": False,
            }
        },
    )
    _send_raid_battle_messages(dup_run)
    dedup_mail = seller.messages.order_by("-id").first()
    assert dedup_mail is not None and dedup_mail.body.count("战败免掠冷却中") == 1


def test_multi_mentor_fan_in_excess_gift_and_071x_dump_are_detected(django_user_model):
    tpl = ItemTemplate.objects.create(key="mm_high_tpl", name="高值古玉", tradeable=True, price=3_000_000)
    now = timezone.now()
    since = now - timedelta(days=7)

    # 1) 2 名资深号各向低声望号单笔输血 > 5M（超单对 mentor 限额）-> 计入 fan_in 并判 alt_feeding
    mule_u, mule_m = _make_player(django_user_model, "mm_mule", age_days=5, prestige=1_000)
    whale1_u, whale1_m = _make_player(django_user_model, "mm_whale1", age_days=60, prestige=20_000)
    whale2_u, whale2_m = _make_player(django_user_model, "mm_whale2", age_days=60, prestige=20_000)
    _record_tx(mule_m, whale1_m, tpl, unit_price=9_000_000, when=now - timedelta(hours=3))
    _record_tx(mule_m, whale2_m, tpl, unit_price=9_000_000, when=now - timedelta(hours=2))
    whale_res = analyze_pair_market_risk([(whale1_u.id, mule_u.id), (whale2_u.id, mule_u.id)], since, now=now)
    assert whale_res[_norm(whale1_u.id, mule_u.id)].classification == CLASSIFICATION_ALT_FEEDING
    assert whale_res[_norm(whale1_u.id, mule_u.id)].fan_in_sender_count >= 2

    # 2) 3 名资深号各单向赠予 1 笔 <= 5M 给同一萌新 -> 超过 mentor_max_distinct_senders(2)，取消豁免并判 alt_feeding
    target_u, target_m = _make_player(django_user_model, "mm_target", age_days=5, prestige=1_000)
    seniors = [_make_player(django_user_model, f"mm_sr_{i}", age_days=60, prestige=20_000) for i in range(3)]
    for idx, (_su, sm) in enumerate(seniors):
        _record_tx(sm, target_m, tpl, unit_price=2_100_000, when=now - timedelta(hours=idx + 1))
    sr_res = analyze_pair_market_risk([(su.id, target_u.id) for su, _ in seniors], since, now=now)
    assert all(sr_res[_norm(su.id, target_u.id)].classification == CLASSIFICATION_ALT_FEEDING for su, _ in seniors)

    # 3) 多小号各以 0.71x 高值甩卖 1 笔给同一资深主号（累计溢价远超阈值）-> 触发 fan_in 并判 alt_feeding
    main_u, main_m = _make_player(django_user_model, "mm_071_main", age_days=60, prestige=20_000)
    alt_a_u, alt_a_m = _make_player(django_user_model, "mm_071_a", age_days=5, prestige=1_500)
    alt_b_u, alt_b_m = _make_player(django_user_model, "mm_071_b", age_days=5, prestige=1_500)
    _record_tx(alt_a_m, main_m, tpl, unit_price=2_130_000, when=now - timedelta(hours=2))
    _record_tx(alt_b_m, main_m, tpl, unit_price=2_130_000, when=now - timedelta(hours=1))
    dump_res = analyze_pair_market_risk([(main_u.id, alt_a_u.id), (main_u.id, alt_b_u.id)], since, now=now)
    assert dump_res[_norm(main_u.id, alt_a_u.id)].classification == CLASSIFICATION_ALT_FEEDING
    assert dump_res[_norm(main_u.id, alt_a_u.id)].fan_in_sender_count >= 2


def test_bank_info_exposes_low_tier_limit_and_profile_rejects_bool_inf(django_user_model):
    _, rookie = _make_player(django_user_model, "bi_rookie", age_days=1, prestige=500, silver=50_000_000)
    info = bank_service.get_bank_info(rookie)
    assert info["low_tier_limit"]["is_restricted"] is True
    assert info["low_tier_limit"]["daily_limit"] == 2
    assert info["low_tier_limit"]["remaining_limit"] == 2

    # bool / inf 伪造画像不得绕过老玩家资格
    tpl = ItemTemplate.objects.create(key="bi_inf_tpl", name="异常画像剑", tradeable=True, price=100_000)
    u1, m1 = _make_player(django_user_model, "bi_u1", age_days=2, prestige=1_000)
    u2, m2 = _make_player(django_user_model, "bi_u2", age_days=2, prestige=1_000)
    now = timezone.now()
    _record_tx(m1, m2, tpl, unit_price=70_000, when=now - timedelta(hours=1))
    res = analyze_pair_market_risk(
        [(u1.id, u2.id)],
        now - timedelta(days=7),
        user_profiles={
            u1.id: {"prestige": 10_000, "account_age_days": float("inf")},
            u2.id: {"prestige": True, "account_age_days": True},
        },
        now=now,
    )
    assert res[_norm(u1.id, u2.id)].classification != CLASSIFICATION_MENTOR_GIFT


def test_combined_low_ratio_fan_in_equal_tier_dumps_and_balanced_truncation(django_user_model, monkeypatch):
    import trade.services.market_risk as market_risk_mod

    tpl = ItemTemplate.objects.create(key="cr_high_tpl", name="汇总甩卖玉", tradeable=True, price=10_000_000)
    now = timezone.now()
    since = now - timedelta(days=7)

    # 1) 1 小号 0.71x 低价甩卖 + 1 同阶号 1.6x 高价接盘 -> 跨类型合并 fan_in == 2
    hub_a_u, hub_a_m = _make_player(django_user_model, "cr_hub_a", age_days=60, prestige=20_000)
    jr_u, jr_m = _make_player(django_user_model, "cr_jr", age_days=5, prestige=1_500)
    eq_high_u, eq_high_m = _make_player(django_user_model, "cr_eq_high", age_days=60, prestige=20_000)
    _record_tx(jr_m, hub_a_m, tpl, unit_price=7_100_000, when=now - timedelta(hours=3))
    _record_tx(hub_a_m, eq_high_m, tpl, unit_price=16_000_000, when=now - timedelta(hours=2))
    mixed_res = analyze_pair_market_risk([(hub_a_u.id, jr_u.id), (hub_a_u.id, eq_high_u.id)], since, now=now)
    assert mixed_res[_norm(hub_a_u.id, jr_u.id)].classification == CLASSIFICATION_ALT_FEEDING
    assert mixed_res[_norm(hub_a_u.id, jr_u.id)].fan_in_sender_count >= 2
    assert mixed_res[_norm(hub_a_u.id, eq_high_u.id)].classification == CLASSIFICATION_ALT_FEEDING

    # 2) 2 同阶高声望账号各以 0.71x 甩卖高值物品给同一收货号 -> 累计溢价超阈值触发 fan_in == 2
    hub_b_u, hub_b_m = _make_player(django_user_model, "cr_hub_b", age_days=60, prestige=20_000)
    eq1_u, eq1_m = _make_player(django_user_model, "cr_eq1", age_days=60, prestige=20_000)
    eq2_u, eq2_m = _make_player(django_user_model, "cr_eq2", age_days=60, prestige=20_000)
    _record_tx(eq1_m, hub_b_m, tpl, unit_price=7_100_000, when=now - timedelta(hours=3))
    _record_tx(eq2_m, hub_b_m, tpl, unit_price=7_100_000, when=now - timedelta(hours=2))
    eq_res = analyze_pair_market_risk([(hub_b_u.id, eq1_u.id), (hub_b_u.id, eq2_u.id)], since, now=now)
    assert eq_res[_norm(hub_b_u.id, eq1_u.id)].classification == CLASSIFICATION_ALT_FEEDING
    assert eq_res[_norm(hub_b_u.id, eq1_u.id)].fan_in_sender_count >= 2

    # 3) _MAX_RISK_TX_ROWS 公平分桶：卖家侧溢出不得饿死买家侧，且受影响 pair 标记 truncated=True
    tr_u, tr_m = _make_player(django_user_model, "cr_trunc_main", age_days=60, prestige=20_000)
    tp_u, tp_m = _make_player(django_user_model, "cr_trunc_peer", age_days=60, prestige=20_000)
    other_u, other_m = _make_player(django_user_model, "cr_trunc_other", age_days=60, prestige=20_000)
    small_tpl = ItemTemplate.objects.create(key="cr_small_tpl", name="截断小件", tradeable=True, price=100_000)
    for idx in range(3):
        _record_tx(tr_m, other_m, small_tpl, unit_price=100_000, when=now - timedelta(minutes=10 + idx))
    _record_tx(tp_m, tr_m, small_tpl, unit_price=100_000, when=now - timedelta(minutes=50))
    monkeypatch.setattr(market_risk_mod, "_MAX_RISK_TX_ROWS", 4)
    trunc_res = analyze_pair_market_risk([(tr_u.id, tp_u.id)], since, now=now)
    summary = trunc_res[_norm(tr_u.id, tp_u.id)]
    assert summary.truncated is True
    # 卖家侧被最新的 3 笔 tr->other 截断为 2 笔，但买家侧仍独立取回较早的 tp->tr 交易
    assert summary.total_trades == 1


def test_combined_surplus_catches_290k_plus_600k_without_flagging_tiny_5k_bargain(django_user_model):
    now = timezone.now()
    since = now - timedelta(days=7)
    tpl_1m = ItemTemplate.objects.create(key="b08_tpl_1m", name="百万宝玉", tradeable=True, price=1_000_000)
    tpl_5k = ItemTemplate.objects.create(key="b08_tpl_5k", name="五千材料", tradeable=True, price=5_000)

    # 1) B08 场景：junior 0.71x (290k) + equal 1.6x (600k) = 890k >= 500k 且 low 腿 >= 100k -> 双方均判 alt_feeding
    main_u, main_m = _make_player(django_user_model, "b08_pos_main", age_days=60, prestige=20_000)
    jr_u, jr_m = _make_player(django_user_model, "b08_pos_jr", age_days=5, prestige=2_000)
    eq_u, eq_m = _make_player(django_user_model, "b08_pos_eq", age_days=30, prestige=15_000)
    _record_tx(jr_m, main_m, tpl_1m, unit_price=710_000, when=now - timedelta(hours=3))
    _record_tx(main_m, eq_m, tpl_1m, unit_price=1_600_000, when=now - timedelta(hours=2))
    pos_res = analyze_pair_market_risk([(main_u.id, jr_u.id), (main_u.id, eq_u.id)], since, now=now)
    assert pos_res[_norm(main_u.id, jr_u.id)].classification == CLASSIFICATION_ALT_FEEDING
    assert pos_res[_norm(main_u.id, eq_u.id)].classification == CLASSIFICATION_ALT_FEEDING
    assert pos_res[_norm(main_u.id, jr_u.id)].fan_in_sender_count >= 2

    # 2) 负向回归：unrelated 5k 0.71x 捡漏 (1.45k 溢价 < 100k) 不得被另一笔 600k 高风险边连坐为 alt_feeding
    neg_main_u, neg_main_m = _make_player(django_user_model, "b08_neg_main", age_days=60, prestige=20_000)
    bargain_u, bargain_m = _make_player(django_user_model, "b08_neg_bargain", age_days=5, prestige=2_000)
    severe_u, severe_m = _make_player(django_user_model, "b08_neg_severe", age_days=30, prestige=15_000)
    _record_tx(bargain_m, neg_main_m, tpl_5k, unit_price=3_550, when=now - timedelta(hours=3))
    _record_tx(neg_main_m, severe_m, tpl_1m, unit_price=1_600_000, when=now - timedelta(hours=2))
    neg_res = analyze_pair_market_risk([(neg_main_u.id, bargain_u.id), (neg_main_u.id, severe_u.id)], since, now=now)
    assert neg_res[_norm(neg_main_u.id, bargain_u.id)].classification == CLASSIFICATION_NEUTRAL
    assert neg_res[_norm(neg_main_u.id, severe_u.id)].classification == CLASSIFICATION_NEUTRAL
    assert neg_res[_norm(neg_main_u.id, bargain_u.id)].fan_in_sender_count == 1


@pytest.mark.django_db
def test_fan_in_edge_floor_and_staff_exempt_exclusion(django_user_model):
    now = timezone.now()
    since = now - timedelta(days=7)
    tpl_100k = ItemTemplate.objects.create(key="fan_floor_100k", name="十万材料", tradeable=True, price=100_000)
    tpl_1m = ItemTemplate.objects.create(key="fan_floor_1m", name="百万宝玉", tradeable=True, price=1_000_000)

    recv_u, recv_m = _make_player(django_user_model, "ff_recv", age_days=60, prestige=20_000)
    alt1_u, alt1_m = _make_player(django_user_model, "ff_alt1", age_days=30, prestige=15_000)
    alt2_u, alt2_m = _make_player(django_user_model, "ff_alt2", age_days=30, prestige=15_000)
    passer_u, passer_m = _make_player(django_user_model, "ff_passer", age_days=30, prestige=15_000)
    staff_u, staff_m = _make_player(django_user_model, "ff_staff", age_days=90, prestige=50_000)
    staff_u.is_staff = True
    staff_u.save(update_fields=["is_staff"])

    # Two severe 1M 1.6x edges establish fan_in == 2 on recv_u.
    _record_tx(recv_m, alt1_m, tpl_1m, unit_price=1_600_000, when=now - timedelta(hours=5))
    _record_tx(recv_m, alt2_m, tpl_1m, unit_price=1_600_000, when=now - timedelta(hours=4))
    # Passer sends a single 100k item at 1.6x (60k surplus < 250k floor) -> must stay neutral.
    _record_tx(recv_m, passer_m, tpl_100k, unit_price=160_000, when=now - timedelta(hours=3))
    # Staff sends a 1M item at 1.6x -> must stay neutral and NOT count toward fan_in.
    _record_tx(recv_m, staff_m, tpl_1m, unit_price=1_600_000, when=now - timedelta(hours=2))

    res = analyze_pair_market_risk(
        [(recv_u.id, alt1_u.id), (recv_u.id, alt2_u.id), (recv_u.id, passer_u.id), (recv_u.id, staff_u.id)],
        since,
        now=now,
    )
    assert res[_norm(recv_u.id, alt1_u.id)].classification == CLASSIFICATION_ALT_FEEDING
    # alt1 + alt2 + passer == 3 (staff_u is excluded from fan_in; otherwise it would be 4).
    assert res[_norm(recv_u.id, alt1_u.id)].fan_in_sender_count == 3
    assert res[_norm(recv_u.id, passer_u.id)].classification == CLASSIFICATION_NEUTRAL
    assert res[_norm(recv_u.id, staff_u.id)].classification == CLASSIFICATION_NEUTRAL
    assert res[_norm(recv_u.id, staff_u.id)].fan_in_sender_count == 0
