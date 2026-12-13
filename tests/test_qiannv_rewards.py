"""兰若寺宝箱随机掉落、绑定与剧情门客领取。"""

import pytest

from core.exceptions import GuestAlreadyOwnedError, GuestCapacityFullError, GuestError, ItemNotConfiguredError
from gameplay.models import InventoryItem, ItemTemplate, Manor, QiannvProgress
from gameplay.services.inventory.use import inventory_random, use_inventory_item
from gameplay.services.manor.core import ensure_manor
from gameplay.services.qiannv_rewards import (
    NING_CARD,
    NING_KEY,
    QIANNV_CHEST_KEY,
    TIANDI_BOOK,
    TIANDI_KEY,
    WATERMELON,
    XIAOQIAN_KEY,
    YAN_KEY,
    claim_pending,
    grant_or_reserve,
)
from gameplay.views.mission_helpers import build_chest_reward_preview
from guests.models import Guest, GuestSkill, GuestTemplate, Skill

pytestmark = pytest.mark.django_db


@pytest.fixture
def manor(django_user_model):
    manor = ensure_manor(django_user_model.objects.create_user(username="qn_rewards"))
    for key, name in ((NING_KEY, "宁采臣"), (XIAOQIAN_KEY, "聂小倩"), (YAN_KEY, "燕赤霞")):
        GuestTemplate.objects.get_or_create(
            key=key, defaults=dict(name=name, rarity="purple", archetype="civil", recruitable=False)
        )
    return manor


@pytest.fixture
def chest(manor):
    ItemTemplate.objects.get_or_create(key=WATERMELON, defaults={"name": "经验西瓜"})
    ItemTemplate.objects.get_or_create(
        key=TIANDI_BOOK,
        defaults={"name": "天地无极", "tradeable": True, "default_bound": False},
    )
    ItemTemplate.objects.get_or_create(
        key=NING_CARD,
        defaults={
            "name": "宁采臣门客卡",
            "effect_type": "tool",
            "is_usable": True,
            "effect_payload": {
                "action": "summon_guest",
                "exclusive_template_keys": [NING_KEY],
                "choices": [{"template_key": NING_KEY, "weight": 100}],
            },
        },
    )
    box, _ = ItemTemplate.objects.update_or_create(
        key=QIANNV_CHEST_KEY,
        defaults={
            "name": "兰若寺宝箱",
            "effect_type": "loot_box",
            "is_usable": True,
            "effect_payload": {
                "mission_reward_version": 1,
                "item_rewards": [{"item_key": WATERMELON}],
                "random_item_groups": [
                    {
                        "label": "天地无极秘术",
                        "chance": 0.02,
                        "min_quantity": 1,
                        "max_quantity": 1,
                        "choices": [{"item_key": TIANDI_BOOK, "weight": 1}],
                    }
                ],
            },
        },
    )
    return InventoryItem.objects.create(manor=manor, template=box, quantity=10)


def _item(manor, key):
    return InventoryItem.objects.get(manor=manor, template__key=key)


def test_chest_no_guarantees_and_ning_card_single_use(manor, chest, monkeypatch):
    progress = QiannvProgress.objects.create(manor=manor, ning_boxes=19, book_boxes=49)
    monkeypatch.setattr(inventory_random, "random", lambda: 0.99)
    use_inventory_item(chest, manor, quantity=3)
    progress.refresh_from_db()
    assert (progress.ning_boxes, progress.book_boxes) == (19, 49)
    assert not InventoryItem.objects.filter(manor=manor, template__key__in=[NING_CARD, TIANDI_BOOK]).exists()
    monkeypatch.setattr(inventory_random, "random", lambda: 0.0)
    result = use_inventory_item(chest, manor)
    card = _item(manor, NING_CARD)
    book = _item(manor, TIANDI_BOOK)
    assert card.quantity == card.bound_quantity == 1
    assert book.quantity == 1 and book.bound_quantity == 0
    assert card.template.name in result["_message"] and book.template.name in result["_message"]
    with monkeypatch.context() as patch:
        patch.setattr(Manor, "guest_capacity", 0)
        with pytest.raises(GuestCapacityFullError):
            use_inventory_item(card, manor)
    card.refresh_from_db()
    assert card.quantity == 1
    use_inventory_item(card, manor)
    progress.refresh_from_db()
    assert progress.ning_obtained
    ning = manor.guests.get(template__key=NING_KEY)
    # 模拟门客已离庄，不能靠另一张卡重复获得。
    ning.status = "vacation"
    ning.save(update_fields=["status"])
    other = ensure_manor(type(manor.user).objects.create_user(username="qn_other"))
    Guest.objects.filter(pk=ning.pk).update(manor=other)
    replacement = InventoryItem.objects.create(manor=manor, template=card.template, quantity=1)
    with pytest.raises(GuestAlreadyOwnedError):
        use_inventory_item(replacement, manor)
    replacement.refresh_from_db()
    assert replacement.quantity == 1


def test_chest_random_hits_and_unbound_tiandi_always_drops(manor, chest, monkeypatch):
    monkeypatch.setattr(inventory_random, "random", lambda: 0.0)
    use_inventory_item(chest, manor, quantity=2)
    assert _item(manor, NING_CARD).quantity == 1
    assert _item(manor, TIANDI_BOOK).quantity == 2
    assert _item(manor, TIANDI_BOOK).bound_quantity == 0
    assert _item(manor, WATERMELON).quantity == 3
    skill, _ = Skill.objects.get_or_create(key=TIANDI_KEY, defaults={"name": "天地无极", "kind": "passive"})
    for key in (NING_KEY, XIAOQIAN_KEY, YAN_KEY):
        guest = Guest.objects.create(manor=manor, template=GuestTemplate.objects.get(key=key))
        GuestSkill.objects.create(guest=guest, skill=skill)
    use_inventory_item(chest, manor)
    assert not QiannvProgress.objects.filter(manor=manor).exists()
    # 天地无极不设三人学会停发上限，依然以不绑定可交易形式正常掉落。
    assert _item(manor, TIANDI_BOOK).quantity == 3
    assert _item(manor, TIANDI_BOOK).bound_quantity == 0
    assert _item(manor, WATERMELON).quantity == 5


def test_chest_preview_and_incomplete_templates(manor, chest):
    templates = ItemTemplate.objects.in_bulk([NING_CARD, TIANDI_BOOK, WATERMELON], field_name="key")
    preview = build_chest_reward_preview(chest.template, templates)
    assert [entry["key"] for entry in preview["possible_items"]] == [NING_CARD, TIANDI_BOOK]
    ItemTemplate.objects.filter(key=TIANDI_BOOK).update(key="qn_missing_book")
    with pytest.raises(ItemNotConfiguredError):
        use_inventory_item(chest, manor)
    chest.refresh_from_db()
    assert chest.quantity == 10
    assert not QiannvProgress.objects.filter(manor=manor).exists()


def test_dual_grant_and_pending_claim(manor, monkeypatch):
    from django.db.models.deletion import ProtectedError

    from gameplay.models import Message
    from gameplay.services.utils.messages import claim_message_attachments

    progress = QiannvProgress.objects.create(manor=manor)
    with monkeypatch.context() as patch:
        patch.setattr(Manor, "guest_capacity", manor.active_guest_count + 1)
        assert grant_or_reserve(manor, progress, "xiaoqian")
        assert not grant_or_reserve(manor, progress, "yan")
        reward_mails = list(Message.objects.filter(manor=manor, kind=Message.Kind.REWARD).order_by("id"))
        assert len(reward_mails) == 2
        direct_mail, mail = reward_mails
        assert "聂小倩已入庄" in direct_mail.title
        assert not direct_mail.has_attachments
        assert not direct_mail.is_deletion_protected
        assert mail.has_attachments
        assert mail.has_protected_attachments
        assert mail.attachments["qiannv_guest"]["role"] == "yan"
        assert "燕赤霞" in mail.get_attachment_summary()
        with pytest.raises(ProtectedError):
            mail.delete()
        with pytest.raises(GuestCapacityFullError):
            claim_message_attachments(mail)
        with pytest.raises(GuestCapacityFullError):
            claim_pending(manor, "yan")
    progress.refresh_from_db()
    mail.refresh_from_db()
    assert progress.xiaoqian_obtained and not progress.xiaoqian_pending
    assert progress.yan_obtained and progress.yan_pending
    assert not mail.is_claimed and mail.is_deletion_protected
    summary = claim_message_attachments(mail)
    assert summary == {"qiannv_guest_燕赤霞": 1}
    mail.refresh_from_db()
    assert mail.is_claimed and not mail.is_deletion_protected
    with pytest.raises(GuestError):
        claim_pending(manor, "yan")
    with pytest.raises(GuestError):
        claim_pending(manor, "ning")
    progress.refresh_from_db()
    assert not progress.yan_pending
    assert not grant_or_reserve(manor, progress, "xiaoqian")
    assert manor.guests.filter(template__key__in=[XIAOQIAN_KEY, YAN_KEY]).count() == 2
