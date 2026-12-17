from __future__ import annotations

import pytest
from django.db import transaction
from django.db.models.deletion import Collector, ProtectedError

from gameplay.models import Message
from gameplay.services.manor.core import ensure_manor


def _protected_message(manor, title: str = "protected message") -> Message:
    return Message.objects.create(
        manor=manor,
        kind=Message.Kind.REWARD,
        title=title,
        attachments={"resources": {"silver": 1}},
    )


@pytest.mark.django_db
def test_direct_message_delete_rejects_unclaimed_attachment(django_user_model):
    user = django_user_model.objects.create_user(username="direct_message_delete", password="pass123")
    manor = ensure_manor(user)
    protected = _protected_message(manor)

    with pytest.raises(ProtectedError, match="未领取附件消息"):
        with transaction.atomic():
            protected.delete()

    assert Message.objects.filter(pk=protected.pk).exists() is True


@pytest.mark.django_db
def test_stale_message_instance_delete_reloads_locked_database_state(django_user_model):
    user = django_user_model.objects.create_user(username="stale_message_delete", password="pass123")
    manor = ensure_manor(user)
    stale_message = Message.objects.create(
        manor=manor,
        kind=Message.Kind.SYSTEM,
        title="stale plain message",
    )
    Message.objects.filter(pk=stale_message.pk).update(
        attachments={"resources": {"silver": 1}},
        is_claimed=False,
        is_deletion_protected=True,
    )

    with pytest.raises(ProtectedError, match="未领取附件消息"):
        stale_message.delete()

    persisted = Message.objects.get(pk=stale_message.pk)
    assert persisted.has_protected_attachments is True


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("delete_path", ["queryset", "cascade"])
def test_collector_delete_reloads_state_changed_after_collection(
    django_user_model,
    monkeypatch,
    delete_path,
):
    user = django_user_model.objects.create_user(
        username=f"collector_stale_message_{delete_path}",
        password="pass123",
    )
    manor = ensure_manor(user)
    message = Message.objects.create(
        manor=manor,
        kind=Message.Kind.SYSTEM,
        title=f"collector stale message {delete_path}",
    )
    original_delete = Collector.delete
    protection_injected = False

    def delete_after_protection(collector):
        nonlocal protection_injected
        collected_message_ids = {instance.pk for instance in collector.data.get(Message, ())}
        if message.pk in collected_message_ids:
            Message.objects.filter(pk=message.pk).update(
                attachments={"resources": {"silver": 1}},
                is_claimed=False,
                is_deletion_protected=True,
            )
            protection_injected = True
        return original_delete(collector)

    monkeypatch.setattr(Collector, "delete", delete_after_protection)

    with pytest.raises(ProtectedError, match="未领取附件消息"):
        if delete_path == "queryset":
            Message.objects.filter(pk=message.pk).delete()
        else:
            manor.delete()

    assert protection_injected is True
    persisted = Message.objects.get(pk=message.pk)
    assert persisted.has_protected_attachments is True
    assert type(manor).objects.filter(pk=manor.pk).exists() is True


@pytest.mark.django_db
def test_manor_delete_rejects_cascade_with_unclaimed_attachment(django_user_model):
    user = django_user_model.objects.create_user(username="manor_message_delete", password="pass123")
    manor = ensure_manor(user)
    protected = _protected_message(manor)

    with pytest.raises(ProtectedError, match="未领取附件消息"):
        with transaction.atomic():
            manor.delete()

    assert type(manor).objects.filter(pk=manor.pk).exists() is True
    assert Message.objects.filter(pk=protected.pk).exists() is True


@pytest.mark.django_db
def test_user_delete_rejects_collector_with_unclaimed_attachment(django_user_model):
    user = django_user_model.objects.create_user(username="user_message_delete", password="pass123")
    manor = ensure_manor(user)
    protected = _protected_message(manor)

    with pytest.raises(ProtectedError, match="未领取附件消息"):
        with transaction.atomic():
            user.delete()

    assert django_user_model.objects.filter(pk=user.pk).exists() is True
    assert Message.objects.filter(pk=protected.pk).exists() is True


@pytest.mark.django_db
def test_manor_delete_allows_plain_and_claimed_attachment_messages(django_user_model):
    user = django_user_model.objects.create_user(username="allowed_message_cascade", password="pass123")
    manor = ensure_manor(user)
    plain = Message.objects.create(manor=manor, kind=Message.Kind.SYSTEM, title="plain message")
    claimed = Message.objects.create(
        manor=manor,
        kind=Message.Kind.REWARD,
        title="claimed message",
        attachments={"items": {"claimed_item": 1}},
        is_claimed=True,
    )

    manor.delete()

    assert type(manor).objects.filter(pk=manor.pk).exists() is False
    assert Message.objects.filter(pk__in=[plain.pk, claimed.pk]).exists() is False


@pytest.mark.django_db
def test_expire_stale_hermit_messages_ignores_unrelated_reward_mails_and_already_expired_mixed(django_user_model):
    from datetime import timedelta

    from django.utils import timezone

    from gameplay.services.utils.messages import expire_stale_hermit_messages

    user = django_user_model.objects.create_user(username="hermit_expiry_batch", password="pass123")
    manor = ensure_manor(user)
    now = timezone.now()

    # 制造超过 200 封无关奖励邮件，验证不会饿死排在其后的隐士邮件过期清理。
    Message.objects.bulk_create(
        [
            Message(
                manor=manor,
                kind=Message.Kind.REWARD,
                title=f"普通奖励邮件 {idx}",
                attachments={"resources": {"silver": 10}},
                is_claimed=False,
                is_deletion_protected=True,
            )
            for idx in range(215)
        ]
    )

    already_expired_mixed = Message.objects.create(
        manor=manor,
        kind=Message.Kind.REWARD,
        title="已标记过期混合邮件",
        attachments={
            "resources": {"silver": 500},
            "hermit_guest": {
                "template_key": "hero_jiang_ziya",
                "guest_name": "姜尚",
                "expires_at": (now - timedelta(days=2)).isoformat(),
                "expired": True,
            },
        },
    )
    newly_expired_pure = Message.objects.create(
        manor=manor,
        kind=Message.Kind.REWARD,
        title="新过期纯隐士邮件",
        attachments={
            "hermit_guest": {
                "template_key": "hero_jiang_ziya",
                "guest_name": "姜尚",
                "expires_at": (now - timedelta(hours=1)).isoformat(),
            }
        },
    )
    # 模拟此前以未过期状态落库、随后自然过期的删除保护标记。
    Message.objects.filter(pk=newly_expired_pure.pk).update(is_deletion_protected=True)

    newly_expired_mixed = Message.objects.create(
        manor=manor,
        kind=Message.Kind.REWARD,
        title="新过期混合隐士邮件",
        attachments={
            "resources": {"silver": 300},
            "hermit_guest": {
                "template_key": "hero_wang_xu",
                "guest_name": "王诩",
                "expires_at": (now - timedelta(minutes=30)).isoformat(),
            },
        },
    )
    assert already_expired_mixed.is_deletion_protected is True
    assert newly_expired_mixed.is_deletion_protected is True

    first_run = expire_stale_hermit_messages(now=now, limit=200)
    assert first_run == 2

    newly_expired_pure.refresh_from_db()
    newly_expired_mixed.refresh_from_db()
    assert newly_expired_pure.attachments["hermit_guest"]["expired"] is True
    assert newly_expired_pure.is_deletion_protected is False
    assert newly_expired_mixed.attachments["hermit_guest"]["expired"] is True
    assert newly_expired_mixed.is_deletion_protected is True

    # 再次调用不得重复重写已标记 expired=True 的混合附件邮件。
    second_run = expire_stale_hermit_messages(now=now, limit=200)
    assert second_run == 0


@pytest.mark.django_db
def test_delete_expired_messages_dry_run_counts_naturally_expired_pure_hermit_mail(django_user_model):
    from datetime import timedelta

    from django.utils import timezone

    from gameplay.services.utils.messages import delete_expired_messages

    user = django_user_model.objects.create_user(username="hermit_dry_run_user", password="pass123")
    manor = ensure_manor(user)
    now = timezone.now()
    old_created_at = now - timedelta(days=40)
    cutoff = now - timedelta(days=30)

    expired_pure = Message.objects.create(
        manor=manor,
        kind=Message.Kind.REWARD,
        title="自然过期纯隐士邮件",
        attachments={
            "hermit_guest": {
                "template_key": "hero_jiang_ziya",
                "guest_name": "姜尚",
                "expires_at": (now - timedelta(days=5)).isoformat(),
            }
        },
    )
    active_pure = Message.objects.create(
        manor=manor,
        kind=Message.Kind.REWARD,
        title="未过期纯隐士邮件",
        attachments={
            "hermit_guest": {
                "template_key": "hero_wang_xu",
                "guest_name": "王诩",
                "expires_at": (now + timedelta(days=5)).isoformat(),
            }
        },
    )
    Message.objects.filter(pk__in=[expired_pure.pk, active_pure.pk]).update(
        created_at=old_created_at,
        is_deletion_protected=True,
    )

    dry_res = delete_expired_messages(cutoff, dry_run=True)
    assert dry_res.deleted_count == 1
    assert dry_res.protected_count == 1
    # dry_run 不得修改数据库状态
    expired_pure.refresh_from_db()
    assert expired_pure.is_deletion_protected is True

    real_res = delete_expired_messages(cutoff, dry_run=False)
    assert real_res == dry_res
    assert Message.objects.filter(pk=expired_pure.pk).exists() is False
    assert Message.objects.filter(pk=active_pure.pk).exists() is True
