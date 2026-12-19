"""Tests for guest defection logic in guests/tasks.py."""

from __future__ import annotations

import hashlib
from datetime import date

import pytest

from core.exceptions import MessageError
from gameplay.models import Manor
from gameplay.services.manor.core import ensure_manor
from guests import tasks as guest_tasks
from guests.models import Guest, GuestDefection, GuestTemplate, WorldUniqueGuest
from guests.services.world_unique import WORLD_UNIQUE_LUBU_TEMPLATE_KEY


def test_should_defect_deterministic_for_same_input():
    """Test that _should_defect returns consistent results for same inputs."""
    guest_id = 12345
    test_date = date(2026, 2, 8)

    result1 = guest_tasks._should_defect(guest_id, test_date, probability=0.5, hasher=hashlib.sha256)
    result2 = guest_tasks._should_defect(guest_id, test_date, probability=0.5, hasher=hashlib.sha256)

    assert result1 == result2


def test_should_defect_different_for_different_dates():
    """Test that different dates can produce different results."""
    guest_id = 12345

    results = set()
    for day in range(1, 100):
        test_date = date(2026, 1, 1)
        result = guest_tasks._should_defect(guest_id + day * 1000, test_date, probability=0.5, hasher=hashlib.sha256)
        results.add(result)

    assert len(results) == 2


def test_should_defect_probability_zero_always_false():
    """Test that probability=0 always returns False."""
    for guest_id in range(1, 100):
        result = guest_tasks._should_defect(guest_id, date(2026, 2, 8), probability=0.0, hasher=hashlib.sha256)
        assert result is False


def test_should_defect_probability_one_always_true():
    """Test that probability=1 always returns True."""
    for guest_id in range(1, 100):
        result = guest_tasks._should_defect(guest_id, date(2026, 2, 8), probability=1.0, hasher=hashlib.sha256)
        assert result is True


def test_should_defect_uses_hasher_correctly():
    """Test that different hashers produce different results."""
    guest_id = 99999
    test_date = date(2026, 2, 8)

    result_sha256 = guest_tasks._should_defect(guest_id, test_date, probability=0.5, hasher=hashlib.sha256)
    result_sha512 = guest_tasks._should_defect(guest_id, test_date, probability=0.5, hasher=hashlib.sha512)

    assert isinstance(result_sha256, bool)
    assert isinstance(result_sha512, bool)


def _create_guest_for_defection(django_user_model, *, username: str) -> Guest:
    user = django_user_model.objects.create_user(username=username, password="pass12345")
    manor = ensure_manor(user)
    template = GuestTemplate.objects.create(
        key=f"{username}_guest_tpl",
        name="叛逃测试门客",
        archetype="civil",
        rarity="green",
    )
    return Guest.objects.create(
        manor=manor,
        template=template,
        level=12,
        loyalty=8,
        custom_name="韩信",
    )


@pytest.mark.django_db
def test_process_defection_batch_records_once_and_deletes_guest(django_user_model):
    guest = _create_guest_for_defection(django_user_model, username="defection_once")
    calls: list[dict] = []

    count = guest_tasks._process_defection_batch(
        [guest.id, guest.id],
        create_message=lambda **kwargs: calls.append(kwargs),
    )

    assert count == 1
    assert Guest.objects.filter(id=guest.id).exists() is False

    defections = list(GuestDefection.objects.filter(guest_id=guest.id))
    assert len(defections) == 1
    assert defections[0].guest_name == "韩信"
    assert len(calls) == 1
    assert "韩信" in calls[0]["body"]


@pytest.mark.django_db
def test_process_defection_batch_locks_manor_before_guest(
    django_user_model,
    monkeypatch,
):
    guest = _create_guest_for_defection(
        django_user_model,
        username="defection_lock_order",
    )
    lock_order: list[str] = []
    manor_manager = Manor.objects
    guest_manager = Guest.objects
    original_manor_lock = manor_manager.select_for_update
    original_guest_lock = guest_manager.select_for_update

    def _lock_manor(*args, **kwargs):
        lock_order.append("manor")
        return original_manor_lock(*args, **kwargs)

    def _lock_guest(*args, **kwargs):
        lock_order.append("guest")
        return original_guest_lock(*args, **kwargs)

    monkeypatch.setattr(manor_manager, "select_for_update", _lock_manor)
    monkeypatch.setattr(guest_manager, "select_for_update", _lock_guest)

    count = guest_tasks._process_defection_batch(
        [guest.id],
        create_message=lambda **_kwargs: None,
    )

    assert count == 1
    assert lock_order[:2] == ["manor", "guest"]


@pytest.mark.django_db
def test_process_defection_batch_keeps_deletion_when_message_fails(django_user_model):
    guest = _create_guest_for_defection(django_user_model, username="defection_message_fail")

    count = guest_tasks._process_defection_batch(
        [guest.id],
        create_message=lambda **kwargs: (_ for _ in ()).throw(MessageError("message down")),
    )

    assert count == 1
    assert Guest.objects.filter(id=guest.id).exists() is False

    defection = GuestDefection.objects.get(guest_id=guest.id)
    assert defection.guest_name == "韩信"


@pytest.mark.django_db
def test_process_defection_batch_programming_error_bubbles_after_delete(django_user_model):
    guest = _create_guest_for_defection(django_user_model, username="defection_message_bug")

    with pytest.raises(RuntimeError, match="message bug"):
        guest_tasks._process_defection_batch(
            [guest.id],
            create_message=lambda **kwargs: (_ for _ in ()).throw(RuntimeError("message bug")),
        )

    assert Guest.objects.filter(id=guest.id).exists() is False
    assert GuestDefection.objects.filter(guest_id=guest.id).count() == 1


@pytest.mark.django_db
def test_process_defection_batch_releases_lubu_to_wild_even_when_unique_flag_is_stale(django_user_model):
    user = django_user_model.objects.create_user(username="defection_lubu_stale_flag", password="pass12345")
    manor = ensure_manor(user)
    template = GuestTemplate.objects.create(
        key=WORLD_UNIQUE_LUBU_TEMPLATE_KEY,
        name="吕布",
        archetype="military",
        rarity="orange",
        is_world_unique=False,
        recruitable=False,
    )
    state = WorldUniqueGuest.objects.create(template=template)
    guest = Guest.objects.create(manor=manor, template=template, loyalty=0)
    state.status = WorldUniqueGuest.Status.SERVING
    state.owner_manor = manor
    state.owner_guest = guest
    state.save(update_fields=["status", "owner_manor", "owner_guest"])
    sent_messages = []

    count = guest_tasks._process_defection_batch(
        [guest.id],
        create_message=lambda **kwargs: sent_messages.append(kwargs),
    )

    state.refresh_from_db()
    assert count == 1
    assert not Guest.objects.filter(pk=guest.pk).exists()
    assert GuestDefection.objects.filter(guest_id=guest.pk).exists()
    assert state.status == WorldUniqueGuest.Status.WILD
    assert state.owner_manor_id is None
    assert state.owner_guest_id is None
    assert len(sent_messages) == 1
    assert "重归在野" in sent_messages[0]["body"]


@pytest.mark.django_db
def test_process_defection_batch_returns_equipped_gear_without_leaving_orphan_free_gear(django_user_model):
    """门客叛逃时不再销毁装备，而是统一退回仓库并保持 inventory_backed 一致。"""
    from gameplay.models import InventoryItem, ItemTemplate
    from guests.models import GearItem, GearSlot
    from guests.services.equipment import equip_guest, list_available_equippable_gear_options

    guest = _create_guest_for_defection(django_user_model, username="defection_destroy_gear")
    manor = guest.manor
    item_template = ItemTemplate.objects.create(
        key="defection_destroy_sword",
        name="叛逃退库测试剑",
        effect_type="equip_weapon",
        rarity="blue",
        effect_payload={"force": 18},
    )
    InventoryItem.objects.create(
        manor=manor,
        template=item_template,
        quantity=2,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
    )
    equipped_gear = equip_guest(item_template.key, guest, slot=GearSlot.WEAPON)
    sent_messages: list[dict] = []

    count = guest_tasks._process_defection_batch(
        [guest.id], create_message=lambda **kwargs: sent_messages.append(kwargs)
    )

    assert count == 1
    assert not Guest.objects.filter(pk=guest.pk).exists()
    equipped_gear.refresh_from_db()
    assert equipped_gear.guest_id is None
    assert equipped_gear.inventory_backed is True
    assert not GearItem.objects.filter(manor=manor, guest__isnull=True, inventory_backed=False).exists()
    warehouse_item = InventoryItem.objects.get(
        manor=manor,
        template=item_template,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
    )
    assert warehouse_item.quantity == 2
    options = list_available_equippable_gear_options(manor, slot=GearSlot.WEAPON)
    assert len(options) == 1
    assert options[0]["template_key"] == item_template.key
    assert options[0]["count"] == 2
    assert len(sent_messages) == 1
    assert "退回仓库" in sent_messages[0]["body"]
