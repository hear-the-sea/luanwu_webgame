"""渲染交易页面的窄屏边界数据，不访问数据库。"""

import contextlib
import io
import runpy
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as Obj

with contextlib.redirect_stdout(io.StringIO()):
    fixture = runpy.run_path(str(Path(__file__).with_name("render_market_buy_page.py")))

from django.template.loader import render_to_string  # noqa: E402

context = fixture["context"]
item = fixture["items"][1]
item.key = "long-item"
listing = fixture["listings"][0]
listing.item_template = item
listing.status = "active"
listing.get_status_display = "在售中"
listing.listed_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
view = sys.argv[1]
if view == "shop":
    shop_item = Obj(
        key="long-shop-item",
        name=item.name,
        description="商店道具说明",
        price=200,
        stock_display="无限",
        available=True,
        image_url="",
        category="道具",
        rarity="orange",
        effect_payload={},
        troop_stat_bonus_summary="",
    )
    sell_row = Obj(
        inventory_item=Obj(template=item, quantity=99),
        quantity=99,
        sell_price=100,
        binding_mode="unbound",
        is_bound=False,
    )
    context.update(
        current_tab="shop",
        shop_view="buy",
        shop_items=[shop_item],
        inventory=[sell_row],
        shop_buy_page_obj=fixture["page"],
        shop_sell_page_obj=fixture["page"],
        shop_filter_query="category=all",
    )
elif view in ("sell", "my_listings"):
    context.update(
        market_view=view,
        tradeable_items=[Obj(template=item, quantity=999999)],
        my_listings=[listing],
        selected_status="all",
        market_duration_options=[Obj(value=24, label="一天", fee=5000)],
    )
else:
    info = Obj(winner_count=10, cutoff_price=1000, bidder_count=4, my_bid_amount=1200, is_safe=True)
    round_obj = Obj(round_number=1)
    headline_slot = Obj(
        id=1,
        round=round_obj,
        item_template=item,
        display_item_name=f"{item.name} ×4",
        bundle_quantity=4,
        tier="headline",
        slot_label="压轴神匣",
        last_sold_price=880,
        is_hot=True,
        bid_info=info,
        starting_price=100,
        min_increment=10,
    )
    regular_slot = Obj(
        id=2,
        round=round_obj,
        item_template=item,
        display_item_name=f"{item.name} ×2",
        bundle_quantity=2,
        tier="standard",
        slot_label="帮会珍材",
        last_sold_price=None,
        is_hot=False,
        bid_info=info,
        starting_price=10,
        min_increment=1,
    )
    bid = Obj(
        slot=headline_slot, amount=1200, status="active", get_status_display="竞拍中", created_at=listing.listed_at
    )
    history_rounds = [
        Obj(
            round_number=1,
            theme_name="上古珍宝夜",
            settled_at=listing.listed_at,
            sold_count=1,
            total_slots=1,
            total_gold_bars=1000,
            slots=[
                Obj(
                    item_template=item,
                    display_name=f"{item.name} ×4",
                    slot_label="压轴神匣",
                    winner_count_actual=1,
                    winner_quota=1,
                    settlement_price=1000,
                    bid_count=5,
                    is_sold=True,
                    status_display="已售出",
                )
            ],
        )
    ]
    context.update(
        current_tab="auction",
        auction_can_enter=True,
        auction_view=view,
        auction_stats=Obj(
            current_round=2,
            theme_name="上古珍宝夜",
            theme_subtitle="压轴神匣现世，明牌神兵与红宝石整包同步开拍",
            end_at=listing.listed_at,
            cycle_days=2,
            close_time_label="21:00",
            time_remaining=1000,
            available_gold_bars=1000,
            my_frozen_gold_bars=0,
        ),
        auction_slots=[headline_slot, regular_slot],
        headline_slots=[headline_slot],
        regular_slots=[regular_slot],
        show_auction_filters=False,
        my_leading_slots=[headline_slot],
        my_bids=[bid],
        auction_history_rounds=history_rounds,
    )

print(render_to_string("trade/trade.html", context))
