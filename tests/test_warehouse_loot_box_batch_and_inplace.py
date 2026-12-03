from __future__ import annotations

import pytest
from django.core.cache import cache
from django.urls import reverse

from core.exceptions import InsufficientStockError, ItemNotUsableError
from gameplay.models import InventoryItem, ItemTemplate
from gameplay.services.inventory.use import MAX_LOOT_BOX_BATCH_OPEN, use_inventory_item
from gameplay.services.manor.core import ensure_manor

pytestmark = pytest.mark.django_db


def _create_loot_box_stock(
    manor,
    *,
    key: str = "batch_test_box",
    name: str = "演武宝箱",
    quantity: int = 15,
    bound_quantity: int = 0,
    payload: dict | None = None,
) -> tuple[InventoryItem, ItemTemplate]:
    reward = ItemTemplate.objects.create(
        key=f"{key}_mat",
        name="精铁矿",
        effect_type=ItemTemplate.EffectType.TOOL,
    )
    box_tpl = ItemTemplate.objects.create(
        key=key,
        name=name,
        effect_type=ItemTemplate.EffectType.LOOT_BOX,
        is_usable=True,
        effect_payload=(
            payload
            if payload is not None
            else {
                "resources": {"grain": 10},
                "silver_min": 50,
                "silver_max": 50,
                "item_rewards": [{"item_key": reward.key, "min_quantity": 2, "max_quantity": 2}],
            }
        ),
    )
    stock = InventoryItem.objects.create(
        manor=manor,
        template=box_tpl,
        quantity=quantity,
        bound_quantity=bound_quantity,
    )
    return stock, reward


def test_loot_box_batch_open_aggregates_rewards_and_consumes_exact_stock(django_user_model):
    manor = ensure_manor(django_user_model.objects.create_user(username="batch_loot_agg"))
    manor.silver = 100
    manor.silver_capacity = 100000
    manor.grain = 0
    manor.grain_capacity = 100000
    manor.save(update_fields=["silver", "silver_capacity", "grain", "grain_capacity"])
    ItemTemplate.objects.get_or_create(key="grain", defaults={"name": "粮食"})

    stock, reward = _create_loot_box_stock(manor, quantity=12, bound_quantity=0)
    result = use_inventory_item(stock, manor, quantity=5, binding_mode="unbound")

    stock.refresh_from_db()
    manor.refresh_from_db()
    assert stock.quantity == 7
    assert stock.bound_quantity == 0
    assert manor.silver == 350
    assert result["opened_count"] == 5
    assert result["_message"].startswith("开启 5 个宝箱获得：")
    assert "粮食+50" in result["_message"]
    assert "银两+250" in result["_message"]
    assert "物品【精铁矿】×10" in result["_message"]
    reward_stock = InventoryItem.objects.get(manor=manor, template=reward)
    assert (reward_stock.quantity, reward_stock.bound_quantity) == (10, 0)


def test_loot_box_batch_open_preserves_bound_vs_unbound_split_when_binding_mode_none(django_user_model):
    manor = ensure_manor(django_user_model.objects.create_user(username="batch_loot_mixed_binding"))
    stock, reward = _create_loot_box_stock(
        manor,
        key="batch_mixed_box",
        quantity=5,
        bound_quantity=2,
        payload={
            "item_rewards": [{"item_key": "batch_mixed_box_mat", "min_quantity": 1, "max_quantity": 1}],
        },
    )

    result = use_inventory_item(stock, manor, quantity=4, binding_mode=None)

    stock.refresh_from_db()
    reward_stock = InventoryItem.objects.get(manor=manor, template=reward)
    assert (stock.quantity, stock.bound_quantity) == (1, 0)
    assert (reward_stock.quantity, reward_stock.bound_quantity) == (4, 2)
    assert result["opened_count"] == 4


def test_loot_box_batch_open_rejects_over_limit_invalid_quantity_and_insufficient_group(django_user_model):
    manor = ensure_manor(django_user_model.objects.create_user(username="batch_loot_validation"))
    stock, reward = _create_loot_box_stock(
        manor,
        key="batch_val_box",
        quantity=15,
        bound_quantity=3,
        payload={"item_rewards": [{"item_key": "batch_val_box_mat", "min_quantity": 1, "max_quantity": 1}]},
    )

    with pytest.raises(ItemNotUsableError, match=f"单次最多同时开启 {MAX_LOOT_BOX_BATCH_OPEN} 个宝箱"):
        use_inventory_item(stock, manor, quantity=MAX_LOOT_BOX_BATCH_OPEN + 1, binding_mode="unbound")

    for bad_qty in (0, -2, True):
        with pytest.raises(ItemNotUsableError, match="使用数量必须为正整数"):
            use_inventory_item(stock, manor, quantity=bad_qty, binding_mode="unbound")

    with pytest.raises(InsufficientStockError):
        use_inventory_item(stock, manor, quantity=4, binding_mode="bound")

    stock.refresh_from_db()
    assert (stock.quantity, stock.bound_quantity) == (15, 3)
    assert not InventoryItem.objects.filter(manor=manor, template=reward).exists()


def test_non_loot_box_rejects_batch_quantity_gt_one(django_user_model):
    manor = ensure_manor(django_user_model.objects.create_user(username="batch_non_box"))
    pack_tpl = ItemTemplate.objects.create(
        key="batch_silver_pack",
        name="银两包",
        effect_type=ItemTemplate.EffectType.RESOURCE_PACK,
        is_usable=True,
        effect_payload={"silver": 100},
    )
    stock = InventoryItem.objects.create(manor=manor, template=pack_tpl, quantity=5)

    with pytest.raises(ItemNotUsableError, match="不支持批量使用"):
        use_inventory_item(stock, manor, quantity=2)

    stock.refresh_from_db()
    assert stock.quantity == 5


def test_use_item_view_loot_box_batch_returns_in_place_payload_and_avoids_page_get_limit(
    manor_with_user,
    settings,
):
    cache.clear()
    manor, client = manor_with_user
    manor.silver = 200
    manor.silver_capacity = 50000
    manor.save(update_fields=["silver", "silver_capacity"])
    stock, _reward = _create_loot_box_stock(
        manor,
        key="view_batch_box",
        quantity=14,
        bound_quantity=0,
        payload={
            "silver_min": 100,
            "silver_max": 100,
            "item_rewards": [{"item_key": "view_batch_box_mat", "min_quantity": 1, "max_quantity": 1}],
        },
    )

    settings.HEAVY_PAGE_GET_RATE_LIMIT_ENABLED = True
    settings.HEAVY_PAGE_GET_USER_LIMIT = 2
    settings.WAREHOUSE_PAGE_GET_USER_LIMIT = 2
    settings.HEAVY_PAGE_GET_IP_LIMIT = 10
    settings.HEAVY_PAGE_GET_WINDOW_SECONDS = 60

    warehouse_url = reverse("gameplay:warehouse")
    page_resp = client.get(warehouse_url)
    assert page_resp.status_code == 200
    html = page_resp.content.decode("utf-8")
    assert "data-warehouse-quantity-cell" in html
    assert f'data-batch-max="{MAX_LOOT_BOX_BATCH_OPEN}"' in html
    assert f"开{MAX_LOOT_BOX_BATCH_OPEN}个" in html

    use_url = reverse("gameplay:use_item", kwargs={"pk": stock.pk})
    # 第一次批量开启 10 个，剩余 4 个，不触发整页 GET 刷新
    resp1 = client.post(
        use_url,
        {"binding_mode": "unbound", "quantity": str(MAX_LOOT_BOX_BATCH_OPEN)},
        HTTP_X_REQUESTED_WITH="XMLHttpRequest",
    )
    assert resp1.status_code == 200
    data1 = resp1.json()
    assert data1["success"] is True
    assert data1["in_place_update"] is True
    assert data1["remaining_quantity"] == 4
    assert data1["max_batch_quantity"] == 4
    assert data1["sidebar"]["silver_label"] == f"1200/{manor.silver_capacity}"
    assert "开启 10 个宝箱获得" in data1["message"]

    # 第二次批量开启剩余 4 个，库存归零删除
    resp2 = client.post(
        use_url,
        {"binding_mode": "unbound", "quantity": "4"},
        HTTP_X_REQUESTED_WITH="XMLHttpRequest",
    )
    assert resp2.status_code == 200
    data2 = resp2.json()
    assert data2["success"] is True
    assert data2["in_place_update"] is True
    assert data2["remaining_quantity"] == 0
    assert data2["max_batch_quantity"] == 0
    assert data2["sidebar"]["silver_label"] == f"1600/{manor.silver_capacity}"
    assert not InventoryItem.objects.filter(pk=stock.pk).exists()
    cache.clear()


def test_use_item_view_resource_pack_returns_in_place_payload_while_tool_keeps_reload(manor_with_user):
    manor, client = manor_with_user
    manor.silver = 100
    manor.silver_capacity = 50000
    manor.save(update_fields=["silver", "silver_capacity"])

    pack_tpl = ItemTemplate.objects.create(
        key="view_inplace_pack",
        name="中袋银两",
        effect_type=ItemTemplate.EffectType.RESOURCE_PACK,
        is_usable=True,
        effect_payload={"silver": 300},
    )
    pack = InventoryItem.objects.create(manor=manor, template=pack_tpl, quantity=3, bound_quantity=1)

    pack_resp = client.post(
        reverse("gameplay:use_item", kwargs={"pk": pack.pk}),
        {"binding_mode": "unbound"},
        HTTP_X_REQUESTED_WITH="XMLHttpRequest",
    )
    assert pack_resp.status_code == 200
    pack_data = pack_resp.json()
    assert pack_data["success"] is True
    assert pack_data["in_place_update"] is True
    assert pack_data["remaining_quantity"] == 1
    assert pack_data["max_batch_quantity"] == 1
    assert pack_data["sidebar"]["silver_label"] == f"400/{manor.silver_capacity}"

    ap_tpl = ItemTemplate.objects.create(
        key="view_reload_tool",
        name="行动力药水",
        effect_type=ItemTemplate.EffectType.TOOL,
        is_usable=True,
        effect_payload={"action": "restore_action_points", "amount": 5},
    )
    ap_item = InventoryItem.objects.create(manor=manor, template=ap_tpl, quantity=2)

    tool_resp = client.post(
        reverse("gameplay:use_item", kwargs={"pk": ap_item.pk}),
        {"binding_mode": "unbound"},
        HTTP_X_REQUESTED_WITH="XMLHttpRequest",
    )
    assert tool_resp.status_code == 200
    tool_data = tool_resp.json()
    assert tool_data["success"] is True
    assert "in_place_update" not in tool_data


def test_use_item_view_rejects_invalid_quantity_string_via_ajax(manor_with_user):
    manor, client = manor_with_user
    stock, _reward = _create_loot_box_stock(manor, key="view_bad_qty_box", quantity=5)

    resp = client.post(
        reverse("gameplay:use_item", kwargs={"pk": stock.pk}),
        {"binding_mode": "unbound", "quantity": "0"},
        HTTP_X_REQUESTED_WITH="XMLHttpRequest",
    )
    assert resp.status_code == 400
    assert resp.json()["success"] is False
    assert "正整数" in resp.json()["error"]
    stock.refresh_from_db()
    assert stock.quantity == 5
