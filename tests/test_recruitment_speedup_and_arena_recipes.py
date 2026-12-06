from __future__ import annotations

from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from core.exceptions import ItemNotUsableError, RecruitmentError
from gameplay.models import InventoryItem, ItemTemplate
from gameplay.services.arena.exchange_helpers import exchange_arena_reward
from gameplay.services.arena.rewards import get_arena_reward_definition
from gameplay.services.inventory.use import use_inventory_item
from gameplay.services.manor.core import get_manor
from guests.models import GuestRarity, GuestRecruitment, GuestTemplate, RecruitmentCandidate, RecruitmentPool
from guests.services.recruitment import (
    RECRUITMENT_SPEEDUP_CARD_KEY,
    start_guest_recruitment,
    use_recruitment_speedup_card,
)


def _create_speedup_card_item(manor, *, quantity: int = 1) -> InventoryItem:
    template, _ = ItemTemplate.objects.get_or_create(
        key=RECRUITMENT_SPEEDUP_CARD_KEY,
        defaults={
            "name": "招募加速卡",
            "description": "八百里加急招贤令，使用后可立即完成当前正在进行的门客招募。",
            "effect_type": ItemTemplate.EffectType.TOOL,
            "rarity": "blue",
            "tradeable": True,
            "price": 2000,
            "storage_space": 25,
            "is_usable": False,
            "effect_payload": {},
            "image": "recruitment_speedup_card.png",
        },
    )
    item, _ = InventoryItem.objects.get_or_create(
        manor=manor,
        template=template,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        defaults={"quantity": quantity, "bound_quantity": 0},
    )
    if item.quantity != quantity:
        item.quantity = quantity
        item.save(update_fields=["quantity"])
    return item


def _create_pool_and_template() -> RecruitmentPool:
    GuestTemplate.objects.get_or_create(
        key="speedup_test_guest",
        defaults={
            "name": "测试贤才",
            "archetype": "military",
            "rarity": GuestRarity.BLACK,
            "base_attack": 12,
            "base_intellect": 8,
            "base_defense": 10,
            "base_agility": 9,
            "base_luck": 5,
            "base_hp": 1200,
        },
    )
    pool, _ = RecruitmentPool.objects.get_or_create(
        key="cunmu",
        defaults={
            "name": "村募",
            "tier": "village",
            "cost": {"silver": 500},
            "draw_count": 3,
            "duration_seconds": 3600,
        },
    )
    return pool


@pytest.mark.django_db
def test_recruitment_speedup_card_cannot_be_used_directly_from_warehouse(django_user_model):
    user = django_user_model.objects.create_user(username="speedup_inv_user", password="password123")
    manor = get_manor(user)
    manor.silver = 50000
    manor.action_points = 500
    manor.save(update_fields=["silver", "action_points"])

    pool = _create_pool_and_template()
    recruitment = start_guest_recruitment(manor, pool)
    assert recruitment.status == GuestRecruitment.Status.PENDING

    card = _create_speedup_card_item(manor, quantity=2)
    with pytest.raises(ItemNotUsableError):
        use_inventory_item(card, manor=manor)

    recruitment.refresh_from_db()
    card.refresh_from_db()
    assert recruitment.status == GuestRecruitment.Status.PENDING
    assert card.quantity == 2


@pytest.mark.django_db
def test_recruitment_speedup_card_rejects_without_active_recruitment(django_user_model):
    user = django_user_model.objects.create_user(username="speedup_idle_user", password="password123")
    manor = get_manor(user)
    card = _create_speedup_card_item(manor, quantity=1)

    with pytest.raises(RecruitmentError, match="当前没有正在进行的门客招募"):
        use_recruitment_speedup_card(manor)

    card.refresh_from_db()
    assert card.quantity == 1


@pytest.mark.django_db
def test_recruitment_speedup_card_view_completes_recruitment(client, django_user_model):
    user = django_user_model.objects.create_user(username="speedup_view_user", password="password123")
    manor = get_manor(user)
    manor.silver = 50000
    manor.action_points = 500
    manor.save(update_fields=["silver", "action_points"])

    pool = _create_pool_and_template()
    recruitment = start_guest_recruitment(manor, pool)
    recruitment.complete_at = timezone.now() + timedelta(hours=2)
    recruitment.save(update_fields=["complete_at"])
    _create_speedup_card_item(manor, quantity=1)

    client.force_login(user)
    hall_resp = client.get(reverse("gameplay:recruitment_hall"))
    assert hall_resp.status_code == 200
    assert "使用招募加速卡立即完成" in hall_resp.content.decode("utf-8")

    response = client.post(reverse("guests:use_recruitment_speedup_card"), HTTP_X_REQUESTED_WITH="XMLHttpRequest")
    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True

    recruitment.refresh_from_db()
    assert recruitment.status == GuestRecruitment.Status.COMPLETED
    assert RecruitmentCandidate.objects.filter(manor=manor).count() > 0
    assert not InventoryItem.objects.filter(manor=manor, template__key=RECRUITMENT_SPEEDUP_CARD_KEY).exists()


@pytest.mark.django_db
def test_arena_rewards_include_experience_fruit_recipes(django_user_model):
    user = django_user_model.objects.create_user(username="recipe_exchange_user", password="password123")
    manor = get_manor(user)
    manor.arena_coins = 3000
    manor.save(update_fields=["arena_coins"])

    expected = [
        ("experience_peach_recipe_exchange", "experience_peach_recipe", 40, 6),
        ("experience_pineapple_recipe_exchange", "experience_pineapple_recipe", 80, 5),
        ("experience_watermelon_recipe_exchange", "experience_watermelon_recipe", 150, 4),
    ]
    total_spent = 0
    for reward_key, item_key, cost_coins, buy_qty in expected:
        ItemTemplate.objects.get_or_create(
            key=item_key,
            defaults={
                "name": item_key,
                "effect_type": ItemTemplate.EffectType.TOOL,
                "rarity": "blue",
                "tradeable": True,
                "is_usable": True,
            },
        )
        definition = get_arena_reward_definition(reward_key)
        assert definition is not None
        assert definition.cost_coins == cost_coins
        assert definition.daily_limit is None
        assert definition.weekly_limit is None
        assert definition.items == {item_key: 1}
        exchange_arena_reward(manor, reward_key, quantity=buy_qty)
        total_spent += cost_coins * buy_qty
        assert (
            InventoryItem.objects.get(
                manor=manor,
                template__key=item_key,
                storage_location=InventoryItem.StorageLocation.WAREHOUSE,
            ).quantity
            == buy_qty
        )

    manor.refresh_from_db()
    assert manor.arena_coins == 3000 - total_spent


@pytest.mark.django_db
def test_arena_rewards_include_recruitment_speedup_card_daily_limit(django_user_model):
    from core.exceptions import ArenaError

    user = django_user_model.objects.create_user(username="speedup_arena_exchange_user", password="password123")
    manor = get_manor(user)
    manor.arena_coins = 500
    manor.save(update_fields=["arena_coins"])

    _create_speedup_card_item(manor, quantity=0)
    definition = get_arena_reward_definition("recruitment_speedup_card_exchange")
    assert definition is not None
    assert definition.cost_coins == 100
    assert definition.daily_limit == 3
    assert definition.items == {RECRUITMENT_SPEEDUP_CARD_KEY: 1}

    exchange_arena_reward(manor, "recruitment_speedup_card_exchange", quantity=2)
    exchange_arena_reward(manor, "recruitment_speedup_card_exchange", quantity=1)
    manor.refresh_from_db()
    assert manor.arena_coins == 200
    assert (
        InventoryItem.objects.get(
            manor=manor,
            template__key=RECRUITMENT_SPEEDUP_CARD_KEY,
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        ).quantity
        == 3
    )

    with pytest.raises(ArenaError):
        exchange_arena_reward(manor, "recruitment_speedup_card_exchange")


@pytest.mark.django_db
def test_luanwu_shop_includes_recruitment_speedup_card(django_user_model):
    from gameplay.services.inventory.core import add_item_to_inventory
    from gameplay.services.luanwu_shop import (
        clear_luanwu_shop_config_cache,
        get_luanwu_shop_product,
        purchase_luanwu_shop_item,
    )

    clear_luanwu_shop_config_cache()
    product = get_luanwu_shop_product(RECRUITMENT_SPEEDUP_CARD_KEY)
    assert product is not None
    assert product.price == 1
    assert product.item_key == RECRUITMENT_SPEEDUP_CARD_KEY
    assert product.reward_quantity == 1

    user = django_user_model.objects.create_user(username="speedup_luanwu_user", password="password123")
    manor = get_manor(user)
    ItemTemplate.objects.get_or_create(
        key="chunqiu_coin",
        defaults={
            "name": "春秋币",
            "effect_type": ItemTemplate.EffectType.RESOURCE,
            "rarity": "orange",
            "tradeable": True,
            "is_usable": False,
        },
    )
    _create_speedup_card_item(manor, quantity=0)
    add_item_to_inventory(manor, "chunqiu_coin", quantity=5, is_bound=False)

    purchase_luanwu_shop_item(manor, RECRUITMENT_SPEEDUP_CARD_KEY, quantity=2)
    assert (
        InventoryItem.objects.get(
            manor=manor,
            template__key="chunqiu_coin",
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        ).quantity
        == 3
    )
    assert (
        InventoryItem.objects.get(
            manor=manor,
            template__key=RECRUITMENT_SPEEDUP_CARD_KEY,
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        ).quantity
        == 2
    )
