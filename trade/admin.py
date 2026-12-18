from django import forms
from django.contrib import admin
from django.db.models import Count, Q

from core.admin_i18n import apply_common_field_labels
from trade.models import (
    AuctionBid,
    AuctionDelivery,
    AuctionRound,
    AuctionSlot,
    FrozenGoldBar,
    GoldBarExchangeLog,
    MarketListing,
    MarketTransaction,
    ShopDailyPurchase,
    ShopPurchaseLog,
    ShopSellLog,
    ShopStock,
)

apply_common_field_labels(
    ShopStock,
    ShopDailyPurchase,
    ShopPurchaseLog,
    ShopSellLog,
    GoldBarExchangeLog,
    MarketListing,
    MarketTransaction,
    AuctionRound,
    AuctionSlot,
    AuctionBid,
    FrozenGoldBar,
    AuctionDelivery,
)


@admin.register(ShopStock)
class ShopStockAdmin(admin.ModelAdmin):
    list_display = ("item_key", "current_stock", "last_refresh")
    search_fields = ("item_key",)


@admin.register(ShopDailyPurchase)
class ShopDailyPurchaseAdmin(admin.ModelAdmin):
    list_display = ("manor", "item_key", "purchase_date", "purchased_quantity", "updated_at")
    list_filter = ("purchase_date",)
    list_select_related = ("manor__user",)
    raw_id_fields = ("manor",)
    search_fields = ("manor__user__username", "item_key")
    date_hierarchy = "purchase_date"
    show_full_result_count = False


@admin.register(ShopPurchaseLog)
class ShopPurchaseLogAdmin(admin.ModelAdmin):
    list_display = (
        "manor",
        "item_key",
        "quantity",
        "unit_price",
        "total_cost",
        "created_at",
    )
    list_filter = ("created_at",)
    list_select_related = ("manor__user",)
    raw_id_fields = ("manor",)
    search_fields = ("manor__user__username", "item_key")
    date_hierarchy = "created_at"
    show_full_result_count = False


@admin.register(ShopSellLog)
class ShopSellLogAdmin(admin.ModelAdmin):
    list_display = (
        "manor",
        "item_key",
        "quantity",
        "unit_price",
        "total_income",
        "created_at",
    )
    list_filter = ("created_at",)
    list_select_related = ("manor__user",)
    raw_id_fields = ("manor",)
    search_fields = ("manor__user__username", "item_key")
    date_hierarchy = "created_at"
    show_full_result_count = False


@admin.register(GoldBarExchangeLog)
class GoldBarExchangeLogAdmin(admin.ModelAdmin):
    list_display = (
        "manor",
        "quantity",
        "silver_cost",
        "exchange_date",
        "created_at",
    )
    list_filter = ("exchange_date",)
    list_select_related = ("manor__user",)
    raw_id_fields = ("manor",)
    search_fields = ("manor__user__username",)
    date_hierarchy = "exchange_date"
    show_full_result_count = False


@admin.register(MarketListing)
class MarketListingAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "seller",
        "item_template",
        "quantity",
        "unit_price",
        "total_price",
        "status",
        "listed_at",
        "expires_at",
    )
    list_filter = ("status", "listed_at", "duration")
    list_select_related = ("seller__user", "item_template")
    search_fields = (
        "seller__user__username",
        "item_template__name",
        "item_template__key",
    )
    date_hierarchy = "listed_at"
    readonly_fields = ("listed_at", "sold_at")
    raw_id_fields = ("seller", "buyer", "item_template")
    show_full_result_count = False


@admin.register(MarketTransaction)
class MarketTransactionAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "get_seller",
        "buyer",
        "get_item_name",
        "total_price",
        "tax_amount",
        "seller_received",
        "transaction_at",
        "buyer_mail_sent",
        "seller_mail_sent",
    )
    list_filter = ("transaction_at", "buyer_mail_sent", "seller_mail_sent")
    list_select_related = ("buyer__user", "listing__seller__user", "listing__item_template")
    search_fields = (
        "buyer__user__username",
        "listing__seller__user__username",
        "listing__item_template__name",
    )
    date_hierarchy = "transaction_at"
    readonly_fields = ("transaction_at",)
    raw_id_fields = ("listing", "buyer")
    show_full_result_count = False

    @admin.display(description="卖家")
    def get_seller(self, obj):
        return obj.listing.seller.user.username

    @admin.display(description="物品")
    def get_item_name(self, obj):
        return f"{obj.listing.item_template.name} x{obj.quantity}"


# ============ 拍卖行管理 ============


class AuctionSlotInline(admin.TabularInline):
    model = AuctionSlot
    extra = 0
    readonly_fields = (
        "item_template",
        "bundle_quantity",
        "quantity",
        "tier",
        "starting_price",
        "current_price",
        "settlement_price",
        "winner_count_actual",
        "bid_count",
        "highest_bidder",
        "status",
    )
    can_delete = False


class AuctionRoundAdminForm(forms.ModelForm):
    class Meta:
        model = AuctionRound
        fields = "__all__"

    def clean_status(self):
        status = self.cleaned_data["status"]
        if status in {AuctionRound.Status.ACTIVE, AuctionRound.Status.SETTLING}:
            existing = AuctionRound.objects.filter(status=status).exclude(pk=self.instance.pk)
            if existing.exists():
                raise forms.ValidationError("已存在相同状态的拍卖轮次，请先处理现有轮次。")
        return status


@admin.register(AuctionRound)
class AuctionRoundAdmin(admin.ModelAdmin):
    form = AuctionRoundAdminForm
    list_display = (
        "round_number",
        "theme_name",
        "status",
        "start_at",
        "end_at",
        "settled_at",
        "get_slot_count",
        "get_sold_count",
    )
    list_filter = ("status",)
    search_fields = ("round_number",)
    date_hierarchy = "start_at"
    readonly_fields = ("start_at", "settled_at")
    inlines = [AuctionSlotInline]

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        if obj is None:
            return tuple(field for field in fields if field != "start_at")
        return fields

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .annotate(
                _slot_count=Count("slots", distinct=True),
                _sold_count=Count("slots", filter=Q(slots__status=AuctionSlot.Status.SOLD), distinct=True),
            )
        )

    @admin.display(description="拍卖位数")
    def get_slot_count(self, obj):
        return obj._slot_count

    @admin.display(description="售出数")
    def get_sold_count(self, obj):
        return obj._sold_count


@admin.register(AuctionSlot)
class AuctionSlotAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "round",
        "item_template",
        "bundle_quantity",
        "quantity",
        "tier",
        "starting_price",
        "current_price",
        "settlement_price",
        "winner_count_actual",
        "bid_count",
        "highest_bidder",
        "status",
    )
    list_filter = ("status", "round__round_number")
    list_select_related = ("round", "item_template", "highest_bidder__user")
    search_fields = (
        "item_template__name",
        "item_template__key",
        "highest_bidder__user__username",
    )
    raw_id_fields = ("round", "item_template", "highest_bidder")


class FrozenGoldBarInline(admin.TabularInline):
    model = FrozenGoldBar
    extra = 0
    readonly_fields = ("manor", "amount", "reason", "frozen_at", "unfrozen_at", "is_frozen")
    can_delete = False


@admin.register(AuctionBid)
class AuctionBidAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "slot",
        "manor",
        "amount",
        "status",
        "frozen_gold_bars",
        "created_at",
        "refunded_at",
    )
    list_filter = ("status", "created_at")
    list_select_related = ("slot__item_template", "manor__user")
    search_fields = (
        "manor__user__username",
        "slot__item_template__name",
    )
    date_hierarchy = "created_at"
    readonly_fields = ("created_at", "refunded_at")
    raw_id_fields = ("slot", "manor")
    inlines = [FrozenGoldBarInline]
    show_full_result_count = False


@admin.register(FrozenGoldBar)
class FrozenGoldBarAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "manor",
        "amount",
        "reason",
        "is_frozen",
        "frozen_at",
        "unfrozen_at",
    )
    list_filter = ("is_frozen", "reason", "frozen_at")
    list_select_related = ("manor__user",)
    search_fields = ("manor__user__username",)
    date_hierarchy = "frozen_at"
    readonly_fields = ("frozen_at", "unfrozen_at")
    raw_id_fields = ("manor", "auction_bid")
    show_full_result_count = False


@admin.register(AuctionDelivery)
class AuctionDeliveryAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "slot",
        "bid",
        "manor",
        "item_template",
        "quantity",
        "settlement_price",
        "status",
        "delivery_method",
        "attempts",
        "created_at",
        "delivered_at",
    )
    list_filter = ("status", "delivery_method", "created_at")
    list_select_related = ("slot", "bid", "manor__user", "item_template")
    search_fields = ("manor__user__username", "item_template__name", "item_template__key")
    readonly_fields = ("created_at", "updated_at", "delivered_at")
    raw_id_fields = ("slot", "bid", "manor", "item_template", "message")
    show_full_result_count = False
