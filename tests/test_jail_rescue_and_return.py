"""俘虏解救归还、裸装快照防刷属性、24 小时邮件附件领取/过期与 Bot 48h 销毁端到端测试。"""

from __future__ import annotations

import random
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone

from core.exceptions import GameError
from gameplay.constants import BuildingKeys
from gameplay.models import (
    BotProfile,
    Building,
    BuildingType,
    InventoryItem,
    ItemTemplate,
    JailInteractionLog,
    JailPrisoner,
    Message,
    RaidRun,
)
from gameplay.services.jail import recruit_prisoner, release_prisoner
from gameplay.services.manor.core import ensure_manor
from gameplay.services.raid.combat import capture as capture_service
from gameplay.services.utils.messages import claim_all_message_attachments, claim_message_attachments, delete_messages
from gameplay.tasks.maintenance import cleanup_expired_jail_prisoners_task
from gameplay.tasks.virtual_players import cleanup_virtual_player_jail_task
from guests.models import GearItem, GearSlot, GearTemplate, Guest, GuestSkill, GuestStatus, GuestTemplate, Skill
from guests.services.equipment import equip_guest

pytestmark = pytest.mark.django_db


def _set_building(manor, key: str, level: int, name: str = "") -> None:
    bt, _ = BuildingType.objects.get_or_create(key=key, defaults={"name": name or key})
    Building.objects.update_or_create(manor=manor, building_type=bt, defaults={"level": level})
    manor.invalidate_building_cache()


def _fill_manor_guests(manor, count: int, *, status: str = GuestStatus.IDLE, prefix: str = "filler") -> list[Guest]:
    tpl, _ = GuestTemplate.objects.get_or_create(
        key=f"{prefix}_tpl",
        defaults={"name": "占位门客", "rarity": "green", "archetype": "military"},
    )
    return [
        Guest.objects.create(manor=manor, template=tpl, custom_name=f"{prefix}{idx}", status=status)
        for idx in range(count)
    ]


def test_capture_strips_gear_bonuses_and_rescue_restores_exact_level_stats_and_skills(django_user_model, settings):
    settings.RAID_DEFENDER_DEFEAT_CAPTURE_RATE = 1.0
    settings.RAID_THIRD_PARTY_PRISONER_STEAL_RATE = 0.0

    attacker = ensure_manor(django_user_model.objects.create_user(username="snap_captor"))
    defender = ensure_manor(django_user_model.objects.create_user(username="snap_owner"))
    _set_building(attacker, BuildingKeys.JAIL, 2, "监牢")
    _set_building(defender, BuildingKeys.JAIL, 0, "监牢")

    tpl = GuestTemplate.objects.create(
        key="snap_hero_tpl",
        name="精锐名将",
        rarity="purple",
        archetype="military",
        base_attack=120,
        base_intellect=80,
        base_defense=100,
        base_agility=95,
        base_luck=55,
    )
    book_skill = Skill.objects.create(key="snap_book_skill", name="绝世剑法", rarity="purple")
    tpl_skill = Skill.objects.create(key="snap_tpl_skill", name="铁壁阵", rarity="blue")
    guest = Guest.objects.create(
        manor=defender,
        template=tpl,
        level=72,
        experience=4567,
        custom_name="自定义战神",
        force=420,
        intellect=210,
        defense_stat=315,
        agility=280,
        luck=60,
        loyalty=92,
        attribute_points=14,
        initial_force=125,
        initial_intellect=82,
        initial_defense=102,
        initial_agility=98,
        allocated_force=40,
        allocated_intellect=10,
        allocated_defense=25,
        allocated_agility=15,
        xisuidan_used=6,
        rarity_pill_used=True,
        avatar_asset_key="avatars/hero_custom.webp",
        super_disguise_applied=True,
        original_avatar_asset_key="",
        status=GuestStatus.IDLE,
    )
    GuestSkill.objects.create(guest=guest, skill=tpl_skill, source=GuestSkill.Source.TEMPLATE)
    GuestSkill.objects.create(guest=guest, skill=book_skill, source=GuestSkill.Source.BOOK)

    # 穿戴一件带武力与套装加成的装备，确保退装后快照不会把装备属性“焊死”到门客身上
    gear_item_tpl, _ = ItemTemplate.objects.get_or_create(
        key="snap_blade",
        defaults={"name": "破阵刀", "effect_type": "equipment"},
    )
    gear_tpl = GearTemplate.objects.create(
        key="snap_blade",
        name="破阵刀",
        slot=GearSlot.WEAPON,
        rarity="purple",
        attack_bonus=150,
        defense_bonus=20,
        extra_stats={"force": 35, "luck": 8},
    )
    gear_item = GearItem.objects.create(manor=defender, template=gear_tpl)
    equip_guest(gear_item, guest)
    guest.refresh_from_db()
    assert guest.force == 455
    assert guest.luck == 68
    assert guest.attack_bonus == 150

    capture_run = RaidRun.objects.create(attacker=attacker, defender=defender)
    capture_report = SimpleNamespace(winner="attacker", defender_team=[{"guest_id": guest.pk}], attacker_team=[])
    outcomes = capture_service._resolve_raid_capture_outcomes(capture_run, capture_report, True, rng=random.Random(1))
    assert "capture" in outcomes
    assert outcomes["capture"]["returned_gear_count"] == 1
    assert not Guest.objects.filter(pk=guest.pk).exists()
    assert InventoryItem.objects.filter(manor=defender, template=gear_item_tpl, quantity=1).exists()
    assert not GearItem.objects.filter(manor=defender, guest__isnull=False).exists()

    prisoner = JailPrisoner.objects.get(captor=attacker, original_manor=defender, status=JailPrisoner.Status.HELD)
    # 快照必须是裸装数值（420 / 60），绝不能包含装备的 +35 武力和 +8 运势
    assert prisoner.guest_snapshot["force"] == 420
    assert prisoner.guest_snapshot["luck"] == 60
    assert prisoner.guest_snapshot["level"] == 72

    # 模拟敌方招降压低了心防，验证反攻解救后仍恢复原主原忠诚 92 与全部养成
    prisoner.loyalty = 35
    prisoner.save(update_fields=["loyalty"])

    # 原主反攻获胜（即使原主没有建监牢也可 100% 解救）
    rescue_run = RaidRun.objects.create(attacker=defender, defender=attacker)
    rescue_report = SimpleNamespace(winner="attacker", defender_team=[], attacker_team=[])
    rescue_outcomes = capture_service._resolve_raid_capture_outcomes(
        rescue_run, rescue_report, True, rng=random.Random(1)
    )
    assert rescue_outcomes["rescue"]["source"] == "rescue_own"
    assert rescue_outcomes["rescue"]["destination"] == "manor"

    restored = Guest.objects.get(manor=defender, template=tpl)
    assert restored.level == 72
    assert restored.experience == 4567
    assert restored.custom_name == "自定义战神"
    assert restored.force == 420
    assert restored.intellect == 210
    assert restored.defense_stat == 315
    assert restored.agility == 280
    assert restored.luck == 60
    assert restored.attack_bonus == 0
    assert restored.defense_bonus == 0
    assert restored.loyalty == 92
    assert restored.attribute_points == 14
    assert restored.allocated_force == 40
    assert restored.xisuidan_used == 6
    assert restored.rarity_pill_used is True
    assert restored.avatar_asset_key == "avatars/hero_custom.webp"
    assert restored.super_disguise_applied is True
    assert list(restored.guest_skills.order_by("id").values_list("skill__key", "source")) == [
        ("snap_tpl_skill", GuestSkill.Source.TEMPLATE),
        ("snap_book_skill", GuestSkill.Source.BOOK),
    ]


def test_release_returns_to_xiaoyao_when_juxian_full_and_mail_attachment_when_both_full(django_user_model):
    captor = ensure_manor(django_user_model.objects.create_user(username="ret_route_captor"))
    owner = ensure_manor(django_user_model.objects.create_user(username="ret_route_owner"))
    _set_building(owner, BuildingKeys.XIAOYAO_SHANZHUANG, 1, "逍遥山庄")

    # 1. 聚贤庄满、逍遥山庄有 1 空位 -> 释放后直接归入逍遥山庄（VACATION）
    _fill_manor_guests(owner, owner.guest_capacity, status=GuestStatus.IDLE, prefix="jx")
    tpl1 = GuestTemplate.objects.create(key="ret_xiaoyao_tpl", name="归闲归队门客", rarity="blue")
    p1 = JailPrisoner.objects.create(
        captor=captor,
        original_manor=owner,
        guest_template=tpl1,
        original_guest_name="归闲归队门客",
        original_level=33,
        loyalty=40,
        captured_loyalty=85,
        status=JailPrisoner.Status.HELD,
    )
    release_prisoner(captor, p1.pk)
    p1.refresh_from_db()
    assert p1.status == JailPrisoner.Status.RETURNED
    returned_vac = Guest.objects.get(manor=owner, template=tpl1)
    assert returned_vac.status == GuestStatus.VACATION
    assert returned_vac.level == 33

    # 2. 现在聚贤庄和逍遥山庄均满 -> 释放后转 24 小时邮件附件
    tpl2 = GuestTemplate.objects.create(key="ret_mail_tpl", name="暂存邮件门客", rarity="purple")
    book_skill = Skill.objects.create(key="ret_mail_skill", name="疾风步", rarity="blue")
    p2 = JailPrisoner.objects.create(
        captor=captor,
        original_manor=owner,
        guest_template=tpl2,
        original_guest_name="暂存邮件门客",
        original_level=58,
        loyalty=45,
        captured_loyalty=90,
        guest_snapshot={
            "version": 1,
            "template_id": tpl2.id,
            "template_key": tpl2.key,
            "level": 58,
            "experience": 123,
            "custom_name": "暂存邮件门客",
            "force": 300,
            "intellect": 200,
            "defense_stat": 220,
            "agility": 250,
            "luck": 55,
            "loyalty": 90,
            "skills": [{"skill_key": book_skill.key, "source": GuestSkill.Source.BOOK}],
        },
        status=JailPrisoner.Status.HELD,
    )
    release_prisoner(captor, p2.pk)
    p2.refresh_from_db()
    assert p2.status == JailPrisoner.Status.PENDING_RETURN
    assert p2.return_expires_at is not None
    mail = p2.return_message
    assert mail is not None
    assert mail.has_attachments is True
    assert mail.has_protected_attachments is True

    # 满员时领取失败，保留未领取状态
    with pytest.raises(GameError, match="聚贤庄与逍遥山庄均已满员"):
        claim_message_attachments(mail)
    mail.refresh_from_db()
    assert mail.is_claimed is False

    # 腾出 1 个聚贤庄空位后，一键领取或单封领取均可成功还原等级与技能
    owner.guests.filter(status=GuestStatus.IDLE).first().delete()
    bulk_result = claim_all_message_attachments(owner)
    assert bulk_result.claimed_count == 1
    assert bulk_result.failed_count == 0
    mail.refresh_from_db()
    p2.refresh_from_db()
    assert mail.is_claimed is True
    assert mail.is_deletion_protected is False
    assert p2.status == JailPrisoner.Status.RETURNED
    restored = Guest.objects.get(manor=owner, template=tpl2)
    assert restored.level == 58
    assert restored.force == 300
    assert list(restored.guest_skills.values_list("skill__key", flat=True)) == [book_skill.key]


def test_pending_return_mail_auto_expires_after_24_hours_and_unlocks_deletion(django_user_model):
    captor = ensure_manor(django_user_model.objects.create_user(username="exp24_captor"))
    owner = ensure_manor(django_user_model.objects.create_user(username="exp24_owner"))
    _fill_manor_guests(owner, owner.guest_capacity, status=GuestStatus.IDLE, prefix="exp24_fill")
    tpl = GuestTemplate.objects.create(key="exp24_target_tpl", name="超时释放门客", rarity="green")
    prisoner = JailPrisoner.objects.create(
        captor=captor,
        original_manor=owner,
        guest_template=tpl,
        original_guest_name="超时释放门客",
        original_level=20,
        loyalty=50,
        captured_loyalty=70,
        status=JailPrisoner.Status.HELD,
    )
    release_prisoner(captor, prisoner.pk)
    prisoner.refresh_from_db()
    mail = prisoner.return_message
    assert mail is not None

    # 未过期前禁止删除
    del_res = delete_messages(owner, [mail.pk])
    assert del_res.deleted_count == 0
    assert del_res.protected_count == 1

    # 24 小时后由定时清理任务自动释放
    summary = cleanup_expired_jail_prisoners_task.run(as_of=(timezone.now() + timedelta(hours=25)).isoformat())
    assert summary["pending_return_released"] == 1
    prisoner.refresh_from_db()
    mail.refresh_from_db()
    assert prisoner.status == JailPrisoner.Status.RELEASED
    assert mail.has_expired_guest_return is True
    assert mail.is_deletion_protected is False
    assert not Guest.objects.filter(manor=owner, template=tpl).exists()

    with pytest.raises(GameError, match="24小时"):
        claim_message_attachments(mail)

    # 过期后允许正常删除邮件
    del_after = delete_messages(owner, [mail.pk])
    assert del_after.deleted_count == 1


def test_bot_jail_keeps_48h_rescue_window_and_destroys_without_returning_after_48h(django_user_model):
    bot_manor = ensure_manor(django_user_model.objects.create_user(username="bot_jail_48h"))
    real_owner = ensure_manor(django_user_model.objects.create_user(username="real_owner_48h"))
    now = timezone.now()
    BotProfile.objects.create(
        manor=bot_manor,
        prestige_band="mid",
        target_prestige_band="mid",
        current_prestige_band="mid",
        growth_seed=1,
        growth_stage=5,
        next_growth_at=now + timedelta(hours=1),
        abandon_at=now + timedelta(days=30),
        retire_at=now + timedelta(days=60),
    )
    tpl = GuestTemplate.objects.create(key="bot_48h_tpl", name="被Bot俘获门客", rarity="blue")
    recent = JailPrisoner.objects.create(
        captor=bot_manor,
        original_manor=real_owner,
        guest_template=tpl,
        original_guest_name="47小时囚徒",
        original_level=40,
        loyalty=80,
        captured_loyalty=80,
        status=JailPrisoner.Status.HELD,
    )
    overdue = JailPrisoner.objects.create(
        captor=bot_manor,
        original_manor=real_owner,
        guest_template=tpl,
        original_guest_name="49小时囚徒",
        original_level=45,
        loyalty=80,
        captured_loyalty=80,
        status=JailPrisoner.Status.HELD,
    )
    JailPrisoner.objects.filter(pk=recent.pk).update(captured_at=now - timedelta(hours=47))
    JailPrisoner.objects.filter(pk=overdue.pk).update(captured_at=now - timedelta(hours=49))

    payload = cleanup_virtual_player_jail_task.run()
    assert payload["released"] == 1
    recent.refresh_from_db()
    overdue.refresh_from_db()
    assert recent.status == JailPrisoner.Status.HELD
    assert overdue.status == JailPrisoner.Status.RELEASED
    # Bot 清理直接销毁，绝不归还给原主也不发归还附件邮件
    assert not Guest.objects.filter(manor=real_owner, template=tpl).exists()
    assert not Message.objects.filter(manor=real_owner, title__contains="归还").exists()


def test_vacation_guest_remains_capturable_on_defender_defeat(django_user_model, settings):
    settings.RAID_DEFENDER_DEFEAT_CAPTURE_RATE = 1.0
    attacker = ensure_manor(django_user_model.objects.create_user(username="vac_cap_att"))
    defender = ensure_manor(django_user_model.objects.create_user(username="vac_cap_def"))
    _set_building(attacker, BuildingKeys.JAIL, 1, "监牢")
    tpl = GuestTemplate.objects.create(key="vac_cap_tpl", name="归闲门客", rarity="green")
    vac_guest = Guest.objects.create(manor=defender, template=tpl, level=25, status=GuestStatus.VACATION)

    run = RaidRun.objects.create(attacker=attacker, defender=defender)
    report = SimpleNamespace(winner="attacker", defender_team=[], attacker_team=[])
    outcomes = capture_service._resolve_raid_capture_outcomes(run, report, True, rng=random.Random(1))

    assert "capture" in outcomes
    assert outcomes["capture"]["template_key"] == tpl.key
    assert not Guest.objects.filter(pk=vac_guest.pk).exists()
    assert JailPrisoner.objects.filter(captor=attacker, original_manor=defender, guest_template=tpl).exists()


def test_transferred_prisoner_allows_new_captor_same_day_recruitment(django_user_model, settings):
    settings.RAID_DEFENDER_DEFEAT_CAPTURE_RATE = 0.0
    settings.RAID_THIRD_PARTY_PRISONER_STEAL_RATE = 1.0
    old_captor = ensure_manor(django_user_model.objects.create_user(username="iso_old_captor"))
    new_captor = ensure_manor(django_user_model.objects.create_user(username="iso_new_captor"))
    original = ensure_manor(django_user_model.objects.create_user(username="iso_original"))
    _set_building(old_captor, BuildingKeys.JAIL, 2, "监牢")
    _set_building(new_captor, BuildingKeys.JAIL, 2, "监牢")

    tpl = GuestTemplate.objects.create(key="iso_tpl", name="换主囚徒", rarity="green")
    prisoner = JailPrisoner.objects.create(
        captor=old_captor,
        original_manor=original,
        guest_template=tpl,
        original_guest_name="换主囚徒",
        original_level=10,
        loyalty=25,
        captured_loyalty=25,
        status=JailPrisoner.Status.HELD,
    )
    gold, _ = ItemTemplate.objects.get_or_create(key="gold_bar", defaults={"name": "金条", "effect_type": "tool"})
    InventoryItem.objects.create(
        manor=new_captor, template=gold, quantity=5, storage_location=InventoryItem.StorageLocation.WAREHOUSE
    )
    # 前任关押方今日已尝试收编失败
    JailInteractionLog.objects.create(
        prisoner=prisoner,
        captor=old_captor,
        method="recruitment",
        usage_date=timezone.localdate(),
        attempt_scope="recruitment",
        heart_before=25,
        heart_after=25,
        affinity_before=0,
        affinity_after=0,
        outcome=JailInteractionLog.Outcome.FAILED,
        copy_key="recruit.fail",
    )

    run = RaidRun.objects.create(attacker=new_captor, defender=old_captor)
    report = SimpleNamespace(winner="attacker", defender_team=[], attacker_team=[])
    outcomes = capture_service._resolve_raid_capture_outcomes(run, report, True, rng=random.Random(1))
    assert outcomes["third_party_capture"]["prisoner_id"] == prisoner.pk

    # 新主当日可以正常尝试归附，不受前任当日记录锁死
    result = recruit_prisoner(
        new_captor, prisoner.pk, rng=SimpleNamespace(randint=lambda a, b: 1, choice=lambda s: s[0])
    )
    assert result.recruited is True


def test_cleanup_expired_pending_return_locks_message_before_prisoner_and_handles_missing_message(
    django_user_model, monkeypatch
):
    from django.db.models.query import QuerySet

    from gameplay.services.jail_return import cleanup_expired_pending_return_prisoners

    captor = ensure_manor(django_user_model.objects.create_user(username="lock_ord_captor"))
    owner = ensure_manor(django_user_model.objects.create_user(username="lock_ord_owner"))
    tpl = GuestTemplate.objects.create(key="lock_ord_tpl", name="锁序测试门客", rarity="green")
    past = timezone.now() - timedelta(hours=25)

    msg = Message.objects.create(
        manor=owner,
        kind=Message.Kind.SYSTEM,
        title="归还邮件",
        attachments={"guest_return": {"prisoner_id": 1, "expired": False}},
    )
    p_with_msg = JailPrisoner.objects.create(
        captor=owner,
        original_manor=owner,
        guest_template=tpl,
        original_guest_name="带邮件囚徒",
        original_level=10,
        loyalty=50,
        captured_loyalty=50,
        status=JailPrisoner.Status.PENDING_RETURN,
        return_expires_at=past,
        return_message=msg,
    )
    msg.attachments = {"guest_return": {"prisoner_id": p_with_msg.pk, "expired": False}}
    msg.save(update_fields=["attachments"])

    p_no_msg = JailPrisoner.objects.create(
        captor=captor,
        original_manor=owner,
        guest_template=tpl,
        original_guest_name="无邮件囚徒",
        original_level=10,
        loyalty=50,
        captured_loyalty=50,
        status=JailPrisoner.Status.PENDING_RETURN,
        return_expires_at=past,
        return_message=None,
    )

    claimed_msg = Message.objects.create(
        manor=owner,
        kind=Message.Kind.SYSTEM,
        title="已领取归还邮件",
        attachments={"guest_return": {"prisoner_id": 999999, "expired": False}},
        is_claimed=True,
    )
    p_already_claimed = JailPrisoner.objects.create(
        captor=owner,
        original_manor=owner,
        guest_template=tpl,
        original_guest_name="已领取囚徒",
        original_level=10,
        loyalty=50,
        captured_loyalty=50,
        status=JailPrisoner.Status.RETURNED,
        return_expires_at=past,
        return_message=claimed_msg,
    )

    lock_sequence: list[str] = []
    original_select_for_update = QuerySet.select_for_update

    def _spy_select_for_update(qs, *args, **kwargs):
        lock_sequence.append(qs.model.__name__)
        return original_select_for_update(qs, *args, **kwargs)

    monkeypatch.setattr(QuerySet, "select_for_update", _spy_select_for_update)

    released = cleanup_expired_pending_return_prisoners(as_of=timezone.now())

    assert released == 2
    assert lock_sequence.index("Message") < lock_sequence.index("JailPrisoner")
    p_with_msg.refresh_from_db()
    p_no_msg.refresh_from_db()
    p_already_claimed.refresh_from_db()
    msg.refresh_from_db()
    claimed_msg.refresh_from_db()
    assert p_with_msg.status == JailPrisoner.Status.RELEASED
    assert p_no_msg.status == JailPrisoner.Status.RELEASED
    assert p_already_claimed.status == JailPrisoner.Status.RETURNED
    assert msg.attachments["guest_return"]["expired"] is True
    assert msg.is_deletion_protected is False
    assert claimed_msg.attachments["guest_return"]["expired"] is False


def test_expire_pending_return_prisoner_reuses_locked_message_without_relocking(django_user_model, monkeypatch):
    from django.db import transaction
    from django.db.models.query import QuerySet

    from gameplay.services.jail_return import expire_pending_return_prisoner_locked

    owner = ensure_manor(django_user_model.objects.create_user(username="reuse_lock_msg_owner"))
    tpl = GuestTemplate.objects.create(key="reuse_lock_msg_tpl", name="复用锁门客", rarity="green")
    msg = Message.objects.create(
        manor=owner,
        kind=Message.Kind.SYSTEM,
        title="归还邮件",
        attachments={"guest_return": {"prisoner_id": 1, "expired": False}},
    )
    prisoner = JailPrisoner.objects.create(
        captor=owner,
        original_manor=owner,
        guest_template=tpl,
        original_guest_name="复用锁门客",
        original_level=10,
        loyalty=50,
        captured_loyalty=50,
        status=JailPrisoner.Status.PENDING_RETURN,
        return_expires_at=timezone.now() - timedelta(hours=2),
        return_message=msg,
    )
    message_locks: list[str] = []
    original_select_for_update = QuerySet.select_for_update

    def _spy(qs, *args, **kwargs):
        if qs.model is Message:
            message_locks.append("Message")
        return original_select_for_update(qs, *args, **kwargs)

    with transaction.atomic():
        locked_msg = Message.objects.select_for_update().get(pk=msg.pk)
        locked_prisoner = JailPrisoner.objects.select_for_update().get(pk=prisoner.pk)
        monkeypatch.setattr(QuerySet, "select_for_update", _spy)
        assert expire_pending_return_prisoner_locked(locked_prisoner, locked_message=locked_msg) is True

    assert message_locks == []
    msg.refresh_from_db()
    assert msg.attachments["guest_return"]["expired"] is True


def test_capture_aborts_and_rolls_back_partial_gear_return_on_missing_item_template(
    django_user_model, monkeypatch, settings
):
    from core.exceptions import ItemNotFoundError
    from guests.services import equipment as equipment_service

    settings.RAID_DEFENDER_DEFEAT_CAPTURE_RATE = 1.0
    settings.RAID_THIRD_PARTY_PRISONER_STEAL_RATE = 0.0

    attacker = ensure_manor(django_user_model.objects.create_user(username="gear_abort_att"))
    defender = ensure_manor(django_user_model.objects.create_user(username="gear_abort_def"))
    _set_building(attacker, BuildingKeys.JAIL, 2, "监牢")

    tpl = GuestTemplate.objects.create(key="gear_abort_guest", name="退装中断门客", rarity="purple", base_attack=100)
    guest = Guest.objects.create(manor=defender, template=tpl, level=20, force=200, status=GuestStatus.IDLE)
    valid_item_tpl = ItemTemplate.objects.create(key="gear_abort_sword", name="完好长剑", effect_type="equip_weapon")
    sword_tpl = GearTemplate.objects.create(
        key="gear_abort_sword", name="完好长剑", slot=GearSlot.WEAPON, rarity="purple", extra_stats={"force": 30}
    )
    sword = GearItem.objects.create(manor=defender, template=sword_tpl)
    equip_guest(sword, guest)
    guest.refresh_from_db()
    assert guest.force == 230

    original_return = equipment_service.return_guest_gear_to_inventory_locked

    def _return_then_missing(locked_loser, target_guest):
        original_return(locked_loser, target_guest)
        raise ItemNotFoundError("缺失装备模板", item_key="ghost_armor")

    monkeypatch.setattr(equipment_service, "return_guest_gear_to_inventory_locked", _return_then_missing)

    run = RaidRun.objects.create(attacker=attacker, defender=defender)
    report = SimpleNamespace(winner="attacker", defender_team=[{"guest_id": guest.pk}], attacker_team=[])
    outcomes = capture_service._resolve_raid_capture_outcomes(run, report, True, rng=random.Random(1))

    assert "capture" not in outcomes
    guest.refresh_from_db()
    sword.refresh_from_db()
    assert guest.force == 230
    assert sword.guest_id == guest.pk
    assert not InventoryItem.objects.filter(manor=defender, template=valid_item_tpl).exists()
    assert not JailPrisoner.objects.filter(captor=attacker, original_manor=defender).exists()


def test_capture_propagates_database_error_from_gear_return_and_preserves_guest(
    django_user_model, monkeypatch, settings
):
    from django.db import DatabaseError

    from guests.services import equipment as equipment_service

    settings.RAID_DEFENDER_DEFEAT_CAPTURE_RATE = 1.0
    settings.RAID_THIRD_PARTY_PRISONER_STEAL_RATE = 0.0

    attacker = ensure_manor(django_user_model.objects.create_user(username="gear_db_err_att"))
    defender = ensure_manor(django_user_model.objects.create_user(username="gear_db_err_def"))
    _set_building(attacker, BuildingKeys.JAIL, 2, "监牢")

    tpl = GuestTemplate.objects.create(key="gear_db_err_guest", name="数据库异常门客", rarity="green")
    guest = Guest.objects.create(manor=defender, template=tpl, level=15, status=GuestStatus.IDLE)

    monkeypatch.setattr(
        equipment_service,
        "return_guest_gear_to_inventory_locked",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(DatabaseError("db lost during gear return")),
    )

    run = RaidRun.objects.create(attacker=attacker, defender=defender)
    report = SimpleNamespace(winner="attacker", defender_team=[{"guest_id": guest.pk}], attacker_team=[])
    with pytest.raises(DatabaseError, match="db lost during gear return"):
        capture_service._resolve_raid_capture_outcomes(run, report, True, rng=random.Random(1))

    assert Guest.objects.filter(pk=guest.pk).exists()
    assert not JailPrisoner.objects.filter(captor=attacker, original_manor=defender).exists()


def test_real_captor_30d_expiration_destroys_without_returning_and_without_notice(django_user_model):
    from gameplay.services.jail_expiration import JAIL_MAX_HOLD_DURATION

    captor = ensure_manor(django_user_model.objects.create_user(username="exp30_captor"))
    owner = ensure_manor(django_user_model.objects.create_user(username="exp30_owner"))
    tpl = GuestTemplate.objects.create(key="exp30_destroy_tpl", name="期满销毁门客", rarity="purple")
    prisoner = JailPrisoner.objects.create(
        captor=captor,
        original_manor=owner,
        guest_template=tpl,
        original_guest_name="期满销毁门客",
        original_level=60,
        loyalty=45,
        captured_loyalty=85,
        status=JailPrisoner.Status.HELD,
    )
    as_of = timezone.now()
    JailPrisoner.objects.filter(pk=prisoner.pk).update(captured_at=as_of - JAIL_MAX_HOLD_DURATION)

    summary = cleanup_expired_jail_prisoners_task.run(as_of=as_of.isoformat())
    assert summary["released"] >= 1
    prisoner.refresh_from_db()
    assert prisoner.status == JailPrisoner.Status.RELEASED
    assert prisoner.return_message_id is None
    assert not Guest.objects.filter(manor=owner, template=tpl).exists()
    assert not Message.objects.filter(manor=owner).exists()


def test_release_duplicate_guest_sends_mail_with_duplicate_hint_and_blocks_claim(django_user_model):
    captor = ensure_manor(django_user_model.objects.create_user(username="dup_ret_captor"))
    owner = ensure_manor(django_user_model.objects.create_user(username="dup_ret_owner"))
    tpl = GuestTemplate.objects.create(key="dup_ret_tpl", name="蜡笔小新测试", rarity="purple")
    new_guest = Guest.objects.create(manor=owner, template=tpl, level=1, status=GuestStatus.IDLE)
    prisoner = JailPrisoner.objects.create(
        captor=captor,
        original_manor=owner,
        guest_template=tpl,
        original_guest_name="蜡笔小新测试",
        original_level=42,
        loyalty=55,
        captured_loyalty=88,
        status=JailPrisoner.Status.HELD,
    )

    release_prisoner(captor, prisoner.pk)
    prisoner.refresh_from_db()
    assert prisoner.status == JailPrisoner.Status.PENDING_RETURN
    mail = prisoner.return_message
    assert mail is not None
    assert "因庄园当前已拥有同名或同系门客「蜡笔小新测试」，暂无法直接入驻，已通过消息附件暂存。" in mail.body
    assert "先处理重复门客后再领取附件" in mail.body
    assert "腾出空位并领取附件" not in mail.body

    with pytest.raises(GameError, match="请先处理重复门客后再领取"):
        claim_message_attachments(mail)

    new_guest.delete()
    claim_message_attachments(mail)
    prisoner.refresh_from_db()
    assert prisoner.status == JailPrisoner.Status.RETURNED
    restored = Guest.objects.get(manor=owner, template=tpl)
    assert restored.level == 42
