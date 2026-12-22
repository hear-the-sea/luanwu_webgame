from __future__ import annotations

import importlib
import random
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from django.apps import apps
from django.conf import settings
from django.db import connection

from battle.combatants_pkg.core import Combatant
from battle.simulation.attack_execution import _perform_attack
from battle.simulation.target_selection import select_attack_targets
from battle.skills import apply_skill_statuses, consume_pending_silenced_event, trigger_skills
from battle.status_manager import prepare_combatants_for_round
from battle.support_effects import (
    WU_GANG_SKILL_KEY,
    cleanse_unit_negative_statuses,
    get_wu_gang_normal_attack_multiplier,
    unit_forbids_active_skills,
)
from battle.utils.status_effects import CONTROL_STATUS_EFFECTS, is_unit_silenced
from core.exceptions import GuestError
from gameplay.models import InventoryItem, ItemTemplate
from gameplay.services.inventory.guest_items import use_guest_rebirth_card
from gameplay.services.manor.core import ensure_manor
from guests.constants import CRAYON_SHINCHAN_TEMPLATE_KEY, GENIE_THREE_WISHES_SKILL_KEY, SHINCHAN_BUTT_HULA_SKILL_KEY
from guests.models import Guest, GuestRarity, GuestSkill, GuestStatus, GuestTemplate, Skill
from guests.services.skills import forget_guest_skill, is_unforgettable_skill

migration_0132 = importlib.import_module("guests.migrations.0132_shinchan_butt_hula_skill")


def _load_yaml(relative_path: str) -> dict:
    path = Path(settings.BASE_DIR) / "data" / relative_path
    with path.open("r", encoding="utf-8") as handle:
        return yaml.safe_load(handle) or {}


def _shinchan_skill() -> dict:
    skills = {row["key"]: row for row in _load_yaml("guest_skills.yaml")["skills"]}
    return skills[SHINCHAN_BUTT_HULA_SKILL_KEY]


def _make_unit(
    *,
    name: str,
    side: str = "defender",
    kind: str = "guest",
    attack: int = 1000,
    defense: int = 100,
    agility: int = 100,
    intellect: int = 100,
    hp: int = 10000,
    max_hp: int = 10000,
    luck: int = 300,
    slot: int = 1,
    skills: list[dict] | None = None,
    has_acted_this_round: bool = False,
) -> Combatant:
    unit = Combatant(
        side=side,
        name=name,
        kind=kind,
        rarity="purple",
        luck=luck,
        troop_strength=100 if kind == "troop" else 0,
        template_key=name,
        guest_id=slot if kind == "guest" else None,
        combatant_slot=slot,
        attack=attack,
        defense=defense,
        agility=agility,
        intellect_attr=intellect,
        hp=hp,
        max_hp=max_hp,
        priority=0,
        skills=list(skills or []),
    )
    unit.current_round = 1
    unit.has_acted_this_round = has_acted_this_round
    return unit


class _FixedRng:
    def __init__(self, value: float = 0.0):
        self.value = value

    def random(self) -> float:
        return self.value

    def shuffle(self, seq) -> None:
        return None

    def choice(self, seq):
        return seq[0]

    def uniform(self, a: float, _b: float) -> float:
        return a


def test_shinchan_butt_hula_yaml_and_unforgettable_contract():
    skill = _shinchan_skill()
    assert skill["name"] == "屁屁草裙舞"
    assert skill["rarity"] == "purple"
    assert skill["kind"] == "active"
    assert skill["targets"] == 2
    assert skill["status_effect"] == "silenced"
    assert skill["status_probability"] == pytest.approx(0.90)
    assert skill["status_duration"] == 1
    assert skill["passive_config"]["active"]["cooldown_rounds"] == 2
    assert skill["passive_config"]["active"]["target_priority"] == "highest_attack_unsilenced_guest"
    assert "silenced" not in CONTROL_STATUS_EFFECTS

    heroes = {row["key"]: row for row in _load_yaml("guests/original.yaml")["heroes"]["purple"]}
    assert heroes[CRAYON_SHINCHAN_TEMPLATE_KEY]["skills"] == [SHINCHAN_BUTT_HULA_SKILL_KEY]
    assert is_unforgettable_skill(SHINCHAN_BUTT_HULA_SKILL_KEY) is True


def test_shinchan_butt_hula_prefers_highest_attack_unsilenced_guests_and_falls_back():
    hula = _shinchan_skill()
    shinchan = _make_unit(name="蜡笔小新", side="attacker", slot=1, skills=[hula])
    low_guest = _make_unit(name="低攻门客", side="defender", attack=800, slot=1)
    high_silenced = _make_unit(name="高攻已沉默", side="defender", attack=3000, slot=2)
    high_silenced.status_effects["silenced"] = {"active": 0, "pending": 1}
    mid_unsilenced = _make_unit(name="中攻未沉默", side="defender", attack=1800, slot=3)
    troop = _make_unit(name="前排护院", side="defender", kind="troop", attack=5000, slot=4)

    selection = select_attack_targets(
        shinchan,
        [shinchan],
        [low_guest, high_silenced, mid_unsilenced, troop],
        _FixedRng(0.0),
        lambda _actor, _rng: [hula],
    )
    assert selection is not None
    assert [u.name for u in selection.engaged_targets] == ["中攻未沉默", "低攻门客"]

    # 门客不足 2 名时，剩余槽位才补打护院
    selection_fallback = select_attack_targets(
        shinchan,
        [shinchan],
        [low_guest, troop],
        _FixedRng(0.0),
        lambda _actor, _rng: [hula],
    )
    assert selection_fallback is not None
    assert [u.name for u in selection_fallback.engaged_targets] == ["低攻门客", "前排护院"]


def test_silenced_status_converts_on_troops_defers_for_acted_and_is_cleanseable():
    hula = _shinchan_skill()
    troop = _make_unit(name="护院", kind="troop", slot=1)
    assert apply_skill_statuses([hula], troop, _FixedRng(0.0)) == ["虚弱"]
    assert troop.status_effects.get("weakened", {}).get("active") == 1
    assert "silenced" not in troop.status_effects

    acted_guest = _make_unit(name="已行动门客", slot=2, has_acted_this_round=True)
    assert apply_skill_statuses([hula], acted_guest, _FixedRng(0.0)) == ["气急败坏"]
    assert acted_guest.status_effects["silenced"] == {"active": 0, "pending": 1}
    assert is_unit_silenced(acted_guest) is False
    assert is_unit_silenced(acted_guest, include_pending=True) is True
    assert unit_forbids_active_skills(acted_guest) is False

    # 下回合晋升为 active 后禁止主动技并可被净化
    prepare_combatants_for_round([], [acted_guest], round_no=2, promote_pending=True)
    assert is_unit_silenced(acted_guest) is True
    assert unit_forbids_active_skills(acted_guest) is True

    cleansed = cleanse_unit_negative_statuses(acted_guest)
    assert "气急败坏" in cleansed
    assert is_unit_silenced(acted_guest) is False


def test_silence_forbids_active_emits_log_preserves_genie_wishes_and_respects_wugang():
    active_skill = {
        "key": "dummy_burst",
        "name": "测试爆发",
        "kind": "active",
        "targets": 1,
        "damage_formula": {"base": 500, "ally": {"force": 2.0}, "enemy": {}},
    }
    genie_skill = {"key": GENIE_THREE_WISHES_SKILL_KEY, "name": "三愿奇术", "kind": "passive"}
    genie = _make_unit(name="灯神", side="attacker", slot=1, skills=[genie_skill, active_skill])
    defender = _make_unit(name="靶子", side="defender", slot=2)
    genie.status_effects["silenced"] = {"active": 1, "pending": 0}

    triggered = trigger_skills(genie, _FixedRng(0.0), attacker_team=[genie], defender_team=[defender])
    assert all(s.get("kind") != "active" for s in triggered)
    assert genie.battle_state.get("_genie_three_wishes_used", 0) == 0
    event = consume_pending_silenced_event(genie)
    assert event is not None
    assert event["effect"] == "气急败坏"

    # 被沉默的单位在真实攻击结算中会把「气急败坏」日志挂到 passive_events_before
    genie.status_effects["silenced"] = {"active": 1, "pending": 0}
    report = _perform_attack(genie, [genie], [defender], random.Random(7), round_priority=0)
    assert report is not None
    assert report.get("skill_used") in (None, "")
    assert any(ev.get("effect") == "气急败坏" for ev in report.get("passive_events_before") or [])

    # 护院或吴刚「伐桂」本身无可用主动技，不误发「气急败坏」日志且吴刚普攻倍率不变
    wugang = _make_unit(
        name="吴刚",
        side="attacker",
        slot=3,
        skills=[{"key": WU_GANG_SKILL_KEY, "name": "伐桂", "kind": "passive"}],
    )
    wugang.status_effects["silenced"] = {"active": 1, "pending": 0}
    trigger_skills(wugang, _FixedRng(0.0), attacker_team=[wugang], defender_team=[defender])
    assert consume_pending_silenced_event(wugang) is None
    assert get_wu_gang_normal_attack_multiplier(wugang) == pytest.approx(2.0)


def test_shinchan_butt_hula_triggers_cooldown_after_cast():
    hula = _shinchan_skill()
    shinchan = _make_unit(name="蜡笔小新", side="attacker", slot=1, luck=300, skills=[hula])
    defender = _make_unit(name="目标", side="defender", slot=2, intellect=0, hp=50000, max_hp=50000)

    report = _perform_attack(shinchan, [shinchan], [defender], _FixedRng(0.0), round_priority=0)
    assert report is not None
    ready_map = shinchan.battle_state.get("_active_skill_ready_round") or {}
    assert ready_map.get(SHINCHAN_BUTT_HULA_SKILL_KEY) == 4  # 第1回合施放，CD 2 -> 第4回合就绪

    # 第2、3回合处于冷却，不可再释放
    shinchan.current_round = 2
    assert trigger_skills(shinchan, _FixedRng(0.0), attacker_team=[shinchan], defender_team=[defender]) == []
    shinchan.current_round = 3
    assert trigger_skills(shinchan, _FixedRng(0.0), attacker_team=[shinchan], defender_team=[defender]) == []
    shinchan.current_round = 4
    assert [
        s["key"] for s in trigger_skills(shinchan, _FixedRng(0.0), attacker_team=[shinchan], defender_team=[defender])
    ] == [SHINCHAN_BUTT_HULA_SKILL_KEY]


@pytest.mark.django_db
def test_migration_0132_idempotent_unforgettable_and_rebirth_keeps_butt_hula(django_user_model):
    user = django_user_model.objects.create_user(username="shinchan_mig_user", password="pass123")
    manor = ensure_manor(user)

    base_tpl, _ = GuestTemplate.objects.update_or_create(
        key=CRAYON_SHINCHAN_TEMPLATE_KEY,
        defaults={"name": "蜡笔小新", "rarity": GuestRarity.PURPLE, "archetype": "military", "recruitable": False},
    )
    converted_tpl, _ = GuestTemplate.objects.update_or_create(
        key=f"guest_rarity_conversion_orange_{base_tpl.pk}",
        defaults={"name": "蜡笔小新", "rarity": GuestRarity.ORANGE, "archetype": "military"},
    )
    unrelated_converted_tpl, _ = GuestTemplate.objects.update_or_create(
        key=f"guest_rarity_conversion_orange_{base_tpl.pk + 9999}",
        defaults={"name": "其他升阶门客", "rarity": GuestRarity.ORANGE, "archetype": "military"},
    )
    existing_books = [
        Skill.objects.create(key=f"mig0132_book_{i}", name=f"存量书{i}", rarity="purple", kind="active")
        for i in range(1, 4)
    ]

    full_slot_shinchan = Guest.objects.create(manor=manor, template=base_tpl, level=50, status=GuestStatus.IDLE)
    for skill in existing_books:
        GuestSkill.objects.create(guest=full_slot_shinchan, skill=skill, source=GuestSkill.Source.BOOK)
    orange_shinchan = Guest.objects.create(manor=manor, template=converted_tpl, level=50, status=GuestStatus.IDLE)
    unrelated_guest = Guest.objects.create(
        manor=manor, template=unrelated_converted_tpl, level=50, status=GuestStatus.IDLE
    )

    schema_editor = SimpleNamespace(connection=connection)
    migration_0132.apply_shinchan_butt_hula_skill(apps, schema_editor)
    # 二次执行严格幂等
    migration_0132.apply_shinchan_butt_hula_skill(apps, schema_editor)

    assert list(base_tpl.initial_skills.values_list("key", flat=True)) == [SHINCHAN_BUTT_HULA_SKILL_KEY]
    assert list(converted_tpl.initial_skills.values_list("key", flat=True)) == [SHINCHAN_BUTT_HULA_SKILL_KEY]
    assert list(unrelated_converted_tpl.initial_skills.values_list("key", flat=True)) == []
    assert set(full_slot_shinchan.guest_skills.values_list("skill__key", flat=True)) == {
        "mig0132_book_1",
        "mig0132_book_2",
        "mig0132_book_3",
        SHINCHAN_BUTT_HULA_SKILL_KEY,
    }
    assert list(orange_shinchan.guest_skills.values_list("skill__key", flat=True)) == [SHINCHAN_BUTT_HULA_SKILL_KEY]
    assert list(unrelated_guest.guest_skills.values_list("skill__key", flat=True)) == []

    # 不可遗忘，且重生卡保留「屁屁草裙舞」
    hula_gs = full_slot_shinchan.guest_skills.get(skill__key=SHINCHAN_BUTT_HULA_SKILL_KEY)
    assert is_unforgettable_skill(hula_gs.skill) is True
    with pytest.raises(GuestError, match="不可遗忘"):
        forget_guest_skill(full_slot_shinchan, hula_gs.pk)

    rebirth_tpl, _ = ItemTemplate.objects.get_or_create(
        key="test_shinchan_rebirth_card",
        defaults={
            "name": "重生卡",
            "effect_type": ItemTemplate.EffectType.TOOL,
            "effect_payload": {"action": "rebirth_guest"},
        },
    )
    rebirth_item = InventoryItem.objects.create(
        manor=manor,
        template=rebirth_tpl,
        quantity=1,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
    )
    use_guest_rebirth_card(manor, rebirth_item, full_slot_shinchan.pk)
    assert list(full_slot_shinchan.guest_skills.values_list("skill__key", flat=True)) == [SHINCHAN_BUTT_HULA_SKILL_KEY]
