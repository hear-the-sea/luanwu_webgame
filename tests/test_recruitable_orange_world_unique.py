"""可招募橙色门客全服唯一、无感招募抢占、叛逃回野、Bot 隔离与存量保护测试。"""

from __future__ import annotations

import json
import random
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from django.core.management import call_command
from django.template.loader import render_to_string

from core.exceptions import NoTemplateAvailableError, PeaceShieldUnavailableError, WorldUniqueGuestError
from gameplay.models import InventoryItem, ItemTemplate, JailPrisoner, RaidRun
from gameplay.selectors.recruitment import get_recruitment_hall_context
from gameplay.services.inventory.use import use_inventory_item
from gameplay.services.manor.core import ensure_manor
from gameplay.services.raid.combat import capture as capture_service
from gameplay.services.raid.protection import activate_peace_shield
from gameplay.services.virtual_player_core.bootstrap_catalog import load_bootstrap_catalog
from gameplay.services.virtual_player_core.config import load_virtual_player_config
from guests import tasks as guest_tasks
from guests.constants import SUPER_GUEST_SUMMON_ACTION
from guests.models import (
    GearItem,
    GearSlot,
    GearTemplate,
    Guest,
    GuestArchetype,
    GuestDefection,
    GuestRarity,
    GuestStatus,
    GuestTemplate,
    RecruitmentCandidate,
    RecruitmentPool,
    WorldUniqueGuest,
)
from guests.services import recruitment, recruitment_templates
from guests.services.recruitment_guests import bulk_finalize_candidates, create_guest_from_template, finalize_candidate
from guests.services.roster import dismiss_guest
from guests.services.world_unique import WORLD_UNIQUE_LUBU_TEMPLATE_KEY, get_world_unique_guest_status
from guests.views.recruit_responses import _format_failed_candidate_message

pytestmark = pytest.mark.django_db


def _make_template(
    key: str,
    name: str,
    *,
    rarity: str = GuestRarity.ORANGE,
    recruitable: bool = True,
    is_world_unique: bool = True,
) -> GuestTemplate:
    template, _ = GuestTemplate.objects.update_or_create(
        key=key,
        defaults={
            "name": name,
            "archetype": "military",
            "rarity": rarity,
            "recruitable": recruitable,
            "is_world_unique": is_world_unique,
            "base_attack": 120,
            "base_intellect": 80,
            "base_defense": 100,
            "base_agility": 90,
            "base_luck": 50,
            "base_hp": 1400,
        },
    )
    if is_world_unique:
        WorldUniqueGuest.objects.update_or_create(
            template=template,
            defaults={
                "status": WorldUniqueGuest.Status.WILD,
                "owner_manor": None,
                "owner_guest": None,
                "owner_prisoner": None,
            },
        )
    recruitment_templates.clear_template_cache()
    return template


def test_yaml_marks_all_52_recruitable_oranges_world_unique_and_keeps_zhaoyun_non_unique():
    root = Path(__file__).resolve().parents[1]
    recruitable_oranges = []
    non_recruitable_oranges = {}
    for yf in sorted((root / "data/guests").glob("*.yaml")):
        data = yaml.safe_load(yf.read_text(encoding="utf-8")) or {}
        for entry in (data.get("heroes") or {}).get("orange") or []:
            if entry.get("recruitable", True):
                recruitable_oranges.append(entry)
            else:
                non_recruitable_oranges[entry["key"]] = entry

    assert len(recruitable_oranges) == 52
    assert all(entry.get("is_world_unique") is True for entry in recruitable_oranges)
    assert non_recruitable_oranges["hist_sljnbc_0012"].get("is_world_unique", False) is False
    assert non_recruitable_oranges[WORLD_UNIQUE_LUBU_TEMPLATE_KEY].get("is_world_unique") is True


def test_recruitment_exhausted_world_unique_orange_falls_back_silently_without_compensation(
    django_user_model,
    monkeypatch,
):
    manor_a = ensure_manor(django_user_model.objects.create_user(username="wu_exhaust_a"))
    manor_b = ensure_manor(django_user_model.objects.create_user(username="wu_exhaust_b"))
    manor_a.prestige = 3000
    manor_a.save(update_fields=["prestige"])
    manor_b.prestige = 3000
    manor_b.save(update_fields=["prestige"])
    pool = RecruitmentPool.objects.create(key="wu_exhaust_pool", name="唯一测试池", cost={}, draw_count=2)
    orange_only = _make_template("wu_exhaust_orange", "唯一名将甲")
    black_fallback = _make_template(
        "wu_exhaust_black",
        "乡民乙",
        rarity=GuestRarity.BLACK,
        recruitable=True,
        is_world_unique=False,
    )

    monkeypatch.setattr(recruitment_templates, "choose_rarity", lambda _rng, **_kwargs: GuestRarity.ORANGE)
    monkeypatch.setattr(
        recruitment_templates,
        "_get_recruitable_templates_by_rarity",
        lambda *, include_world_unique=False: {
            GuestRarity.ORANGE: [orange_only] if include_world_unique else [],
            GuestRarity.BLACK: [black_fallback],
        },
    )
    monkeypatch.setattr(recruitment_templates, "_get_hermit_templates", lambda: [])

    # 玩家 A 抽到并接纳该唯一橙客
    candidates_a = recruitment._build_recruitment_candidates(manor_a, pool, seed=1, total_draw_count=1)
    assert [c.template_id for c in candidates_a] == [orange_only.id]
    guest_a = finalize_candidate(candidates_a[0])
    assert guest_a.template_id == orange_only.id
    state = WorldUniqueGuest.objects.get(template=orange_only)
    assert state.status == WorldUniqueGuest.Status.SERVING
    assert state.owner_manor_id == manor_a.pk
    assert state.owner_guest_id == guest_a.pk

    # 全服已无在野橙客时，玩家 B 招募自动回落普通池、不再出现橙客且无报错/补偿
    candidates_b = recruitment._build_recruitment_candidates(manor_b, pool, seed=2, total_draw_count=2)
    assert len(candidates_b) == 2
    assert all(c.template_id == black_fallback.id for c in candidates_b)


def test_recruitment_soft_avoids_recently_drawn_unique_orange_candidate(django_user_model, monkeypatch):
    manor_a = ensure_manor(django_user_model.objects.create_user(username="wu_soft_a"))
    manor_b = ensure_manor(django_user_model.objects.create_user(username="wu_soft_b"))
    manor_a.prestige = 3000
    manor_a.save(update_fields=["prestige"])
    manor_b.prestige = 3000
    manor_b.save(update_fields=["prestige"])
    pool = RecruitmentPool.objects.create(key="wu_soft_pool", name="软避让池", cost={}, draw_count=1)
    orange_1 = _make_template("wu_soft_o1", "名将一")
    orange_2 = _make_template("wu_soft_o2", "名将二")

    RecruitmentCandidate.objects.create(
        manor=manor_a,
        pool=pool,
        template=orange_1,
        display_name=orange_1.name,
        rarity=GuestRarity.ORANGE,
        archetype="military",
    )

    monkeypatch.setattr(recruitment_templates, "choose_rarity", lambda _rng, **_kwargs: GuestRarity.ORANGE)
    monkeypatch.setattr(
        recruitment_templates,
        "_get_recruitable_templates_by_rarity",
        lambda *, include_world_unique=False: {
            GuestRarity.ORANGE: [orange_1, orange_2] if include_world_unique else [],
        },
    )
    monkeypatch.setattr(recruitment_templates, "_get_hermit_templates", lambda: [])

    candidates_b = recruitment._build_recruitment_candidates(manor_b, pool, seed=5, total_draw_count=1)
    assert [c.template_id for c in candidates_b] == [orange_2.id]


def test_accept_collision_silently_replaces_with_another_wild_unique_orange(django_user_model):
    manor_a = ensure_manor(django_user_model.objects.create_user(username="wu_collide_a"))
    manor_b = ensure_manor(django_user_model.objects.create_user(username="wu_collide_b"))
    pool = RecruitmentPool.objects.create(key="wu_collide_pool", name="撞车池", cost={}, draw_count=1)
    orange_1 = _make_template("wu_collide_o1", "曹操测试")
    orange_2 = _make_template("wu_collide_o2", "刘备测试")
    GuestTemplate.objects.filter(rarity=GuestRarity.ORANGE, recruitable=True, is_world_unique=True).exclude(
        pk__in=[orange_1.pk, orange_2.pk]
    ).update(is_world_unique=False)

    cand_a = RecruitmentCandidate.objects.create(
        manor=manor_a,
        pool=pool,
        template=orange_1,
        display_name=orange_1.name,
        rarity=GuestRarity.ORANGE,
        archetype="military",
    )
    cand_b = RecruitmentCandidate.objects.create(
        manor=manor_b,
        pool=pool,
        template=orange_1,
        display_name=orange_1.name,
        rarity=GuestRarity.ORANGE,
        archetype="military",
    )

    guests_a, failed_a = bulk_finalize_candidates([cand_a])
    assert [g.template_id for g in guests_a] == [orange_1.id]
    assert failed_a == []

    # 玩家 B 接纳同一候选时，系统无感改招仍在野的 orange_2
    guests_b, failed_b = bulk_finalize_candidates([cand_b])
    assert [g.template_id for g in guests_b] == [orange_2.id]
    assert failed_b == []
    assert WorldUniqueGuest.objects.get(template=orange_1).owner_manor_id == manor_a.pk
    assert WorldUniqueGuest.objects.get(template=orange_2).owner_manor_id == manor_b.pk
    assert not RecruitmentCandidate.objects.filter(pk=cand_b.pk).exists()


def test_accept_collision_with_zero_wild_cleans_stale_candidate_without_consuming_slot(django_user_model):
    manor_a = ensure_manor(django_user_model.objects.create_user(username="wu_zero_a"))
    manor_b = ensure_manor(django_user_model.objects.create_user(username="wu_zero_b"))
    pool = RecruitmentPool.objects.create(key="wu_zero_pool", name="零在野池", cost={}, draw_count=2)
    orange_only = _make_template("wu_zero_only", "独苗橙客")
    normal_green = _make_template(
        "wu_zero_green",
        "普通绿客",
        rarity=GuestRarity.GREEN,
        recruitable=True,
        is_world_unique=False,
    )

    cand_a = RecruitmentCandidate.objects.create(
        manor=manor_a,
        pool=pool,
        template=orange_only,
        display_name=orange_only.name,
        rarity=GuestRarity.ORANGE,
        archetype="military",
    )
    cand_b_unique = RecruitmentCandidate.objects.create(
        manor=manor_b,
        pool=pool,
        template=orange_only,
        display_name=orange_only.name,
        rarity=GuestRarity.ORANGE,
        archetype="military",
    )
    cand_b_normal = RecruitmentCandidate.objects.create(
        manor=manor_b,
        pool=pool,
        template=normal_green,
        display_name=normal_green.name,
        rarity=GuestRarity.GREEN,
        archetype="military",
    )

    # 先让 A 拿走唯一橙客，并确保全库没有任何其他在野唯一橙客
    WorldUniqueGuest.objects.exclude(template=orange_only).delete()
    GuestTemplate.objects.filter(rarity=GuestRarity.ORANGE, recruitable=True, is_world_unique=True).exclude(
        pk=orange_only.pk
    ).update(is_world_unique=False)
    finalize_candidate(cand_a)

    # B 同时接纳失效的唯一橙客与普通绿客：不发补偿、清理失效候补、绿客成功入队
    guests_b, failed_b = bulk_finalize_candidates([cand_b_unique, cand_b_normal])
    assert [g.template_id for g in guests_b] == [normal_green.id]
    assert len(failed_b) == 1
    assert getattr(failed_b[0], "_failure_reason", None) == "world_unique_unavailable"
    assert _format_failed_candidate_message(failed_b) == "1 名唯一名将已投奔他处"
    assert not RecruitmentCandidate.objects.filter(pk=cand_b_unique.pk).exists()
    assert not RecruitmentCandidate.objects.filter(pk=cand_b_normal.pk).exists()


def test_recruitable_world_unique_orange_lifecycle_dismiss_defect_capture_and_shield(
    django_user_model,
    monkeypatch,
):
    owner = ensure_manor(django_user_model.objects.create_user(username="wu_life_owner"))
    captor = ensure_manor(django_user_model.objects.create_user(username="wu_life_captor"))
    orange = _make_template("wu_life_orange", "关羽测试")
    pool = RecruitmentPool.objects.create(key="wu_life_pool", name="周期池", cost={}, draw_count=1)

    # 1. 绕过唯一服务直接创建被总闸门拦截
    with pytest.raises(WorldUniqueGuestError, match="唯一门客招募流程"):
        create_guest_from_template(manor=owner, template=orange)

    # 2. 招募入队后，不禁止开免战牌（免战牌限制仅对吕布生效）
    cand = RecruitmentCandidate.objects.create(
        manor=owner,
        pool=pool,
        template=orange,
        display_name=orange.name,
        rarity=GuestRarity.ORANGE,
        archetype="military",
    )
    guest = finalize_candidate(cand)
    activate_peace_shield(owner, duration_seconds=3600)
    owner.refresh_from_db()
    assert owner.peace_shield_until is not None

    # 3. 允许辞退并回归在野
    dismiss_guest(guest)
    assert get_world_unique_guest_status(template_key=orange.key)["is_available"] is True

    # 4. 再次招募后允许被俘进监牢（非吕布特例）
    cand2 = RecruitmentCandidate.objects.create(
        manor=owner,
        pool=pool,
        template=orange,
        display_name=orange.name,
        rarity=GuestRarity.ORANGE,
        archetype="military",
    )
    guest2 = finalize_candidate(cand2)
    monkeypatch.setattr(capture_service, "_can_attempt_capture", lambda *_args, **_kwargs: True)
    run = RaidRun.objects.create(attacker=captor, defender=owner)
    report = SimpleNamespace(winner="attacker", attacker_team=[], defender_team=[{"guest_id": guest2.pk}])
    capture_payload = capture_service._try_capture_guest(run, report, True, rng=random.Random(1))
    assert capture_payload is not None
    state = WorldUniqueGuest.objects.get(template=orange)
    assert state.status == WorldUniqueGuest.Status.CAPTURED
    assert state.owner_manor_id == captor.pk
    prisoner = JailPrisoner.objects.get(pk=state.owner_prisoner_id)
    assert prisoner.captor_id == captor.pk

    # 5. 真人释放囚徒按「聚贤庄 -> 逍遥山庄 -> 邮件」归还原主（原主聚贤庄有空位时直接归队 RETURNED），再测试低忠诚叛逃销毁装备并回归在野
    from gameplay.services.jail import release_prisoner

    release_prisoner(captor, prisoner.pk)
    prisoner.refresh_from_db()
    assert prisoner.status == JailPrisoner.Status.RETURNED
    state.refresh_from_db()
    assert state.status == WorldUniqueGuest.Status.SERVING
    assert state.owner_manor_id == owner.pk
    assert get_world_unique_guest_status(template_key=orange.key)["is_available"] is False

    guest3 = Guest.objects.get(manor=owner, template=orange)
    guest3.loyalty = 5
    guest3.save(update_fields=["loyalty"])
    from gameplay.models import InventoryItem, ItemTemplate

    ItemTemplate.objects.create(key="wu_life_blade", name="青龙测试刀", effect_type="equip_weapon", rarity="orange")
    gear_tpl = GearTemplate.objects.create(key="wu_life_blade", name="青龙测试刀", slot=GearSlot.WEAPON)
    gear = GearItem.objects.create(manor=owner, template=gear_tpl, guest=guest3)

    defected = guest_tasks._process_defection_batch([guest3.pk], create_message=lambda **_kwargs: None)
    assert defected == 1
    assert not Guest.objects.filter(pk=guest3.pk).exists()
    gear.refresh_from_db()
    assert gear.guest_id is None
    assert gear.inventory_backed is True
    assert InventoryItem.objects.get(manor=owner, template__key="wu_life_blade").quantity == 1
    assert GuestDefection.objects.filter(guest_id=guest3.pk).exists()
    assert get_world_unique_guest_status(template_key=orange.key)["is_available"] is True


def test_lubu_still_blocks_peace_shield(django_user_model):
    owner = ensure_manor(django_user_model.objects.create_user(username="wu_lubu_shield"))
    lubu_tpl = _make_template(WORLD_UNIQUE_LUBU_TEMPLATE_KEY, "吕布", recruitable=False, is_world_unique=True)
    lubu = create_guest_from_template(manor=owner, template=lubu_tpl, allow_world_unique=True)
    WorldUniqueGuest.objects.filter(template=lubu_tpl).update(
        status=WorldUniqueGuest.Status.SERVING,
        owner_manor=owner,
        owner_guest=lubu,
    )
    with pytest.raises(PeaceShieldUnavailableError, match="吕布"):
        activate_peace_shield(owner, duration_seconds=3600)


def test_virtual_player_catalog_and_default_pool_exclude_world_unique_oranges():
    unique_orange = _make_template("wu_bot_excluded_orange", "机器人禁招橙客")
    normal_purple = _make_template(
        "wu_bot_allowed_purple",
        "机器人可招紫客",
        rarity=GuestRarity.PURPLE,
        recruitable=True,
        is_world_unique=False,
    )
    default_pool = recruitment_templates._get_recruitable_templates_by_rarity()
    default_ids = {tpl.id for group in default_pool.values() for tpl in group}
    assert unique_orange.id not in default_ids
    assert normal_purple.id in default_ids

    player_pool = recruitment_templates._get_recruitable_templates_by_rarity(include_world_unique=True)
    player_ids = {tpl.id for group in player_pool.values() for tpl in group}
    assert unique_orange.id in player_ids

    catalog = load_bootstrap_catalog(load_virtual_player_config())
    catalog_keys = {entry.key for entry in catalog.guests}
    assert unique_orange.key not in catalog_keys
    assert normal_purple.key in catalog_keys


def test_super_guest_summon_card_fails_cleanly_when_all_unique_oranges_are_occupied(django_user_model, monkeypatch):
    manor_a = ensure_manor(django_user_model.objects.create_user(username="wu_card_a"))
    manor_b = ensure_manor(django_user_model.objects.create_user(username="wu_card_b"))
    orange = _make_template("wu_card_orange", "卡池橙客")
    guest_a = create_guest_from_template(manor=manor_a, template=orange, allow_world_unique=True)
    WorldUniqueGuest.objects.filter(template=orange).update(
        status=WorldUniqueGuest.Status.SERVING,
        owner_manor=manor_a,
        owner_guest=guest_a,
    )
    card_tpl = ItemTemplate.objects.create(
        key="wu_super_card_test",
        name="超级门客召唤卡",
        effect_type=ItemTemplate.EffectType.TOOL,
        rarity="orange",
        is_usable=True,
        effect_payload={"action": SUPER_GUEST_SUMMON_ACTION},
    )
    card = InventoryItem.objects.create(
        manor=manor_b,
        template=card_tpl,
        quantity=1,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
    )
    monkeypatch.setattr(
        "guests.services.recruitment_templates._get_recruitable_templates_by_rarity",
        lambda *, include_world_unique=False: {GuestRarity.ORANGE: [orange] if include_world_unique else []},
    )
    with pytest.raises(NoTemplateAvailableError):
        use_inventory_item(card, manor_b)
    card.refresh_from_db()
    assert card.quantity == 1


def test_load_guest_templates_protects_existing_duplicates_and_enables_clean_unique(django_user_model, tmp_path):
    manor_1 = ensure_manor(django_user_model.objects.create_user(username="wu_sync_1"))
    manor_2 = ensure_manor(django_user_model.objects.create_user(username="wu_sync_2"))

    dup_tpl = _make_template("wu_sync_dup", "测试服存量橙客", is_world_unique=False)
    Guest.objects.create(manor=manor_1, template=dup_tpl)
    Guest.objects.create(manor=manor_2, template=dup_tpl)

    clean_tpl = _make_template("wu_sync_clean", "新服干净橙客", is_world_unique=False)

    payload = {
        "templates": [
            {
                "key": dup_tpl.key,
                "name": dup_tpl.name,
                "archetype": "military",
                "rarity": "orange",
                "recruitable": True,
                "is_world_unique": True,
            },
            {
                "key": clean_tpl.key,
                "name": clean_tpl.name,
                "archetype": "military",
                "rarity": "orange",
                "recruitable": True,
                "is_world_unique": True,
            },
        ]
    }
    main_file = tmp_path / "templates.json"
    main_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    empty_skills = tmp_path / "skills.json"
    empty_skills.write_text("{}", encoding="utf-8")
    empty_heroes = tmp_path / "heroes"
    empty_heroes.mkdir()

    call_command(
        "load_guest_templates",
        file=str(main_file),
        skills_file=str(empty_skills),
        heroes_dir=str(empty_heroes),
        skip_images=True,
        verbosity=0,
    )

    dup_tpl.refresh_from_db()
    clean_tpl.refresh_from_db()
    assert dup_tpl.is_world_unique is False
    assert clean_tpl.is_world_unique is True
    assert WorldUniqueGuest.objects.get(template=clean_tpl).status == WorldUniqueGuest.Status.WILD


def test_recruitment_hall_does_not_render_world_unique_orange_directory(django_user_model):
    owner = ensure_manor(django_user_model.objects.create_user(username="wu_hall_owner"))
    owner.name = "名将庄园"
    owner.save(update_fields=["name"])
    wild_orange = _make_template("wu_hall_wild", "在野橙将")
    serving_orange = _make_template("wu_hall_serving", "仕官橙将")
    guest = create_guest_from_template(manor=owner, template=serving_orange, allow_world_unique=True)
    WorldUniqueGuest.objects.filter(template=serving_orange).update(
        status=WorldUniqueGuest.Status.SERVING,
        owner_manor=owner,
        owner_guest=guest,
    )

    context = get_recruitment_hall_context(owner, records_limit=5, use_cache=False)
    assert "world_unique_orange_summary" not in context
    html = render_to_string("gameplay/recruitment_hall.html", context)
    assert "天下名将录" not in html
    assert wild_orange.name not in html
    assert serving_orange.name not in html


def test_low_prestige_manor_cannot_recruit_orange_through_hall_even_with_fallback(django_user_model, monkeypatch):
    manor = ensure_manor(django_user_model.objects.create_user(username="wu_low_prestige"))
    manor.prestige = 1999
    manor.save(update_fields=["prestige"])
    pool = RecruitmentPool.objects.create(key="wu_prestige_pool", name="声望门槛池", cost={}, draw_count=2)
    orange_only = _make_template("wu_prestige_orange", "高望橙将")
    black_fallback = _make_template(
        "wu_prestige_black",
        "乡民丙",
        rarity=GuestRarity.BLACK,
        recruitable=True,
        is_world_unique=False,
    )

    monkeypatch.setattr(
        recruitment_templates,
        "_get_recruitable_templates_by_rarity",
        lambda *, include_world_unique=False: {
            GuestRarity.ORANGE: [orange_only] if include_world_unique else [],
            GuestRarity.PURPLE: [],
            GuestRarity.BLACK: [black_fallback],
        },
    )
    monkeypatch.setattr(recruitment_templates, "_get_hermit_templates", lambda: [])

    # 即便强行抽到橙色或紫色（紫池为空），低于 2000 声望时也绝不能出橙客或向上兜底到橙客。
    monkeypatch.setattr(recruitment_templates, "choose_rarity", lambda _rng, **_kw: GuestRarity.ORANGE)
    low_orange_candidates = recruitment._build_recruitment_candidates(manor, pool, seed=11, total_draw_count=2)
    assert [c.template_id for c in low_orange_candidates] == [black_fallback.id, black_fallback.id]

    monkeypatch.setattr(recruitment_templates, "choose_rarity", lambda _rng, **_kw: GuestRarity.PURPLE)
    low_purple_fallback = recruitment._build_recruitment_candidates(manor, pool, seed=12, total_draw_count=2)
    assert [c.template_id for c in low_purple_fallback] == [black_fallback.id, black_fallback.id]

    # 达到 2000 声望后，聚贤庄立即解锁招募在野唯一橙客。
    manor.prestige = 2000
    manor.save(update_fields=["prestige"])
    monkeypatch.setattr(recruitment_templates, "choose_rarity", lambda _rng, **_kw: GuestRarity.ORANGE)
    unlocked_candidates = recruitment._build_recruitment_candidates(manor, pool, seed=13, total_draw_count=1)
    assert [c.template_id for c in unlocked_candidates] == [orange_only.id]


def test_super_guest_summon_card_is_not_blocked_by_hall_prestige_threshold(django_user_model):
    manor = ensure_manor(django_user_model.objects.create_user(username="wu_card_low_prestige"))
    assert manor.prestige == 0
    wild_orange = _make_template("wu_card_wild_orange", "神卡橙将")
    GuestTemplate.objects.filter(rarity=GuestRarity.ORANGE, recruitable=True).exclude(pk=wild_orange.pk).update(
        recruitable=False
    )
    recruitment_templates.clear_template_cache()

    card_tpl, _ = ItemTemplate.objects.get_or_create(
        key="super_guest_summon_card",
        defaults={
            "name": "超级门客招募卡",
            "effect_type": "tool",
            "effect_payload": {"action": SUPER_GUEST_SUMMON_ACTION},
            "is_usable": True,
        },
    )
    if not card_tpl.is_usable:
        card_tpl.is_usable = True
        card_tpl.save(update_fields=["is_usable"])
    inv_item = InventoryItem.objects.create(
        manor=manor,
        template=card_tpl,
        quantity=1,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
    )

    result = use_inventory_item(inv_item, quantity=1)
    assert result["全服唯一"] is True
    assert WorldUniqueGuest.objects.get(template=wild_orange).owner_manor_id == manor.pk


def test_purple_draw_exhausted_never_escalates_to_orange_even_with_high_prestige(django_user_model, monkeypatch):
    manor = ensure_manor(django_user_model.objects.create_user(username="wu_high_prestige_no_escalate"))
    manor.prestige = 240_000
    manor.save(update_fields=["prestige"])
    pool = RecruitmentPool.objects.create(key="wu_pool_no_escalate", name="高声望防越级池", cost={}, draw_count=3)
    orange_only = _make_template("wu_no_escalate_orange", "高声望唯一橙")
    black_fallback = GuestTemplate.objects.create(
        key="wu_no_escalate_black",
        name="高声望兜底黑",
        rarity=GuestRarity.BLACK,
        archetype=GuestArchetype.MILITARY,
        recruitable=True,
        is_world_unique=False,
    )

    monkeypatch.setattr(
        recruitment_templates,
        "_get_recruitable_templates_by_rarity",
        lambda *, include_world_unique=False: {
            GuestRarity.ORANGE: [orange_only] if include_world_unique else [],
            GuestRarity.PURPLE: [],
            GuestRarity.BLACK: [black_fallback],
        },
    )
    monkeypatch.setattr(recruitment_templates, "_get_hermit_templates", lambda: [])
    monkeypatch.setattr(recruitment_templates, "choose_rarity", lambda _rng, **_kw: GuestRarity.PURPLE)

    candidates = recruitment._build_recruitment_candidates(manor, pool, seed=19, total_draw_count=3)
    assert [c.template_id for c in candidates] == [black_fallback.id, black_fallback.id, black_fallback.id]


def test_orphan_unique_guest_defection_mail_does_not_claim_returned_to_wild(django_user_model):
    from gameplay.models import Message
    from guests.tasks import _process_defection_batch

    manor = ensure_manor(django_user_model.objects.create_user(username="wu_orphan_defect_owner"))
    tpl = _make_template("wu_orphan_defect_tpl", "孤立唯一将")
    # 模拟孤立数据：已有 Guest 实例，但没有对应 SERVING 状态的 WorldUniqueGuest 行。
    WorldUniqueGuest.objects.filter(template=tpl).delete()
    orphan_guest = Guest.objects.create(
        manor=manor,
        template=tpl,
        loyalty=0,
        status=GuestStatus.IDLE,
    )

    processed = _process_defection_batch(
        [int(orphan_guest.id)],
        create_message=Message.objects.create,
    )
    assert processed == 1
    assert not Guest.objects.filter(pk=orphan_guest.pk).exists()
    mail = Message.objects.filter(manor=manor).order_by("-id").first()
    assert mail is not None
    assert "重归在野" not in mail.body


def test_migration_0106_handles_bot_owner_and_single_held_prisoner(django_user_model):
    import importlib
    from datetime import timedelta

    from django.apps import apps
    from django.db import connection
    from django.utils import timezone

    from gameplay.models import BotProfile, JailPrisoner

    migration_mod = importlib.import_module("guests.migrations.0106_recruitable_orange_world_unique")

    real_manor = ensure_manor(django_user_model.objects.create_user(username="mig0106_real"))
    bot_manor = ensure_manor(django_user_model.objects.create_user(username="mig0106_bot"))
    now = timezone.now()
    BotProfile.objects.create(
        manor=bot_manor,
        archetype=BotProfile.Archetype.BALANCED,
        growth_seed=101,
        next_growth_at=now,
        abandon_at=now + timedelta(days=30),
        retire_at=now + timedelta(days=60),
    )
    captor_manor = ensure_manor(django_user_model.objects.create_user(username="mig0106_captor"))

    tpl_wild = GuestTemplate.objects.create(
        key="mig0106_orange_wild",
        name="迁移在野橙",
        rarity=GuestRarity.ORANGE,
        archetype=GuestArchetype.MILITARY,
        recruitable=True,
        is_world_unique=False,
    )
    tpl_real = GuestTemplate.objects.create(
        key="mig0106_orange_real",
        name="迁移真人橙",
        rarity=GuestRarity.ORANGE,
        archetype=GuestArchetype.MILITARY,
        recruitable=True,
        is_world_unique=False,
    )
    real_guest = Guest.objects.create(manor=real_manor, template=tpl_real)

    tpl_bot = GuestTemplate.objects.create(
        key="mig0106_orange_bot",
        name="迁移虚拟橙",
        rarity=GuestRarity.ORANGE,
        archetype=GuestArchetype.MILITARY,
        recruitable=True,
        is_world_unique=False,
    )
    Guest.objects.create(manor=bot_manor, template=tpl_bot)

    tpl_prisoner = GuestTemplate.objects.create(
        key="mig0106_orange_prisoner",
        name="迁移俘虏橙",
        rarity=GuestRarity.ORANGE,
        archetype=GuestArchetype.MILITARY,
        recruitable=True,
        is_world_unique=False,
    )
    prisoner = JailPrisoner.objects.create(
        captor=captor_manor,
        original_manor=real_manor,
        guest_template=tpl_prisoner,
        original_guest_name="迁移俘虏橙",
        original_level=10,
        captured_loyalty=50,
        status=JailPrisoner.Status.HELD,
    )

    class _DummySchemaEditor:
        def __init__(self, conn):
            self.connection = conn

    migration_mod.enable_recruitable_orange_world_unique(apps, _DummySchemaEditor(connection))

    tpl_wild.refresh_from_db()
    tpl_real.refresh_from_db()
    tpl_bot.refresh_from_db()
    tpl_prisoner.refresh_from_db()

    assert tpl_wild.is_world_unique is True
    assert WorldUniqueGuest.objects.get(template=tpl_wild).status == WorldUniqueGuest.Status.WILD

    assert tpl_real.is_world_unique is True
    real_state = WorldUniqueGuest.objects.get(template=tpl_real)
    assert real_state.status == WorldUniqueGuest.Status.SERVING
    assert real_state.owner_guest_id == real_guest.id

    # 仅虚拟玩家持有时跳过启用，防止 Bot 锁死唯一名额。
    assert tpl_bot.is_world_unique is False
    assert not WorldUniqueGuest.objects.filter(template=tpl_bot).exists()

    # 仅 1 名在押俘虏时直接进入 CAPTURED 唯一态。
    assert tpl_prisoner.is_world_unique is True
    prisoner_state = WorldUniqueGuest.objects.get(template=tpl_prisoner)
    assert prisoner_state.status == WorldUniqueGuest.Status.CAPTURED
    assert prisoner_state.owner_prisoner_id == prisoner.id
    assert prisoner_state.owner_manor_id == captor_manor.id
