import pytest
from django.core.cache import cache
from django.db import DatabaseError
from django.urls import reverse

from core.exceptions import GuestAllocationResetError, ItemNotUsableError
from gameplay.models import InventoryItem, ItemTemplate
from guests.models import Guest, GuestTemplate


@pytest.mark.django_db
class TestInventoryGuestItemActions:
    def test_use_guest_disguise_card_requires_avatar_key(self, manor_with_user):
        manor, client = manor_with_user
        template = ItemTemplate.objects.create(
            key="view_guest_disguise_card_item",
            name="门客易容卡",
            effect_payload={"action": "disguise_guest_avatar"},
        )
        item = InventoryItem.objects.create(manor=manor, template=template, quantity=1)

        response = client.post(
            reverse("gameplay:use_guest_disguise", kwargs={"pk": item.pk}),
            {"guest_id": 1},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )

        assert response.status_code == 400
        assert response.json()["error"] == "请选择新的门客形象"

    def test_use_guest_disguise_card_forwards_avatar_key(self, manor_with_user, monkeypatch):
        manor, client = manor_with_user
        template = ItemTemplate.objects.create(
            key="view_guest_disguise_card_forward",
            name="门客易容卡",
            effect_payload={"action": "disguise_guest_avatar"},
        )
        item = InventoryItem.objects.create(manor=manor, template=template, quantity=1)
        captured = {}

        def fake_use(*args):
            captured["args"] = args
            return {"_message": "已更换形象"}

        monkeypatch.setattr("gameplay.views.inventory.use_guest_disguise_card", fake_use)

        response = client.post(
            reverse("gameplay:use_guest_disguise", kwargs={"pk": item.pk}),
            {"guest_id": 9, "avatar_key": "pig_wu_male1.png"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )

        assert response.status_code == 200
        assert response.json() == {"success": True, "message": "已更换形象"}
        assert captured["args"][:3] == (manor, item, 9)
        assert captured["args"][3] == "pig_wu_male1.png"

    def test_use_rebirth_card_rejects_non_positive_guest_id(self, manor_with_user, monkeypatch):
        manor, client = manor_with_user
        template = ItemTemplate.objects.create(
            key="view_rebirth_card_item",
            name="门客重生卡",
            effect_payload={"action": "rebirth_guest"},
        )
        item = InventoryItem.objects.create(manor=manor, template=template, quantity=1)
        called = {"count": 0}

        def _unexpected_call(*args, **kwargs):
            called["count"] += 1
            return {}

        monkeypatch.setattr("gameplay.views.inventory.use_guest_rebirth_card", _unexpected_call)

        response = client.post(
            reverse("gameplay:use_rebirth_card", kwargs={"pk": item.pk}),
            {"guest_id": -1},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        assert response.status_code == 400
        payload = response.json()
        assert payload["success"] is False
        assert "请选择要重生的门客" in payload["error"]
        assert called["count"] == 0

    def test_use_rebirth_card_rejects_non_mapping_effect_payload(self, manor_with_user, monkeypatch):
        manor, client = manor_with_user
        template = ItemTemplate.objects.create(
            key="view_rebirth_card_bad_payload",
            name="门客重生卡坏结构",
            effect_payload=False,
        )
        item = InventoryItem.objects.create(manor=manor, template=template, quantity=1)
        called = {"count": 0}

        def _unexpected_call(*args, **kwargs):
            called["count"] += 1
            return {}

        monkeypatch.setattr("gameplay.views.inventory.use_guest_rebirth_card", _unexpected_call)

        with pytest.raises(AssertionError, match="invalid inventory target-guest item effect_payload"):
            client.post(
                reverse("gameplay:use_rebirth_card", kwargs={"pk": item.pk}),
                {"guest_id": 1},
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            )

        assert called["count"] == 0

    def test_use_xisuidan_rejects_non_positive_guest_id(self, manor_with_user, monkeypatch):
        manor, client = manor_with_user
        template = ItemTemplate.objects.create(
            key="view_xisuidan_item",
            name="洗髓丹",
            effect_payload={"action": "reroll_growth"},
        )
        item = InventoryItem.objects.create(manor=manor, template=template, quantity=1)
        called = {"count": 0}

        def _unexpected_call(*args, **kwargs):
            called["count"] += 1
            return {}

        monkeypatch.setattr("gameplay.views.inventory.use_xisuidan", _unexpected_call)

        response = client.post(
            reverse("gameplay:use_xisuidan", kwargs={"pk": item.pk}),
            {"guest_id": -1},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        assert response.status_code == 400
        payload = response.json()
        assert payload["success"] is False
        assert "请选择要洗髓的门客" in payload["error"]
        assert called["count"] == 0

    def test_use_xidianka_rejects_non_positive_guest_id(self, manor_with_user, monkeypatch):
        manor, client = manor_with_user
        template = ItemTemplate.objects.create(
            key="view_xidianka_item",
            name="洗点卡",
            effect_payload={"action": "reset_allocation"},
        )
        item = InventoryItem.objects.create(manor=manor, template=template, quantity=1)
        called = {"count": 0}

        def _unexpected_call(*args, **kwargs):
            called["count"] += 1
            return {}

        monkeypatch.setattr("gameplay.views.inventory.use_xidianka", _unexpected_call)

        response = client.post(
            reverse("gameplay:use_xidianka", kwargs={"pk": item.pk}),
            {"guest_id": -1},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        assert response.status_code == 400
        payload = response.json()
        assert payload["success"] is False
        assert "请选择要洗点的门客" in payload["error"]
        assert called["count"] == 0

    def test_use_xidianka_known_error_returns_400(self, manor_with_user, monkeypatch):
        manor, client = manor_with_user
        template = ItemTemplate.objects.create(
            key="view_xidianka_item_known_error",
            name="洗点卡已知错误",
            effect_payload={"action": "reset_allocation"},
        )
        item = InventoryItem.objects.create(manor=manor, template=template, quantity=1)

        monkeypatch.setattr(
            "gameplay.views.inventory.use_xidianka",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(GuestAllocationResetError(message="无需使用洗点卡")),
        )

        response = client.post(
            reverse("gameplay:use_xidianka", kwargs={"pk": item.pk}),
            {"guest_id": 1},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        assert response.status_code == 400
        payload = response.json()
        assert payload["success"] is False
        assert "无需使用洗点卡" in payload["error"]

    def test_use_guest_rarity_upgrade_rejects_non_positive_guest_id(self, manor_with_user, monkeypatch):
        manor, client = manor_with_user
        template = ItemTemplate.objects.create(
            key="view_rarity_upgrade_item",
            name="《上将的自我修养》残卷1",
            effect_payload={"action": "upgrade_guest_rarity"},
        )
        item = InventoryItem.objects.create(manor=manor, template=template, quantity=1)
        called = {"count": 0}

        def _unexpected_call(*args, **kwargs):
            called["count"] += 1
            return {}

        monkeypatch.setattr("gameplay.views.inventory.use_guest_rarity_upgrade_item", _unexpected_call)

        response = client.post(
            reverse("gameplay:use_guest_rarity_upgrade", kwargs={"pk": item.pk}),
            {"guest_id": -1},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        assert response.status_code == 400
        payload = response.json()
        assert payload["success"] is False
        assert "请选择要升阶的门客" in payload["error"]
        assert called["count"] == 0

    @pytest.mark.parametrize(
        ("recruitable", "pill_used", "error_text"),
        [(False, False, "非招募门客无法使用升阶丹药"), (True, True, "每名门客仅限使用一次")],
    )
    def test_use_guest_rarity_pill_returns_specific_unavailability_reason(
        self, manor_with_user, recruitable, pill_used, error_text
    ):
        manor, client = manor_with_user
        guest_template = GuestTemplate.objects.create(
            key="view_pill_guest", name="目标门客", rarity="green", recruitable=recruitable
        )
        guest = Guest.objects.create(manor=manor, template=guest_template, rarity_pill_used=pill_used)
        pill = ItemTemplate.objects.create(
            key="view_green_to_blue_pill",
            name="绿转蓝丸子",
            effect_type=ItemTemplate.EffectType.TOOL,
            is_usable=True,
            effect_payload={"action": "upgrade_guest_rarity", "source_rarity": "green", "target_rarity": "blue"},
        )
        item = InventoryItem.objects.create(manor=manor, template=pill, quantity=1)

        response = client.post(
            reverse("gameplay:use_guest_rarity_upgrade", kwargs={"pk": item.pk}),
            {"guest_id": guest.pk},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )

        assert response.status_code == 400
        assert response.json()["success"] is False
        assert error_text in response.json()["error"]
        item.refresh_from_db()
        assert item.quantity == 1

    def test_use_soul_container_rejects_non_positive_guest_id(self, manor_with_user, monkeypatch):
        manor, client = manor_with_user
        template = ItemTemplate.objects.create(
            key="view_soul_container_item",
            name="灵魂容器",
            effect_payload={"action": "soul_fusion"},
        )
        item = InventoryItem.objects.create(manor=manor, template=template, quantity=1)
        called = {"count": 0}

        def _unexpected_call(*args, **kwargs):
            called["count"] += 1
            return {}

        monkeypatch.setattr("gameplay.views.inventory.use_soul_container", _unexpected_call)

        response = client.post(
            reverse("gameplay:use_soul_container", kwargs={"pk": item.pk}),
            {"guest_id": 0},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        assert response.status_code == 400
        payload = response.json()
        assert payload["success"] is False
        assert "请选择要融合的门客" in payload["error"]
        assert called["count"] == 0

    def test_use_item_ajax_handles_known_error(self, manor_with_user, monkeypatch):
        manor, client = manor_with_user
        template = ItemTemplate.objects.create(key="view_use_item_known_error", name="普通道具")
        item = InventoryItem.objects.create(manor=manor, template=template, quantity=1)

        monkeypatch.setattr(
            "gameplay.views.inventory.use_inventory_item",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(ItemNotUsableError("普通道具", message="use blocked")),
        )

        response = client.post(
            reverse("gameplay:use_item", kwargs={"pk": item.pk}),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        assert response.status_code == 400
        payload = response.json()
        assert payload["success"] is False
        assert "use blocked" in payload["error"]

    def test_use_resource_pack_ajax_requires_and_accepts_overflow_confirmation(self, manor_with_user):
        manor, client = manor_with_user
        manor.silver = manor.silver_capacity
        manor.save(update_fields=["silver"])
        template = ItemTemplate.objects.create(
            key="view_resource_pack_overflow_confirmation",
            name="满额银两包",
            effect_type=ItemTemplate.EffectType.RESOURCE_PACK,
            is_usable=True,
            effect_payload={"silver": 500},
        )
        item = InventoryItem.objects.create(manor=manor, template=template, quantity=1)
        url = reverse("gameplay:use_item", kwargs={"pk": item.pk})

        response = client.post(url, HTTP_X_REQUESTED_WITH="XMLHttpRequest")

        assert response.status_code == 409
        payload = response.json()
        assert payload["success"] is False
        assert payload["requires_confirmation"] is True
        assert payload["confirmation_type"] == "resource_overflow"
        assert payload["confirmation_title"] == "资源溢出确认"
        assert payload["credited_resources"] == {}
        assert payload["overflow_resources"] == {"silver": 500}
        assert isinstance(payload["confirmation_token"], str)
        assert "道具仍会消耗1个" in payload["confirmation_message"]
        item.refresh_from_db()
        assert item.quantity == 1

        first_confirmation_token = payload["confirmation_token"]
        response = client.post(
            url,
            {"resource_overflow_confirmation": f"{first_confirmation_token}tampered"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        assert response.status_code == 409
        item.refresh_from_db()
        assert item.quantity == 1

        manor.silver = manor.silver_capacity - 100
        manor.save(update_fields=["silver"])
        response = client.post(
            url,
            {"resource_overflow_confirmation": first_confirmation_token},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )

        assert response.status_code == 409
        payload = response.json()
        assert payload["credited_resources"] == {"silver": 100}
        assert payload["overflow_resources"] == {"silver": 400}
        assert payload["confirmation_token"] != first_confirmation_token
        item.refresh_from_db()
        assert item.quantity == 1

        response = client.post(
            url,
            {"resource_overflow_confirmation": payload["confirmation_token"]},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )

        assert response.status_code == 200
        payload = response.json()
        assert payload["success"] is True
        assert payload["message"] == "满额银两包 使用成功：实际获得：银两+100；因容量上限未获得：银两+400"
        assert not InventoryItem.objects.filter(pk=item.pk).exists()

    def test_use_item_allows_one_hundred_twenty_requests_per_minute(self, manor_with_user, monkeypatch):
        cache.clear()
        manor, client = manor_with_user
        template = ItemTemplate.objects.create(key="view_use_item_rate_limit", name="限流道具", is_usable=True)
        item = InventoryItem.objects.create(manor=manor, template=template, quantity=1)

        monkeypatch.setattr("gameplay.views.inventory.use_inventory_item", lambda *_args, **_kwargs: {"_message": "ok"})

        url = reverse("gameplay:use_item", kwargs={"pk": item.pk})
        try:
            for _ in range(120):
                response = client.post(url, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
                assert response.status_code == 200

            response = client.post(url, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
            assert response.status_code == 429
            assert "频繁" in response.json()["error"]
        finally:
            cache.clear()

    @pytest.mark.parametrize(
        ("url_name", "action", "service_attr", "expected_limit"),
        [
            ("gameplay:use_xisuidan", "reroll_growth", "use_xisuidan", 60),
            ("gameplay:use_rebirth_card", "rebirth_guest", "use_guest_rebirth_card", 30),
        ],
    )
    def test_target_guest_item_views_enforce_relaxed_rate_limits(
        self,
        manor_with_user,
        monkeypatch,
        url_name,
        action,
        service_attr,
        expected_limit,
    ):
        cache.clear()
        manor, client = manor_with_user
        template = ItemTemplate.objects.create(
            key=f"view_rl_{action}",
            name=f"限流目标道具_{action}",
            effect_type=ItemTemplate.EffectType.TOOL,
            effect_payload={"action": action},
            is_usable=True,
        )
        item = InventoryItem.objects.create(manor=manor, template=template, quantity=1)

        monkeypatch.setattr(f"gameplay.views.inventory.{service_attr}", lambda *_args, **_kwargs: {"_message": "ok"})

        url = reverse(url_name, kwargs={"pk": item.pk})
        try:
            for _ in range(expected_limit):
                response = client.post(url, {"guest_id": "1"}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
                assert response.status_code == 200

            response = client.post(url, {"guest_id": "1"}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
            assert response.status_code == 429
            assert "频繁" in response.json()["error"]
        finally:
            cache.clear()

    def test_use_item_ajax_legacy_value_error_bubbles_up(self, manor_with_user, monkeypatch):
        manor, client = manor_with_user
        template = ItemTemplate.objects.create(key="view_use_item_legacy_error", name="旧式异常道具")
        item = InventoryItem.objects.create(manor=manor, template=template, quantity=1)

        monkeypatch.setattr(
            "gameplay.views.inventory.use_inventory_item",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(ValueError("legacy use blocked")),
        )

        with pytest.raises(ValueError, match="legacy use blocked"):
            client.post(
                reverse("gameplay:use_item", kwargs={"pk": item.pk}),
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            )

    def test_use_item_ajax_database_error_returns_500(self, manor_with_user, monkeypatch):
        manor, client = manor_with_user
        template = ItemTemplate.objects.create(key="view_use_item_database_error", name="数据库异常道具")
        item = InventoryItem.objects.create(manor=manor, template=template, quantity=1)

        monkeypatch.setattr(
            "gameplay.views.inventory.use_inventory_item",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(DatabaseError("db down")),
        )

        response = client.post(
            reverse("gameplay:use_item", kwargs={"pk": item.pk}),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        assert response.status_code == 500
        payload = response.json()
        assert payload["success"] is False
        assert "操作失败，请稍后再试" in payload["error"]

    def test_use_item_ajax_programming_error_bubbles_up(self, manor_with_user, monkeypatch):
        manor, client = manor_with_user
        template = ItemTemplate.objects.create(key="view_use_item_runtime_error", name="运行时异常道具")
        item = InventoryItem.objects.create(manor=manor, template=template, quantity=1)

        monkeypatch.setattr(
            "gameplay.views.inventory.use_inventory_item",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("boom")),
        )

        with pytest.raises(RuntimeError, match="boom"):
            client.post(
                reverse("gameplay:use_item", kwargs={"pk": item.pk}),
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            )

    def test_use_item_ajax_malformed_success_message_bubbles_up(self, manor_with_user, monkeypatch):
        manor, client = manor_with_user
        template = ItemTemplate.objects.create(key="view_use_item_bad_message", name="坏消息道具", is_usable=True)
        item = InventoryItem.objects.create(manor=manor, template=template, quantity=1)

        monkeypatch.setattr(
            "gameplay.views.inventory.use_inventory_item",
            lambda *_args, **_kwargs: {"_message": {"bad": "payload"}},
        )

        with pytest.raises(AssertionError, match="invalid inventory use_item success message"):
            client.post(
                reverse("gameplay:use_item", kwargs={"pk": item.pk}),
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            )

    def test_use_rebirth_card_database_error_returns_500(self, manor_with_user, monkeypatch):
        manor, client = manor_with_user
        template = ItemTemplate.objects.create(
            key="view_rebirth_card_item_unexpected",
            name="门客重生卡异常",
            effect_payload={"action": "rebirth_guest"},
        )
        item = InventoryItem.objects.create(manor=manor, template=template, quantity=1)

        monkeypatch.setattr(
            "gameplay.views.inventory.use_guest_rebirth_card",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(DatabaseError("db down")),
        )

        response = client.post(
            reverse("gameplay:use_rebirth_card", kwargs={"pk": item.pk}),
            {"guest_id": 1},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        assert response.status_code == 500
        payload = response.json()
        assert payload["success"] is False
        assert "操作失败，请稍后再试" in payload["error"]

    def test_use_rebirth_card_programming_error_bubbles_up(self, manor_with_user, monkeypatch):
        manor, client = manor_with_user
        template = ItemTemplate.objects.create(
            key="view_rebirth_card_item_runtime",
            name="门客重生卡运行时异常",
            effect_payload={"action": "rebirth_guest"},
        )
        item = InventoryItem.objects.create(manor=manor, template=template, quantity=1)

        monkeypatch.setattr(
            "gameplay.views.inventory.use_guest_rebirth_card",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("boom")),
        )

        with pytest.raises(RuntimeError, match="boom"):
            client.post(
                reverse("gameplay:use_rebirth_card", kwargs={"pk": item.pk}),
                {"guest_id": 1},
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            )

    def test_use_rebirth_card_legacy_value_error_bubbles_up(self, manor_with_user, monkeypatch):
        manor, client = manor_with_user
        template = ItemTemplate.objects.create(
            key="view_rebirth_card_item_value_error",
            name="门客重生卡旧式异常",
            effect_payload={"action": "rebirth_guest"},
        )
        item = InventoryItem.objects.create(manor=manor, template=template, quantity=1)

        monkeypatch.setattr(
            "gameplay.views.inventory.use_guest_rebirth_card",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(ValueError("legacy rebirth")),
        )

        with pytest.raises(ValueError, match="legacy rebirth"):
            client.post(
                reverse("gameplay:use_rebirth_card", kwargs={"pk": item.pk}),
                {"guest_id": 1},
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            )
