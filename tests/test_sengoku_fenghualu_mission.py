from __future__ import annotations

from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.db import connection
from django.urls import reverse

from core.exceptions import GuestAlreadyOwnedError, InsufficientStockError, ItemNotUsableError
from gameplay.models import InventoryItem, ItemTemplate, MissionTemplate
from gameplay.selectors.warehouse import get_warehouse_context
from gameplay.services.inventory.use import use_inventory_item
from gameplay.services.manor.core import ensure_manor
from gameplay.services.mission_difficulty import load_mission_difficulty_ratings
from guests.models import Guest, GuestTemplate, WorldUniqueGuest
from guests.services.world_unique import (
    SENGOKU_WORLD_UNIQUE_SCROLL_TARGETS,
    get_world_unique_guest_status,
    release_world_unique_guest_after_dismissal,
)
from trade.services.shop_config import get_buy_price, reload_shop_config
from trade.services.shop_service import buy_item

DATA_DIR = Path(__file__).resolve().parents[1] / "data"

SENGOKU_CARD_KEYS = (
    "sengoku_card_oda_nobunaga",
    "sengoku_card_tokugawa_ieyasu",
    "sengoku_card_uesugi_kenshin",
    "sengoku_card_toyotomi_hideyoshi",
    "sengoku_card_takeda_shingen",
    "sengoku_card_sanada_yukimura",
    "sengoku_card_otani_yoshitsugu",
    "sengoku_card_mori_motonari",
    "sengoku_card_sanada_masayuki",
    "sengoku_card_ishida_mitsunari",
)

SENGOKU_UNIQUE_PURPLE_KEYS = (
    "sengoku_tokugawa_ieyasu",
    "sengoku_uesugi_kenshin",
    "sengoku_toyotomi_hideyoshi",
    "sengoku_takeda_shingen",
    "sengoku_sanada_yukimura",
    "sengoku_otani_yoshitsugu",
    "sengoku_mori_motonari",
    "sengoku_sanada_masayuki",
    "sengoku_ishida_mitsunari",
)


def _grant_item(manor, item_key: str, quantity: int, *, bound_quantity: int = 0) -> InventoryItem:
    template = ItemTemplate.objects.get(key=item_key)
    item, _ = InventoryItem.objects.update_or_create(
        manor=manor,
        template=template,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        defaults={"quantity": quantity, "bound_quantity": bound_quantity},
    )
    return item


def _ensure_base_consumables() -> None:
    defaults_map = {
        "buxuedan": {"name": "补血丹", "effect_type": "medicine", "rarity": "blue", "storage_space": 5},
        "experience_pineapple": {
            "name": "经验菠萝",
            "effect_type": "experience_items",
            "rarity": "blue",
            "storage_space": 5,
        },
        "mission_card": {"name": "任务卡", "effect_type": "tool", "rarity": "purple", "storage_space": 10},
    }
    for key, defaults in defaults_map.items():
        ItemTemplate.objects.get_or_create(key=key, defaults=defaults)


@pytest.mark.django_db
def test_sengoku_templates_mission_and_shop_catalog_synced():
    mission = MissionTemplate.objects.get(key="sengoku_fenghualu")
    assert mission.name == "战国风华录"
    assert mission.difficulty == "intermediate"
    assert mission.display_order == 1000
    assert mission.daily_limit == 3
    assert mission.mission_card_daily_limit == 5
    assert mission.enemy_technology == {"level": 8, "guest_level": 80, "guest_bonus": 0.32}
    assert sum(mission.enemy_troops.values()) == 1200
    assert len(mission.enemy_guests) == 5
    assert mission.drop_table == {"silver": 45000, "mission_chest_v3_sengoku_fenghualu": 1}
    assert len(mission.description) >= 200

    ratings = load_mission_difficulty_ratings()
    assert (
        ratings["shanhaiguan"]["value"]
        < ratings["mid_autumn_moon_palace_trial"]["value"]
        < ratings["liangshanbo_zhuyingtai"]["value"]
        < ratings["sengoku_fenghualu"]["value"]
        < ratings["zhuiji_manzu"]["value"]
    )

    oda = GuestTemplate.objects.get(key="sengoku_oda_nobunaga")
    assert oda.rarity == "orange"
    assert oda.recruitable is False
    assert oda.is_world_unique is False
    assert oda.growth_range == [8, 13]
    assert oda.initial_skills.count() == 0
    assert len(oda.flavor) >= 120

    ranmaru = GuestTemplate.objects.get(key="sengoku_mori_ranmaru")
    assert ranmaru.rarity == "blue"
    assert ranmaru.recruitable is False
    assert ranmaru.is_world_unique is False
    assert ranmaru.growth_range == [6, 9]
    assert ranmaru.initial_skills.count() == 0
    assert len(ranmaru.flavor) >= 120

    weight_profiles = set()
    for key in SENGOKU_UNIQUE_PURPLE_KEYS:
        tpl = GuestTemplate.objects.get(key=key)
        assert tpl.rarity == "purple"
        assert tpl.recruitable is False
        assert tpl.is_world_unique is True
        assert tpl.growth_range == [6, 12]
        assert tpl.initial_skills.count() == 0
        assert len(tpl.flavor) >= 120
        weight_profiles.add(tuple(sorted(tpl.attribute_weights.items())))
    # 9 位唯一紫应各具鲜明成长倾向，不千篇一律
    assert len(weight_profiles) == 9

    boss_keys = [entry["key"] for entry in mission.enemy_guests]
    boss_templates = list(GuestTemplate.objects.filter(key__in=boss_keys))
    assert len(boss_templates) == 5
    assert sum(b.base_hp for b in boss_templates) == 11_160
    assert all(b.initial_skills.exists() for b in boss_templates)

    # 10 种人物卡均可交易且占 1 空间
    for card_key in SENGOKU_CARD_KEYS:
        card = ItemTemplate.objects.get(key=card_key)
        assert card.tradeable is True
        assert card.is_usable is False
        assert card.storage_space == 1

    # 商铺售价校验（0329 调价后）：织田 900 万，9 紫各 600 万，森兰丸 300 万
    reload_shop_config()
    assert get_buy_price("sengoku_oda_nobunaga_guest_scroll") == 9_000_000
    assert get_buy_price("sengoku_mori_ranmaru_guest_scroll") == 3_000_000
    for scroll_key in SENGOKU_WORLD_UNIQUE_SCROLL_TARGETS:
        assert get_buy_price(scroll_key) == 6_000_000


@pytest.mark.django_db
def test_sengoku_chest_drops_buxuedan_and_multiple_sengoku_cards(django_user_model):
    from gameplay.views.mission_helpers import build_chest_reward_preview

    _ensure_base_consumables()
    chest_tpl = ItemTemplate.objects.get(key="mission_chest_v3_sengoku_fenghualu")
    reward_templates = {t.key: t for t in ItemTemplate.objects.all()}
    preview = build_chest_reward_preview(chest_tpl, reward_templates)
    assert preview["guaranteed"] == ["银两", "补血丹"]
    assert "任务卡" not in preview["possible"]
    assert "×" not in str(preview)
    # 10 张人物卡在预览中各自只出现 1 次（不重复）且不展示数量
    card_labels = [label for label in preview["possible"] if "人物卡" in label]
    assert len(card_labels) == 10
    assert len(set(card_labels)) == 10

    user = django_user_model.objects.create_user(username="sengoku_chest_tester")
    manor = ensure_manor(user)
    manor.silver_capacity = 500_000
    manor.save(update_fields=["silver_capacity"])
    initial_silver = manor.silver
    chest = _grant_item(manor, "mission_chest_v3_sengoku_fenghualu", 5)

    use_inventory_item(chest, manor, quantity=5)
    manor.refresh_from_db()
    assert manor.silver == initial_silver + 100_000

    buxuedan_qty = (
        InventoryItem.objects.filter(manor=manor, template__key="buxuedan").values_list("quantity", flat=True).first()
        or 0
    )
    assert buxuedan_qty == 10

    card_total = sum(
        InventoryItem.objects.filter(manor=manor, template__key__in=SENGOKU_CARD_KEYS).values_list(
            "quantity", flat=True
        )
    )
    # 每箱保底掉落 2~4 张战国人物卡，5 箱合计必在 10~20 张之间
    assert 10 <= card_total <= 20


@pytest.mark.django_db
def test_oda_nobunaga_non_unique_orange_summon_and_per_manor_limit(django_user_model):
    manor_a = ensure_manor(django_user_model.objects.create_user(username="sengoku_oda_a"))
    manor_b = ensure_manor(django_user_model.objects.create_user(username="sengoku_oda_b"))
    manor_a.silver = 30_000_000
    manor_a.save(update_fields=["silver"])
    manor_b.silver = 20_000_000
    manor_b.save(update_fields=["silver"])

    buy_item(manor_a, "sengoku_oda_nobunaga_guest_scroll", 2)
    scroll_a = InventoryItem.objects.get(manor=manor_a, template__key="sengoku_oda_nobunaga_guest_scroll")
    _grant_item(manor_a, "sengoku_card_oda_nobunaga", 199)

    with pytest.raises(InsufficientStockError):
        use_inventory_item(scroll_a, manor_a)

    # 卡不足时 0 损耗
    assert InventoryItem.objects.get(manor=manor_a, template__key="sengoku_card_oda_nobunaga").quantity == 199
    assert InventoryItem.objects.get(manor=manor_a, template__key="sengoku_oda_nobunaga_guest_scroll").quantity == 2

    _grant_item(manor_a, "sengoku_card_oda_nobunaga", 400)
    result = use_inventory_item(scroll_a, manor_a)
    assert "织田信长" in result["_message"]
    assert manor_a.guests.filter(template__key="sengoku_oda_nobunaga").count() == 1
    assert InventoryItem.objects.get(manor=manor_a, template__key="sengoku_card_oda_nobunaga").quantity == 200
    assert InventoryItem.objects.get(manor=manor_a, template__key="sengoku_oda_nobunaga_guest_scroll").quantity == 1

    # 同庄园不可重复召唤
    scroll_a.refresh_from_db()
    with pytest.raises(GuestAlreadyOwnedError):
        use_inventory_item(scroll_a, manor_a)
    assert InventoryItem.objects.get(manor=manor_a, template__key="sengoku_card_oda_nobunaga").quantity == 200
    assert InventoryItem.objects.get(manor=manor_a, template__key="sengoku_oda_nobunaga_guest_scroll").quantity == 1

    # 非全服唯一：另一庄园仍可正常召唤织田信长
    buy_item(manor_b, "sengoku_oda_nobunaga_guest_scroll", 1)
    scroll_b = InventoryItem.objects.get(manor=manor_b, template__key="sengoku_oda_nobunaga_guest_scroll")
    _grant_item(manor_b, "sengoku_card_oda_nobunaga", 200)
    use_inventory_item(scroll_b, manor_b)
    assert manor_b.guests.filter(template__key="sengoku_oda_nobunaga").count() == 1


@pytest.mark.django_db
def test_world_unique_purple_scroll_shows_service_status_and_blocks_duplicate_without_loss(client, django_user_model):
    user_a = django_user_model.objects.create_user(username="sengoku_unique_a")
    user_b = django_user_model.objects.create_user(username="sengoku_unique_b")
    manor_a = ensure_manor(user_a)
    manor_b = ensure_manor(user_b)

    scroll_key = "sengoku_tokugawa_ieyasu_guest_scroll"
    card_key = "sengoku_card_tokugawa_ieyasu"
    guest_key = "sengoku_tokugawa_ieyasu"

    scroll_a = _grant_item(manor_a, scroll_key, 1)
    _grant_item(manor_a, card_key, 200)
    scroll_b = _grant_item(manor_b, scroll_key, 1)
    _grant_item(manor_b, card_key, 200)

    # 1. 在野时，仓库使用界面展示“在野”与当前人物卡进度
    ctx_before = get_warehouse_context(manor_b, current_tab="warehouse")
    row_b = next(item for item in ctx_before["inventory_items"] if item.template.key == scroll_key)
    assert row_b.world_unique_use_guest_name == "德川家康"
    assert row_b.world_unique_use_status_summary == "在野"
    assert "德川家康人物卡：200 / 200 张" in row_b.summon_required_items_summary

    # 2. 玩家 A 成功召唤全服唯一紫
    use_inventory_item(scroll_a, manor_a)
    guest_a = Guest.objects.get(manor=manor_a, template__key=guest_key)
    status = get_world_unique_guest_status(template_key=guest_key)
    assert status["status"] == WorldUniqueGuest.Status.SERVING
    assert manor_a.display_name in status["summary"]

    # 3. 玩家 B 打开仓库页面，使用界面应清晰看到德川家康的仕官情况
    client.force_login(user_b)
    resp = client.get(reverse("gameplay:warehouse"))
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    assert 'data-world-unique-guest-name="德川家康"' in html
    assert f'data-world-unique-status-summary="{status["summary"]}"' in html
    assert 'data-required-items-summary="德川家康人物卡：200 / 200 张"' in html

    # 4. 玩家 B 强行使用卷轴：拒绝且 0 损耗（卷轴和 200 张人物卡全部保留）
    with pytest.raises(GuestAlreadyOwnedError):
        use_inventory_item(scroll_b, manor_b)
    assert InventoryItem.objects.get(manor=manor_b, template__key=scroll_key).quantity == 1
    assert InventoryItem.objects.get(manor=manor_b, template__key=card_key).quantity == 200
    assert not manor_b.guests.filter(template__key=guest_key).exists()

    # 5. 玩家 A 辞退恢复在野后，玩家 B 可重新成功召唤
    release_world_unique_guest_after_dismissal(manor_a, guest_id=guest_a.pk, template_key=guest_key)
    ctx_after_release = get_warehouse_context(manor_b, current_tab="warehouse")
    row_b_wild = next(item for item in ctx_after_release["inventory_items"] if item.template.key == scroll_key)
    assert row_b_wild.world_unique_use_status_summary == "在野"

    use_inventory_item(scroll_b, manor_b)
    assert manor_b.guests.filter(template__key=guest_key).count() == 1
    assert not InventoryItem.objects.filter(manor=manor_b, template__key=card_key).exists()


@pytest.mark.django_db
def test_mori_ranmaru_any_200_cards_pool_modal_and_custom_mix_summon(client, django_user_model):
    user_a = django_user_model.objects.create_user(username="sengoku_ranmaru_a")
    user_b = django_user_model.objects.create_user(username="sengoku_ranmaru_b")
    manor_a = ensure_manor(user_a)
    manor_b = ensure_manor(user_b)

    # 先让玩家 B 占掉德川家康，验证森兰丸弹窗能识别“已仕官（建议优先消耗）”
    _grant_item(manor_b, "sengoku_tokugawa_ieyasu_guest_scroll", 1)
    _grant_item(manor_b, "sengoku_card_tokugawa_ieyasu", 200)
    use_inventory_item(
        InventoryItem.objects.get(manor=manor_b, template__key="sengoku_tokugawa_ieyasu_guest_scroll"),
        manor_b,
    )

    scroll_a = _grant_item(manor_a, "sengoku_mori_ranmaru_guest_scroll", 2)
    _grant_item(manor_a, "sengoku_card_tokugawa_ieyasu", 80)
    _grant_item(manor_a, "sengoku_card_uesugi_kenshin", 70)
    _grant_item(manor_a, "sengoku_card_mori_motonari", 60)
    _grant_item(manor_a, "sengoku_card_oda_nobunaga", 50)

    # 1. 验证仓库上下文为森兰丸卷轴注入卡池选项与智能优先级
    ctx = get_warehouse_context(manor_a, current_tab="warehouse")
    row = next(item for item in ctx["inventory_items"] if item.template.key == "sengoku_mori_ranmaru_guest_scroll")
    pool_cfg = row.required_item_pool_config
    assert pool_cfg["total_quantity"] == 200
    assert pool_cfg["total_owned"] == 260
    assert pool_cfg["has_enough"] is True
    by_key = {opt["item_key"]: opt for opt in pool_cfg["options"]}
    assert by_key["sengoku_card_tokugawa_ieyasu"]["auto_priority"] == 1
    assert "建议优先消耗" in by_key["sengoku_card_tokugawa_ieyasu"]["status_badge"]
    assert by_key["sengoku_card_uesugi_kenshin"]["auto_priority"] == 2
    assert by_key["sengoku_card_oda_nobunaga"]["auto_priority"] == 3

    client.force_login(user_a)
    page_resp = client.get(reverse("gameplay:warehouse"))
    assert page_resp.status_code == 200
    page_html = page_resp.content.decode("utf-8")
    assert "js-open-item-pool-modal" in page_html
    assert "一键智能凑满" in page_html

    # 2. 错误配比（合计 199 != 200）：拒绝且 0 损耗
    bad_resp = client.post(
        reverse("gameplay:use_item", args=[scroll_a.pk]),
        {
            "binding_mode": "unbound",
            "pool_qty_sengoku_card_tokugawa_ieyasu": "80",
            "pool_qty_sengoku_card_uesugi_kenshin": "70",
            "pool_qty_sengoku_card_mori_motonari": "49",
            "pool_qty_sengoku_card_oda_nobunaga": "0",
        },
        HTTP_X_REQUESTED_WITH="XMLHttpRequest",
    )
    assert bad_resp.status_code == 400
    assert InventoryItem.objects.get(manor=manor_a, template__key="sengoku_card_tokugawa_ieyasu").quantity == 80

    # 3. 正确混搭配比（80 + 70 + 50 = 200，不消耗织田信长卡）
    ok_resp = client.post(
        reverse("gameplay:use_item", args=[scroll_a.pk]),
        {
            "binding_mode": "unbound",
            "pool_qty_sengoku_card_tokugawa_ieyasu": "80",
            "pool_qty_sengoku_card_uesugi_kenshin": "70",
            "pool_qty_sengoku_card_mori_motonari": "50",
            "pool_qty_sengoku_card_oda_nobunaga": "0",
        },
        HTTP_X_REQUESTED_WITH="XMLHttpRequest",
    )
    assert ok_resp.status_code == 200
    assert manor_a.guests.filter(template__key="sengoku_mori_ranmaru").count() == 1
    assert not InventoryItem.objects.filter(manor=manor_a, template__key="sengoku_card_tokugawa_ieyasu").exists()
    assert not InventoryItem.objects.filter(manor=manor_a, template__key="sengoku_card_uesugi_kenshin").exists()
    assert InventoryItem.objects.get(manor=manor_a, template__key="sengoku_card_mori_motonari").quantity == 10
    assert InventoryItem.objects.get(manor=manor_a, template__key="sengoku_card_oda_nobunaga").quantity == 50
    assert InventoryItem.objects.get(manor=manor_a, template__key="sengoku_mori_ranmaru_guest_scroll").quantity == 1

    # 4. 同庄园禁止重复召唤森兰丸
    _grant_item(manor_a, "sengoku_card_ishida_mitsunari", 200)
    scroll_a.refresh_from_db()
    with pytest.raises(GuestAlreadyOwnedError):
        use_inventory_item(
            scroll_a,
            manor_a,
            required_item_pool_consumption={"sengoku_card_ishida_mitsunari": 200},
        )
    assert InventoryItem.objects.get(manor=manor_a, template__key="sengoku_card_ishida_mitsunari").quantity == 200

    # 5. 非全服唯一：另一庄园不传显式配比也能按默认优先级自动凑满 200 张召唤森兰丸
    scroll_b = _grant_item(manor_b, "sengoku_mori_ranmaru_guest_scroll", 1)
    _grant_item(manor_b, "sengoku_card_takeda_shingen", 120)
    _grant_item(manor_b, "sengoku_card_sanada_yukimura", 80)
    _grant_item(manor_b, "sengoku_card_oda_nobunaga", 30)
    use_inventory_item(scroll_b, manor_b)
    assert manor_b.guests.filter(template__key="sengoku_mori_ranmaru").count() == 1
    # 紫卡优先耗尽，织田信长橙卡完整保留
    assert InventoryItem.objects.get(manor=manor_b, template__key="sengoku_card_oda_nobunaga").quantity == 30


@pytest.mark.django_db
def test_required_item_pool_rejects_disallowed_key_and_non_pool_item(django_user_model):
    _ensure_base_consumables()
    manor = ensure_manor(django_user_model.objects.create_user(username="sengoku_pool_guard"))
    ranmaru_scroll = _grant_item(manor, "sengoku_mori_ranmaru_guest_scroll", 1)
    _grant_item(manor, "buxuedan", 200)
    with pytest.raises(ItemNotUsableError, match="不支持的材料类型"):
        use_inventory_item(ranmaru_scroll, manor, required_item_pool_consumption={"buxuedan": 200})

    oda_scroll = _grant_item(manor, "sengoku_oda_nobunaga_guest_scroll", 1)
    with pytest.raises(ItemNotUsableError, match="不支持自定义材料配比"):
        use_inventory_item(oda_scroll, manor, required_item_pool_consumption={"sengoku_card_oda_nobunaga": 200})


@pytest.mark.django_db
def test_sengoku_migration_sync_is_idempotent():
    migration = import_module("gameplay.migrations.0312_sengoku_fenghualu_mission")
    from django.apps import apps

    migration.sync_sengoku_fenghualu_mission(apps, SimpleNamespace(connection=connection))

    assert MissionTemplate.objects.filter(key="sengoku_fenghualu").exists()
    assert GuestTemplate.objects.filter(key__startswith="sengoku_").count() == 11
    assert GuestTemplate.objects.filter(key__startswith="task_sengoku_").count() == 5
