from __future__ import annotations

from datetime import timedelta
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.conf import settings
from django.contrib.messages import get_messages
from django.core.files.storage import default_storage
from django.db import connection
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from core.game_data.item_catalog import load_item_templates_payload
from gameplay.constants import REGION_DICT
from gameplay.models import InventoryItem, ItemTemplate, Message
from gameplay.services.luanwu_shop import (
    CHUNQIU_COIN_ITEM_KEY,
    clear_luanwu_shop_config_cache,
    purchase_luanwu_shop_item,
)
from gameplay.services.manor.core import ensure_manor
from gameplay.services.raid.relocation import RELOCATION_ORDER_ITEM_KEY

migration_0374 = import_module("gameplay.migrations.0374_relocation_order_item")


def test_relocation_order_yaml_schema_and_icon_asset():
    payload = load_item_templates_payload(Path(settings.BASE_DIR) / "data" / "item_templates.yaml")
    entries = {row["key"]: row for row in payload["items"]}
    entry = entries[RELOCATION_ORDER_ITEM_KEY]

    assert entry["name"] == "迁城令"
    assert entry["effect_type"] == "tool"
    assert entry["category"] == "utility_item"
    assert entry["subcategory"] == "manor_utility"
    assert entry["rarity"] == "blue"
    assert entry["tradeable"] is True
    assert entry["is_usable"] is False
    assert entry["image"] == "relocation_order.png"

    icon_path = Path(settings.BASE_DIR) / "data" / "images" / "items" / "relocation_order.png"
    assert icon_path.exists()
    with Image.open(icon_path) as image:
        assert image.size == (1024, 1024)


@pytest.mark.django_db
def test_relocation_order_migration_luanwu_shop_purchase_and_settings_relocate(
    django_user_model, django_capture_on_commit_callbacks
):
    clear_luanwu_shop_config_cache()
    schema = SimpleNamespace(connection=connection)
    for _ in range(2):
        migration_0374.apply_relocation_order_item(apps, schema)

    tpl = ItemTemplate.objects.get(key=RELOCATION_ORDER_ITEM_KEY)
    assert tpl.name == "迁城令"
    assert tpl.is_usable is False
    assert tpl.image and default_storage.exists(str(tpl.image))

    coin_tpl, _ = ItemTemplate.objects.get_or_create(
        key=CHUNQIU_COIN_ITEM_KEY,
        defaults={"name": "春秋币", "effect_type": ItemTemplate.EffectType.RESOURCE},
    )
    user = django_user_model.objects.create_user(username="relocate_e2e_user", password="pass12345")
    manor = ensure_manor(user)
    manor.newbie_protection_until = None
    manor.save(update_fields=["newbie_protection_until"])
    InventoryItem.objects.create(manor=manor, template=coin_tpl, quantity=10)

    client = Client()
    client.force_login(user)

    # 未持有迁城令时，设置页面提示前往乱舞商城购买
    resp_empty = client.get(reverse("gameplay:settings"))
    assert resp_empty.status_code == 200
    body_empty = resp_empty.content.decode("utf-8")
    assert "庄园迁移" in body_empty
    assert "您没有迁城令" in body_empty
    assert "乱舞商城" in body_empty

    # 在乱舞商城以 5 春秋币兑换 1 个迁城令
    purchase_result = purchase_luanwu_shop_item(manor, RELOCATION_ORDER_ITEM_KEY, 1, allow_bound=True)
    assert purchase_result["total_cost"] == 5
    assert purchase_result["currency_remaining"] == 5
    order_item = InventoryItem.objects.get(
        manor=manor,
        template=tpl,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
    )
    assert order_item.quantity == 1
    assert order_item.can_use_in_warehouse is False
    assert order_item.warehouse_use_hint == "请在设置页面使用"

    # 持有迁城令时，设置页面展示迁移表单
    resp_ready = client.get(reverse("gameplay:settings"))
    assert resp_ready.status_code == 200
    body_ready = resp_ready.content.decode("utf-8")
    assert "确认迁移" in body_ready
    assert "冷却时间" in body_ready

    # 提交迁移到另一地区，消耗迁城令并触发 7 天冷却与系统消息
    target_region = next(key for key in REGION_DICT if key != manor.region)
    with django_capture_on_commit_callbacks(execute=True):
        resp_post = client.post(reverse("gameplay:relocate_manor"), {"new_region": target_region})
    assert resp_post.status_code == 302
    assert resp_post.url == reverse("gameplay:settings")
    flash_texts = [str(msg) for msg in get_messages(resp_post.wsgi_request)]
    assert any("庄园已成功迁移至" in text for text in flash_texts)

    manor.refresh_from_db()
    assert manor.region == target_region
    assert manor.last_relocation_at is not None
    assert not InventoryItem.objects.filter(manor=manor, template=tpl, quantity__gt=0).exists()
    assert Message.objects.filter(manor=manor, kind=Message.Kind.SYSTEM, title="庄园迁移成功").exists()

    # 再补 1 个迁城令，在 7 天冷却期内再次尝试迁移应被拒绝，且页面展示冷却提示
    InventoryItem.objects.update_or_create(
        manor=manor,
        template=tpl,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        defaults={"quantity": 1, "bound_quantity": 0},
    )
    resp_cd = client.get(reverse("gameplay:settings"))
    assert resp_cd.status_code == 200
    body_cd = resp_cd.content.decode("utf-8")
    assert "迁移冷却中" in body_cd
    assert "冷却结束时间" in body_cd

    resp_cd_post = client.post(reverse("gameplay:relocate_manor"), {"new_region": target_region})
    assert resp_cd_post.status_code == 302
    cd_flash = [str(msg) for msg in get_messages(resp_cd_post.wsgi_request)]
    assert any("冷却中" in text for text in cd_flash)
    assert InventoryItem.objects.get(manor=manor, template=tpl).quantity == 1

    # 7 天后冷却解除，可再次迁移
    manor.last_relocation_at = timezone.now() - timedelta(days=7, seconds=5)
    manor.save(update_fields=["last_relocation_at"])
    resp_after_cd = client.post(reverse("gameplay:relocate_manor"), {"new_region": target_region})
    assert resp_after_cd.status_code == 302
    after_flash = [str(msg) for msg in get_messages(resp_after_cd.wsgi_request)]
    assert any("庄园已成功迁移至" in text for text in after_flash)


@pytest.mark.django_db
def test_same_region_relocation_never_lands_on_original_coordinates(django_user_model, monkeypatch):
    from gameplay.services.raid import relocation as relocation_service

    user = django_user_model.objects.create_user(username="reloc_same_region_u", password="StrongPass123!")
    manor = ensure_manor(user)
    manor.newbie_protection_until = timezone.now() - timedelta(days=1)
    manor.last_relocation_at = None
    manor.save(update_fields=["newbie_protection_until", "last_relocation_at"])
    old_region = manor.region
    old_x, old_y = manor.coordinate_x, manor.coordinate_y

    # 强制随机序列前两次返回原坐标，验证同地区重随会跳过原地并落到新坐标
    rolls = iter([old_x, old_y, old_x, old_y, (old_x % 90) + 1, (old_y % 90) + 1])
    monkeypatch.setattr(relocation_service.random, "randint", lambda _a, _b: next(rolls))

    new_x, new_y = relocation_service.relocate_manor(manor, old_region, consume_item=False)
    assert (new_x, new_y) != (old_x, old_y)
