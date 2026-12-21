from __future__ import annotations

import pytest

from battle.random_context import RNG_STREAM_LOOT, BattleRandomContext
from core.exceptions import ArenaExchangeError, ArenaRewardLimitError, MessageError
from gameplay.models import ArenaExchangeRecord, InventoryItem, ItemTemplate, Message
from gameplay.services.arena.core import exchange_arena_reward
from gameplay.services.arena.exchange_helpers import ARENA_EXCHANGE_RANDOM_ITEMS_DISCRIMINATOR
from gameplay.services.arena.helpers import resolve_random_reward_items
from gameplay.services.arena.rewards import get_arena_reward_definition
from gameplay.services.buildings.blueprint_catalog import BlueprintCatalogEntry
from gameplay.services.manor.core import ensure_manor
from tests.arena_services.support import User, ensure_gladiator_item_templates, ensure_sanguoyanyi_arena_item_templates


@pytest.mark.django_db
def test_exchange_arena_reward_deducts_coins_and_creates_record():
    user = User.objects.create_user(username="arena_exchange", password="pass123", email="arena_exchange@test.local")
    manor = ensure_manor(user)
    manor.arena_coins = 1000
    manor.save(update_fields=["arena_coins"])
    initial_grain = manor.grain

    result = exchange_arena_reward(manor, "grain_pack_small", quantity=2)

    manor.refresh_from_db()
    assert result.total_cost == 160
    assert manor.arena_coins == 840
    assert manor.grain > initial_grain
    record = ArenaExchangeRecord.objects.get(manor=manor, reward_key="grain_pack_small")
    assert record.payload["replay"]["base_seed"] > 0
    assert record.payload["replay"]["rng_version"] > 0


@pytest.mark.django_db
def test_exchange_arena_reward_gladiator_chest_grants_silver_and_weighted_item(monkeypatch):
    user = User.objects.create_user(
        username="arena_exchange_gladiator",
        password="pass123",
        email="arena_exchange_gladiator@test.local",
    )
    manor = ensure_manor(user)
    ensure_gladiator_item_templates()
    manor.arena_coins = 600
    manor.save(update_fields=["arena_coins"])
    initial_silver = manor.silver

    monkeypatch.setattr("battle.random_context.generate_base_seed", lambda: 9)
    result = exchange_arena_reward(manor, "gladiator_chest", quantity=1)

    manor.refresh_from_db()
    assert result.total_cost == 500
    assert manor.arena_coins == 100
    assert manor.silver == initial_silver + 10000
    assert result.credited_resources == {"silver": 10000}
    assert result.granted_items == {"equip_jiaodoushitoukui": 1}
    assert result.random_granted_items == {"equip_jiaodoushitoukui": 1}
    assert InventoryItem.objects.filter(manor=manor, template__key="equip_jiaodoushitoukui", quantity=1).exists()
    record = ArenaExchangeRecord.objects.get(manor=manor, reward_key="gladiator_chest")
    replay = record.payload["replay"]
    replay_context = BattleRandomContext.create(replay["base_seed"], rng_version=replay["rng_version"])
    assert (
        resolve_random_reward_items(
            result.reward.random_items,
            result.quantity,
            rng=replay_context.rng(
                RNG_STREAM_LOOT,
                discriminator=ARENA_EXCHANGE_RANDOM_ITEMS_DISCRIMINATOR,
            ),
        )
        == result.random_granted_items
    )


@pytest.mark.django_db
def test_exchange_arena_reward_gladiator_chest_respects_daily_limit():
    user = User.objects.create_user(
        username="arena_exchange_gladiator_limit",
        password="pass123",
        email="arena_exchange_gladiator_limit@test.local",
    )
    manor = ensure_manor(user)
    ensure_gladiator_item_templates()
    manor.arena_coins = 3000
    manor.save(update_fields=["arena_coins"])

    exchange_arena_reward(manor, "gladiator_chest", quantity=2)

    with pytest.raises(ArenaRewardLimitError, match="角斗士宝箱今日最多可兑换 2 次"):
        exchange_arena_reward(manor, "gladiator_chest", quantity=1)


@pytest.mark.django_db
def test_exchange_arena_reward_rejects_random_blueprint_when_rarity_pool_is_empty(monkeypatch):
    user = User.objects.create_user(
        username="arena_exchange_blueprint_invalid",
        password="pass123",
        email="arena_exchange_blueprint_invalid@test.local",
    )
    manor = ensure_manor(user)
    manor.arena_coins = 600
    manor.save(update_fields=["arena_coins"])
    monkeypatch.setattr("gameplay.services.arena.exchange_helpers.load_blueprint_catalog", lambda: {})

    with pytest.raises(ArenaExchangeError, match="该图纸兑换暂不可用，请稍后重试"):
        exchange_arena_reward(manor, "blueprint_blue_exchange", quantity=1)

    manor.refresh_from_db()
    assert manor.arena_coins == 600
    assert not InventoryItem.objects.filter(manor=manor, template__key__startswith="blueprint_").exists()


@pytest.mark.django_db
def test_exchange_arena_reward_randomly_grants_from_all_matching_blueprints(monkeypatch):
    user = User.objects.create_user(
        username="arena_exchange_blueprint_valid",
        password="pass123",
        email="arena_exchange_blueprint_valid@test.local",
    )
    manor = ensure_manor(user)
    manor.arena_coins = 600
    manor.save(update_fields=["arena_coins"])
    reward = get_arena_reward_definition("blueprint_blue_exchange")
    assert reward is not None
    assert reward.name == "随机蓝色装备图纸"
    assert reward.random_blueprint_pool is not None
    assert reward.random_blueprint_pool.rarity == "blue"
    blueprint_key = "blueprint_random_blue_b"
    ItemTemplate.objects.create(
        key=blueprint_key,
        name="随机蓝色图纸B",
        effect_type=ItemTemplate.EffectType.TOOL,
        rarity="blue",
        tradeable=True,
        is_usable=False,
    )
    monkeypatch.setattr(
        "gameplay.services.arena.exchange_helpers.load_blueprint_catalog",
        lambda: {
            "blueprint_random_blue_a": BlueprintCatalogEntry(
                key="blueprint_random_blue_a",
                rarity="blue",
                result_key="equip_test_blueprint_result_a",
                result_rarity="blue",
            ),
            blueprint_key: BlueprintCatalogEntry(
                key=blueprint_key,
                rarity="blue",
                result_key="equip_test_blueprint_result_b",
                result_rarity="blue",
            ),
            "blueprint_random_purple": BlueprintCatalogEntry(
                key="blueprint_random_purple",
                rarity="purple",
                result_key="equip_test_blueprint_result_purple",
                result_rarity="purple",
            ),
        },
    )
    monkeypatch.setattr("battle.random_context.generate_base_seed", lambda: 2)

    result = exchange_arena_reward(manor, reward.key, quantity=1)

    manor.refresh_from_db()
    assert manor.arena_coins == 0
    assert result.total_cost == 600
    assert result.granted_items == {blueprint_key: 1}
    assert result.random_granted_items == {blueprint_key: 1}
    assert InventoryItem.objects.filter(manor=manor, template__key=blueprint_key, quantity=1).exists()


def test_wulin_chest_config_has_requested_rewards_and_probability_tiers():
    reward = get_arena_reward_definition("wulin_chest")

    assert reward is not None
    assert reward.cost_coins == 1000
    assert reward.weekly_limit == 2
    options = {option.item_key: option for option in reward.random_items}
    purple_keys = {
        "equip_duoqinghuan",
        "equip_libiegou",
        "equip_biyudao",
        "equip_duomingfeidao",
        "equip_xuedao",
        "equip_jinshejian",
        "equip_jinshezui",
        "equip_yuanyangdao",
        "equip_shenghuoling",
    }
    orange_keys = {
        "equip_kongquelin",
        "equip_xiaolifeidao",
        "equip_yuanyuewandao",
        "equip_tianyamingyuedao",
        "equip_shangshanfaeling",
        "equip_jianghuling",
    }

    assert set(options) == {"chunqiu_coin", *purple_keys, *orange_keys}
    assert sum(option.weight for option in options.values()) == 100
    assert (options["chunqiu_coin"].weight, options["chunqiu_coin"].amount) == (58, 10)
    assert all(options[key].weight == 4 and options[key].amount == 1 for key in purple_keys)
    assert all(options[key].weight == 1 and options[key].amount == 1 for key in orange_keys)


@pytest.mark.django_db
def test_exchange_arena_reward_wulin_chest_respects_weekly_limit(monkeypatch):
    user = User.objects.create_user(
        username="arena_exchange_wulin_limit",
        password="pass123",
        email="arena_exchange_wulin_limit@test.local",
    )
    manor = ensure_manor(user)
    ItemTemplate.objects.get_or_create(
        key="chunqiu_coin",
        defaults={
            "name": "春秋币",
            "effect_type": ItemTemplate.EffectType.RESOURCE,
            "rarity": "blue",
            "tradeable": True,
            "is_usable": False,
        },
    )
    manor.arena_coins = 3000
    manor.save(update_fields=["arena_coins"])
    monkeypatch.setattr("battle.random_context.generate_base_seed", lambda: 10)

    result = exchange_arena_reward(manor, "wulin_chest", quantity=2)

    manor.refresh_from_db()
    assert result.total_cost == 2000
    assert manor.arena_coins == 1000
    assert result.granted_items == {"chunqiu_coin": 20}
    assert InventoryItem.objects.filter(manor=manor, template__key="chunqiu_coin", quantity=20).exists()
    message = Message.objects.filter(manor=manor, title="竞技场兑换成功：武林宝箱").latest("created_at")
    assert "物品已入库：春秋币×20" in message.body

    with pytest.raises(ArenaRewardLimitError, match="武林宝箱本周最多可兑换 2 次"):
        exchange_arena_reward(manor, "wulin_chest", quantity=1)

    manor.refresh_from_db()
    assert manor.arena_coins == 1000
    assert InventoryItem.objects.get(manor=manor, template__key="chunqiu_coin").quantity == 20


@pytest.mark.django_db
def test_exchange_arena_reward_panfeng_guest_card_grants_item():
    user = User.objects.create_user(
        username="arena_exchange_panfeng_card",
        password="pass123",
        email="arena_exchange_panfeng_card@test.local",
    )
    manor = ensure_manor(user)
    ensure_sanguoyanyi_arena_item_templates()
    manor.arena_coins = 1200
    manor.save(update_fields=["arena_coins"])

    result = exchange_arena_reward(manor, "panfeng_guest_exchange", quantity=1)

    manor.refresh_from_db()
    assert result.total_cost == 1000
    assert manor.arena_coins == 200
    assert result.granted_items == {"panfeng_guest_card": 1}
    assert InventoryItem.objects.filter(manor=manor, template__key="panfeng_guest_card", quantity=1).exists()


@pytest.mark.django_db
def test_exchange_arena_reward_xingdaorong_guest_card_grants_item():
    user = User.objects.create_user(
        username="arena_exchange_xingdaorong_card",
        password="pass123",
        email="arena_exchange_xingdaorong_card@test.local",
    )
    manor = ensure_manor(user)
    ensure_sanguoyanyi_arena_item_templates()
    manor.arena_coins = 1200
    manor.save(update_fields=["arena_coins"])

    result = exchange_arena_reward(manor, "xingdaorong_guest_exchange", quantity=1)

    manor.refresh_from_db()
    assert result.total_cost == 1000
    assert manor.arena_coins == 200
    assert result.granted_items == {"xingdaorong_guest_card": 1}
    assert InventoryItem.objects.filter(manor=manor, template__key="xingdaorong_guest_card", quantity=1).exists()


@pytest.mark.django_db
def test_exchange_arena_reward_peerless_general_upgrade_grants_item():
    user = User.objects.create_user(
        username="arena_exchange_peerless_upgrade",
        password="pass123",
        email="arena_exchange_peerless_upgrade@test.local",
    )
    manor = ensure_manor(user)
    ensure_sanguoyanyi_arena_item_templates()
    manor.arena_coins = 1200
    manor.save(update_fields=["arena_coins"])

    result = exchange_arena_reward(manor, "peerless_general_upgrade_reward", quantity=1)

    manor.refresh_from_db()
    assert result.total_cost == 1000
    assert manor.arena_coins == 200
    assert result.granted_items == {"peerless_general_upgrade_token": 1}
    assert InventoryItem.objects.filter(
        manor=manor, template__key="peerless_general_upgrade_token", quantity=1
    ).exists()


@pytest.mark.django_db
def test_exchange_arena_reward_peerless_general_upgrade_2_grants_item():
    user = User.objects.create_user(
        username="arena_exchange_peerless_upgrade_2",
        password="pass123",
        email="arena_exchange_peerless_upgrade_2@test.local",
    )
    manor = ensure_manor(user)
    ensure_sanguoyanyi_arena_item_templates()
    manor.arena_coins = 12000
    manor.save(update_fields=["arena_coins"])

    result = exchange_arena_reward(manor, "peerless_general_upgrade_reward_2", quantity=1)

    manor.refresh_from_db()
    assert result.total_cost == 10000
    assert manor.arena_coins == 2000
    assert result.granted_items == {"peerless_general_upgrade_token_2": 1}
    assert InventoryItem.objects.filter(
        manor=manor, template__key="peerless_general_upgrade_token_2", quantity=1
    ).exists()


@pytest.mark.django_db
def test_exchange_arena_reward_keeps_success_when_explicit_message_error(monkeypatch):
    user = User.objects.create_user(
        username="arena_exchange_message_fail",
        password="pass123",
        email="arena_exchange_message_fail@test.local",
    )
    manor = ensure_manor(user)
    manor.arena_coins = 1000
    manor.save(update_fields=["arena_coins"])

    monkeypatch.setattr(
        "gameplay.services.arena.exchange_helpers.create_message",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(MessageError("message backend down")),
    )

    result = exchange_arena_reward(manor, "grain_pack_small", quantity=1)

    manor.refresh_from_db()
    assert result.total_cost == 80
    assert manor.arena_coins == 920
    assert ArenaExchangeRecord.objects.filter(manor=manor, reward_key="grain_pack_small").count() == 1


@pytest.mark.django_db
def test_exchange_arena_reward_runtime_marker_error_bubbles_up(monkeypatch):
    user = User.objects.create_user(
        username="arena_exchange_runtime_fail",
        password="pass123",
        email="arena_exchange_runtime_fail@test.local",
    )
    manor = ensure_manor(user)
    manor.arena_coins = 1000
    manor.save(update_fields=["arena_coins"])

    monkeypatch.setattr(
        "gameplay.services.arena.exchange_helpers.create_message",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("message backend down")),
    )

    with pytest.raises(RuntimeError, match="message backend down"):
        exchange_arena_reward(manor, "grain_pack_small", quantity=1)


@pytest.mark.django_db
def test_exchange_arena_reward_blue_to_purple_pill_respects_60_day_limit():
    from datetime import timedelta

    from django.utils import timezone

    user = User.objects.create_user(
        username="arena_exchange_blue_to_purple",
        password="pass123",
        email="arena_exchange_blue_to_purple@test.local",
    )
    manor = ensure_manor(user)
    ItemTemplate.objects.get_or_create(
        key="blue_to_purple_pill",
        defaults={
            "name": "蓝转紫丸子",
            "effect_type": ItemTemplate.EffectType.TOOL,
            "rarity": "purple",
            "tradeable": True,
            "is_usable": True,
        },
    )
    manor.arena_coins = 50000
    manor.save(update_fields=["arena_coins"])

    reward = get_arena_reward_definition("blue_to_purple_pill_exchange")
    assert reward is not None
    assert reward.cost_coins == 20000
    assert reward.period_days == 60
    assert reward.period_limit == 1

    # 一次兑换 2 个应直接被 60 天限购拦截且不扣币
    with pytest.raises(ArenaRewardLimitError, match="蓝转紫丸子每 60 天最多可兑换 1 次"):
        exchange_arena_reward(manor, "blue_to_purple_pill_exchange", quantity=2)
    manor.refresh_from_db()
    assert manor.arena_coins == 50000

    # 首次兑换成功
    result = exchange_arena_reward(manor, "blue_to_purple_pill_exchange", quantity=1)
    manor.refresh_from_db()
    assert result.total_cost == 20000
    assert manor.arena_coins == 30000
    assert result.granted_items == {"blue_to_purple_pill": 1}
    assert InventoryItem.objects.filter(manor=manor, template__key="blue_to_purple_pill", quantity=1).exists()

    # 当日及第 59 天内再次兑换均被拦截
    with pytest.raises(ArenaRewardLimitError, match="蓝转紫丸子每 60 天最多可兑换 1 次"):
        exchange_arena_reward(manor, "blue_to_purple_pill_exchange", quantity=1)

    record = ArenaExchangeRecord.objects.get(manor=manor, reward_key="blue_to_purple_pill_exchange")
    ArenaExchangeRecord.objects.filter(pk=record.pk).update(created_at=timezone.now() - timedelta(days=59))
    with pytest.raises(ArenaRewardLimitError, match="蓝转紫丸子每 60 天最多可兑换 1 次"):
        exchange_arena_reward(manor, "blue_to_purple_pill_exchange", quantity=1)

    # 满 60 天后恢复可兑换
    ArenaExchangeRecord.objects.filter(pk=record.pk).update(created_at=timezone.now() - timedelta(days=60, minutes=1))
    second_result = exchange_arena_reward(manor, "blue_to_purple_pill_exchange", quantity=1)
    manor.refresh_from_db()
    assert second_result.total_cost == 20000
    assert manor.arena_coins == 10000
    assert InventoryItem.objects.get(manor=manor, template__key="blue_to_purple_pill").quantity == 2


@pytest.mark.django_db
def test_exchange_arena_reward_green_to_blue_pill_respects_30_day_limit():
    from datetime import timedelta

    from django.utils import timezone

    user = User.objects.create_user(
        username="arena_exchange_green_to_blue",
        password="pass123",
        email="arena_exchange_green_to_blue@test.local",
    )
    manor = ensure_manor(user)
    ItemTemplate.objects.get_or_create(
        key="green_to_blue_pill",
        defaults={
            "name": "绿转蓝丸子",
            "effect_type": ItemTemplate.EffectType.TOOL,
            "rarity": "blue",
            "tradeable": True,
            "is_usable": True,
        },
    )
    manor.arena_coins = 15000
    manor.save(update_fields=["arena_coins"])

    reward = get_arena_reward_definition("green_to_blue_pill_exchange")
    assert reward is not None
    assert reward.cost_coins == 6000
    assert reward.period_days == 30
    assert reward.period_limit == 1

    result = exchange_arena_reward(manor, "green_to_blue_pill_exchange", quantity=1)
    manor.refresh_from_db()
    assert result.total_cost == 6000
    assert manor.arena_coins == 9000
    assert result.granted_items == {"green_to_blue_pill": 1}

    record = ArenaExchangeRecord.objects.get(manor=manor, reward_key="green_to_blue_pill_exchange")
    ArenaExchangeRecord.objects.filter(pk=record.pk).update(created_at=timezone.now() - timedelta(days=29))
    with pytest.raises(ArenaRewardLimitError, match="绿转蓝丸子每 30 天最多可兑换 1 次"):
        exchange_arena_reward(manor, "green_to_blue_pill_exchange", quantity=1)

    ArenaExchangeRecord.objects.filter(pk=record.pk).update(created_at=timezone.now() - timedelta(days=30, minutes=1))
    second_result = exchange_arena_reward(manor, "green_to_blue_pill_exchange", quantity=1)
    manor.refresh_from_db()
    assert second_result.total_cost == 6000
    assert manor.arena_coins == 3000
    assert InventoryItem.objects.get(manor=manor, template__key="green_to_blue_pill").quantity == 2


@pytest.mark.django_db
def test_exchange_arena_reward_xisuidan_respects_weekly_limit():
    user = User.objects.create_user(
        username="arena_exchange_xisuidan",
        password="pass123",
        email="arena_exchange_xisuidan@test.local",
    )
    manor = ensure_manor(user)
    ItemTemplate.objects.get_or_create(
        key="xisuidan",
        defaults={
            "name": "洗髓丹",
            "effect_type": ItemTemplate.EffectType.TOOL,
            "rarity": "orange",
            "tradeable": True,
            "is_usable": True,
        },
    )
    manor.arena_coins = 3500
    manor.save(update_fields=["arena_coins"])

    reward = get_arena_reward_definition("xisuidan_exchange")
    assert reward is not None
    assert reward.cost_coins == 1500
    assert reward.weekly_limit == 1
    assert reward.daily_limit is None
    assert reward.items == {"xisuidan": 1}

    result = exchange_arena_reward(manor, "xisuidan_exchange", quantity=1)
    manor.refresh_from_db()
    assert result.total_cost == 1500
    assert manor.arena_coins == 2000
    assert result.granted_items == {"xisuidan": 1}
    assert InventoryItem.objects.get(manor=manor, template__key="xisuidan").quantity == 1
    assert ArenaExchangeRecord.objects.get(manor=manor, reward_key="xisuidan_exchange").quantity == 1

    with pytest.raises(ArenaRewardLimitError, match="洗髓丹本周最多可兑换 1 次"):
        exchange_arena_reward(manor, "xisuidan_exchange", quantity=1)

    manor.refresh_from_db()
    assert manor.arena_coins == 2000


@pytest.mark.django_db
def test_exchange_arena_reward_ceyin_heji_book_costs_10000_without_limit():
    user = User.objects.create_user(
        username="arena_exchange_ceyin_heji",
        password="pass123",
        email="arena_exchange_ceyin_heji@test.local",
    )
    manor = ensure_manor(user)
    ItemTemplate.objects.get_or_create(
        key="book_ceyin_heji",
        defaults={
            "name": "《策印合击》秘术",
            "effect_type": ItemTemplate.EffectType.SKILL_BOOK,
            "rarity": "purple",
            "tradeable": True,
            "is_usable": False,
        },
    )
    manor.arena_coins = 25000
    manor.save(update_fields=["arena_coins"])

    reward = get_arena_reward_definition("ceyin_heji_book_exchange")
    assert reward is not None
    assert reward.cost_coins == 10000
    assert reward.daily_limit is None
    assert reward.weekly_limit is None
    assert reward.period_days is None
    assert reward.period_limit is None
    assert reward.items == {"book_ceyin_heji": 1}

    first_result = exchange_arena_reward(manor, "ceyin_heji_book_exchange", quantity=1)
    second_result = exchange_arena_reward(manor, "ceyin_heji_book_exchange", quantity=1)
    manor.refresh_from_db()
    assert first_result.total_cost == 10000
    assert second_result.total_cost == 10000
    assert first_result.granted_items == {"book_ceyin_heji": 1}
    assert second_result.granted_items == {"book_ceyin_heji": 1}
    assert manor.arena_coins == 5000
    assert InventoryItem.objects.get(manor=manor, template__key="book_ceyin_heji").quantity == 2
