from datetime import timedelta

import pytest
from django.utils import timezone

from core.config import TRADE
from gameplay.models import InventoryItem, ItemTemplate
from trade.services import market_service


@pytest.fixture(autouse=True)
def disable_market_visibility_delay(monkeypatch):
    """现有集市基础流程用例默认跳过随机延迟公开，专项防小号测试单独覆盖延迟期行为。"""
    monkeypatch.setattr(market_service, "roll_listing_visibility_delay_seconds", lambda: 0)


@pytest.fixture
def tradeable_item_template(db):
    template, _ = ItemTemplate.objects.get_or_create(
        key="test_tradeable_item",
        defaults={
            "name": "测试可交易物品",
            "effect_type": "none",
            "tradeable": True,
            "price": 1000,
        },
    )
    return template


@pytest.fixture
def untradeable_item_template(db):
    template, _ = ItemTemplate.objects.get_or_create(
        key="test_untradeable_item",
        defaults={
            "name": "测试不可交易物品",
            "effect_type": "none",
            "tradeable": False,
            "price": 500,
        },
    )
    return template


@pytest.fixture
def seller_manor(django_user_model, tradeable_item_template):
    user = django_user_model.objects.create_user(username="seller", password="pass12345")
    user.date_joined = timezone.now() - timedelta(days=TRADE.TRADE_MIN_ACCOUNT_AGE_DAYS + 1)
    user.save(update_fields=["date_joined"])
    from gameplay.services.manor.core import ensure_manor

    manor = ensure_manor(user)
    manor.silver = 100000
    manor.silver_capacity = 200000
    manor.prestige = TRADE.MARKET_MIN_PRESTIGE
    manor.prestige_silver_spent = TRADE.MARKET_MIN_PRESTIGE * 1000
    manor.save()
    InventoryItem.objects.create(
        manor=manor,
        template=tradeable_item_template,
        quantity=100,
        storage_location="warehouse",
    )
    return manor


@pytest.fixture
def buyer_manor(django_user_model):
    user = django_user_model.objects.create_user(username="buyer", password="pass12345")
    user.date_joined = timezone.now() - timedelta(days=TRADE.TRADE_MIN_ACCOUNT_AGE_DAYS + 1)
    user.save(update_fields=["date_joined"])
    from gameplay.services.manor.core import ensure_manor

    manor = ensure_manor(user)
    manor.silver = 500000
    manor.silver_capacity = 1000000
    manor.prestige = TRADE.MARKET_MIN_PRESTIGE
    manor.prestige_silver_spent = TRADE.MARKET_MIN_PRESTIGE * 1000
    manor.save()
    return manor
