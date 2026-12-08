from __future__ import annotations

import pytest
from django.core.files.storage import default_storage
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from gameplay.models import InventoryItem, ItemTemplate, MissionTemplate, TroopBankStorage
from gameplay.selectors.warehouse import get_warehouse_context
from gameplay.services.manor.core import ensure_manor
from gameplay.services.resources import load_resource_production_basis
from gameplay.utils.template_loader import clear_item_template_effect_type_cache, get_item_template_ids_by_effect_types
from guests.avatar import resolve_guest_avatar_url
from guests.models import Guest, GuestStatus, GuestTemplate


@pytest.mark.django_db
def test_item_template_effect_type_cache_hits_and_invalidates_on_save_and_delete():
    clear_item_template_effect_type_cache()
    first = ItemTemplate.objects.create(
        key="cache_eff_exp_1",
        name="经验缓存测试1",
        effect_type=ItemTemplate.EffectType.EXPERIENCE_ITEM,
    )
    ids = get_item_template_ids_by_effect_types((ItemTemplate.EffectType.EXPERIENCE_ITEM,))
    assert first.id in ids

    with CaptureQueriesContext(connection) as hit_queries:
        cached_ids = get_item_template_ids_by_effect_types((ItemTemplate.EffectType.EXPERIENCE_ITEM,))
    assert cached_ids == ids
    assert len(hit_queries) == 0

    second = ItemTemplate.objects.create(
        key="cache_eff_exp_2",
        name="经验缓存测试2",
        effect_type=ItemTemplate.EffectType.EXPERIENCE_ITEM,
    )
    refreshed_ids = get_item_template_ids_by_effect_types((ItemTemplate.EffectType.EXPERIENCE_ITEM,))
    assert second.id in refreshed_ids

    second.delete()
    after_delete_ids = get_item_template_ids_by_effect_types((ItemTemplate.EffectType.EXPERIENCE_ITEM,))
    assert second.id not in after_delete_ids


@pytest.mark.django_db
def test_roster_page_merges_exp_and_medicine_into_single_template_id_query(django_user_model, client):
    user = django_user_model.objects.create_user(username="roster_opt_user", password="password123")
    manor = ensure_manor(user)
    exp_tpl = ItemTemplate.objects.create(
        key="roster_opt_exp",
        name="测试经验书",
        effect_type=ItemTemplate.EffectType.EXPERIENCE_ITEM,
    )
    med_tpl = ItemTemplate.objects.create(
        key="roster_opt_med",
        name="测试金疮药",
        effect_type=ItemTemplate.EffectType.MEDICINE,
    )
    InventoryItem.objects.create(
        manor=manor,
        template=exp_tpl,
        quantity=3,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
    )
    InventoryItem.objects.create(
        manor=manor,
        template=med_tpl,
        quantity=5,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
    )
    # 预热 effect_type ID 缓存
    get_item_template_ids_by_effect_types((ItemTemplate.EffectType.EXPERIENCE_ITEM, ItemTemplate.EffectType.MEDICINE))

    client.force_login(user)
    with CaptureQueriesContext(connection) as captured:
        resp = client.get(reverse("guests:roster"))

    assert resp.status_code == 200
    assert len(resp.context["exp_items"]) == 1
    assert resp.context["exp_items"][0].template.name == "测试经验书"
    assert resp.context["medicine_quantity"] == 5

    # 不再有按 template__effect_type 全仓扫表的查询
    inv_table = InventoryItem._meta.db_table.lower()
    effect_type_scans = [
        q["sql"]
        for q in captured.captured_queries
        if inv_table in q["sql"].lower()
        and "effect_type" in q["sql"].lower()
        and "where" in q["sql"].lower()
        and "effect_type" in q["sql"].lower().partition(" where ")[2]
    ]
    assert effect_type_scans == []


@pytest.mark.django_db
def test_task_board_list_view_skips_detail_modal_asset_and_troop_queries(django_user_model, client):
    user = django_user_model.objects.create_user(username="task_board_list_opt", password="password123")
    ensure_manor(user)
    MissionTemplate.objects.get_or_create(
        key="opt_list_mission",
        defaults={"name": "列表延迟测试任务", "difficulty": MissionTemplate.Difficulty.JUNIOR, "daily_limit": 3},
    )
    client.force_login(user)
    # 预热模板/难度等进程级缓存
    client.get(reverse("gameplay:tasks"))

    with CaptureQueriesContext(connection) as captured:
        resp = client.get(reverse("gameplay:tasks"))

    assert resp.status_code == 200
    assert resp.context["selected_mission"] is None
    sqls = [q["sql"].lower() for q in captured.captured_queries]
    assert not any("guests_guesttemplate" in sql for sql in sqls)
    assert not any("guests_skillbook" in sql for sql in sqls)
    assert not any("gameplay_scoutrecord" in sql for sql in sqls)
    assert not any("gameplay_raidrun" in sql for sql in sqls)


@pytest.mark.django_db
def test_warehouse_selector_defers_payload_and_skips_frozen_gold_bar_without_gold(django_user_model):
    user = django_user_model.objects.create_user(username="warehouse_defer_opt", password="password123")
    manor = ensure_manor(user)
    tpl = ItemTemplate.objects.create(
        key="wh_opt_sword",
        name="延迟测试宝剑",
        effect_type="equip_weapon",
        rarity="blue",
        description="很长的描述" * 50,
        effect_payload={"damage": 99},
    )
    InventoryItem.objects.create(
        manor=manor,
        template=tpl,
        quantity=2,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
    )

    with CaptureQueriesContext(connection) as captured:
        ctx = get_warehouse_context(manor, current_tab="warehouse", selected_category="all", page=1)

    assert ctx["frozen_gold_bars"] == 0
    assert ctx["inventory_items"][0].template.effect_payload == {"damage": 99}
    sqls = [q["sql"].lower() for q in captured.captured_queries]
    # 无金条时不查 trade_frozengoldbar
    assert not any("frozengoldbar" in sql for sql in sqls)


@pytest.mark.django_db
def test_warehouse_view_skips_resource_projection_and_sidebar_grain_query(django_user_model, client):
    user = django_user_model.objects.create_user(username="warehouse_view_opt", password="password123")
    ensure_manor(user)
    client.force_login(user)

    with CaptureQueriesContext(connection) as captured:
        resp = client.get(reverse("gameplay:warehouse"))

    assert resp.status_code == 200
    sqls = [q["sql"].lower() for q in captured.captured_queries]
    assert not any("gameplay_building" in sql for sql in sqls)
    assert not any("gameplay_playertechnology" in sql for sql in sqls)


@pytest.mark.django_db
def test_load_resource_production_basis_queries_troop_bank_only_once(django_user_model):
    user = django_user_model.objects.create_user(username="bank_once_opt", password="password123")
    manor = ensure_manor(user)

    with CaptureQueriesContext(connection) as captured:
        load_resource_production_basis(manor)

    bank_table = TroopBankStorage._meta.db_table.lower()
    bank_queries = [q["sql"] for q in captured.captured_queries if bank_table in q["sql"].lower()]
    assert len(bank_queries) == 1


@pytest.mark.django_db
def test_resolve_guest_avatar_url_checks_storage_exists_at_most_once(django_user_model, monkeypatch):
    user = django_user_model.objects.create_user(username="avatar_stat_opt", password="password123")
    manor = ensure_manor(user)
    tpl = GuestTemplate.objects.create(
        key="avatar_stat_tpl",
        name="头像测试门客",
        archetype="civil",
        rarity="gray",
    )
    guest = Guest.objects.create(
        manor=manor,
        template=tpl,
        status=GuestStatus.IDLE,
        avatar_asset_key="guests/custom_once.webp",
    )
    exists_calls: list[str] = []

    def fake_exists(path: str) -> bool:
        exists_calls.append(path)
        return True

    monkeypatch.setattr(default_storage, "exists", fake_exists)
    url = resolve_guest_avatar_url(guest)
    assert url.endswith("guests/custom_once.webp")
    assert exists_calls == ["guests/custom_once.webp"]
