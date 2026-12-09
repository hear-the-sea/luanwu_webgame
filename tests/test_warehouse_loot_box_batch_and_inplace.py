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


def test_non_batch_usable_tool_rejects_batch_quantity_gt_one(django_user_model):
    manor = ensure_manor(django_user_model.objects.create_user(username="batch_non_box"))
    tool_tpl = ItemTemplate.objects.create(
        key="batch_ap_tool",
        name="行动力药水",
        effect_type=ItemTemplate.EffectType.TOOL,
        is_usable=True,
        effect_payload={"action": "restore_action_points", "amount": 5},
    )
    stock = InventoryItem.objects.create(manor=manor, template=tool_tpl, quantity=5)

    with pytest.raises(ItemNotUsableError, match="不支持批量使用"):
        use_inventory_item(stock, manor, quantity=2)

    stock.refresh_from_db()
    assert stock.quantity == 5


def test_resource_pack_batch_use_grants_scaled_resources_and_rejects_over_limit(django_user_model):
    manor = ensure_manor(django_user_model.objects.create_user(username="batch_resource_pack_ok"))
    manor.silver = 100
    manor.silver_capacity = 100000
    manor.grain = 0
    manor.grain_capacity = 100000
    manor.save(update_fields=["silver", "silver_capacity", "grain", "grain_capacity"])
    ItemTemplate.objects.get_or_create(key="grain", defaults={"name": "粮食"})

    pack_tpl = ItemTemplate.objects.create(
        key="batch_silver_grain_pack",
        name="综合补给包",
        effect_type=ItemTemplate.EffectType.RESOURCE_PACK,
        is_usable=True,
        effect_payload={"silver": 120, "grain": 30},
    )
    stock = InventoryItem.objects.create(manor=manor, template=pack_tpl, quantity=12, bound_quantity=0)

    with pytest.raises(ItemNotUsableError, match=f"单次最多同时开启 {MAX_LOOT_BOX_BATCH_OPEN} 个资源包"):
        use_inventory_item(stock, manor, quantity=MAX_LOOT_BOX_BATCH_OPEN + 1, binding_mode="unbound")

    result = use_inventory_item(stock, manor, quantity=5, binding_mode="unbound")

    stock.refresh_from_db()
    manor.refresh_from_db()
    assert stock.quantity == 7
    assert manor.silver == 700
    assert manor.grain == 150
    assert result["used_count"] == 5
    assert result["credited_resources"] == {"silver": 600, "grain": 150}
    assert result["overflow_resources"] == {}
    assert result["_message"] == "使用 5 个，实际获得：银两+600、粮食+150"


def test_resource_pack_batch_use_preserves_bound_vs_unbound_grain_split(django_user_model):
    manor = ensure_manor(django_user_model.objects.create_user(username="batch_resource_pack_split"))
    manor.grain = 0
    manor.grain_capacity = 100000
    manor.save(update_fields=["grain", "grain_capacity"])
    grain_tpl, _ = ItemTemplate.objects.get_or_create(key="grain", defaults={"name": "粮食"})
    InventoryItem.objects.filter(manor=manor, template=grain_tpl).delete()

    pack_tpl = ItemTemplate.objects.create(
        key="batch_mixed_grain_pack",
        name="混合粮食包",
        effect_type=ItemTemplate.EffectType.RESOURCE_PACK,
        is_usable=True,
        effect_payload={"grain": 10},
    )
    stock = InventoryItem.objects.create(manor=manor, template=pack_tpl, quantity=5, bound_quantity=2)

    result = use_inventory_item(stock, manor, quantity=4, binding_mode=None)

    stock.refresh_from_db()
    grain_stock = InventoryItem.objects.get(manor=manor, template=grain_tpl)
    assert (stock.quantity, stock.bound_quantity) == (1, 0)
    assert (grain_stock.quantity, grain_stock.bound_quantity) == (40, 20)
    assert result["used_count"] == 4
    assert result["credited_resources"] == {"grain": 40}


def test_resource_pack_batch_use_overflow_confirmation_scoped_to_quantity(django_user_model):
    from core.exceptions import ItemResourceOverflowConfirmationRequired

    manor = ensure_manor(django_user_model.objects.create_user(username="batch_resource_pack_overflow"))
    manor.silver = 750
    manor.silver_capacity = 1000
    manor.save(update_fields=["silver", "silver_capacity"])

    pack_tpl = ItemTemplate.objects.create(
        key="batch_overflow_silver_pack",
        name="溢出银两包",
        effect_type=ItemTemplate.EffectType.RESOURCE_PACK,
        is_usable=True,
        effect_payload={"silver": 100},
    )
    stock = InventoryItem.objects.create(manor=manor, template=pack_tpl, quantity=5, bound_quantity=0)

    with pytest.raises(ItemResourceOverflowConfirmationRequired) as single_overflow:
        # 先把容量调低到单包也会溢出，拿 1 个包的快照，校验不能重放到 3 个包
        manor.silver = 950
        manor.save(update_fields=["silver"])
        use_inventory_item(stock, manor, quantity=1, binding_mode="unbound")

    manor.silver = 750
    manor.save(update_fields=["silver"])
    with pytest.raises(ItemResourceOverflowConfirmationRequired) as batch_overflow:
        use_inventory_item(
            stock,
            manor,
            quantity=3,
            binding_mode="unbound",
            resource_overflow_confirmation=single_overflow.value.confirmation_snapshot,
        )

    assert batch_overflow.value.credited_resources == {"silver": 250}
    assert batch_overflow.value.overflow_resources == {"silver": 50}
    assert "使用 3 个「溢出银两包」共包含：银两+300" in str(batch_overflow.value)
    assert "道具仍会消耗3个" in str(batch_overflow.value)
    stock.refresh_from_db()
    assert stock.quantity == 5

    result = use_inventory_item(
        stock,
        manor,
        quantity=3,
        binding_mode="unbound",
        resource_overflow_confirmation=batch_overflow.value.confirmation_snapshot,
    )
    stock.refresh_from_db()
    manor.refresh_from_db()
    assert stock.quantity == 2
    assert manor.silver == 1000
    assert result["used_count"] == 3
    assert result["credited_resources"] == {"silver": 250}
    assert result["overflow_resources"] == {"silver": 50}
    assert result["_message"] == "使用 3 个，实际获得：银两+250；因容量上限未获得：银两+50"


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
    pack = InventoryItem.objects.create(manor=manor, template=pack_tpl, quantity=6, bound_quantity=1)

    pack_resp = client.post(
        reverse("gameplay:use_item", kwargs={"pk": pack.pk}),
        {"binding_mode": "unbound", "quantity": "3"},
        HTTP_X_REQUESTED_WITH="XMLHttpRequest",
    )
    assert pack_resp.status_code == 200
    pack_data = pack_resp.json()
    assert pack_data["success"] is True
    assert pack_data["in_place_update"] is True
    assert pack_data["remaining_quantity"] == 2
    assert pack_data["max_batch_quantity"] == 2
    assert pack_data["sidebar"]["silver_label"] == f"1000/{manor.silver_capacity}"
    assert "使用 3 个，实际获得：银两+900" in pack_data["message"]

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


def test_warehouse_page_renders_batch_controls_for_single_chest_and_resource_pack_only(manor_with_user):
    manor, client = manor_with_user
    single_box, _ = _create_loot_box_stock(manor, key="single_qty_box", name="单件宝箱", quantity=1)
    single_pack_tpl = ItemTemplate.objects.create(
        key="single_qty_pack",
        name="单件银两包",
        effect_type=ItemTemplate.EffectType.RESOURCE_PACK,
        is_usable=True,
        effect_payload={"silver": 100},
    )
    single_pack = InventoryItem.objects.create(manor=manor, template=single_pack_tpl, quantity=1)
    multi_pack_tpl = ItemTemplate.objects.create(
        key="multi_qty_pack",
        name="多件银两包",
        effect_type=ItemTemplate.EffectType.RESOURCE_PACK,
        is_usable=True,
        effect_payload={"silver": 100},
    )
    multi_pack = InventoryItem.objects.create(manor=manor, template=multi_pack_tpl, quantity=5)
    ap_tpl = ItemTemplate.objects.create(
        key="single_check_tool",
        name="普通行动力药水",
        effect_type=ItemTemplate.EffectType.TOOL,
        is_usable=True,
        effect_payload={"action": "restore_action_points", "amount": 5},
    )
    ap_item = InventoryItem.objects.create(manor=manor, template=ap_tpl, quantity=3)

    response = client.get(reverse("gameplay:warehouse"))
    assert response.status_code == 200
    html = response.content.decode("utf-8")

    # 1 件宝箱、1 件资源包、5 件资源包均渲染输入框与「开N个」按钮
    assert html.count('data-batch-max="1"') == 2
    assert html.count(">开1个</button>") == 2
    assert 'data-batch-max="5"' in html
    assert ">开5个</button>" in html

    # 验证各行对应 URL 的表单 class：宝箱和资源包带 tw-use-batch-form，普通 tool 不带
    assert (
        f'action="{reverse("gameplay:use_item", kwargs={"pk": single_box.pk})}"\n                                        class="tw-use-batch-form"'
        in html
    )
    assert (
        f'action="{reverse("gameplay:use_item", kwargs={"pk": single_pack.pk})}"\n                                        class="tw-use-batch-form"'
        in html
    )
    assert (
        f'action="{reverse("gameplay:use_item", kwargs={"pk": multi_pack.pk})}"\n                                        class="tw-use-batch-form"'
        in html
    )
    ap_form_marker = f'action="{reverse("gameplay:use_item", kwargs={"pk": ap_item.pk})}"'
    assert ap_form_marker in html
    ap_section = html.split(ap_form_marker, 1)[1].split("</form>", 1)[0]
    assert "tw-use-batch-form" not in ap_section
    assert "js-batch-open-max" not in ap_section


def test_use_item_view_resource_pack_batch_overflow_confirmation_flow(manor_with_user):
    manor, client = manor_with_user
    manor.silver = manor.silver_capacity - 250
    manor.save(update_fields=["silver"])
    pack_tpl = ItemTemplate.objects.create(
        key="view_batch_overflow_pack",
        name="批量溢出银两包",
        effect_type=ItemTemplate.EffectType.RESOURCE_PACK,
        is_usable=True,
        effect_payload={"silver": 100},
    )
    pack = InventoryItem.objects.create(manor=manor, template=pack_tpl, quantity=5, bound_quantity=0)
    use_url = reverse("gameplay:use_item", kwargs={"pk": pack.pk})

    first_resp = client.post(
        use_url,
        {"binding_mode": "unbound", "quantity": "4"},
        HTTP_X_REQUESTED_WITH="XMLHttpRequest",
    )
    assert first_resp.status_code == 409
    first_data = first_resp.json()
    assert first_data["requires_confirmation"] is True
    assert first_data["credited_resources"] == {"silver": 250}
    assert first_data["overflow_resources"] == {"silver": 150}
    assert "道具仍会消耗4个" in first_data["confirmation_message"]

    confirm_resp = client.post(
        use_url,
        {
            "binding_mode": "unbound",
            "quantity": "4",
            "resource_overflow_confirmation": first_data["confirmation_token"],
        },
        HTTP_X_REQUESTED_WITH="XMLHttpRequest",
    )
    assert confirm_resp.status_code == 200
    confirm_data = confirm_resp.json()
    assert confirm_data["success"] is True
    assert confirm_data["in_place_update"] is True
    assert confirm_data["remaining_quantity"] == 1
    assert confirm_data["max_batch_quantity"] == 1
    assert "使用 4 个，实际获得：银两+250；因容量上限未获得：银两+150" in confirm_data["message"]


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
