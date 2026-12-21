"""针对物品道具、门客招募、踢馆及跨模块联动的审计修复回归测试。"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.contrib.auth import get_user_model
from django.db import DatabaseError, IntegrityError
from django.test import RequestFactory
from django.utils import timezone

from battle.models import BattleReport, TroopTemplate
from battle.random_context import RNG_STREAM_CAPTURE, BattleRandomContext
from core.config import BUILDING_KEYS
from core.exceptions import (
    PeaceShieldUnavailableError,
    RaidRetreatStateError,
    RaidStartError,
    RecruitmentCandidateStateError,
    RecruitmentError,
    ScoutRetreatStateError,
    ScoutStartError,
    WorldUniqueGuestError,
)
from gameplay.constants import PVPConstants
from gameplay.models import (
    BotProfile,
    BotRetaliationPlan,
    InventoryItem,
    ItemTemplate,
    JailPrisoner,
    Manor,
    PlayerTroop,
    RaidRun,
    ScoutRecord,
    TemporaryGuestOccupation,
)
from gameplay.selectors.recruitment import get_recruitment_hall_context
from gameplay.selectors.warehouse import get_warehouse_context
from gameplay.services.action_points import ACTION_POINT_EXPEDITION_COST, get_current_action_points
from gameplay.services.inventory.guest_items import use_super_guest_disguise_card
from gameplay.services.inventory.use import use_inventory_item
from gameplay.services.jail_return import deliver_prisoner_back_to_original_manor_locked
from gameplay.services.manor.core import ensure_manor
from gameplay.services.raid import protection as raid_protection
from gameplay.services.raid import scout as scout_service
from gameplay.services.raid.combat import battle as combat_battle
from gameplay.services.raid.combat import capture as raid_capture
from gameplay.services.raid.combat import refresh_flow as raid_refresh_flow
from gameplay.services.raid.combat import retreat as combat_retreat
from gameplay.services.raid.combat import runs as combat_runs
from gameplay.services.raid.combat.raid_inputs import _validate_and_normalize_raid_inputs
from gameplay.services.virtual_player_raids import executor as vp_executor
from gameplay.services.virtual_player_raids.config import VirtualPlayerRaidConfig
from gameplay.services.work import refresh_work_assignments
from guests.constants import RARITY_CONVERSION_TEMPLATE_KEY_PREFIX, SUPER_GUEST_DISGUISE_HP_BONUS
from guests.models import (
    GearItem,
    GearSlot,
    GearTemplate,
    Guest,
    GuestRarity,
    GuestRecruitment,
    GuestStatus,
    GuestTemplate,
    RecruitmentCandidate,
    RecruitmentPool,
    RecruitmentPoolEntry,
    WorldUniqueGuest,
)
from guests.services import custom_guest as custom_guest_service
from guests.services import recruitment as recruitment_service
from guests.services import recruitment_guests as recruitment_guests_service
from guests.services import recruitment_queries, recruitment_templates
from guests.services import world_unique as world_unique_service
from guests.tasks import scan_guest_recruitments
from guests.views.recruit_responses import _format_failed_candidate_message
from guilds.models import Guild, GuildMember, GuildRaidRun
from guilds.services import guild_raids

User = get_user_model()


def _create_manor(username: str, *, silver: int = 500_000, prestige: int = 50_000) -> Manor:
    user = User.objects.create_user(username=username, password="pass123")
    manor = ensure_manor(user)
    manor.silver = silver
    manor.prestige = prestige
    manor.newbie_protection_until = None
    manor.peace_shield_until = None
    manor.save(update_fields=["silver", "prestige", "newbie_protection_until", "peace_shield_until"])
    return manor


# ---------------------------------------------------------------------------
# 一、跨模块联动修复（#1 吕布卷轴、#2 超级易容+800血、#3 蓝转紫被俘还原）
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_lvbu_scroll_rejects_newbie_protection_and_clears_peace_shield():
    manor = _create_manor("audit_lvbu_shield_owner")
    lubu_tpl, _ = GuestTemplate.objects.get_or_create(
        key=world_unique_service.WORLD_UNIQUE_LUBU_TEMPLATE_KEY,
        defaults={
            "name": "吕布",
            "rarity": GuestRarity.ORANGE,
            "archetype": "military",
            "recruitable": False,
            "is_world_unique": True,
        },
    )
    if not lubu_tpl.is_world_unique:
        lubu_tpl.is_world_unique = True
        lubu_tpl.save(update_fields=["is_world_unique"])

    scroll_tpl, _ = ItemTemplate.objects.get_or_create(
        key=world_unique_service.WORLD_UNIQUE_LUBU_SCROLL_ITEM_KEY,
        defaults={
            "name": "吕布招募卷轴",
            "effect_type": ItemTemplate.EffectType.TOOL,
            "is_usable": True,
            "effect_payload": {
                "action": "summon_guest",
                "exclusive_template_keys": [lubu_tpl.key],
                "choices": [{"template_key": lubu_tpl.key, "weight": 100}],
            },
        },
    )
    scroll = InventoryItem.objects.create(manor=manor, template=scroll_tpl, quantity=2)

    # 新手保护期内拒绝召唤且不消耗卷轴
    manor.newbie_protection_until = timezone.now() + timedelta(hours=24)
    manor.save(update_fields=["newbie_protection_until"])
    with pytest.raises(WorldUniqueGuestError, match="新手保护期"):
        use_inventory_item(scroll, manor=manor)
    scroll.refresh_from_db()
    assert scroll.quantity == 2

    # 免战牌期内允许召唤，且自动清除当前免战牌
    manor.newbie_protection_until = None
    manor.peace_shield_until = timezone.now() + timedelta(days=3)
    manor.save(update_fields=["newbie_protection_until", "peace_shield_until"])
    result = use_inventory_item(scroll, manor=manor)
    manor.refresh_from_db()
    scroll.refresh_from_db()
    assert result["已解除免战"] is True
    assert "已自动解除当前免战保护" in result["_message"]
    assert manor.peace_shield_until is None
    assert scroll.quantity == 1
    assert manor.guests.filter(template=lubu_tpl).exists()


@pytest.mark.django_db
def test_super_disguise_hp_bonus_preserved_after_geared_capture_and_return(monkeypatch):
    attacker = _create_manor("audit_disguise_capture_a")
    defender = _create_manor("audit_disguise_capture_d")
    tpl = GuestTemplate.objects.create(
        key="audit_disguise_capture_tpl",
        name="易容测试将",
        rarity=GuestRarity.BLUE,
        archetype="military",
        base_hp=1200,
    )
    guest = Guest.objects.create(manor=defender, template=tpl, level=20, status=GuestStatus.IDLE, loyalty=80)

    disguise_tpl, _ = ItemTemplate.objects.get_or_create(
        key="super_guest_disguise_card",
        defaults={
            "name": "超级门客易容卡",
            "effect_type": ItemTemplate.EffectType.TOOL,
            "is_usable": True,
            "effect_payload": {
                "action": "disguise_guest",
                "avatar_override": "lvbu_monkey",
                "hp": SUPER_GUEST_DISGUISE_HP_BONUS,
                "force": 20,
                "agility": 20,
            },
        },
    )
    disguise_item = InventoryItem.objects.create(manor=defender, template=disguise_tpl, quantity=1)
    use_super_guest_disguise_card(defender, disguise_item, guest.pk)
    guest.refresh_from_db()
    assert guest.super_disguise_applied is True
    assert guest.hp_bonus == SUPER_GUEST_DISGUISE_HP_BONUS

    # 穿戴带 hp extra_stats 的装备后再被俘，验证退装与归还均保留 +800 hp_bonus
    gear_item_tpl = ItemTemplate.objects.create(
        key="audit_disguise_armor",
        name="测试铠甲",
        effect_type="equip_armor",
        is_usable=False,
    )
    gear_tpl = GearTemplate.objects.create(
        key=gear_item_tpl.key,
        name=gear_item_tpl.name,
        slot=GearSlot.ARMOR,
        rarity="blue",
        defense_bonus=10,
        extra_stats={"hp": 300},
    )
    GearItem.objects.create(manor=defender, guest=guest, template=gear_tpl)
    guest.defense_bonus = 10
    guest.hp_bonus += 300
    guest.save(update_fields=["defense_bonus", "hp_bonus"])

    run = RaidRun.objects.create(attacker=attacker, defender=defender)
    report = SimpleNamespace(defender_team=[{"guest_id": guest.pk}])
    monkeypatch.setattr(raid_capture, "_can_attempt_capture", lambda *_args, **_kwargs: True)
    payload = raid_capture._try_capture_guest(
        run,
        report,
        True,
        rng=BattleRandomContext.create(777).rng(RNG_STREAM_CAPTURE),
    )
    assert payload is not None
    prisoner = JailPrisoner.objects.get(captor=attacker, original_manor=defender)
    assert prisoner.guest_snapshot["hp_bonus"] == SUPER_GUEST_DISGUISE_HP_BONUS

    from django.db import transaction

    with transaction.atomic():
        locked_prisoner = JailPrisoner.objects.select_for_update().get(pk=prisoner.pk)
        ret = deliver_prisoner_back_to_original_manor_locked(locked_prisoner, reason="release")

    assert ret.guest is not None
    assert ret.guest.super_disguise_applied is True
    assert ret.guest.hp_bonus == SUPER_GUEST_DISGUISE_HP_BONUS
    assert ret.guest.current_hp == ret.guest.max_hp


@pytest.mark.django_db
def test_capture_converted_purple_guest_restores_original_blue_template(monkeypatch):
    attacker = _create_manor("audit_purple_capture_a")
    defender = _create_manor("audit_purple_capture_d")
    source_blue = GuestTemplate.objects.create(
        key="audit_source_blue_hero",
        name="原蓝将",
        rarity=GuestRarity.BLUE,
        archetype="military",
        base_hp=1200,
    )
    converted_purple = GuestTemplate.objects.create(
        key=f"{RARITY_CONVERSION_TEMPLATE_KEY_PREFIX}purple_{source_blue.pk}",
        name=source_blue.name,
        rarity=GuestRarity.PURPLE,
        archetype="military",
        base_hp=1500,
    )
    guest = Guest.objects.create(
        manor=defender,
        template=converted_purple,
        level=25,
        loyalty=50,
        rarity_pill_used=True,
    )
    run = RaidRun.objects.create(attacker=attacker, defender=defender)
    report = SimpleNamespace(defender_team=[{"guest_id": guest.pk}])
    monkeypatch.setattr(raid_capture, "_can_attempt_capture", lambda *_args, **_kwargs: True)

    payload = raid_capture._try_capture_guest(
        run,
        report,
        True,
        rng=BattleRandomContext.create(1234).rng(RNG_STREAM_CAPTURE),
    )
    assert payload is not None
    prisoner = JailPrisoner.objects.get(captor=attacker, original_manor=defender)
    assert prisoner.guest_template_id == source_blue.pk
    assert prisoner.guest_template.rarity == GuestRarity.BLUE
    assert prisoner.rarity_pill_used is True


# ---------------------------------------------------------------------------
# 二、物品道具修复（#4 奴隶卡与释放、#5 仅IDLE、#6 升阶key过滤、#8 自消耗+1）
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_slave_card_works_on_auto_training_idle_guest_and_work_refresh_releases():
    attacker = _create_manor("audit_slave_attacker")
    target = _create_manor("audit_slave_target")
    tpl = GuestTemplate.objects.create(key="audit_slave_tpl", name="自动修炼门客", rarity="blue", archetype="civil")
    now = timezone.now()
    guest = Guest.objects.create(
        manor=target,
        template=tpl,
        level=20,
        status=GuestStatus.IDLE,
        training_complete_at=now + timedelta(hours=1),
    )
    card_tpl, _ = ItemTemplate.objects.get_or_create(
        key="guild_slave_card",
        defaults={
            "name": "奴隶卡",
            "effect_type": ItemTemplate.EffectType.TOOL,
            "is_usable": True,
            "effect_payload": {"action": "occupy_target_guest"},
        },
    )
    card_item = InventoryItem.objects.create(manor=attacker, template=card_tpl, quantity=1)

    res = use_inventory_item(card_item, manor=attacker, target_manor_id=target.pk)
    assert res["受影响门客"] == guest.display_name
    guest.refresh_from_db()
    assert guest.status == GuestStatus.WORKING
    assert guest.training_complete_at is None
    assert guest.training_remaining_seconds is not None

    # 过期后，通过打工页刷新即可释放占用并恢复修炼计时
    TemporaryGuestOccupation.objects.filter(guest=guest).update(expires_at=now - timedelta(seconds=5))
    refresh_work_assignments(target)
    guest.refresh_from_db()
    assert guest.status == GuestStatus.IDLE
    assert guest.training_complete_at is not None
    assert not TemporaryGuestOccupation.objects.filter(guest=guest).exists()


@pytest.mark.django_db
def test_self_consuming_summon_card_summary_counts_self_and_rarity_upgrade_keys_csv():
    manor = _create_manor("audit_warehouse_summary_user")
    crayon_tpl, _ = ItemTemplate.objects.get_or_create(
        key="kasukabe_crayon",
        defaults={
            "name": "小新的蜡笔",
            "effect_type": ItemTemplate.EffectType.TOOL,
            "is_usable": True,
            "effect_payload": {
                "action": "summon_guest",
                "required_items": {"kasukabe_crayon": 149},
                "choices": [{"template_key": "orig_crayon_shinchan_purple", "weight": 100}],
            },
        },
    )
    InventoryItem.objects.create(manor=manor, template=crayon_tpl, quantity=149)

    upgrade_tpl = ItemTemplate.objects.create(
        key="audit_upgrade_token_1",
        name="残卷测试",
        effect_type=ItemTemplate.EffectType.TOOL,
        is_usable=True,
        effect_payload={
            "action": "upgrade_guest_rarity",
            "source_template_keys": ["audit_src_a", "audit_src_b"],
            "target_template_map": {"audit_src_a": "audit_dst_a", "audit_src_b": "audit_dst_b"},
        },
    )
    InventoryItem.objects.create(manor=manor, template=upgrade_tpl, quantity=1)

    ctx = get_warehouse_context(manor, current_tab="warehouse", selected_category="all", page=1)
    by_key = {row.template.key: row for row in ctx["inventory_items"]}
    assert "149 / 150 张" in by_key["kasukabe_crayon"].summon_required_items_summary
    assert by_key["audit_upgrade_token_1"].rarity_upgrade_source_keys_csv == "audit_src_a,audit_src_b"


@pytest.mark.django_db
def test_rename_manor_locks_manor_and_consumes_card():
    from gameplay.services.manor.naming import rename_manor

    manor = _create_manor("audit_rename_lock_user")
    card_tpl, _ = ItemTemplate.objects.get_or_create(
        key="manor_rename_card",
        defaults={"name": "庄园命名卡", "effect_type": ItemTemplate.EffectType.TOOL, "is_usable": False},
    )
    card = InventoryItem.objects.create(manor=manor, template=card_tpl, quantity=2)

    rename_manor(manor, "清风小筑")
    manor.refresh_from_db()
    card.refresh_from_db()
    assert manor.name == "清风小筑"
    assert card.quantity == 1


# ---------------------------------------------------------------------------
# 三、门客招募修复（#9 ~ #18）
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_scan_guest_recruitments_isolates_poison_row_and_still_finalizes_others(monkeypatch):
    manor_a = _create_manor("audit_scan_poison_a")
    manor_b = _create_manor("audit_scan_poison_b")
    pool, _ = RecruitmentPool.objects.get_or_create(
        key="audit_scan_pool",
        defaults={"name": "扫描池", "tier": RecruitmentPool.Tier.CUNMU, "draw_count": 1, "cost": {}},
    )
    now = timezone.now()
    rec_bad = GuestRecruitment.objects.create(
        manor=manor_a,
        pool=pool,
        status=GuestRecruitment.Status.PENDING,
        complete_at=now - timedelta(minutes=2),
        draw_count=1,
        seed=1,
    )
    rec_good = GuestRecruitment.objects.create(
        manor=manor_b,
        pool=pool,
        status=GuestRecruitment.Status.PENDING,
        complete_at=now - timedelta(minutes=1),
        draw_count=1,
        seed=2,
    )
    processed: list[int] = []

    def _fake_finalize(rec, **_kwargs):
        if rec.id == rec_bad.id:
            raise AssertionError("poisoned row")
        processed.append(rec.id)
        return True

    monkeypatch.setattr("guests.services.recruitment.finalize_guest_recruitment", _fake_finalize)

    with pytest.raises(AssertionError, match="poisoned row"):
        scan_guest_recruitments()
    assert processed == [rec_good.id]


@pytest.mark.django_db
def test_world_unique_get_or_create_locked_state_handles_concurrent_integrity_error(monkeypatch):
    tpl = GuestTemplate.objects.create(
        key="audit_wu_race_tpl",
        name="竞态唯一将",
        rarity=GuestRarity.ORANGE,
        archetype="military",
        recruitable=True,
        is_world_unique=True,
    )
    created_row = WorldUniqueGuest.objects.create(template=tpl, status=WorldUniqueGuest.Status.WILD)
    first_call = {"done": False}
    orig_select = world_unique_service._select_world_unique_for_update

    def _mock_select(queryset, *, skip_locked=False):
        if not first_call["done"]:
            first_call["done"] = True
            return WorldUniqueGuest.objects.none()
        return orig_select(queryset, skip_locked=skip_locked)

    monkeypatch.setattr(world_unique_service, "_select_world_unique_for_update", _mock_select)
    monkeypatch.setattr(
        WorldUniqueGuest.objects,
        "create",
        lambda **_kwargs: (_ for _ in ()).throw(IntegrityError("duplicate key")),
    )

    locked, skipped = world_unique_service._get_or_create_locked_state(tpl, skip_locked=False)
    assert skipped is False
    assert locked is not None
    assert locked.pk == created_row.pk


@pytest.mark.django_db
def test_bulk_finalize_preserves_unique_candidate_on_lock_contention(monkeypatch):
    manor = _create_manor("audit_wu_busy_manor")
    other_manor = _create_manor("audit_wu_other_manor")
    pool, _ = RecruitmentPool.objects.get_or_create(
        key="audit_wu_pool",
        defaults={"name": "唯一测试池", "tier": RecruitmentPool.Tier.DIANSHI, "draw_count": 1, "cost": {}},
    )
    tpl_a = GuestTemplate.objects.create(
        key="audit_wu_busy_a",
        name="唯一名将甲",
        rarity=GuestRarity.ORANGE,
        archetype="military",
        recruitable=True,
        is_world_unique=True,
    )
    # 令 tpl_a 已被他人占领
    existing_guest = Guest.objects.create(manor=other_manor, template=tpl_a)
    WorldUniqueGuest.objects.create(
        template=tpl_a,
        status=WorldUniqueGuest.Status.SERVING,
        owner_manor=other_manor,
        owner_guest=existing_guest,
    )
    candidate = RecruitmentCandidate.objects.create(
        manor=manor,
        pool=pool,
        template=tpl_a,
        display_name=tpl_a.name,
        rarity=GuestRarity.ORANGE,
        archetype="military",
    )

    def _fake_replacement(*_args, had_lock_contention_out=None, **_kwargs):
        if had_lock_contention_out is not None:
            had_lock_contention_out.append(True)
        return None

    monkeypatch.setattr(
        recruitment_guests_service,
        "claim_replacement_recruitable_world_unique_guest_locked",
        _fake_replacement,
    )

    guests, failed = recruitment_guests_service.bulk_finalize_candidates([candidate])
    assert guests == []
    assert len(failed) == 1
    assert getattr(failed[0], "_failure_reason", None) == "world_unique_busy"
    assert RecruitmentCandidate.objects.filter(pk=candidate.pk).exists()
    assert "正被其他庄园争夺" in _format_failed_candidate_message(failed)


@pytest.mark.django_db
def test_speedup_card_does_not_consume_card_when_recruitment_already_due():
    manor = _create_manor("audit_speedup_due_user")
    pool, _ = RecruitmentPool.objects.get_or_create(
        key="audit_speedup_pool",
        defaults={"name": "加速测试池", "tier": RecruitmentPool.Tier.CUNMU, "draw_count": 1, "cost": {}},
    )
    GuestTemplate.objects.get_or_create(
        key="audit_speedup_gray",
        defaults={"name": "普通门客", "rarity": GuestRarity.BLACK, "archetype": "civil", "recruitable": True},
    )
    speedup_tpl, _ = ItemTemplate.objects.get_or_create(
        key=recruitment_service.RECRUITMENT_SPEEDUP_CARD_KEY,
        defaults={"name": "招募加速卡", "effect_type": ItemTemplate.EffectType.TOOL, "is_usable": False},
    )
    card = InventoryItem.objects.create(manor=manor, template=speedup_tpl, quantity=2)
    now = timezone.now()
    GuestRecruitment.objects.create(
        manor=manor,
        pool=pool,
        status=GuestRecruitment.Status.PENDING,
        complete_at=now - timedelta(seconds=10),
        draw_count=1,
        seed=123,
    )

    result = recruitment_service.use_recruitment_speedup_card(manor, now=now)
    card.refresh_from_db()
    assert result["card_consumed"] is False
    assert "未消耗招募加速卡" in str(result["_message"])
    assert card.quantity == 2


@pytest.mark.django_db
def test_failed_recruitment_refunds_silver_and_action_points_with_message(monkeypatch):
    manor = _create_manor("audit_recruit_refund_user", silver=10_000)
    manor.action_points = 500
    manor.action_points_updated_at = timezone.now()
    manor.save(update_fields=["action_points", "action_points_updated_at"])

    pool, _ = RecruitmentPool.objects.get_or_create(
        key="audit_refund_pool",
        defaults={
            "name": "退款测试池",
            "tier": RecruitmentPool.Tier.DIANSHI,
            "draw_count": 1,
            "cost": {"silver": 2000},
        },
    )
    now = timezone.now()
    rec = GuestRecruitment.objects.create(
        manor=manor,
        pool=pool,
        status=GuestRecruitment.Status.PENDING,
        cost={"silver": 2000},
        complete_at=now - timedelta(seconds=5),
        draw_count=1,
        seed=99,
    )

    monkeypatch.setattr(
        recruitment_service,
        "_build_recruitment_candidates",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RecruitmentError("测试卡池异常")),
    )
    assert recruitment_service.finalize_guest_recruitment(rec, now=now) is False
    manor.refresh_from_db()
    assert manor.silver == 12_000
    assert get_current_action_points(manor, now=now) == 500 + ACTION_POINT_EXPEDITION_COST


@pytest.mark.django_db
def test_custom_guest_appearance_update_preserves_super_disguise():
    manor = _create_manor("audit_custom_disguise_user")
    custom_tpl, _ = GuestTemplate.objects.get_or_create(
        key="custom_guest_green",
        defaults={"name": "专属武客", "rarity": GuestRarity.GREEN, "archetype": "military", "recruitable": False},
    )
    guest = Guest.objects.create(
        manor=manor,
        template=custom_tpl,
        status=GuestStatus.IDLE,
        avatar_asset_key="old_avatar.webp",
        avatar_override_key="lvbu_monkey",
        original_avatar_asset_key="old_avatar.webp",
        super_disguise_applied=True,
        use_original_avatar=False,
    )
    from guests.avatar import get_custom_guest_avatar_filenames
    from guests.models import CustomGuestProgress

    CustomGuestProgress.objects.update_or_create(manor=manor, defaults={"guest": guest})
    valid_avatars = get_custom_guest_avatar_filenames()
    assert valid_avatars
    chosen_avatar = valid_avatars[0]

    custom_guest_service.update_custom_guest_appearance(manor, guest.pk, "云中客", chosen_avatar)
    guest.refresh_from_db()
    assert guest.custom_name == "云中客"
    assert guest.avatar_override_key == "lvbu_monkey"
    assert guest.original_avatar_asset_key == guest.avatar_asset_key
    assert guest.use_original_avatar is True
    assert guest.can_switch_avatar is True


@pytest.mark.django_db
def test_choose_template_from_entries_retries_same_rarity_siblings_before_downgrading():
    import random

    pool, _ = RecruitmentPool.objects.get_or_create(
        key="audit_multi_entry_pool",
        defaults={"name": "多条目测试池", "tier": RecruitmentPool.Tier.XIANGSHI, "draw_count": 1, "cost": {}},
    )
    mil_tpl = GuestTemplate.objects.create(
        key="audit_multi_purple_mil",
        name="紫武",
        rarity=GuestRarity.PURPLE,
        archetype="military",
        recruitable=True,
    )
    civ_tpl = GuestTemplate.objects.create(
        key="audit_multi_purple_civ",
        name="紫文",
        rarity=GuestRarity.PURPLE,
        archetype="civil",
        recruitable=True,
    )
    e1 = RecruitmentPoolEntry.objects.create(pool=pool, rarity=GuestRarity.PURPLE, archetype="military", weight=1000)
    e2 = RecruitmentPoolEntry.objects.create(pool=pool, rarity=GuestRarity.PURPLE, archetype="civil", weight=1)

    # 紫武已排除，即便先抽中 military 条目也应重试同稀有度的 civil 条目，而非降级
    chosen = recruitment_templates.choose_template_from_entries(
        [e1, e2],
        random.Random(1),
        excluded_ids={mil_tpl.id},
        templates_by_rarity={GuestRarity.PURPLE: [mil_tpl, civ_tpl]},
        rarity=GuestRarity.PURPLE,
        prestige=5000,
    )
    assert chosen.id == civ_tpl.id


@pytest.mark.django_db
def test_expired_candidates_rejected_on_read_and_finalize_and_stale_message_is_accurate():
    manor = _create_manor("audit_expired_cand_user")
    pool, _ = RecruitmentPool.objects.get_or_create(
        key="audit_expired_pool",
        defaults={"name": "过期测试池", "tier": RecruitmentPool.Tier.CUNMU, "draw_count": 1, "cost": {}},
    )
    tpl = GuestTemplate.objects.create(
        key="audit_expired_tpl",
        name="过期候选将",
        rarity=GuestRarity.BLACK,
        archetype="civil",
        recruitable=True,
    )
    old_cand = RecruitmentCandidate.objects.create(
        manor=manor,
        pool=pool,
        template=tpl,
        display_name="过期甲",
        rarity=GuestRarity.BLACK,
        archetype="civil",
    )
    RecruitmentCandidate.objects.filter(pk=old_cand.pk).update(created_at=timezone.now() - timedelta(hours=25))
    old_cand.refresh_from_db()

    assert list(recruitment_queries.list_candidates(manor)) == []
    with pytest.raises(RecruitmentCandidateStateError, match="超过24小时保留期限"):
        recruitment_guests_service.finalize_candidate(old_cand)

    # 失效候补不应误报“门客容量不足”
    stale_dummy = RecruitmentCandidate(id=999_999, manor=manor, pool=pool, template=tpl)
    guests, failed = recruitment_guests_service.bulk_finalize_candidates([stale_dummy])
    assert guests == []
    msg = _format_failed_candidate_message(failed)
    assert "已失效" in msg
    assert "容量不足" not in msg


@pytest.mark.django_db
def test_recruitment_hall_context_reads_magnifying_glass_freshly_without_stale_cache():
    manor = _create_manor("audit_hall_live_glass_user")
    glass_tpl, _ = ItemTemplate.objects.get_or_create(
        key="fangdajing",
        defaults={"name": "放大镜", "effect_type": ItemTemplate.EffectType.TOOL, "is_usable": False},
    )
    ctx1 = get_recruitment_hall_context(manor, records_limit=5, use_cache=True)
    assert ctx1["magnifying_glass_items"] == []

    # 缓存生效窗口内仓库新增放大镜，再次读取应立即可见而非被 5s 缓存吞掉
    item = InventoryItem.objects.create(manor=manor, template=glass_tpl, quantity=3)
    ctx2 = get_recruitment_hall_context(manor, records_limit=5, use_cache=True)
    assert len(ctx2["magnifying_glass_items"]) == 1
    assert ctx2["magnifying_glass_items"][0]["id"] == item.id
    assert ctx2["recruitment_action_point_cost"] == ACTION_POINT_EXPEDITION_COST


# ---------------------------------------------------------------------------
# 四、踢馆、侦察、帮派踢馆与虚拟玩家修复（#19 ~ #27）
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_collect_due_raid_run_ids_includes_incoming_marching_for_defender():
    attacker = _create_manor("audit_refresh_a")
    defender = _create_manor("audit_refresh_d")
    now = timezone.now()
    marching = RaidRun.objects.create(
        attacker=attacker,
        defender=defender,
        status=RaidRun.Status.MARCHING,
        battle_at=now - timedelta(seconds=1),
        return_at=now + timedelta(minutes=5),
    )
    returning = RaidRun.objects.create(
        attacker=attacker,
        defender=defender,
        status=RaidRun.Status.RETURNING,
        battle_at=now - timedelta(minutes=5),
        return_at=now - timedelta(seconds=1),
    )

    m_ids, r_ids, ret_ids = raid_refresh_flow.collect_due_raid_run_ids(defender, now, RaidRun)
    assert m_ids == [marching.id]
    assert r_ids == []
    assert ret_ids == []
    assert returning.id not in r_ids


@pytest.mark.django_db
def test_scout_rules_block_concurrent_outbound_and_peace_shield_and_copy(monkeypatch):
    attacker = _create_manor("audit_scout_rules_a")
    defender = _create_manor("audit_scout_rules_d")
    scout_tpl, _ = TroopTemplate.objects.get_or_create(key=PVPConstants.SCOUT_TROOP_KEY, defaults={"name": "探子"})
    PlayerTroop.objects.create(manor=attacker, troop_template=scout_tpl, count=5)

    # A3：保护期内发起侦察报错文案为“侦察”而非“攻击”
    attacker.peace_shield_until = timezone.now() + timedelta(hours=2)
    attacker.save(update_fields=["peace_shield_until"])
    with pytest.raises(ScoutStartError, match="免战牌保护期内无法发起侦察"):
        scout_service.start_scout(attacker, defender)
    attacker.peace_shield_until = None
    attacker.save(update_fields=["peace_shield_until"])

    monkeypatch.setattr(scout_service.scout_followups, "schedule_scout_completion", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        scout_service.scout_followups, "schedule_scout_return_completion", lambda *_args, **_kwargs: None
    )

    rec = scout_service.start_scout(attacker, defender)
    # 禁止对同一目标连发第二支在途侦察
    with pytest.raises(ScoutStartError, match="已有探子正在前往"):
        scout_service.start_scout(attacker, defender)

    # 有在途侦察时进攻方不可开免战牌
    with pytest.raises(PeaceShieldUnavailableError):
        raid_protection.activate_peace_shield(attacker, 3600)

    # 途中防守方开启免战牌，探子到达时应安全折返、不采情报且返程后归还探子
    defender.peace_shield_until = timezone.now() + timedelta(hours=8)
    defender.save(update_fields=["peace_shield_until"])
    scout_service.finalize_scout(rec, now=rec.complete_at)
    rec.refresh_from_db()
    assert rec.status == ScoutRecord.Status.RETURNING
    assert rec.was_retreated is True
    assert rec.intel_data.get("blocked_reason") == "对方已开启免战牌保护"
    assert PlayerTroop.objects.get(manor=attacker, troop_template=scout_tpl).count == 4

    scout_service.finalize_scout_return(rec, now=rec.return_at)
    assert PlayerTroop.objects.get(manor=attacker, troop_template=scout_tpl).count == 5


@pytest.mark.django_db
def test_raid_inputs_reject_malformed_troop_loadout_and_bool_guest_ids():
    attacker = _create_manor("audit_input_a")
    defender = _create_manor("audit_input_d")

    with pytest.raises(RaidStartError, match="门客参数无效"):
        _validate_and_normalize_raid_inputs(attacker, defender, [True], {})  # type: ignore[list-item]
    with pytest.raises(RaidStartError, match="护院配置无效"):
        _validate_and_normalize_raid_inputs(attacker, defender, [1], {"dao_ke": "abc"})  # type: ignore[dict-item]
    with pytest.raises(RaidStartError, match="护院配置无效"):
        _validate_and_normalize_raid_inputs(attacker, defender, [1], {"dao_ke": [1]})  # type: ignore[dict-item]
    with pytest.raises(RaidStartError, match="护院配置无效"):
        _validate_and_normalize_raid_inputs(attacker, defender, [1], {"dao_ke": True})


@pytest.mark.django_db
def test_overdue_raid_and_scout_retreats_are_rejected():
    attacker = _create_manor("audit_overdue_retreat_a")
    defender = _create_manor("audit_overdue_retreat_d")
    now = timezone.now()

    raid_run = RaidRun.objects.create(
        attacker=attacker,
        defender=defender,
        status=RaidRun.Status.MARCHING,
        travel_time=60,
        battle_at=now - timedelta(seconds=1),
        return_at=now + timedelta(seconds=59),
    )
    assert combat_retreat.can_raid_retreat(raid_run, marching_status=RaidRun.Status.MARCHING, now=now) is False
    with pytest.raises(RaidRetreatStateError):
        combat_runs.request_raid_retreat(raid_run)

    scout_rec = ScoutRecord.objects.create(
        attacker=attacker,
        defender=defender,
        status=ScoutRecord.Status.SCOUTING,
        scout_cost=1,
        success_rate=0.5,
        travel_time=60,
        complete_at=now - timedelta(seconds=1),
    )
    assert scout_service.can_scout_retreat(scout_rec, now=now) is False
    with pytest.raises(ScoutRetreatStateError):
        scout_service.request_scout_retreat(scout_rec)


@pytest.mark.django_db
def test_guild_raid_retreat_refunds_defender_daily_defense_count(monkeypatch):
    user_a = User.objects.create_user(username="audit_guild_a", password="pass123")
    user_b = User.objects.create_user(username="audit_guild_b", password="pass123")
    ensure_manor(user_a)
    ensure_manor(user_b)
    now = timezone.localtime(timezone.now()).replace(hour=12, minute=0, second=0, microsecond=0)
    today = timezone.localdate(now)
    guild_a = Guild.objects.create(name="攻方帮", founder=user_a, silver=100_000)
    guild_b = Guild.objects.create(
        name="守方帮",
        founder=user_b,
        pvp_defense_count_today=2,
        pvp_defense_count_reset_at=today,
    )
    member_a = GuildMember.objects.create(guild=guild_a, user=user_a, position="leader")
    run = GuildRaidRun.objects.create(
        attacker_guild=guild_a,
        defender_guild=guild_b,
        started_by=member_a,
        status=GuildRaidRun.Status.MARCHING,
        travel_time=600,
        started_at=now,
        battle_at=now + timedelta(seconds=600),
        return_at=now + timedelta(seconds=1200),
    )
    monkeypatch.setattr(guild_raids.timezone, "now", lambda: now + timedelta(seconds=60))
    monkeypatch.setattr(guild_raids, "schedule_guild_raid_completion", lambda *_args, **_kwargs: None)

    guild_raids.request_retreat(run=run, operator=user_a)
    guild_b.refresh_from_db()
    assert guild_b.pvp_defense_count_today == 1


@pytest.mark.django_db
def test_virtual_player_scouting_plan_defers_until_scout_returns(monkeypatch):
    bot_manor = _create_manor("audit_vp_bot")
    target_manor = _create_manor("audit_vp_target")
    now = timezone.now()
    BotProfile.objects.create(
        manor=bot_manor,
        growth_seed=1,
        next_growth_at=now + timedelta(hours=2),
        abandon_at=now + timedelta(days=30),
        retire_at=now + timedelta(days=60),
    )
    scout_rec = ScoutRecord.objects.create(
        attacker=bot_manor,
        defender=target_manor,
        status=ScoutRecord.Status.SCOUTING,
        scout_cost=1,
        success_rate=0.5,
        travel_time=120,
        complete_at=now - timedelta(seconds=5),
    )
    plan = BotRetaliationPlan.objects.create(
        target_manor=target_manor,
        attacker_manor=bot_manor,
        scout_record=scout_rec,
        behavior_mode=BotRetaliationPlan.BehaviorMode.SCOUT_ONLY,
        status=BotRetaliationPlan.Status.SCOUTING,
        scheduled_action_at=now,
    )
    monkeypatch.setattr(
        scout_service.scout_followups, "schedule_scout_return_completion", lambda *_args, **_kwargs: None
    )

    import random

    outcome = vp_executor._process_scouting_plan(
        plan,
        now=now,
        config=VirtualPlayerRaidConfig(),
        rng=random.Random(1),
    )
    plan.refresh_from_db()
    scout_rec.refresh_from_db()
    assert outcome == "deferred"
    assert scout_rec.status == ScoutRecord.Status.RETURNING
    assert plan.status == BotRetaliationPlan.Status.SCOUTING
    assert plan.scheduled_action_at > now


@pytest.mark.django_db
def test_defense_recovery_flag_is_false_when_nothing_needed_healing(monkeypatch):
    attacker = _create_manor("audit_recovery_noop_a")
    defender = _create_manor("audit_recovery_noop_d")
    now = timezone.now()
    prior_report = BattleReport.objects.create(
        manor=attacker,
        opponent_name="防守方",
        winner="attacker",
        starts_at=now - timedelta(minutes=1),
        completed_at=now - timedelta(minutes=1),
    )
    RaidRun.objects.create(attacker=attacker, defender=defender, battle_report=prior_report)
    run = RaidRun.objects.create(attacker=attacker, defender=defender, troop_loadout={})

    # 防守方没有 IDLE 门客且所有城防建筑为 0 级（无可恢复对象）
    defender.buildings.filter(building_type__key__in=(BUILDING_KEYS.WALL, BUILDING_KEYS.ARROW_TOWER)).update(level=0)

    monkeypatch.setattr(
        "battle.services.simulate_report",
        lambda **_kwargs: SimpleNamespace(winner="attacker", defender_city_defenses=[]),
    )
    monkeypatch.setattr(combat_battle, "_apply_guest_damage_from_report", lambda *_args, **_kwargs: None)

    combat_battle._execute_raid_battle(run)
    assert not (run.battle_rewards or {}).get("defense_recovery")


# ---------------------------------------------------------------------------
# 五、二轮复查加固回归测试
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_world_unique_live_copy_check_skips_lock_on_clean_wild_and_handles_lock_contention(monkeypatch):
    tpl = GuestTemplate.objects.create(
        key="audit_wu_nolock_tpl",
        name="无锁校验将",
        rarity=GuestRarity.ORANGE,
        recruitable=True,
        is_world_unique=True,
        base_attack=10,
        base_intellect=10,
        base_defense=10,
        base_agility=10,
        base_luck=10,
    )
    called_current_read = False
    original_check = world_unique_service._are_snapshot_rows_deleted_in_current_read

    def _spy_check(queryset):
        nonlocal called_current_read
        called_current_read = True
        return original_check(queryset)

    monkeypatch.setattr(world_unique_service, "_are_snapshot_rows_deleted_in_current_read", _spy_check)
    # 正常在野场景不应触发当前读加锁（零 Gap Lock / 零锁序反转）
    assert world_unique_service._is_template_free_of_live_copies(tpl) is True
    assert called_current_read is False

    # 存在脏活体门客时应检出并返回 False
    manor = _create_manor("audit_wu_dirty_owner")
    Guest.objects.create(manor=manor, template=tpl, status=GuestStatus.IDLE)
    assert world_unique_service._is_template_free_of_live_copies(tpl) is False
    assert called_current_read is True

    # 当前读触发 nowait DatabaseError 时应保守视作未释放返回 False
    class _LockedQuerySet:
        db = "default"

        def select_for_update(self, **_kwargs):
            raise DatabaseError("could not obtain lock")

    assert original_check(_LockedQuerySet()) is False


@pytest.mark.django_db
def test_raid_run_and_scout_record_can_retreat_properties_check_arrival_time():
    attacker = _create_manor("audit_prop_retreat_a")
    defender = _create_manor("audit_prop_retreat_d")
    now = timezone.now()

    future_raid = RaidRun.objects.create(
        attacker=attacker,
        defender=defender,
        status=RaidRun.Status.MARCHING,
        battle_at=now + timedelta(minutes=5),
        return_at=now + timedelta(minutes=10),
    )
    due_raid = RaidRun.objects.create(
        attacker=attacker,
        defender=defender,
        status=RaidRun.Status.MARCHING,
        battle_at=now - timedelta(seconds=1),
        return_at=now + timedelta(minutes=5),
    )
    assert future_raid.can_retreat is True
    assert due_raid.can_retreat is False

    future_scout = ScoutRecord.objects.create(
        attacker=attacker,
        defender=defender,
        status=ScoutRecord.Status.SCOUTING,
        complete_at=now + timedelta(minutes=5),
    )
    due_scout = ScoutRecord.objects.create(
        attacker=attacker,
        defender=defender,
        status=ScoutRecord.Status.SCOUTING,
        complete_at=now - timedelta(seconds=1),
    )
    assert future_scout.can_retreat is True
    assert due_scout.can_retreat is False


@pytest.mark.django_db
def test_protection_block_reason_respects_explicit_settlement_now(monkeypatch):
    from gameplay.services.raid.combat.travel import get_defender_protection_block_reason

    attacker = _create_manor("audit_prot_now_a")
    defender = _create_manor("audit_prot_now_d")
    now = timezone.now()
    # 免战牌 5 分钟前已过期，但若侦察的到达结算时刻在 10 分钟前，当时应仍受保护
    defender.peace_shield_until = now - timedelta(minutes=5)
    defender.save(update_fields=["peace_shield_until"])

    arrival_time = now - timedelta(minutes=10)
    assert get_defender_protection_block_reason(defender, now=now) is None
    assert get_defender_protection_block_reason(defender, now=arrival_time) == "对方处于免战牌保护期"

    scout_rec = ScoutRecord.objects.create(
        attacker=attacker,
        defender=defender,
        status=ScoutRecord.Status.SCOUTING,
        scout_cost=1,
        success_rate=1.0,
        travel_time=60,
        complete_at=arrival_time,
    )
    monkeypatch.setattr(
        scout_service.scout_followups, "schedule_scout_return_completion", lambda *_args, **_kwargs: None
    )
    scout_service.finalize_scout(scout_rec, now=arrival_time)
    scout_rec.refresh_from_db()
    assert scout_rec.status == ScoutRecord.Status.RETURNING
    assert scout_rec.was_retreated is True
    assert scout_rec.intel_data.get("blocked_reason") == "对方已开启免战牌保护"


@pytest.mark.django_db
def test_warehouse_selector_adds_lubu_protection_notice():
    manor = _create_manor("audit_lubu_notice_user")
    GuestTemplate.objects.get_or_create(
        key=world_unique_service.WORLD_UNIQUE_LUBU_TEMPLATE_KEY,
        defaults={
            "name": "吕布",
            "rarity": GuestRarity.ORANGE,
            "is_world_unique": True,
            "recruitable": False,
            "base_attack": 20,
            "base_intellect": 10,
            "base_defense": 18,
            "base_agility": 18,
            "base_luck": 15,
        },
    )
    scroll_tpl, _ = ItemTemplate.objects.get_or_create(
        key=world_unique_service.WORLD_UNIQUE_LUBU_SCROLL_ITEM_KEY,
        defaults={
            "name": "吕布召唤卷轴",
            "effect_type": ItemTemplate.EffectType.TOOL,
            "effect_payload": {
                "action": "summon_guest",
                "guest_key": world_unique_service.WORLD_UNIQUE_LUBU_TEMPLATE_KEY,
            },
            "is_usable": True,
        },
    )
    InventoryItem.objects.create(manor=manor, template=scroll_tpl, quantity=1)

    # 1. 免战牌状态下，弹窗应提示将解除免战牌
    manor.peace_shield_until = timezone.now() + timedelta(hours=2)
    manor.save(update_fields=["peace_shield_until"])
    ctx_shield = get_warehouse_context(manor, current_tab="warehouse", selected_category="all", page=1)
    scroll_entry = next(entry for entry in ctx_shield["inventory_items"] if entry.template.key == scroll_tpl.key)
    assert "解除你当前的免战牌保护" in getattr(scroll_entry, "world_unique_use_extra_notice", "")

    # 2. 新手保护状态下，弹窗应提示保护期结束后方可召唤
    manor.peace_shield_until = None
    manor.newbie_protection_until = timezone.now() + timedelta(hours=2)
    manor.save(update_fields=["peace_shield_until", "newbie_protection_until"])
    ctx_newbie = get_warehouse_context(manor, current_tab="warehouse", selected_category="all", page=1)
    scroll_entry_newbie = next(entry for entry in ctx_newbie["inventory_items"] if entry.template.key == scroll_tpl.key)
    assert "新手保护期" in getattr(scroll_entry_newbie, "world_unique_use_extra_notice", "")


@pytest.mark.django_db
def test_failed_recruitment_refund_reports_silver_overflow_honestly(monkeypatch, django_capture_on_commit_callbacks):
    from gameplay.models import Message

    manor = _create_manor("audit_refund_overflow_user", silver=19_500)
    manor.silver_capacity = 20_000
    manor.action_points = 50
    manor.action_points_updated_at = timezone.now()
    manor.save(update_fields=["silver_capacity", "action_points", "action_points_updated_at"])

    empty_pool = RecruitmentPool.objects.create(
        key="audit_refund_overflow_pool",
        name="溢出测试卡池",
        tier=RecruitmentPool.Tier.DIANSHI,
        cost={"silver": 2_000},
        cooldown_seconds=60,
        draw_count=1,
    )
    now = timezone.now()
    rec = GuestRecruitment.objects.create(
        manor=manor,
        pool=empty_pool,
        source=GuestRecruitment.Source.PLAYER,
        status=GuestRecruitment.Status.PENDING,
        cost={"silver": 2_000},
        draw_count=1,
        duration_seconds=60,
        complete_at=now - timedelta(seconds=1),
    )
    monkeypatch.setattr(
        recruitment_service,
        "_build_recruitment_candidates",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RecruitmentError("测试卡池异常")),
    )

    with django_capture_on_commit_callbacks(execute=True):
        assert recruitment_service.finalize_guest_recruitment(rec, now=now) is False

    manor.refresh_from_db()
    assert manor.silver == 20_000
    notice = Message.objects.filter(manor=manor, title__contains="退还通知").order_by("-id").first()
    assert notice is not None
    assert "银两 500" in notice.body
    assert "另有 1500 银两因库容已满未能入账" in notice.body


@pytest.mark.django_db
def test_recruit_views_refresh_state_on_missing_or_expired_candidates():
    import json

    from guests.views.recruit import accept_candidate_view, use_magnifying_glass_view

    manor = _create_manor("audit_view_refresh_user")
    pool = RecruitmentPool.objects.create(
        key="audit_view_refresh_pool",
        name="刷新测试卡池",
        tier=RecruitmentPool.Tier.CUNMU,
        cost={},
        cooldown_seconds=60,
        draw_count=1,
    )
    tpl = GuestTemplate.objects.create(
        key="audit_view_refresh_tpl",
        name="过期门客",
        rarity=GuestRarity.BLACK,
        archetype="civil",
        recruitable=True,
        base_attack=5,
        base_intellect=5,
        base_defense=5,
        base_agility=5,
        base_luck=5,
    )
    glass_tpl, _ = ItemTemplate.objects.get_or_create(
        key="fangdajing",
        defaults={"name": "放大镜", "effect_type": ItemTemplate.EffectType.TOOL, "is_usable": False},
    )
    glass_item = InventoryItem.objects.create(manor=manor, template=glass_tpl, quantity=2)
    expired_candidate = RecruitmentCandidate.objects.create(
        manor=manor,
        pool=pool,
        template=tpl,
        rarity=tpl.rarity,
        archetype=tpl.archetype,
        display_name=tpl.name,
        rarity_revealed=False,
    )
    RecruitmentCandidate.objects.filter(pk=expired_candidate.pk).update(created_at=timezone.now() - timedelta(hours=30))

    rf = RequestFactory()
    # 1. 提交不存在的 candidate_id（模拟已被后台任务清理）应返回 refresh_state HTML
    req_missing = rf.post(
        "/guests/recruit/accept/",
        data={"scope": "selected", "action": "accept", "candidate_ids": ["999999"]},
        HTTP_X_REQUESTED_WITH="XMLHttpRequest",
    )
    req_missing.user = manor.user
    resp_missing = accept_candidate_view(req_missing)
    assert resp_missing.status_code == 400
    payload_missing = json.loads(resp_missing.content)
    assert "hall_candidates_html" in payload_missing

    # 2. 仅有过期候选时点击放大镜，应返回 refresh_state HTML 且提示无可用候选
    req_glass = rf.post(
        "/guests/recruit/magnifying-glass/",
        data={"item_id": str(glass_item.id)},
        HTTP_X_REQUESTED_WITH="XMLHttpRequest",
    )
    req_glass.user = manor.user
    resp_glass = use_magnifying_glass_view(req_glass)
    assert resp_glass.status_code == 400
    payload_glass = json.loads(resp_glass.content)
    assert "hall_candidates_html" in payload_glass
    assert "没有可显现稀有度的候选门客" in payload_glass["error"]


@pytest.mark.django_db
def test_guild_raid_blocked_by_protection_refunds_defender_daily_defense_count(monkeypatch):
    user_a = User.objects.create_user(username="audit_guild_blk_a", password="pass123")
    user_b = User.objects.create_user(username="audit_guild_blk_b", password="pass123")
    ensure_manor(user_a)
    ensure_manor(user_b)
    now = timezone.localtime(timezone.now()).replace(hour=12, minute=0, second=0, microsecond=0)
    today = timezone.localdate(now)
    guild_a = Guild.objects.create(name="阻断攻方帮", founder=user_a, silver=100_000)
    guild_b = Guild.objects.create(
        name="阻断守方帮",
        founder=user_b,
        pvp_defense_count_today=2,
        pvp_defense_count_reset_at=today,
        defeat_protection_until=now + timedelta(hours=6),
    )
    member_a = GuildMember.objects.create(guild=guild_a, user=user_a, position="leader")
    run = GuildRaidRun.objects.create(
        attacker_guild=guild_a,
        defender_guild=guild_b,
        started_by=member_a,
        status=GuildRaidRun.Status.MARCHING,
        travel_time=600,
        started_at=now - timedelta(seconds=600),
        battle_at=now - timedelta(seconds=1),
        return_at=now + timedelta(seconds=600),
    )
    monkeypatch.setattr(guild_raids, "schedule_guild_raid_completion", lambda *_args, **_kwargs: None)

    assert guild_raids.process_guild_raid_battle(run, now=now) is True
    run.refresh_from_db()
    guild_b.refresh_from_db()
    assert run.status == GuildRaidRun.Status.RETREATED
    assert "战败保护期" in run.blocked_reason
    assert guild_b.pvp_defense_count_today == 1


# ---------------------------------------------------------------------------
# 六、三轮深挖加固回归测试
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_process_raid_battle_skips_early_call_before_battle_at():
    attacker = _create_manor("audit_early_battle_a")
    defender = _create_manor("audit_early_battle_d")
    now = timezone.now()
    run = RaidRun.objects.create(
        attacker=attacker,
        defender=defender,
        status=RaidRun.Status.MARCHING,
        travel_time=300,
        battle_at=now + timedelta(seconds=120),
        return_at=now + timedelta(seconds=420),
    )

    combat_battle.process_raid_battle(run, now=now)
    run.refresh_from_db()
    assert run.status == RaidRun.Status.MARCHING
    assert run.battle_report is None


@pytest.mark.django_db
def test_can_attack_target_respects_explicit_now_for_protection_windows():
    from gameplay.services.raid.utils import can_attack_target

    attacker = _create_manor("audit_can_atk_now_a")
    defender = _create_manor("audit_can_atk_now_d")
    now = timezone.now()
    # 免战牌 5 分钟前已过期，若按 10 分钟前的历史时刻检查则仍在保护中
    attacker.peace_shield_until = now - timedelta(minutes=5)
    attacker.save(update_fields=["peace_shield_until"])
    can_now, _ = can_attack_target(attacker, defender, now=now, use_cached_recent_attacks=False)
    can_earlier, reason_earlier = can_attack_target(
        attacker, defender, now=now - timedelta(minutes=10), use_cached_recent_attacks=False
    )
    assert can_now is True
    assert can_earlier is False
    assert "免战牌保护期内无法发起攻击" in reason_earlier

    attacker.peace_shield_until = None
    attacker.save(update_fields=["peace_shield_until"])
    defender.peace_shield_until = now - timedelta(minutes=5)
    defender.save(update_fields=["peace_shield_until"])
    can_def_now, _ = can_attack_target(attacker, defender, now=now, use_cached_recent_attacks=False)
    can_def_earlier, reason_def = can_attack_target(
        attacker, defender, now=now - timedelta(minutes=10), use_cached_recent_attacks=False
    )
    assert can_def_now is True
    assert can_def_earlier is False
    assert "对方处于免战牌保护期" in reason_def


@pytest.mark.django_db
def test_retain_candidates_deletes_expired_rows_encountered_in_batch():
    manor = _create_manor("audit_retain_exp_user")
    manor.retainer_count = 0
    manor.save(update_fields=["retainer_count"])
    pool = RecruitmentPool.objects.create(
        key="audit_retain_exp_pool",
        name="收家丁过期测试池",
        tier=RecruitmentPool.Tier.CUNMU,
        cost={},
        cooldown_seconds=60,
        draw_count=2,
    )
    tpl = GuestTemplate.objects.create(
        key="audit_retain_exp_tpl",
        name="家丁候选",
        rarity=GuestRarity.BLACK,
        archetype="civil",
        recruitable=True,
    )
    c1 = RecruitmentCandidate.objects.create(
        manor=manor, pool=pool, template=tpl, rarity=tpl.rarity, archetype=tpl.archetype, display_name="新鲜候选"
    )
    c2 = RecruitmentCandidate.objects.create(
        manor=manor, pool=pool, template=tpl, rarity=tpl.rarity, archetype=tpl.archetype, display_name="过期候选"
    )
    RecruitmentCandidate.objects.filter(pk=c2.pk).update(created_at=timezone.now() - timedelta(hours=30))
    c2.refresh_from_db()

    retained, error_msg, gained = recruitment_guests_service.retain_candidates([c1, c2])
    assert retained == 1
    assert gained > 0
    assert error_msg and "超过24小时保留期限" in error_msg
    assert not RecruitmentCandidate.objects.filter(pk=c1.pk).exists()
    assert not RecruitmentCandidate.objects.filter(pk=c2.pk).exists()


@pytest.mark.django_db
def test_loot_box_full_resource_overflow_omits_empty_resource_label():
    manor = _create_manor("audit_lootbox_overflow_user", silver=20_000)
    manor.silver_capacity = 20_000
    manor.save(update_fields=["silver_capacity"])
    box_tpl = ItemTemplate.objects.create(
        key="audit_overflow_only_box",
        name="满仓测试宝箱",
        effect_type=ItemTemplate.EffectType.LOOT_BOX,
        is_usable=True,
        effect_payload={"resources": {"silver": 500}},
    )
    box = InventoryItem.objects.create(manor=manor, template=box_tpl, quantity=1)
    result = use_inventory_item(box, manor=manor)
    assert result["_message"] == "打开宝箱未能获得资源（因容量上限未获得：银两+500）"
    assert "资源：" not in result["_message"]


@pytest.mark.django_db
def test_use_item_view_normalizes_blank_binding_mode_and_optional_fields():
    import json

    from gameplay.views.inventory import use_item_view

    manor = _create_manor("audit_blank_fields_user", silver=1_000)
    manor.silver_capacity = 50_000
    manor.save(update_fields=["silver_capacity"])
    pack_tpl = ItemTemplate.objects.create(
        key="audit_blank_fields_pack",
        name="银两测试包",
        effect_type=ItemTemplate.EffectType.RESOURCE_PACK,
        is_usable=True,
        effect_payload={"silver": 100},
    )
    pack = InventoryItem.objects.create(manor=manor, template=pack_tpl, quantity=1)

    rf = RequestFactory()
    req = rf.post(
        f"/warehouse/use/{pack.pk}/",
        data={"binding_mode": "", "guest_template_key": "", "wish_option": ""},
        HTTP_X_REQUESTED_WITH="XMLHttpRequest",
    )
    req.user = manor.user
    resp = use_item_view(req, pack.pk)
    assert resp.status_code == 200
    payload = json.loads(resp.content)
    assert payload["success"] is True
    manor.refresh_from_db()
    assert manor.silver == 1_100


# ---------------------------------------------------------------------------
# 七、全文件覆盖终检回归测试
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_scout_intel_warehouse_summary_counts_only_unbound_equipment():
    from gameplay.services.raid.scout_intel import gather_scout_intel

    defender = _create_manor("audit_scout_bound_equip_d")
    sword_tpl = ItemTemplate.objects.create(
        key="audit_scout_mixed_sword",
        name="混绑神剑",
        effect_type="equip_weapon",
        rarity="purple",
        tradeable=True,
    )
    InventoryItem.objects.create(
        manor=defender,
        template=sword_tpl,
        quantity=10,
        bound_quantity=9,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
    )

    intel = gather_scout_intel(defender, scout_level=150)
    summary = intel["warehouse_summary"]
    assert summary["has_loot"] is True
    assert summary["equipment_count"] == 1
    assert summary["equipment_rarities"][0]["count"] == 1


@pytest.mark.django_db
def test_relocate_manor_rejects_active_outbound_or_returning_scout():
    from core.exceptions import RelocationError
    from gameplay.constants import REGION_DICT
    from gameplay.services.raid.relocation import relocate_manor

    manor = _create_manor("audit_relocate_scout_a")
    target = _create_manor("audit_relocate_scout_d")
    now = timezone.now()
    rec = ScoutRecord.objects.create(
        attacker=manor,
        defender=target,
        status=ScoutRecord.Status.SCOUTING,
        complete_at=now + timedelta(minutes=5),
    )
    region = next(iter(REGION_DICT.keys()))

    with pytest.raises(RelocationError, match="探子正在侦察中"):
        relocate_manor(manor, region)

    rec.status = ScoutRecord.Status.RETURNING
    rec.return_at = now + timedelta(minutes=5)
    rec.save(update_fields=["status", "return_at"])
    with pytest.raises(RelocationError, match="探子正在侦察中"):
        relocate_manor(manor, region)


@pytest.mark.django_db
def test_guild_raid_reserve_loot_returns_only_actually_deducted_items(monkeypatch):
    import random

    from guilds.models import GuildWarehouse
    from guilds.services import guild_raid_loot

    user_a = User.objects.create_user(username="audit_gloot_a", password="pass123")
    user_b = User.objects.create_user(username="audit_gloot_b", password="pass123")
    ensure_manor(user_a)
    ensure_manor(user_b)
    guild_a = Guild.objects.create(name="掠夺测试攻帮", founder=user_a, silver=10_000)
    guild_b = Guild.objects.create(name="掠夺测试守帮", founder=user_b, silver=100_000)
    tpl, _ = ItemTemplate.objects.get_or_create(
        key="audit_guild_loot_grain",
        defaults={"name": "测试粮草", "effect_type": ItemTemplate.EffectType.RESOURCE},
    )
    GuildWarehouse.objects.create(guild=guild_b, item_key=tpl.key, quantity=100, contribution_cost=5)

    monkeypatch.setattr(
        guild_raid_loot,
        "get_guild_raid_rules",
        lambda: {
            "silver_floor": 0,
            "silver_loot_percent": 10,
            "warehouse_loot_percent": 50,
            "warehouse_loot_whitelist": [tpl.key],
        },
    )
    # 模拟异常场景：draw 返回超过了实际库龄，导致条件 update 返回 0 行
    monkeypatch.setattr(
        guild_raid_loot,
        "draw_weighted_item_loot_with_grain_fill",
        lambda *_args, **_kwargs: {tpl.key: 999},
    )

    from django.db import transaction

    with transaction.atomic():
        silver, items, costs = guild_raid_loot.reserve_guild_raid_loot(
            attacker_guild=guild_a,
            defender_guild=guild_b,
            guests=[],
            troop_loadout={},
            battle_report=None,
            rng=random.Random(1),
        )
    assert silver == 10_000
    assert items == {}
    assert costs == {}


@pytest.mark.django_db
def test_restore_scout_troops_handles_integrity_error_in_nested_savepoint(monkeypatch):
    from django.db import transaction
    from django.db.models.query import QuerySet

    from battle.models import TroopTemplate
    from gameplay.constants import PVPConstants
    from gameplay.models import PlayerTroop
    from gameplay.services.raid import scout as scout_service

    manor = _create_manor("audit_scout_sp_user")
    scout_tpl, _ = TroopTemplate.objects.get_or_create(key=PVPConstants.SCOUT_TROOP_KEY, defaults={"name": "探子"})
    PlayerTroop.objects.update_or_create(manor=manor, troop_template=scout_tpl, defaults={"count": 2})

    # 模拟并发竞态：首次 UPDATE 未命中，随后 CREATE 触发真实唯一约束 IntegrityError，
    # 由嵌套 savepoint 隔离后回退到第二次 UPDATE 完成累加，且不破坏外层事务。
    original_update = QuerySet.update
    first_troop_update_skipped = {"done": False}

    def _racy_update(qs, **kwargs):
        if qs.model is PlayerTroop and not first_troop_update_skipped["done"]:
            first_troop_update_skipped["done"] = True
            return 0
        return original_update(qs, **kwargs)

    monkeypatch.setattr(QuerySet, "update", _racy_update)

    with transaction.atomic():
        scout_service._restore_scout_troops(manor, 3)
        # 若未包裹嵌套 savepoint，此处查询会因外层事务受损而失败
        troop = PlayerTroop.objects.get(manor=manor, troop_template=scout_tpl)
        assert troop.count == 5


@pytest.mark.django_db
def test_fail_raid_run_due_missing_manor_locks_manor_before_guests(monkeypatch):
    from django.db.models.query import QuerySet

    from gameplay.services.raid.combat.battle_post_actions import fail_raid_run_due_missing_manor

    attacker = _create_manor("audit_missing_lock_att")
    defender = _create_manor("audit_missing_lock_def")
    tpl = GuestTemplate.objects.create(
        key="audit_missing_lock_tpl",
        name="失联门客",
        rarity=GuestRarity.GREEN,
        archetype="military",
        recruitable=True,
    )
    guest = Guest.objects.create(manor=attacker, template=tpl, status=GuestStatus.DEPLOYED)
    now = timezone.now()
    run = RaidRun.objects.create(
        attacker=attacker,
        defender=defender,
        status=RaidRun.Status.MARCHING,
        troop_loadout={},
        travel_time=60,
        battle_at=now,
        return_at=now + timedelta(seconds=60),
    )
    run.guests.add(guest)

    lock_order: list[str] = []
    original_sfu = QuerySet.select_for_update

    def _spy_sfu(qs, *args, **kwargs):
        if qs.model in (Manor, Guest):
            lock_order.append(qs.model.__name__)
        return original_sfu(qs, *args, **kwargs)

    monkeypatch.setattr(QuerySet, "select_for_update", _spy_sfu)

    fail_raid_run_due_missing_manor(
        run,
        now=now,
        normalize_positive_int_mapping=lambda raw: dict(raw or {}),
        add_troops_batch=lambda *_args, **_kwargs: None,
    )
    assert lock_order[:2] == ["Manor", "Guest"]
    guest.refresh_from_db()
    assert guest.status == GuestStatus.IDLE


@pytest.mark.django_db
def test_retain_candidates_skips_leading_expired_and_cleans_single_expired():
    manor = _create_manor("audit_retain_skip_user")
    manor.retainer_count = 0
    manor.save(update_fields=["retainer_count"])
    pool = RecruitmentPool.objects.create(
        key="audit_retain_skip_pool",
        name="跳过过期家丁池",
        tier=RecruitmentPool.Tier.CUNMU,
        cost={},
        cooldown_seconds=60,
        draw_count=3,
    )
    tpl = GuestTemplate.objects.create(
        key="audit_retain_skip_tpl",
        name="家丁跳过候选",
        rarity=GuestRarity.BLACK,
        archetype="civil",
        recruitable=True,
    )
    expired_first = RecruitmentCandidate.objects.create(
        manor=manor, pool=pool, template=tpl, rarity=tpl.rarity, archetype=tpl.archetype, display_name="队首过期"
    )
    fresh_middle = RecruitmentCandidate.objects.create(
        manor=manor, pool=pool, template=tpl, rarity=tpl.rarity, archetype=tpl.archetype, display_name="中间新鲜"
    )
    expired_last = RecruitmentCandidate.objects.create(
        manor=manor, pool=pool, template=tpl, rarity=tpl.rarity, archetype=tpl.archetype, display_name="队尾过期"
    )
    old_ts = timezone.now() - timedelta(hours=30)
    RecruitmentCandidate.objects.filter(pk__in=[expired_first.pk, expired_last.pk]).update(created_at=old_ts)
    expired_first.refresh_from_db()
    expired_last.refresh_from_db()

    retained, error_msg, gained = recruitment_guests_service.retain_candidates(
        [expired_first, fresh_middle, expired_last]
    )
    assert retained == 1
    assert gained > 0
    assert error_msg and "超过24小时保留期限" in error_msg
    assert not RecruitmentCandidate.objects.filter(pk__in=[expired_first.pk, fresh_middle.pk, expired_last.pk]).exists()

    # 单条过期候补收为家丁也应原子清理该过期记录
    solo_expired = RecruitmentCandidate.objects.create(
        manor=manor, pool=pool, template=tpl, rarity=tpl.rarity, archetype=tpl.archetype, display_name="单条过期"
    )
    RecruitmentCandidate.objects.filter(pk=solo_expired.pk).update(created_at=old_ts)
    solo_expired.refresh_from_db()

    retained_solo, solo_err, solo_gained = recruitment_guests_service.retain_candidates([solo_expired])
    assert retained_solo == 0
    assert solo_gained == 0
    assert solo_err and "超过24小时保留期限" in solo_err
    assert not RecruitmentCandidate.objects.filter(pk=solo_expired.pk).exists()


@pytest.mark.django_db
def test_retain_expired_candidates_ajax_error_refreshes_hall_state():
    import json

    from django.test import Client
    from django.urls import reverse

    manor = _create_manor("audit_retain_ajax_user")
    pool = RecruitmentPool.objects.create(
        key="audit_retain_ajax_pool",
        name="AJAX过期测试池",
        tier=RecruitmentPool.Tier.CUNMU,
        cost={},
        cooldown_seconds=60,
        draw_count=1,
    )
    tpl = GuestTemplate.objects.create(
        key="audit_retain_ajax_tpl",
        name="AJAX家丁候选",
        rarity=GuestRarity.BLACK,
        archetype="civil",
        recruitable=True,
    )
    expired = RecruitmentCandidate.objects.create(
        manor=manor, pool=pool, template=tpl, rarity=tpl.rarity, archetype=tpl.archetype, display_name="已过期候补"
    )
    RecruitmentCandidate.objects.filter(pk=expired.pk).update(created_at=timezone.now() - timedelta(hours=30))

    client = Client()
    client.force_login(manor.user)
    resp = client.post(
        reverse("guests:candidate_accept"),
        {"scope": "selected", "action": "retain", "candidate_ids": [str(expired.pk)]},
        HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        HTTP_ACCEPT="application/json",
    )
    assert resp.status_code == 400
    payload = json.loads(resp.content)
    assert "超过24小时保留期限" in payload.get("error", "")
    assert "hall_candidates_html" in payload
    assert payload.get("candidate_count") == 0
    assert not RecruitmentCandidate.objects.filter(pk=expired.pk).exists()
